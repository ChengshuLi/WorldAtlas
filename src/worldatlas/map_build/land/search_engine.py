"""Search component runs in batches for the closest reference shores."""

from collections.abc import Iterator
from typing import NamedTuple

import numpy as np

from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.rle import RowRunIndex
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.land.certificates import ShoreTileBoundsIndex
from worldatlas.map_build.land.exact_search import ExactShoreSearch


class GroupedRuns(NamedTuple):
    """View the same land runs with shared IDs for source-connected queries."""

    grid: Grid
    row_index: RowRunIndex
    runs: np.ndarray


type SearchGrid = ComponentGrid | GroupedRuns


def match_component_runs(
    run_component_ids: np.ndarray, component_ids: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Find the runs that belong to the selected components.

    Args:
        run_component_ids: One component ID per run in the batch.
        component_ids: Selected IDs in ascending order.

    Returns:
        Two integer arrays in run order. The first indexes the matching
        runs within the batch. The second indexes their IDs in component_ids.
    """
    if not len(component_ids):
        empty = np.empty(0, dtype=np.int64)
        return empty, empty
    component_positions_by_run = np.searchsorted(component_ids, run_component_ids)
    # Clip lookup positions for run IDs above the largest selected ID.
    comparison_positions = np.minimum(
        component_positions_by_run, len(component_ids) - 1
    )
    selected_run_indices = np.flatnonzero(
        component_ids[comparison_positions] == run_component_ids
    )
    return selected_run_indices, component_positions_by_run[selected_run_indices]


def iter_component_run_blocks(
    components: SearchGrid,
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


def first_component_cells(
    components: SearchGrid, component_ids: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Check the component runs and find the first cell of each selected component.

    Args:
        components: Open component grid.
        component_ids: Sorted component IDs to locate.

    Returns:
        (rows, columns), with one int32 row and int64 column per component.

    Raises:
        ValueError: A run has invalid columns or a requested component is missing.
    """
    missing_run_index = len(components.runs)
    first_run_indices = np.full(len(component_ids), missing_run_index, dtype=np.int64)
    grid_width = components.grid.width
    for first_run_index, run_block in iter_component_run_blocks(components):
        if np.any(run_block[:, 0] >= run_block[:, 1]) or np.any(
            run_block[:, 1] > grid_width
        ):
            raise ValueError("invalid component run")
        selected_run_indices, component_positions = match_component_runs(
            run_block[:, 2], component_ids
        )
        # A component can appear in several runs. Keep the earliest one.
        np.minimum.at(
            first_run_indices,
            component_positions,
            first_run_index + selected_run_indices,
        )
    if np.any(first_run_indices == missing_run_index):
        raise ValueError("incomplete component coverage")
    first_rows = components.row_index.rows_for_runs(first_run_indices).astype(np.int32)
    first_columns = components.runs[first_run_indices, 0].astype(np.int64)
    return first_rows, first_columns


def component_shore_distance_upper_bounds(
    components: SearchGrid,
    component_ids: np.ndarray,
    shore_tile_bounds_index: ShoreTileBoundsIndex,
    candidate_owner_entity_ids: np.ndarray,
) -> np.ndarray:
    """Measure the shortest sampled shore distance for each component.

    Args:
        components: Open component grid checked by `first_component_cells`.
        component_ids: Sorted IDs of the components found by the first scan.
        shore_tile_bounds_index: Index of sampled shore cells by owner.
        candidate_owner_entity_ids: Candidate owner IDs in component order.

    Returns:
        A 1-D float array in component order. Each value is the shortest
        distance measured in metres between a run endpoint and a sampled
        shore cell of its candidate owner. A closer pair may exist.
    """
    distance_upper_bounds = np.full(len(component_ids), np.inf)
    # Each run contributes up to two endpoints, for up to 8,192 queries per batch.
    for first_run_index, run_block in iter_component_run_blocks(components, 4096):
        selected_run_indices, component_positions = match_component_runs(
            run_block[:, 2], component_ids
        )
        if not len(selected_run_indices):
            continue

        # A one-cell run has the same first and last column, so query it once.
        run_rows = components.row_index.rows_for_runs(
            first_run_index + selected_run_indices
        )
        first_columns = run_block[selected_run_indices, 0]
        last_columns = run_block[selected_run_indices, 1] - 1
        has_two_endpoints = first_columns != last_columns
        endpoint_rows = np.r_[run_rows, run_rows[has_two_endpoints]]
        endpoint_columns = np.r_[first_columns, last_columns[has_two_endpoints]]
        endpoint_component_positions = np.r_[
            component_positions, component_positions[has_two_endpoints]
        ]
        sample_distances = shore_tile_bounds_index.distances_to_sampled_shores(
            endpoint_rows,
            endpoint_columns,
            candidate_owner_entity_ids[endpoint_component_positions],
        )
        # A component can have several endpoints in a batch and span multiple batches.
        np.minimum.at(
            distance_upper_bounds, endpoint_component_positions, sample_distances
        )
    return distance_upper_bounds


def iter_component_query_runs(
    components: SearchGrid,
    component_ids: np.ndarray,
    *,
    runs_per_batch: int = 100000,
    needs_exact_search: np.ndarray | None = None,
) -> Iterator[tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]]:
    """Split the selected runs into batches of search intervals.

    A run can continue into the next batch. Each interval stays on the same
    map row and belongs to the same component as its original run.

    Args:
        components: Open component grid checked by `first_component_cells`.
        component_ids: Sorted component IDs to search.
        runs_per_batch: Number of original runs to scan at once.
        needs_exact_search: Bool array in component ID order. When supplied,
            only yield intervals for components marked True.

    Yields:
        Four 1-D integer arrays with one row, first column, exclusive end
        column and position in `component_ids` per query.
    """
    columns_per_query = 1024
    queries_per_batch = 65536
    for first_run_index, run_block in iter_component_run_blocks(
        components, runs_per_batch
    ):
        selected_run_indices, component_positions = match_component_runs(
            run_block[:, 2], component_ids
        )
        if needs_exact_search is not None:
            unresolved_runs = needs_exact_search[component_positions]
            selected_run_indices = selected_run_indices[unresolved_runs]
            component_positions = component_positions[unresolved_runs]

        run_rows = components.row_index.rows_for_runs(
            first_run_index + selected_run_indices
        ).astype(np.int32)
        run_start_columns = run_block[selected_run_indices, 0].astype(np.int64)
        run_end_columns = run_block[selected_run_indices, 1].astype(np.int64)
        run_lengths = run_end_columns - run_start_columns
        query_counts_by_run = (run_lengths + columns_per_query - 1) // columns_per_query
        # With three queries in one run and two in the next, offsets [0, 3, 5]
        # give queries 0–2 to the first run and 3–4 to the second.
        run_query_offsets = np.r_[0, np.cumsum(query_counts_by_run)]
        total_queries = int(run_query_offsets[-1])
        for first_query_index in range(0, total_queries, queries_per_batch):
            check_cancelled()
            end_query_index = min(first_query_index + queries_per_batch, total_queries)
            query_indices = np.arange(first_query_index, end_query_index)
            run_positions = np.searchsorted(
                run_query_offsets[1:], query_indices, side="right"
            )
            positions_in_run = query_indices - run_query_offsets[run_positions]
            query_start_columns = (
                run_start_columns[run_positions] + positions_in_run * columns_per_query
            )
            query_end_columns = np.minimum(
                run_end_columns[run_positions], query_start_columns + columns_per_query
            )
            yield (
                run_rows[run_positions],
                query_start_columns,
                query_end_columns,
                component_positions[run_positions],
            )


