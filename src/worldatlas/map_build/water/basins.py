"""Find land owners whose shores touch a basin's water."""

from collections.abc import Iterable, MutableMapping, Sequence
from typing import TypedDict

import numpy as np
from numba import njit
from numba.core.types import int64, uint64
from numba.typed.typeddict import Dict as NumbaDict

from worldatlas.map_build.core.grid import column_windows
from worldatlas.map_build.core.physical_codes import LAND_CELL_CODE
from worldatlas.map_build.core.rle import RowRunGrid
from worldatlas.map_build.execution.control import check_cancelled


class BasinShoreCounts(TypedDict):
    """Store the total basin water cells and shore edge counts by land owner."""

    water_cell_count: int
    shore_edge_counts_by_entity_id: dict[int, int]


@njit(cache=True, boundscheck=True)
def _count_shore_edges_in_window(
    basin_water: np.ndarray,
    basin_offset: int,
    window: tuple[int, int],
    physical_row: tuple[np.ndarray, np.ndarray],
    ownership_row: tuple[np.ndarray, np.ndarray],
    edge_counts_by_entity_id: MutableMapping[int, np.uint64],
) -> None:
    """Add one edge for each basin water cell next to a land cell in the window.

    Args:
        basin_water: One Boolean per cell of the water row's full search window.
        basin_offset: Index in basin_water for the first column in this window.
            For a window starting at column 0 after wrapping, this can be
            greater than 0 because the mask continues after the longitude seam.
        window: Start and exclusive end columns on the adjacent row.
        physical_row: Exclusive run ends and physical codes of the adjacent row.
        ownership_row: Exclusive run ends and owner IDs of the adjacent row.
        edge_counts_by_entity_id: Shared edge counts keyed by land owner ID.
            Updated in place.
    """
    first_column, end_column = window
    physical_ends, physical_codes = physical_row
    owner_ends, owner_ids = ownership_row
    # Begin with the runs containing first_column. A run that ends there
    # is already outside the window because its end is exclusive.
    physical_run = np.searchsorted(physical_ends, first_column, side="right")
    owner_run = np.searchsorted(owner_ends, first_column, side="right")
    column = first_column
    while column < end_column:
        physical_end = physical_ends[physical_run]
        owner_end = owner_ends[owner_run]
        stretch_end = min(physical_end, owner_end, end_column)
        if physical_codes[physical_run] == LAND_CELL_CODE:
            # In this stretch all adjacent cells are land with the same owner.
            mask_start = basin_offset + column - first_column
            mask_end = mask_start + stretch_end - column
            count = np.count_nonzero(basin_water[mask_start:mask_end])
            if count:
                owner_id = int(owner_ids[owner_run])
                previous_count = edge_counts_by_entity_id.get(owner_id, np.uint64(0))
                edge_counts_by_entity_id[owner_id] = previous_count + np.uint64(count)
        if stretch_end == physical_end:
            physical_run += 1
        if stretch_end == owner_end:
            owner_run += 1
        column = stretch_end


def count_basin_water_cells_and_shore_edges(
    basin_water_rows: Iterable[tuple[int, Sequence[tuple[int, int, int]]]],
    columns: tuple[int, int],
    physical: RowRunGrid,
    ownership: RowRunGrid,
) -> BasinShoreCounts:
    """Count the basin water cells and the shore edges that touch them.

    Args:
        basin_water_rows: (row_index, spans) records from the rule scope.
            Each (start_column, exclusive_end_column, 1) span marks basin water,
            including water with an owner. Columns are in global grid order.
        columns: Basin's first and exclusive end columns. May wrap at ±180°.
        physical: Land and water grid streams.
        ownership: Ownership grid at the start of the rule group. The land
            phase has already assigned and checked all land inside the parent.

    Returns:
        A ``BasinShoreCounts`` dictionary. Each entry in
        ``shore_edge_counts_by_entity_id`` counts shared edges between basin water
        and land owned by that entity.
    """
    first_column, end_column = columns
    # Numba's dictionary lets the compiled scan update one counter per owner.
    shore_edge_counts = NumbaDict.empty(int64, uint64)
    windows_by_column_offset = {
        column_offset: column_windows(
            first_column + column_offset,
            end_column + column_offset,
            physical.grid.width,
        )
        for column_offset in (-1, 0, 1)
    }
    basin_windows = windows_by_column_offset[0]
    water_cell_count = 0
    for row_index, water_spans in basin_water_rows:
        check_cancelled()
        in_basin_water = np.zeros(end_column - first_column, dtype=bool)
        mask_offset = 0
        for window_start, window_end in basin_windows:
            # A window across ±180° continues from column zero in the same mask.
            for start, end, _ in water_spans:
                first = max(start, window_start)
                last = min(end, window_end)
                if first < last:
                    mask_start = mask_offset + first - window_start
                    mask_end = mask_offset + last - window_start
                    in_basin_water[mask_start:mask_end] = True
            mask_offset += window_end - window_start
        water_cell_count += int(np.count_nonzero(in_basin_water))
        # Read the current row once for both sideways checks.
        for row_offset, column_offsets in ((0, (-1, 1)), (-1, (0,)), (1, (0,))):
            adjacent_row = row_index + row_offset
            if not 0 <= adjacent_row < physical.grid.height:
                continue
            physical_row = physical.row(adjacent_row)
            ownership_row = ownership.row(adjacent_row)
            for column_offset in column_offsets:
                # Adjacent windows follow the water mask order, even at the seam.
                mask_offset = 0
                for window in windows_by_column_offset[column_offset]:
                    _count_shore_edges_in_window(
                        in_basin_water,
                        mask_offset,
                        window,
                        physical_row,
                        ownership_row,
                        shore_edge_counts,
                    )
                    mask_offset += window[1] - window[0]
    return {
        "water_cell_count": water_cell_count,
        "shore_edge_counts_by_entity_id": {
            owner_id: int(count) for owner_id, count in shore_edge_counts.items()
        },
    }
