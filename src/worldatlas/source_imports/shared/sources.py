"""Acquire verified inputs and locate selected datasets for construction methods."""

import time
from collections.abc import Iterator, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any
from zipfile import ZipFile, is_zipfile

from osgeo import gdal
from pyproj import CRS, Transformer
from shapely import from_wkb, transform
from shapely.geometry.base import BaseGeometry

from worldatlas.geodesy.wgs84 import signed_grid_copies, signed_grid_shifts
from worldatlas.source_assets.archives import archive_member
from worldatlas.source_assets.cache import SourceCache
from worldatlas.source_assets.catalog import catalog_sources
from worldatlas.source_imports.shared.recipe_types import SourceId
from worldatlas.source_imports.shared.runtime import Runtime


def read_vector_features(
    path: Path | str, bounds: Sequence[float], fields: Sequence[str] = ()
) -> Iterator[tuple[BaseGeometry, tuple[str | int, ...]]]:
    """Read features near the requested bounds from a single georeferenced layer.

    Args:
        path: GDAL vector dataset path, including a path inside a ZIP.
        bounds: West, south, east, and north limits in WGS84 degrees.
        fields: Names of string or integer attributes to read with each shape.

    Yields:
        Whole features in the query's longitude frame and their attributes.
        At 180°, include features touching the opposite copy of the edge.

    Raises:
        ValueError: The source lacks a single layer or a coordinate reference.
    """
    wgs84 = CRS.from_epsg(4326)
    with gdal.ExceptionMgr(), gdal.OpenEx(str(path), gdal.OF_VECTOR) as dataset:
        if dataset.GetLayerCount() != 1:
            raise ValueError('source requires one vector layer')
        layer = dataset.GetLayer(0)
        reference = layer.GetSpatialRef()
        if reference is None:
            raise ValueError('source requires its coordinate reference')
        source_crs = CRS.from_wkt(reference.ExportToWkt())
        to_source = Transformer.from_crs(wgs84, source_crs, always_xy=True)
        # A Pacific-centred projection can return 179° followed by 181°.
        # Preserve that edge until the whole polygon is on the query grid.
        to_wgs84 = Transformer.from_crs(
            source_crs, wgs84, always_xy=True, force_over=True
        )
        project = not source_crs.equals(wgs84, ignore_axis_order=True)
        west, south, east, north = bounds
        shifts = tuple(signed_grid_shifts(west, east))
        seen = set()
        for shift in shifts:
            # Only the edge of a shifted envelope can meet signed source data.
            left = max(-180, west + shift)
            right = min(180, east + shift)
            layer.SetSpatialFilterRect(
                *to_source.transform_bounds(
                    left, south, right, north, densify_pts=21, errcheck=True
                )
            )
            for feature in layer:
                # Different longitude windows may hit the same native feature.
                if len(shifts) > 1:
                    fid = feature.GetFID()
                    if fid in seen:
                        continue
                    seen.add(fid)
                geometry = from_wkb(bytes(feature.GetGeometryRef().ExportToWkb()))
                if project:
                    geometry = transform(  # pyright: ignore[reportCallIssue]
                        geometry,
                        to_wgs84.transform,  # pyright: ignore[reportArgumentType]
                        interleaved=False,
                    )
                values = tuple(feature[field] for field in fields)
                for part in signed_grid_copies(geometry):
                    left, _, right, _ = part.bounds
                    if left <= east and right >= west:
                        yield part, values


def gdal_dataset_path(path: Path | str, member: str | None = None) -> str:
    """Resolve a local dataset or an archive member for GDAL.

    Args:
        path: Local dataset or ZIP archive.
        member: Dataset path inside the archive. An omitted ZIP member selects
            the sole Shapefile in the archive.

    Returns:
        A filesystem path or GDAL virtual ZIP path.

    Raises:
        ValueError: The archive selection is invalid, missing, or ambiguous.
    """
    path = Path(path).resolve(strict=True)
    if path.suffix.lower() != ".zip":
        if member is None:
            return str(path)
        if not is_zipfile(path):
            raise ValueError("archive member supplied for a non-archive source")
    with ZipFile(path) as archive:
        if member is None:
            # GDAL finds the companion files from the Shapefile entry point.
            candidates = [
                name for name in archive.namelist() if name.lower().endswith(".shp")
            ]
            if len(candidates) != 1:
                raise ValueError("select one vector dataset archive member")
            member = candidates[0]
        selected = archive_member(archive, member)
    return f"/vsizip/{{{path}}}/{selected.filename}"


def acquire_sources(
    runtime: Runtime,
    requests: Sequence[SourceId],
    *,
    timing: dict[str, Any] | None = None,
    checksums: dict[str, str] | None = None,
) -> list[Path]:
    """Resolve every source together and stage the files needed for calculation.

    Release the database connection before downloading. A saved recipe's
    database links already validate any evidence IDs that do not name inputs.

    Args:
        runtime: The import's database connection factory and cache directory.
        requests: Source IDs for the files to acquire, in caller order.
        timing: Optional dictionary for catalog, staging, and transfer times.
        checksums: If supplied, record the verified SHA-256 by source ID.

    Returns:
        Verified local paths in request order.

    Raises:
        ValueError: Required download settings are missing, a source is
            missing from Neon, or a file fails verification.
    """
    if runtime.cache_dir is None:
        raise ValueError('this method requires --cache-dir for downloaded input files')

    started = time.monotonic()
    with runtime.connect() as database:
        sources = catalog_sources(database, requests)
    if timing is not None:
        timing['catalog_seconds'] = time.monotonic() - started

    started = time.monotonic()
    with closing(SourceCache(runtime.cache_dir)) as cache:
        paths = [cache.acquire(sources[source_id]) for source_id in requests]
    if timing is not None and cache.downloads:
        intervals = [(transfer.started, transfer.ended) for transfer in cache.downloads]
        timing['download_intervals'] = intervals
        timing['download_seconds'] = sum(end - start for start, end in intervals)
    if timing is not None:
        timing['source_staging_seconds'] = time.monotonic() - started
    if checksums is not None:
        checksums.update({key: pin["sha256"] for key, pin in sources.items()})
    return paths
