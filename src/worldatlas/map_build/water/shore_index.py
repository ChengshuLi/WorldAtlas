"""Find the land cells that share an edge with physical water."""

import numpy as np
from numba import njit
from numba.extending import register_jitable

from worldatlas.map_build.core.physical_codes import LAND_CELL_CODE, WATER_CELL_CODE
from worldatlas.map_build.core.rle import (
    RowRunGrid,
    RowRunIndex,
    concatenate_uint32_parts,
)


@register_jitable
def _append_shore_span(
    spans: np.ndarray,
    span_count: int,
    first_span_of_row: int,
    start_column: int,
    end_column: int,
) -> int:
    """Add an interval in column order, merging it with the last if they meet.

    Args:
        spans: Output array of (start column, exclusive end column) pairs.
        span_count: Number of pairs already written.
        first_span_of_row: Index of this row's first pair.
        start_column: Inclusive start column to add.
        end_column: Exclusive end column to add.

    Returns:
        Number of pairs written after adding the interval.
    """
    if span_count > first_span_of_row and start_column <= spans[span_count - 1, 1]:
        spans[span_count - 1, 1] = max(end_column, spans[span_count - 1, 1])
        return span_count
    spans[span_count, 0] = start_column
    spans[span_count, 1] = end_column
    return span_count + 1


@njit(cache=True, boundscheck=True)
def _scan_shore_rows(
    physical_row_offsets: np.ndarray,
    physical_runs: np.ndarray,
    shore_row_offsets: np.ndarray,
    first_row: int,
    end_row: int,
) -> np.ndarray:
    """Walk three neighbouring rows together, one stretch of columns at a time.

    Args:
        physical_row_offsets: One run offset per map row plus the final offset.
        physical_runs: An array of (exclusive end column, physical code) pairs.
        shore_row_offsets: Whole-map output offsets, filled through first_row.
        first_row: First map row to scan.
        end_row: Exclusive end row.

    Returns:
        A uint32 array of shape (N, 2) with one (inclusive start, exclusive end)
        pair per shore run. Updates shore_row_offsets through end_row.
    """
    height = len(physical_row_offsets) - 1
    first_input_run = int(physical_row_offsets[max(0, first_row - 1)])
    end_input_run = int(physical_row_offsets[min(height, end_row + 1)])
    # A land run can add two end cells and one initial stretch. An input
    # run boundary can also split a stretch when that row is checked from
    # above and again from below. Five slots per input run cover both checks.
    spans = np.empty((5 * (end_input_run - first_input_run), 2), dtype=np.uint32)
    span_count = 0
    for row in range(first_row, end_row):
        first_run = int(physical_row_offsets[row])
        end_run = int(physical_row_offsets[row + 1])
        first_shore_span = span_count
        # At the first or last map row, the missing neighbour adds no water.
        north_run = int(physical_row_offsets[max(0, row - 1)])
        south_run = int(physical_row_offsets[min(height - 1, row + 1)])
        start_column = 0
        for run in range(first_run, end_run):
            end_column = int(physical_runs[run, 0])
            if physical_runs[run, 1] == LAND_CELL_CODE:
                # Water on the same row can make only the end cells shore.
                # The first and last columns also touch across the longitude seam.
                left_run = run - 1 if run > first_run else end_run - 1
                right_run = run + 1 if run + 1 < end_run else first_run
                if physical_runs[left_run, 1] == WATER_CELL_CODE:
                    span_count = _append_shore_span(
                        spans,
                        span_count,
                        first_shore_span,
                        start_column,
                        start_column + 1,
                    )

                # Water in a row above or below can make a whole stretch shore.
                column = start_column
                while column < end_column:
                    # Advance past the runs that ended before this column.
                    while physical_runs[north_run, 0] <= column:
                        north_run += 1
                    while physical_runs[south_run, 0] <= column:
                        south_run += 1
                    stretch_end = min(
                        end_column,
                        int(physical_runs[north_run, 0]),
                        int(physical_runs[south_run, 0]),
                    )
                    if (
                        physical_runs[north_run, 1] == WATER_CELL_CODE
                        or physical_runs[south_run, 1] == WATER_CELL_CODE
                    ):
                        span_count = _append_shore_span(
                            spans, span_count, first_shore_span, column, stretch_end
                        )
                    column = stretch_end

                if physical_runs[right_run, 1] == WATER_CELL_CODE:
                    span_count = _append_shore_span(
                        spans, span_count, first_shore_span, end_column - 1, end_column
                    )
            start_column = end_column
        shore_row_offsets[row + 1] = shore_row_offsets[first_row] + span_count
    return spans[:span_count].copy()


class PhysicalShoreRuns:
    """Hold land runs that share a grid edge with physical water.

    Store the spans in memory in row order. ``start_columns[i]`` and
    ``end_columns[i]`` give the inclusive start and exclusive end of span
    ``i``. Both column arrays are one-dimensional and use uint32.
    ``row_index.offsets`` tells you where to look in the two column arrays.
    Each offset is a position in those arrays. The actual map columns live
    in ``start_columns`` and ``end_columns``. The offsets are stored as
    uint64, with one starting position per map row and the total span count
    at the end. For row ``r``, read ``[offsets[r]:offsets[r + 1]]`` from
    both column arrays.

    For example, a three-row map could have these arrays::

        row_index.offsets = [0, 2, 2, 3]
        start_columns     = [4, 12, 7]
        end_columns       = [8, 14, 9]

    Row 0 uses ``[0:2]`` in both arrays, giving columns 4 through 7 and 12
    through 13. Row 1 uses ``[2:2]``, which is empty. Row 2 uses ``[2:3]``,
    giving columns 7 and 8.
    """

    def __init__(self, physical: RowRunGrid, *, rows_per_batch: int = 256) -> None:
        """Build runs for the physical shores in north-to-south order.

        Args:
            physical: Full row-run grid with land (17) and water (1).
            rows_per_batch: Number of map rows to process at once.

        Raises:
            ValueError: The grid is missing rows, a physical row is invalid,
                or the batch size is nonpositive.
        """
        height = physical.grid.height
        if rows_per_batch <= 0:
            raise ValueError("rows_per_batch must be positive")
        if physical.stored_rows != range(height):
            raise ValueError("physical shore search needs all map rows")
        for row in range(height):
            _, physical_codes = physical.row(row)
            if np.any(
                (physical_codes != WATER_CELL_CODE) & (physical_codes != LAND_CELL_CODE)
            ):
                raise ValueError("invalid physical row")

        physical_runs = physical.runs.reshape(-1, 2)
        shore_row_offsets = np.zeros(height + 1, dtype=np.uint64)
        start_column_parts = []
        end_column_parts = []
        for first_row in range(0, height, rows_per_batch):
            spans = _scan_shore_rows(
                physical.row_index.offsets,
                physical_runs,
                shore_row_offsets,
                first_row,
                min(height, first_row + rows_per_batch),
            )
            start_column_parts.append(spans[:, 0])
            end_column_parts.append(spans[:, 1])
        self.row_index = RowRunIndex(0, shore_row_offsets)
        self.start_columns = concatenate_uint32_parts(start_column_parts)
        self.end_columns = concatenate_uint32_parts(end_column_parts)
