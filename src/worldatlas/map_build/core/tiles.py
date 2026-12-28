"""Locate map tiles and split horizontal cell runs at tile boundaries."""

from collections.abc import Iterator
from typing import NamedTuple

import numpy as np

from worldatlas.geodesy.wgs84 import MAX_RADIUS
from worldatlas.map_build.core.grid import Grid


def tile_centers_and_radii(
    grid: Grid,
    left: np.ndarray,
    right: np.ndarray,
    top: np.ndarray,
    bottom: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Bound the distance from each rectangle's centre to its cell centres.

    Args:
        grid: Full map grid.
        left: First columns.
        right: Exclusive end columns.
        top: First rows.
        bottom: Exclusive end rows.

    Returns:
        Centre longitudes and latitudes in degrees and upper bounds on WGS84
        surface distances in metres.
    """
    latitudes = grid.north - (top + bottom) * grid.step / 2
    longitudes = grid.west + (left + right) * grid.step / 2
    # Bound the path to any cell centre using the widest longitude step
    # in the tile and the largest radius of curvature on WGS84.
    half_lat = (bottom - top - 1) * grid.step / 2
    half_lon = (right - left - 1) * grid.step / 2
    min_abs_latitude = np.maximum(0, np.abs(latitudes) - half_lat)
    radii = MAX_RADIUS * np.hypot(
        np.deg2rad(half_lat),
        np.cos(np.deg2rad(min_abs_latitude)) * np.deg2rad(half_lon),
    )
    return longitudes, latitudes, radii


def tile_order_and_splits(keys: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Sort records by tile key and locate the boundaries between groups.

    Args:
        keys: One integer tile key per record.

    Returns:
        Original record indices in stable key order and the split positions
        between consecutive groups, as expected by NumPy's split function.
    """
    order = keys.argsort(kind="stable")
    sorted_keys = keys[order]
    splits = np.flatnonzero(sorted_keys[1:] != sorted_keys[:-1]) + 1
    return order, splits


def group_tile_indices(keys: np.ndarray) -> Iterator[tuple[int, np.ndarray]]:
    """Group record indices by tile, preserving input order within each tile.

    Args:
        keys: One integer per record, identifying its tile or group within a tile.

    Yields:
        Each distinct key in ascending order and its original record indices.
    """
    if not len(keys):
        return
    order, splits = tile_order_and_splits(keys)
    for indices in np.split(order, splits):
        yield int(keys[indices[0]]), indices


def expand_index_ranges(
    labels: np.ndarray, starts: np.ndarray, ends: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Pair each label with every index in its range.

    Args:
        labels: One source index per range, in output order.
        starts: Inclusive start indices.
        ends: Exclusive end indices.

    Returns:
        Repeated labels and matching indices. For example, ranges [5, 7)
        and [2, 3) with labels [8, 4] produce [8, 8, 4] and [5, 6, 2].
    """
    counts = np.subtract(ends, starts, dtype=np.intp)
    sources = np.repeat(labels, counts)
    # Shift each range's end from its position in the flat output back to
    # its original index. The same shift applies to every index in the range.
    shifts = np.subtract(ends, np.cumsum(counts), dtype=np.intp)
    return sources, np.arange(len(sources)) + np.repeat(shifts, counts)


class TileRunPieces(NamedTuple):
    """Give each clipped piece's source run, tile column, and column range."""

    source_run_indices: np.ndarray
    tile_columns: np.ndarray
    starts: np.ndarray
    ends: np.ndarray


def split_runs_into_tile_columns(
    left: np.ndarray, right: np.ndarray, tile_cells: int
) -> TileRunPieces:
    """Clip each run to every tile column it crosses.

    Args:
        left: One-dimensional array of inclusive start columns.
        right: Matching array of exclusive end columns, with right > left.
        tile_cells: Number of columns per tile.

    Returns:
        (source indices, tile columns, clipped starts, clipped ends). For a
        tile width of 100, [95, 105) yields [95, 100) in tile column 0 and
        [100, 105) in tile column 1. Both pieces have the same source index.
    """
    source_run_indices, tile_columns = expand_index_ranges(
        np.arange(len(left)), left // tile_cells, (right - 1) // tile_cells + 1
    )
    starts = np.maximum(left[source_run_indices], tile_columns * tile_cells)
    ends = np.minimum(right[source_run_indices], (tile_columns + 1) * tile_cells)
    return TileRunPieces(source_run_indices, tile_columns, starts, ends)
