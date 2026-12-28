"""Verify and open selected physical raster and vector inputs."""

from collections.abc import Iterator
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Literal

import numpy as np
import pyarrow as pa
import shapely as shp
from osgeo import gdal, ogr, osr

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.execution.runtime import RunFilePins
from worldatlas.map_build.execution.timing import TaskTiming
from worldatlas.map_build.inputs.configuration import LandLayer
from worldatlas.shared.files import FilePin
from worldatlas.source_assets.cache import SourceCache


class ShardMask(FilePin):
    """Pin one completed water mask and its report."""

    status: Literal['candidate-only']
    report: FilePin


def open_physical_cache(
    directory: Path,
    pins: RunFilePins,
    timing: TaskTiming | None,
    *,
    pending_download_directory: Path | None = None,
) -> closing[SourceCache]:
    """Open a process-local cache for physical source files.

    Args:
        directory: Shared directory for verified source files.
        pins: Checksum verifier for this build attempt.
        timing: Physical build recorder, or None during a later division.
        pending_download_directory: Staging directory for parallel downloads.

    Returns:
        A context manager that closes the cache on exit.
    """
    return closing(
        SourceCache(
            directory,
            checksum=pins.source_digest,
            check_cancelled=check_cancelled,
            pending_download_directory=pending_download_directory,
            measure_download=lambda key: (
                timing.measure('physical', f'download/{key}', timing_kind='download')
                if timing is not None
                else nullcontext()
            ),
        )
    )


def checked_files(spec: LandLayer[FilePin], pins: RunFilePins) -> dict[str, str]:
    """Verify all files that can affect the selected vector dataset.

    Args:
        spec: Dataset path and checksums for every required file.
        pins: Attempt-local file checksum verifier.

    Returns:
        Absolute path strings mapped to SHA-256 digests.

    Raises:
        ValueError: A file path is repeated within the layer, or a required file
            or Shapefile companion is unpinned or changed.
    """
    files = {str(Path(f['path']).resolve()): f['sha256'] for f in spec['files']}
    if len(files) != len(spec['files']):
        raise ValueError('coastline file paths must be unique within each layer')
    dataset = str(Path(spec['dataset']).resolve())
    if dataset not in files:
        raise ValueError('dataset must be among hash-pinned files')
    if dataset.lower().endswith('.shp'):
        shapefile = Path(dataset)
        stem = shapefile.with_suffix('')
        for ext in ('.shp', '.shx', '.dbf', '.prj'):
            if str(shapefile.with_suffix(ext)) not in files:
                raise ValueError('shapefile needs pinned .shp, .shx, .dbf and .prj')
        # Sidecars may change interpretation; no untracked companion permitted.
        for p in stem.parent.glob(stem.name + '.*'):
            if p.is_file() and str(p.resolve()) not in files:
                raise ValueError(f'unpinned shapefile companion: {p}')
    for p, expected in files.items():
        if pins.source_digest(Path(p)) != expected:
            raise ValueError(f'input digest mismatch: {p}')
    return files


def open_coastline_layer(spec: LandLayer[FilePin]) -> tuple[gdal.Dataset, ogr.Layer]:
    """Open a coastline layer in longitude and latitude and apply its selection.

    Args:
        spec: Dataset path, optional layer name, and explicit filter.

    Returns:
        The dataset and selected layer. Keep the dataset alive while reading the layer.

    Raises:
        ValueError: The layer, coordinate reference, filter, or ID lookup is unavailable.
    """
    ds = ogr.Open(spec['dataset'], 0)
    if ds is None:
        raise ValueError(f"cannot open dataset: {spec['dataset']}")
    layer_name = spec.get('layer')
    layer = ds.GetLayerByName(layer_name) if layer_name else ds.GetLayer(0)
    if layer is None:
        raise ValueError('layer not found')
    if not layer.TestCapability(ogr.OLCRandomRead):
        raise ValueError(
            f"coastline layer must support lookup by feature ID: {spec['dataset']}"
        )
    srs = layer.GetSpatialRef()
    expected = osr.SpatialReference()
    expected.ImportFromEPSG(4326)
    if srs is not None:
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    expected.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    if srs is None or not srs.IsSame(expected):
        raise ValueError(
            'layer must explicitly declare EPSG:4326; reprojection is not implicit'
        )
    feature_filter = spec['where']
    if feature_filter is not None and (
        layer.SetAttributeFilter(feature_filter) != ogr.OGRERR_NONE
    ):
        raise ValueError('invalid source selection predicate')
    return ds, layer


