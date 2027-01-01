"""Write claims for land components and water cells using their nearest shores."""

from collections.abc import Collection, Iterator, Set
from itertools import accumulate, groupby
from pathlib import Path

import numpy as np
from numba import njit

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import (
    LayerReport,
    merge_rows,
    patch_rows,
    write_layer,
)
from worldatlas.map_build.division.areas import owner_spans
from worldatlas.map_build.division.scope import Scope
from worldatlas.map_build.division.shores import OwnedShoreRuns
from worldatlas.map_build.execution.runtime import task_scratch
from worldatlas.map_build.land.assignments import assign_components
from worldatlas.map_build.land.reference_index import build_reference_index
from worldatlas.map_build.water.nearest_shore_rectangles import (
    assign_water_cells_to_nearest_shore,
)


def eligible_land_component_ids(scope: Scope) -> set[int]:
    """Collect the IDs of land components with eligible cells.

    Args:
        scope: Prepared rule scope.

    Returns:
        Set of physical component IDs.
    """
    component_ids: set[int] = set()
    for runs in scope.eligible_land_runs.values():
        component_ids.update(runs[:, 2].tolist())
    return component_ids


def write_nearest_land_component_claims(
    scope: Scope,
    references: OwnedShoreRuns,
    query_component_ids: Set[int],
    directory: Path | str,
) -> LayerReport:
    """Write claims for selected land components using the nearest reference shore.

    Args:
        scope: Scope of the cells eligible for assignment.
        references: Shore runs labelled with the eligible owner entity IDs.
        query_component_ids: Selected land component IDs to search.
        directory: New directory for the claim layer.

    Returns:
        Layer report with assigned bounds and cell counts by owner.
    """
    directory = Path(directory)
    directory.mkdir()
    with task_scratch(directory) as scratch:
        shore_index = build_reference_index(
            references.iter_shore_runs_by_row(), scratch / "reference-index"
        )
        land_components = scope.physical_component_grid("land")
        component_ids, owner_entity_ids = assign_components(
            land_components,
            shore_index,
            component_ids_to_assign=query_component_ids,
        )

    return write_layer(
        directory / "claims",
        scope.grid,
        (
            (y, owner_spans(runs, component_ids, owner_entity_ids))
            for y, runs in scope.eligible_land_runs.items()
        ),
    )


@njit(cache=True, boundscheck=True)
def _shore_search_mask_for_window(
    spans: np.ndarray,
    row_numbers: np.ndarray,
    row_offsets: np.ndarray,
    window_start: int,
    window_end: int,
) -> tuple[tuple[int, int, int, int], np.ndarray] | None:
    """Clip one batch of eligible spans and draw them into a Boolean mask.

    Args:
        spans: (start, exclusive end, ignored code) records in row order.
        row_numbers: One absolute map row number per supplied row.
        row_offsets: Where each row begins in spans, followed by the span count.
        window_start: First column of the search window.
        window_end: Exclusive end column of the search window.

    Returns:
        ((first column, end column, first row, end row), mask). The columns
        enclose the eligible cells in the window, and the rows enclose the
        whole batch, including any gaps. The Boolean mask has one entry per
        cell in those bounds. Return None if the window is empty.
    """
    # Measure the occupied columns first so the mask only needs that width.
    first_column, end_column = window_end, window_start
    for span_start, span_end, _ in spans:
        if span_start < window_end and span_end > window_start:
            first_column = min(first_column, max(span_start, window_start))
            end_column = max(end_column, min(span_end, window_end))
    if first_column >= end_column:
        return None

    first_row, end_row = row_numbers[0], row_numbers[-1] + 1
    mask = np.zeros((end_row - first_row, end_column - first_column), dtype=np.bool_)
    # Use map row numbers to leave missing rows False in the mask.
    for row_index, row_number in enumerate(row_numbers):
        for span_index in range(row_offsets[row_index], row_offsets[row_index + 1]):
            span_start, span_end, _ = spans[span_index]
            if span_start < window_end and span_end > window_start:
                mask_start = max(span_start, first_column) - first_column
                mask_end = min(span_end, end_column) - first_column
                mask[row_number - first_row, mask_start:mask_end] = True
    bounds = int(first_column), int(end_column), int(first_row), int(end_row)
    return bounds, mask


