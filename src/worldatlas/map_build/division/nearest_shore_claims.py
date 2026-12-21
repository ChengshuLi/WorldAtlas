"""Write claims for land components and water cells using their nearest shores."""

from collections.abc import Collection, Iterator, Set
from itertools import accumulate, chain, groupby
from pathlib import Path

import numpy as np
from numba import njit

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import (
    LayerReport,
    merge_rows,
    patch_rows,
    write_layer,
    write_run_rows,
)
from worldatlas.map_build.core.rle import complete_row, overlay
from worldatlas.map_build.division.areas import write_single_owner_claims
from worldatlas.map_build.division.channels import compare_banks
from worldatlas.map_build.division.scope import Scope, selected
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
    components = scope.physical_component_grid("land")
    component_ids = set()
    for y in scope.assignment_row_range:
        parts = components.row(y)
        if not len(parts):
            continue
        component_runs = complete_row(
            scope.grid.width,
            np.column_stack((parts[:, :2], parts[:, 2] + np.uint32(1))),
        )
        _, _, (eligible, row_component_ids) = overlay(
            scope.eligible_cell_runs_for_row(y), component_runs
        )
        component_ids.update(
            int(component_id) - 1
            for component_id in np.unique(
                row_component_ids[(eligible != 0) & (row_component_ids != 0)]
            )
        )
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

    def component_claim_rows() -> Iterator[tuple[int, np.ndarray, np.ndarray]]:
        """Emit the chosen owner for each eligible part of a component.

        Yields:
            (row, run_ends, owner_entity_ids) covering the whole row.
            Owner 0 marks cells the rule does not claim.
        """
        for y in scope.assignment_row_range:
            parts = land_components.row(y)
            parts = parts[selected(parts[:, 2], component_ids)]
            claimed = complete_row(
                scope.grid.width,
                np.column_stack(
                    (
                        parts[:, :2],
                        owner_entity_ids[np.searchsorted(component_ids, parts[:, 2])],
                    )
                ),
            )
            _, ends, (eligible, owned) = overlay(
                scope.eligible_cell_runs_for_row(y), claimed
            )
            claim_entity_ids = np.where(eligible != 0, owned, 0)
            if claim_entity_ids.any():
                yield y, ends.astype(np.uint32, copy=False), claim_entity_ids

    return write_run_rows(
        directory / "claims", scope.grid, component_claim_rows(), trim_empty_rows=True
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
    eligible_rows: Iterator[tuple[int, list[tuple[int, int, int]]]],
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
        eligible_batch_rows = list(batch_rows)
        row_numbers = np.asarray(
            [row for row, _ in eligible_batch_rows], dtype=np.int64
        )
        row_offsets = np.fromiter(
            accumulate((len(spans) for _, spans in eligible_batch_rows), initial=0),
            dtype=np.intp,
        )
        spans = np.asarray(
            list(
                chain.from_iterable(row_spans for _, row_spans in eligible_batch_rows)
            ),
            dtype=np.uint32,
        ).reshape(-1, 3)
        search_windows = []
        for window_start, window_end in column_windows:
            if (
                search_window := _shore_search_mask_for_window(
                    spans, row_numbers, row_offsets, window_start, window_end
                )
            ) is not None:
                search_windows.append(search_window)
        yield search_windows


def write_nearest_water_cell_claims(
    grid: Grid,
    eligible_rows: Iterator[tuple[int, list[tuple[int, int, int]]]],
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
    shore_owner_entity_ids = (
        reference_cells.shore_owner_entity_ids
        if eligible_shore_owner_entity_ids is None
        else tuple(sorted(eligible_shore_owner_entity_ids))
    )
    if not shore_owner_entity_ids:
        if distance_limit is None:
            raise ValueError("selected cells have no eligible reference shores")
        # The coastal rule can leave this water for a later rule to assign.
        return write_layer(directory, grid, ())
    if len(shore_owner_entity_ids) == 1 and distance_limit is None:
        # Every eligible cell goes to the sole owner, so skip the distance search.
        return write_single_owner_claims(
            grid, eligible_rows, shore_owner_entity_ids[0], directory
        )
    reference_indexes = reference_cells.indexes
    try:
        shore_indexes = {
            entity_id: reference_indexes[entity_id]
            for entity_id in shore_owner_entity_ids
        }
    except KeyError as error:
        raise ValueError(
            f"missing participant shore for entity {error.args[0]}"
        ) from error

    def iter_claim_rows() -> Iterator[tuple[int, list[tuple[int, int, int]]]]:
        """Process the eligible windows and merge their assigned spans in row order.

        Yields:
            (row, spans) with the nearest eligible owner.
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
                if reference_cells.channels:
                    compare_banks(
                        grid,
                        reference_cells.channels,
                        owner_entity_ids,
                        first_column,
                        first_row,
                        shore_indexes,
                        distance_limit,
                    )
                window_claim_rows.append(
                    patch_rows(owner_entity_ids, window_bounds, grid)
                )
            yield from merge_rows(window_claim_rows)

    return write_layer(directory, grid, iter_claim_rows())