def coastline_batches(
    layer: ogr.Layer, batch_size: int
) -> Iterator[tuple[np.ndarray, pa.Array, np.ndarray]]:
    """Read selected coastline polygons in source order for both physical indexes.

    Args:
        layer: Open coastline layer with its selection already applied.
        batch_size: Maximum number of features per batch.

    Yields:
        Original feature IDs, binary geometry for GDAL and polygons for GEOS.

    Raises:
        ValueError: A feature lacks the ID needed to retrieve it during division.
    """
    options = [f'MAX_FEATURES_IN_BATCH={batch_size}', 'INCLUDE_FID=YES']
    with layer.GetArrowStreamAsPyArrow(options=options) as stream:
        for batch in stream:
            ids = batch.field(layer.GetFIDColumn() or 'OGC_FID').to_numpy()
            if np.any(ids < 0):
                raise ValueError('coastline polygon is missing a feature ID')
            data = batch.field(layer.GetGeometryColumn() or 'wkb_geometry')
            yield ids, data, shp.from_wkb(data.to_numpy(zero_copy_only=False))


def create_mask(path: Path, grid: Grid) -> gdal.Dataset:
    """Create a tiled, one-bit GeoTIFF on the shared physical grid.

    Args:
        path: New TIFF file.
        grid: Validated WGS84 physical grid.

    Returns:
        Writable single-band GDAL dataset.
    """
    dataset = gdal.GetDriverByName('GTiff').Create(
        str(path),
        grid.width,
        grid.height,
        1,
        gdal.GDT_Byte,
        options=[
            'TILED=YES',
            'BLOCKXSIZE=512',
            'BLOCKYSIZE=512',
            'NBITS=1',
            'COMPRESS=DEFLATE',
            'SPARSE_OK=YES',
            'BIGTIFF=YES',
        ],
    )
    dataset.SetGeoTransform(grid.geotransform(0, 0))
    spatial_reference = osr.SpatialReference()
    spatial_reference.ImportFromEPSG(4326)
    dataset.SetSpatialRef(spatial_reference)
    return dataset


def open_mask(entry: FilePin, grid: Grid, files: RunFilePins) -> gdal.Dataset:
    """Open a verified single-band uint8 mask on the physical grid.

    Args:
        entry: File path and expected SHA-256.
        grid: Shared raster dimensions, origin and step.
        files: Attempt-local file checksum verifier.

    Returns:
        GDAL dataset for the aligned WGS84 raster.

    Raises:
        ValueError: The hash, grid, coordinate reference, or band format differs.
    """
    path = Path(entry['path']).resolve()
    if files.pin(path)['sha256'] != entry['sha256']:
        raise ValueError(f'input hash mismatch: {path}')
    ds = gdal.Open(str(path))
    if (
        ds is None
        or ds.RasterXSize != grid.width
        or ds.RasterYSize != grid.height
        or ds.GetGeoTransform() != grid.geotransform(0, 0)
    ):
        raise ValueError(f'grid mismatch: {path}')
    if ds.RasterCount != 1 or ds.GetRasterBand(1).DataType != gdal.GDT_Byte:
        raise ValueError(f'physical mask must have one uint8 band: {path}')
    actual = ds.GetSpatialRef()
    expected = osr.SpatialReference()
    expected.ImportFromEPSG(4326)
    if actual is None:
        raise ValueError(f'missing CRS: {path}')
    actual.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    expected.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    if not actual.IsSame(expected):
        raise ValueError(f'CRS mismatch: {path}')
    return ds
