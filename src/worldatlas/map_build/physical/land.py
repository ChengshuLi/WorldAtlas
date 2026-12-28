#!/usr/bin/env python3
"""Rasterize hash-pinned EPSG:4326 polygon land into a one-bit candidate mask."""

import json
import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, cast

import numpy as np
import pyarrow as pa
import shapely as shp
from osgeo import gdal, osr

from worldatlas.geodesy.ogr import geometry_layer
from worldatlas.map_build.core.grid import Grid, GridWindow
from worldatlas.map_build.core.tiles import group_tile_indices
from worldatlas.map_build.execution.control import check_cancelled, emit_progress
from worldatlas.map_build.execution.runtime import RunFilePins
from worldatlas.map_build.inputs.configuration import (
    GridSettings,
    LandLayer,
    LandSettings,
)
from worldatlas.map_build.physical.sources import (
    coastline_batches,
    create_mask,
    open_coastline_layer,
    verify_coastline_files,
)
from worldatlas.shared.files import FilePin, write_json

gdal.UseExceptions()

_COASTLINE_BATCH_SIZE = 16_384


@dataclass
class _IndexedLandLayer:
    """Keep one copy of the source geometry and index its rows by strip."""

    srs: osr.SpatialReference
    feature_count: int
    strips: list[list[tuple[pa.Array, np.ndarray]]]


def _index_land_layer(
    spec: LandLayer[FilePin], strips: shp.STRtree
) -> _IndexedLandLayer:
    """Validate coastline polygons and find the strips each could touch.

    Args:
        spec: Coastline dataset and selection to index.
        strips: Geographic bounds of the horizontal strips in map order.

    Returns:
        Selected binary polygons with their row indices for each strip.

    Raises:
        ValueError: The selection is empty or contains an invalid polygon.
    """
    rows: list[list[tuple[pa.Array, np.ndarray]]] = [[] for _ in range(len(strips))]
    dataset, layer = open_coastline_layer(spec)
    feature_count = 0
    with dataset:
        srs = layer.GetSpatialRef().Clone()
        for ids, data, shapes in coastline_batches(layer, _COASTLINE_BATCH_SIZE):
            check_cancelled()
            for invalid, reason in (
                (shp.is_missing(shapes) | shp.is_empty(shapes), 'empty'),
                (
                    ~np.isin(
                        shp.get_type_id(shapes),
                        [shp.GeometryType.POLYGON, shp.GeometryType.MULTIPOLYGON],
                    ),
                    'nonpolygon',
                ),
                (~shp.is_valid(shapes), 'invalid'),
            ):
                if invalid.any():
                    raise ValueError(f'{reason} geometry at feature {ids[invalid][0]}')
            feature_count += len(ids)
            indices, keys = strips.query(shapes)
            for key, hits in group_tile_indices(keys):
                rows[key].append((data, indices[hits]))

    if not feature_count:
        raise ValueError('selection yielded no features')
    return _IndexedLandLayer(srs, feature_count, rows)


class LandRasterReport(TypedDict):
    """Record inputs, counts, and checksums from the landraster step."""

    status: str
    configuration_sha256: str
    grid: GridSettings
    feature_counts: list[int]
    land_cells: int
    land_sha256: str
    gdal: str


def run(
    configuration_sha256: str,
    output: Path | str,
    grid: Grid,
    *,
    settings: LandSettings[FilePin],
    minimum_free_bytes: int,
    files: RunFilePins,
    emit: Callable[[str], None] = emit_progress,
) -> LandRasterReport:
    """Mark each grid cell whose centre lies in a selected coastline polygon.

    Args:
        configuration_sha256: Checksum of the saved stage settings.
        output: New directory for the land raster and report.
        grid: Shared physical build grid.
        settings: Local coastline files, selection, and rasterization options.
        minimum_free_bytes: Shared physical build disk reserve in bytes.
        files: Attempt-local file checksum verifier.
        emit: Function that receives each progress message.

    Returns:
        Report with selected layer counts, the grid, and the land raster's SHA-256.
    """
    width, height = grid.width, grid.height
    specs = settings['land']
    if not specs:
        raise ValueError('nonempty explicitly pinned land inputs required')
    strip_rows = settings.get('strip_rows', 512)
    output = Path(output).resolve()
    # Check the input files and index the selected polygons before creating outputs.
    for spec in specs:
        verify_coastline_files(spec, files)
    strips = [
        GridWindow(0, width, y, min(y + strip_rows, height))
        for y in range(0, height, strip_rows)
    ]
    strip_index = shp.STRtree([strip.polygon(grid) for strip in strips])
    layers = [_index_land_layer(spec, strip_index) for spec in specs]
    feature_counts = [source.feature_count for source in layers]
    os.mkdir(output)
    land_mask = create_mask(output / 'land.tif', grid)
    land_cells = 0
    for i, strip in enumerate(strips):
        check_cancelled()
        if shutil.disk_usage(output).free < minimum_free_bytes:
            raise ValueError(
                'free disk below configured reserve; partial output left in place'
            )
        strip_raster = gdal.GetDriverByName('MEM').Create(
            '', width, strip.bottom - strip.top, 1, gdal.GDT_Byte
        )
        strip_raster.SetGeoTransform(grid.geotransform(strip.left, strip.top))
        for source in layers:
            batches = source.strips[i]
            if batches:
                polygons = pa.concat_arrays(
                    [data.take(indices) for data, indices in batches]
                )
                dataset, layer = geometry_layer(polygons, source.srs)
                with dataset:
                    gdal.RasterizeLayer(strip_raster, [1], layer, burn_values=[1])
        values = strip_raster.ReadAsArray()
        land_cells += int(np.count_nonzero(values))
        land_mask.GetRasterBand(1).WriteArray(values, strip.left, strip.top)
        emit(json.dumps({'rows_done': strip.bottom, 'land_cells': land_cells}))
    check_cancelled()
    land_mask.Close()
    for spec in specs:
        verify_coastline_files(spec, files)
    report: LandRasterReport = {
        'status': 'candidate-only',
        'configuration_sha256': configuration_sha256,
        'grid': cast(GridSettings, vars(grid)),
        'feature_counts': feature_counts,
        'land_cells': land_cells,
        'land_sha256': files.pin(output / 'land.tif')['sha256'],
        'gdal': gdal.VersionInfo('--version'),
    }
    write_json(output / 'report.json', report)
    return report
