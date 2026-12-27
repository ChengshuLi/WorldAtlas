"""Batch exact tile-local water burns using GDAL's supported Python bindings.

Arrow batches populate tile layers without a Python Feature per polygon, while
gdal_array.OpenArray shares the existing NumPy tile with the rasterizer.
"""

import hashlib
import time
from collections.abc import Iterable
from enum import IntEnum
from pathlib import Path
from typing import cast

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import shapely as shp
from osgeo import gdal, gdal_array, ogr

import worldatlas.geodesy.ogr as geometry_io
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.tiles import group_tile_indices


def finite_points(
    data: np.ndarray, starts: np.ndarray, lengths: np.ndarray, selected: np.ndarray
) -> np.ndarray:
    """Identify finite two-dimensional points without decoding every geometry.

    Args:
        data: Flat uint8 array of WKB bytes.
        starts: Byte offset of each record.
        lengths: Byte length of each record.
        selected: Bool mask of records to inspect.

    Returns:
        Bool array marking standard finite Point records in either byte order.
    """
    result = np.zeros(len(starts), dtype=np.bool_)
    indices = np.flatnonzero(selected & (lengths == 21))
    if not len(indices):
        return result
    offsets = starts[indices]
    headers = data[offsets[:, None] + np.arange(5)]
    little = np.all(headers == [1, 1, 0, 0, 0], axis=1)
    big = np.all(headers == [0, 0, 0, 0, 1], axis=1)
    for mask, dtype in ((little, '<f8'), (big, '>f8')):
        slots = np.flatnonzero(mask)
        if len(slots):
            coordinates = (
                data[offsets[slots, None] + np.arange(5, 21)].view(dtype).reshape(-1, 2)
            )
            result[indices[slots]] = np.all(np.isfinite(coordinates), axis=1)
    return result


class GeometryStatus(IntEnum):
    """Outcome of checking one selected source geometry."""

    SKIPPED = 0
    POLYGON = 1
    MALFORMED = 2
    NON_POLYGON = 3
    INVALID_POLYGON = 4
    MISSING = 5
    NONFINITE = 6


type TileGeometryRows = dict[tuple[int, int], list[int]]


