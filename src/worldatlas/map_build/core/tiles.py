"""Locate map tiles and split horizontal cell runs at tile boundaries."""

from collections.abc import Iterator
from typing import NamedTuple

import numpy as np

from worldatlas.map_build.core.grid import Grid


def tile_cell_bounds(
    grid: Grid, tile_row: int, tile_column: int, tile_side_cells: int
) -> tuple[int, int, int, int]:
    """Find a tile's cell bounds, clipping them at the map edges.

    Args:
        grid: Layout of the full map.
        tile_row: Zero-based row on this tile grid.
        tile_column: Zero-based column on this tile grid.
        tile_side_cells: Side length of a full tile in cells.

    Returns:
        (first column, end column, first row, end row), with exclusive ends.

    Raises:
        ValueError: The tile starts outside the grid or covers no cells.
    """
    first_row = tile_row * tile_side_cells
    first_column = tile_column * tile_side_cells
    end_row = min(grid.height, first_row + tile_side_cells)
    end_column = min(grid.width, first_column + tile_side_cells)
    if not (0 <= first_row < end_row and 0 <= first_column < end_column):
        raise ValueError("tile outside grid")
    return first_column, end_column, first_row, end_row


def tile_centers_and_angular_radii(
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
        Centre latitudes and longitudes in degrees and angular bounds in radians.
    """
    latitudes = grid.north - (top + bottom) * grid.step / 2
    longitudes = grid.west + (left + right) * grid.step / 2
    # Follow a straight path in latitude and longitude to any cell centre.
    # The widest longitude step along it occurs nearest the equator. Using
    # that width for the whole diagonal bounds the shorter great-circle arc.
    half_lat = (bottom - top - 1) * grid.step / 2
    half_lon = (right - left - 1) * grid.step / 2
    closest = np.maximum(0, np.abs(latitudes) - half_lat)
    radii = np.hypot(
        np.deg2rad(half_lat), np.cos(np.deg2rad(closest)) * np.deg2rad(half_lon)
    )
    return latitudes, longitudes, radii


def group_tile_indices(keys: np.ndarray) -> Iterator[tuple[int, np.ndarray]]:
    """Group record indices by tile, preserving input order within each tile.

    Args:
        keys: One integer per record, identifying its tile or group within a tile.

    Yields:
        Each distinct key in ascending order and its original record indices.
    """
    if not len(keys):
        return
    order = keys.argsort(kind="stable")
    breaks = np.flatnonzero(np.diff(keys[order])) + 1
    for indices in np.split(order, breaks):
        yield int(keys[indices[0]]), indices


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
    first_tiles, last_tiles = left // tile_cells, (right - 1) // tile_cells
    pieces_per_run = (last_tiles - first_tiles + 1).astype(np.int64)
    source_run_indices = np.repeat(np.arange(len(left)), pieces_per_run)
    # If the two runs have [2, 1] pieces, their first pieces are at indices
    # 0 and 2. Repeating those offsets gives [0, 0, 2]. Subtracting from
    # [0, 1, 2] gives the piece numbers within each run, [0, 1, 0].
    offsets = np.repeat(np.cumsum(pieces_per_run) - pieces_per_run, pieces_per_run)
    tile_columns = (
        np.repeat(first_tiles, pieces_per_run)
        + np.arange(len(source_run_indices))
        - offsets
    )
    starts = np.maximum(left[source_run_indices], tile_columns * tile_cells)
    ends = np.minimum(right[source_run_indices], (tile_columns + 1) * tile_cells)
    return TileRunPieces(source_run_indices, tile_columns, starts, ends)
