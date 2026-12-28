"""Find land component bounds and split runs into intervals for shore searches."""

from collections.abc import Iterator

import numpy as np

from worldatlas.map_build.core.component_grid import ComponentGrid, match_component_runs
from worldatlas.map_build.core.tiles import expand_index_ranges
from worldatlas.map_build.execution.control import check_cancelled


def iter_component_run_blocks(
    components: ComponentGrid,
    runs_per_batch: int = 100000,
) -> Iterator[tuple[int, np.ndarray]]:
    """Read batches from the component grid's open array.

    Args:
        components: Open component grid.
        runs_per_batch: Maximum run count per batch.

    Yields:
        (first run index, runs). The N-by-3 uint32 array is a view with
        columns (start column, exclusive end column, component ID).

    Raises:
        ValueError: The batch size is nonpositive.
    """
    if runs_per_batch < 1:
        raise ValueError("component run batch size must be positive")
    for first_run_index in range(0, len(components.runs), runs_per_batch):
        check_cancelled()
        end_run_index = first_run_index + runs_per_batch
        yield first_run_index, components.runs[first_run_index:end_run_index]


def component_bounds(
    components: ComponentGrid, component_ids: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Locate each selected component and its first cell in a single scan.

    Args:
        components: Open component grid.
        component_ids: Sorted component IDs to locate.

    Returns:
        (first column, end column, first row, end row, column of first cell)
        in component order. End coordinates are exclusive.

    Raises:
        ValueError: A run has invalid columns or a requested component is missing.
    """
    missing_run_index = len(components.runs)
    first_run_indices = np.full(len(component_ids), missing_run_index, dtype=np.int64)
    grid_width = components.grid.width
    left = np.full(len(component_ids), grid_width, np.int64)
    right = np.zeros(len(component_ids), np.int64)
    last_run_indices = np.zeros(len(component_ids), np.int64)
    for first_run_index, run_block in iter_component_run_blocks(components):
        if np.any(run_block[:, 0] >= run_block[:, 1]) or np.any(
            run_block[:, 1] > grid_width
        ):
            raise ValueError("invalid component run")
        selected_run_indices, component_positions = match_component_runs(
            run_block[:, 2], component_ids
        )
        # A component may span many batches. Use the first and last run
        # indices to look up rows just once per component.
        positions = first_run_index + selected_run_indices
        np.minimum.at(first_run_indices, component_positions, positions)
        np.maximum.at(last_run_indices, component_positions, positions)
        np.minimum.at(left, component_positions, run_block[selected_run_indices, 0])
        np.maximum.at(right, component_positions, run_block[selected_run_indices, 1])
    if np.any(first_run_indices == missing_run_index):
        raise ValueError("incomplete component coverage")
    first_rows = components.row_index.rows_for_runs(first_run_indices).astype(np.int32)
    first_columns = components.runs[first_run_indices, 0].astype(np.int64)
    end_rows = components.row_index.rows_for_runs(last_run_indices) + 1
    return left, right, first_rows, end_rows, first_columns


def iter_component_query_runs(
    components: ComponentGrid, component_ids: np.ndarray
) -> Iterator[tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]]:
    """Split selected runs into short search intervals, one input block at a time.

    Short intervals keep the search radius small along long stretches of land.

    Args:
        components: Open component grid checked by `component_bounds`.
        component_ids: Sorted component IDs to search.

    Yields:
        Four 1-D integer arrays with one row, first column, exclusive end
        column and position in `component_ids` per query.
    """
    columns_per_query = 1024
    for first_run_index, run_block in iter_component_run_blocks(components):
        selected_run_indices, component_positions = match_component_runs(
            run_block[:, 2], component_ids
        )
        if not len(selected_run_indices):
            continue
        run_rows = components.row_index.rows_for_runs(
            first_run_index + selected_run_indices
        ).astype(np.int32)
        run_start_columns = run_block[selected_run_indices, 0].astype(np.int64)
        run_end_columns = run_block[selected_run_indices, 1].astype(np.int64)
        run_lengths = run_end_columns - run_start_columns
        query_counts_by_run = (run_lengths + columns_per_query - 1) // columns_per_query
        source, offsets = expand_index_ranges(
            np.arange(len(run_lengths)), np.zeros_like(run_lengths), query_counts_by_run
        )
        starts = run_start_columns[source] + offsets * columns_per_query
        ends = np.minimum(run_end_columns[source], starts + columns_per_query)
        yield run_rows[source], starts, ends, component_positions[source]