def find_components_needing_exact_search(
    components: SearchGrid,
    component_ids: np.ndarray,
    shore_tile_bounds_index: ShoreTileBoundsIndex,
    distance_upper_bounds: np.ndarray,
    candidate_owner_entity_ids: np.ndarray,
) -> np.ndarray:
    """Try to prove the candidate owner for every run of each component.

    Args:
        components: Open component grid.
        component_ids: Sorted IDs of the selected components.
        shore_tile_bounds_index: Index for bounding distances to reference cells.
        distance_upper_bounds: Measured upper distance bound per component, in metres.
        candidate_owner_entity_ids: One candidate owner ID per component.

    Returns:
        One bool per component, in component ID order. True means at least
        one run needs exact distance measurements to settle its owner.
    """
    needs_exact_search = np.zeros(len(component_ids), dtype=bool)
    for (
        rows,
        start_columns,
        end_columns,
        component_positions,
    ) in iter_component_query_runs(components, component_ids):
        owners_are_proven = shore_tile_bounds_index.prove_run_owners(
            rows,
            start_columns,
            end_columns,
            distance_upper_bounds[component_positions],
            candidate_owner_entity_ids[component_positions],
        )
        # One unresolved interval is enough to check the whole component.
        needs_exact_search[component_positions[~owners_are_proven]] = True
    return needs_exact_search


def resolve_owners_by_exact_shore_distance(
    components: SearchGrid,
    component_ids: np.ndarray,
    exact_shore_search: ExactShoreSearch,
    candidate_owner_entity_ids: np.ndarray,
    needs_exact_search: np.ndarray,
    distance_upper_bounds: np.ndarray,
) -> np.ndarray:
    """Find the closest shore owner for components still unresolved.

    Args:
        components: Open component grid.
        component_ids: Sorted component IDs. The three per-component arrays
            follow this order.
        exact_shore_search: Exact WGS84 search over verified shore runs.
        candidate_owner_entity_ids: Candidate owner entity IDs.
        needs_exact_search: Bool array marking components needing exact distances.
        distance_upper_bounds: Measured distance to the candidate owner's shore
            for each component, in metres.

    Returns:
        One uint32 owner entity ID per component. Exact ties go to the lower ID.

    Raises:
        ValueError: A measured distance is invalid.
    """
    best_distances = distance_upper_bounds.copy()
    best_owner_entity_ids = candidate_owner_entity_ids.copy()
    for (
        rows,
        start_columns,
        end_columns,
        component_positions,
    ) in iter_component_query_runs(
        components,
        component_ids,
        runs_per_batch=10000,
        needs_exact_search=needs_exact_search,
    ):
        for row, start_column, end_column, component_position in zip(
            rows, start_columns, end_columns, component_positions
        ):
            check_cancelled()
            best_distance_and_owner = (
                float(best_distances[component_position]),
                int(best_owner_entity_ids[component_position]),
            )
            (
                best_distances[component_position],
                best_owner_entity_ids[component_position],
            ) = exact_shore_search.best_shore_match_for_run(
                int(row), int(start_column), int(end_column), best_distance_and_owner
            )
    return best_owner_entity_ids