def iter_shore_search_masks(
    eligible_rows: Iterator[tuple[int, np.ndarray]],
    column_windows: tuple[tuple[int, int], ...],
) -> Iterator[list[tuple[tuple[int, int, int, int], np.ndarray]]]:
    """Make small Boolean rectangles for the nearest-shore search.

    Args:
        eligible_rows: Sorted (row, spans) records with only eligible cells.
            Each span is (first_column, exclusive_end_column, 1).
        column_windows: Disjoint (first_column, exclusive_end_column) ranges,
            with separate ranges for a scope that crosses ±180°.

    Yields:
        One list of (bounds, mask) pairs per row batch. Bounds are
        (first_column, end_column, first_row, end_row) with exclusive ends.
        Each mask is a 2-D bool array marking eligible cells inside its bounds.
    """
    for _, batch_rows in groupby(eligible_rows, key=lambda row: row[0] // 64):
        rows, parts = zip(*batch_rows)
        row_numbers = np.asarray(rows, dtype=np.int64)
        row_offsets = np.fromiter(accumulate(map(len, parts), initial=0), dtype=np.intp)
        spans = np.concatenate(parts)
        search_windows = []
        for window_start, window_end in column_windows:
            if (
                search_window := _shore_search_mask_for_window(
                    spans, row_numbers, row_offsets, window_start, window_end
                )
            ) is not None:
                search_windows.append(search_window)
        yield search_windows


def _single_owner_rows(
    eligible_rows: Iterator[tuple[int, np.ndarray]], target: int
) -> Iterator[tuple[int, np.ndarray]]:
    """Label eligible water spans without changing the shared input arrays.

    Args:
        eligible_rows: Sorted rows of (start column, exclusive end column, 1) spans.
        target: The only eligible shore owner.

    Yields:
        Row number and a copy of its spans labelled with the target child.
    """
    for y, spans in eligible_rows:
        claims = spans.copy()
        claims[:, 2] = target
        yield y, claims


def write_nearest_water_cell_claims(
    grid: Grid,
    eligible_rows: Iterator[tuple[int, np.ndarray]],
    reference_cells: OwnedShoreRuns,
    distance_limit: float | None = None,
    *,
    column_windows: tuple[tuple[int, int], ...],
    directory: Path | str,
    eligible_shore_owner_entity_ids: Collection[int] | None = None,
) -> LayerReport:
    """Write claims for eligible water cells using the nearest eligible shore.

    Args:
        grid: Full map dimensions.
        eligible_rows: Nonempty stream of sorted (row, spans) records of cells
            the rule can claim.
        reference_cells: Labelled shore runs and spatial indexes.
        distance_limit: Optional cutoff in metres for cell assignments.
        column_windows: Disjoint column ranges containing the eligible cells.
        directory: New directory for the output layer.
        eligible_shore_owner_entity_ids: Distinct owner IDs whose shores the rule
            may use. None uses every owner in reference_cells. An empty collection
            means there are no eligible owners.

    Returns:
        Layer report with assigned bounds and counts by owner.

    Raises:
        ValueError: The prepared cells cannot be assigned.
    """
    rows = nearest_water_rows(
        grid,
        eligible_rows,
        reference_cells,
        distance_limit,
        column_windows=column_windows,
        eligible_shore_owner_entity_ids=eligible_shore_owner_entity_ids,
    )
    return write_layer(directory, grid, rows)


def nearest_water_rows(
    grid: Grid,
    eligible_rows: Iterator[tuple[int, np.ndarray]],
    reference_cells: OwnedShoreRuns,
    distance_limit: float | None = None,
    *,
    column_windows: tuple[tuple[int, int], ...],
    eligible_shore_owner_entity_ids: Collection[int] | None = None,
) -> Iterator[tuple[int, np.ndarray]]:
    """Find claims for eligible water cells using the nearest eligible shore.

    Args:
        grid: Full map dimensions.
        eligible_rows: Nonempty stream of sorted (row, spans) records of cells
            the rule can claim.
        reference_cells: Labelled shore runs and spatial indexes.
        distance_limit: Optional cutoff in metres for cell assignments.
        column_windows: Disjoint column ranges containing the eligible cells.
        eligible_shore_owner_entity_ids: Distinct owner IDs whose shores the rule
            may use. None uses every owner in reference_cells. An empty collection
            means there are no eligible owners.

    Returns:
        Iterator of global row numbers and labelled spans in column order.

    Raises:
        ValueError: The prepared cells cannot be assigned.
    """
    shore_owner_entity_ids = reference_cells.shore_owner_entity_ids
    if eligible_shore_owner_entity_ids is not None:
        requested = set(eligible_shore_owner_entity_ids)
        missing = requested.difference(shore_owner_entity_ids)
        if missing:
            raise ValueError(f"missing participant shore for entity {min(missing)}")
        shore_owner_entity_ids = tuple(sorted(requested))
    if not shore_owner_entity_ids:
        if distance_limit is None:
            raise ValueError("selected cells have no eligible reference shores")
        # The coastal rule can leave this water for a later rule to assign.
        return iter(())
    if len(shore_owner_entity_ids) == 1 and distance_limit is None:
        # Every eligible cell goes to the sole owner, so skip the distance search.
        return _single_owner_rows(eligible_rows, shore_owner_entity_ids[0])
    reference_indexes = reference_cells.indexes
    shore_indexes = {
        entity_id: reference_indexes[entity_id] for entity_id in shore_owner_entity_ids
    }

    def iter_claim_rows() -> Iterator[tuple[int, np.ndarray]]:
        """Stream the windows after validating all references.

        Yields:
            Global row number and labelled spans in column order.
        """
        for search_windows in iter_shore_search_masks(eligible_rows, column_windows):
            window_claim_rows = []
            for window_bounds, eligible_mask in search_windows:
                first_column, _, first_row, _ = window_bounds
                owner_entity_ids = assign_water_cells_to_nearest_shore(
                    eligible_mask,
                    first_column,
                    first_row,
                    grid,
                    shore_indexes,
                    band=distance_limit,
                )
                window_claim_rows.append(
                    patch_rows(owner_entity_ids, window_bounds, grid)
                )
            yield from merge_rows(window_claim_rows)

    return iter_claim_rows()