def _read_polygons(
    geometry: pa.Array, selected: np.ndarray
) -> tuple[np.ndarray, np.ndarray, int | None]:
    """Validate selected polygon rows and collect their bounding boxes.

    Args:
        geometry: Arrow column of WKB shapes.
        selected: Rows that passed the subtype check.

    Returns:
        Bounds (west, south, east, north) for each valid polygon in source
        order, status per input row, and the first fatal error row or None.
    """
    valid_bits, byte_offsets, geometry_bytes = geometry.buffers()
    count = len(geometry)
    status = np.zeros(count, dtype=np.uint8)
    offsets = np.frombuffer(
        byte_offsets,
        dtype=np.int64 if pa.types.is_large_binary(geometry.type) else np.int32,
    )
    # An Arrow slice shares its buffers with the original array.
    start, end = geometry.offset, geometry.offset + count
    starts = offsets[start:end]
    lengths = offsets[start + 1 : end + 1] - starts
    data = (
        np.frombuffer(geometry_bytes, dtype=np.uint8)
        if geometry_bytes is not None
        else np.empty(0, dtype=np.uint8)
    )
    selected = np.asarray(selected, dtype=np.bool_)
    has_geometry = np.ones(count, dtype=np.bool_)
    if valid_bits is not None:
        bits = np.frombuffer(valid_bits, dtype=np.uint8)
        positions = np.arange(start, end)
        has_geometry = (bits[positions // 8] & (1 << (positions % 8))) != 0

    # A finite point needs no GDAL object because it cannot fill an area.
    points = finite_points(data, starts, lengths, selected & has_geometry)
    status[points] = GeometryStatus.NON_POLYGON
    # GEOS validates ordinary polygon records in a single batch. Leave other
    # encodings to GDAL, which also decides how to classify malformed records.
    remaining = selected & ~points
    lengths_ok = (lengths >= 5) & (lengths <= np.iinfo(np.int32).max)
    candidates = np.flatnonzero(remaining & has_geometry & lengths_ok)
    headers = data[starts[candidates, None] + np.arange(5)]
    little = (headers[:, 0] == 1) & np.all(headers[:, 2:] == 0, axis=1)
    big = np.all(headers[:, :4] == 0, axis=1)
    kinds = (ogr.wkbPolygon, ogr.wkbMultiPolygon)
    standard = (little & np.isin(headers[:, 1], kinds)) | (
        big & np.isin(headers[:, 4], kinds)
    )
    candidates = candidates[standard]
    shapes = shp.from_wkb(
        geometry.take(pa.array(candidates)).to_numpy(zero_copy_only=False),
        on_invalid='ignore',
    )
    decoded = ~shp.is_missing(shapes) & ~shp.is_empty(shapes)
    valid = decoded & shp.is_valid(shapes)
    status[candidates[decoded]] = GeometryStatus.INVALID_POLYGON
    status[candidates[valid]] = GeometryStatus.POLYGON
    bounds = np.empty((count, 4), dtype=np.float64)
    bounds[candidates[valid]] = shp.bounds(shapes[valid])
    for index in np.flatnonzero(remaining & (status == GeometryStatus.SKIPPED)):
        if not has_geometry[index]:
            status[index] = GeometryStatus.MISSING
            break
        if not lengths_ok[index]:
            status[index] = GeometryStatus.MALFORMED
            break
        try:
            shape = ogr.CreateGeometryFromWkb(geometry[index].as_py())
        except RuntimeError:
            shape = None
        if shape is None or shape.IsEmpty():
            status[index] = GeometryStatus.MALFORMED
            break
        if ogr.GT_Flatten(shape.GetGeometryType()) not in kinds:
            status[index] = GeometryStatus.NON_POLYGON
        elif shape.IsValid():
            status[index] = GeometryStatus.POLYGON
            west, east, south, north = shape.GetEnvelope()
            bounds[index] = west, south, east, north
        else:
            status[index] = GeometryStatus.INVALID_POLYGON
    rows = np.flatnonzero(status == GeometryStatus.POLYGON)
    bounds = bounds[rows]
    status[rows[~np.isfinite(bounds).all(axis=1)]] = GeometryStatus.NONFINITE
    errors = np.flatnonzero(
        (status == GeometryStatus.MALFORMED)
        | (status == GeometryStatus.MISSING)
        | (status == GeometryStatus.NONFINITE)
    )
    if len(errors):
        first = int(errors[0])
        status[first + 1 :] = GeometryStatus.SKIPPED
        return bounds, status, first
    return bounds, status, None


def _index_water_tiles(
    geometry: pa.Array, rows: np.ndarray, bounds: np.ndarray, grid: Grid, tile: int
) -> tuple[pa.Array, TileGeometryRows]:
    """Group single-tile polygons directly and reduce larger ones by strip.

    Args:
        geometry: Original WKB column.
        rows: Valid polygon row numbers.
        bounds: Polygon extents in the same order.
        grid: Shared physical build grid.
        tile: Tile side in cells.

    Returns:
        Original geometry with strip shapes appended, and indices to draw
        per (tile column, tile row).
    """
    tiles: TileGeometryRows = {}
    strip_shapes = []
    west, south, east, north = bounds.T
    left = np.floor((west - grid.west) / grid.step / tile)
    right = np.floor((east - grid.west) / grid.step / tile)
    top = np.floor((grid.north - north) / grid.step / tile)
    bottom = np.floor((grid.north - south) / grid.step / tile)
    single = (
        (left == right)
        & (top == bottom)
        & (left >= 0)
        & (top >= 0)
        & (west < grid.west + grid.width * grid.step)
        & (north > grid.north - grid.height * grid.step)
    )
    across = (grid.width + tile - 1) // tile
    keys = (top[single] * across + left[single]).astype(np.int64)
    simple_rows = rows[single]
    for key, indices in group_tile_indices(keys):
        y, x = divmod(key, across)
        tiles[x, y] = simple_rows[indices].tolist()
    for row, extent in zip(rows[~single], bounds[~single], strict=True):
        index = int(row)
        window = grid.window_for_extent(tuple(extent))
        if window is None:
            continue
        shape = ogr.CreateGeometryFromWkb(geometry[index].as_py())
        kind = ogr.GT_Flatten(shape.GetGeometryType())
        first_column, end_column, first_row, end_row = window
        first_tile_row = first_row // tile
        last_tile_row = (end_row - 1) // tile
        candidate_tiles: Iterable[tuple[int, int]]
        if kind == ogr.wkbMultiPolygon:
            # Index each piece separately so gaps between pieces add no tiles.
            part_tiles = set()
            for part in range(shape.GetGeometryCount()):
                component = cast(ogr.Geometry, shape.GetGeometryRef(part))
                if component.IsEmpty():
                    continue
                west, east, south, north = component.GetEnvelope()
                part_window = grid.window_for_extent((west, south, east, north))
                if part_window is not None:
                    left, right, top, bottom = part_window
                    part_tiles.update(
                        (tile_row, tile_column)
                        for tile_row in range(top // tile, (bottom - 1) // tile + 1)
                        for tile_column in range(left // tile, (right - 1) // tile + 1)
                    )
            candidate_tiles = sorted(part_tiles)
        else:
            candidate_tiles = (
                (tile_row, tile_column)
                for tile_row in range(first_tile_row, last_tile_row + 1)
                for tile_column in range(
                    first_column // tile, (end_column - 1) // tile + 1
                )
            )

        # Tiles in the same row share one reduced shape for this polygon.
        strip_indices: dict[int, int | None] = {}
        strips = (
            geometry_io.PolygonStrips(shape)
            if first_tile_row != last_tile_row
            else None
        )
        for tile_row, tile_column in candidate_tiles:
            geometry_row: int | None = index
            if strips is not None:
                if tile_row not in strip_indices:
                    wkb = strips.wkb(
                        grid.north - tile_row * tile * grid.step,
                        grid.north
                        - min(grid.height, (tile_row + 1) * tile) * grid.step,
                        grid.step,
                    )
                    strip_indices[tile_row] = (
                        len(geometry) + len(strip_shapes) if wkb is not None else None
                    )
                    if wkb is not None:
                        strip_shapes.append(wkb)
                geometry_row = strip_indices[tile_row]
            if geometry_row is not None:
                tiles.setdefault((tile_column, tile_row), []).append(geometry_row)
    if strip_shapes:
        geometry = pa.concat_arrays(
            [geometry, pa.array(strip_shapes, type=geometry.type)]
        )
    return geometry, tiles


def _draw_water_tiles(
    raster: gdal.Dataset,
    geometry: pa.Array,
    tiles: TileGeometryRows,
    grid: Grid,
    tile: int,
) -> None:
    """Draw each tile's polygons over the water already present in that tile.

    Args:
        raster: Target water mask updated in place.
        geometry: Arrow binary array of shapes referenced by the tiles.
        tiles: Tile coordinates mapped to rows in the geometry array.
        grid: Shared physical build grid.
        tile: Tile width and height in cells before clipping to the grid.

    Raises:
        ValueError: GDAL cannot position or draw a tile.
    """
    srs = raster.GetSpatialRef()
    band = raster.GetRasterBand(1)
    for (tile_column, tile_row), indices in tiles.items():
        x, y = tile_column * tile, tile_row * tile
        width = min(tile, grid.width - x)
        height = min(tile, grid.height - y)
        values = band.ReadAsArray(x, y, width, height, buf_type=gdal.GDT_Byte)
        target = gdal_array.OpenArray(values)
        if target is None or target.SetGeoTransform(grid.geotransform(x, y)):
            raise ValueError('GDAL tile transform failed')
        if srs is not None:
            target.SetSpatialRef(srs)
        dataset, layer = geometry_io.geometry_layer(
            pc.take(geometry, pa.array(indices, type=pa.int64())), srs
        )
        # The dataset owns the temporary layer while GDAL draws it.
        with dataset:
            if gdal.RasterizeLayer(target, [1], layer, burn_values=[1]):
                raise ValueError('GDAL water geometry rasterization failed')
        target.FlushCache()
        band.WriteArray(values, x, y)


class WaterBatch:
    """Mark water from Arrow geometry batches using GDAL and NumPy tiles."""

    def __init__(self) -> None:
        """Prepare the batch rasterizer and its timing counters."""
        self.provenance = {
            'implementation': 'python-gdal-api-v2',
            'binding_sha256': hashlib.sha256(
                Path(__file__).read_bytes() + Path(geometry_io.__file__).read_bytes()
            ).hexdigest(),
            'gdal': gdal.VersionInfo(),
        }
        self.timings = {'parse_validate_index_seconds': 0.0, 'tile_burn_seconds': 0.0}

    def burn(
        self,
        raster: gdal.Dataset,
        geometry: pa.Array,
        selected: np.ndarray,
        grid: Grid,
        tile: int,
    ) -> tuple[np.ndarray, int | None]:
        """Mark selected polygon cells in the output raster.

        Args:
            raster: Target raster updated in place.
            geometry: Arrow column of WKB geometry byte strings.
            selected: Boolean array indicating which rows to inspect.
            grid: Shared physical build grid.
            tile: Tile width and height in cells before clipping to the grid.

        Returns:
            (status, failed_row), with a uint8 status per source row. If a
            geometry cannot be read, failed_row is its index and no tiles are
            drawn. None means the whole batch was processed.

        Raises:
            ValueError: The Arrow column has the wrong type or GDAL fails to draw.
        """
        if isinstance(geometry, pa.ExtensionArray) and geometry.type.extension_name in (
            'geoarrow.wkb',
            'geoarrow.large_wkb',
        ):
            geometry = geometry.storage
        if not (
            pa.types.is_binary(geometry.type) or pa.types.is_large_binary(geometry.type)
        ):
            raise ValueError('GeoParquet geometry must be a binary WKB array')

        started = time.perf_counter()
        bounds, status, failed_row = _read_polygons(geometry, selected)
        if failed_row is not None:
            return status, failed_row
        geometry, tiles = _index_water_tiles(
            geometry,
            np.flatnonzero(status == GeometryStatus.POLYGON),
            bounds,
            grid,
            tile,
        )
        ready_to_draw = time.perf_counter()
        self.timings['parse_validate_index_seconds'] += ready_to_draw - started
        _draw_water_tiles(raster, geometry, tiles, grid, tile)
        self.timings['tile_burn_seconds'] += time.perf_counter() - ready_to_draw
        return status, None
