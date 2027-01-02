"""Prepare cells and shore references for the four nearest-assignment rules."""

from __future__ import annotations

from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING

from worldatlas.map_build.core.layers import LayerReport, merge_rows, write_layer
from worldatlas.map_build.division.nearest_shore_claims import (
    eligible_land_component_ids,
    nearest_water_rows,
    write_nearest_land_component_claims,
)
from worldatlas.map_build.division.scope import Scope
from worldatlas.map_build.division.water_gaps import WaterGaps, marine_rows
from worldatlas.map_build.water.basins import count_basin_water_cells_and_shore_edges

if TYPE_CHECKING:
    from worldatlas.map_build.division.engine import ParentDivision


class BasinClaimReport(LayerReport, total=False):
    """Include basin water and shore-edge counts when the rule has work."""

    physical_water_cells: int
    participant_shore_edges: dict[int, int]


def nearest_land(
    context: ParentDivision, scope: Scope, directory: Path | str
) -> LayerReport:
    """Assign land components using owned shores on selected landmasses and components.

    Args:
        context: Parent's land components and physical shores.
        scope: Eligible land and the points that select reference shores.
        directory: New output directory.

    Returns:
        Claim layer report.

    Raises:
        ValueError: A reference point does not identify parent land.
    """
    query_component_ids = eligible_land_component_ids(scope)
    if not query_component_ids:
        # Only look up reference shores when there is a land component to assign.
        return write_layer(directory, scope.grid, ())
    features = scope.rule["features"]
    reference_component_ids = scope.components_on_landmasses(
        features.get("reference_landmass", ())
    )
    components = context.physical_component_grid("land")
    for feature in features.get("reference_component", ()):
        lon, lat = feature["geometry"]["coordinates"]
        component_id = components.component_id_at_point(lon, lat)
        if component_id is None:
            raise ValueError("a component reference does not identify parent land")
        reference_component_ids.add(component_id)
    references = context.get_physical_shore_geometry().label_by_land_owner(
        scope.starting_ownership,
        reference_components=(components, reference_component_ids),
    )
    return write_nearest_land_component_claims(
        scope, references, query_component_ids, directory
    )


def nearest_basin_water(
    context: ParentDivision, scope: Scope, directory: Path | str
) -> BasinClaimReport:
    """Assign basin water using the shores of owners that border the basin.

    Args:
        context: Parent's physical water, land owners and shores.
        scope: Rule scope with one basin polygon.
        directory: New output directory.

    Returns:
        Claim layer report. When cells are eligible, include physical-water
        cell counts and bordering shore-edge counts by owner.
    """
    # Count borders using all basin water, then assign just the eligible water.
    # Both sets of spans come from the same pass through the scope.
    basin_scope_rows = list(scope.iter_physical_and_eligible_cell_rows())
    eligible_rows = (
        (row_index, eligible_spans)
        for row_index, _, eligible_spans in basin_scope_rows
        if len(eligible_spans)
    )
    first_eligible_row = next(eligible_rows, None)
    if first_eligible_row is None:
        # Find bordering owners only when the basin has water to assign.
        return {**write_layer(directory, scope.grid, ())}
    shores = context.shore_references_for_water(scope.starting_ownership)
    basin_shore_counts = count_basin_water_cells_and_shore_edges(
        ((row_index, water_spans) for row_index, water_spans, _ in basin_scope_rows),
        shores,
    )
    shore_edges_by_entity_id = basin_shore_counts["shore_edge_counts_by_entity_id"]
    basin_claim_rows = nearest_water_rows(
        scope.grid,
        chain((first_eligible_row,), eligible_rows),
        shores,
        column_windows=scope.assignment_column_windows,
        eligible_shore_owner_entity_ids=shore_edges_by_entity_id.keys(),
    )
    return {
        **write_layer(directory, scope.grid, basin_claim_rows),
        "participant_shore_edges": shore_edges_by_entity_id,
        "physical_water_cells": basin_shore_counts["water_cell_count"],
    }


def nearest_water(
    context: ParentDivision,
    scope: Scope,
    directory: Path | str,
    *,
    distance_limit: float | None = None,
    gaps: WaterGaps | None = None,
) -> LayerReport:
    """Assign water from bordering marine claims or eligible land shores.

    Args:
        context: Parent's land owners and their shores.
        scope: Water cells eligible for assignment.
        directory: New output directory.
        gaps: Pre-fill components and eligible marine references.
        distance_limit: Maximum distance from shore in metres, if limited.

    Returns:
        Claim layer report with counts by owner. Water past the distance
        limit stays available to later rules.
    """
    eligible_rows = scope.iter_eligible_cell_rows()
    overridden_gap_numbers = None
    claim_streams = []
    if gaps is not None:
        shore_spans_by_row, marine_gap_spans, overridden_gap_numbers = gaps.partition(
            eligible_rows, scope.rule
        )
        if len(marine_gap_spans):
            claim_streams.append(
                marine_rows(scope.grid, marine_gap_spans, gaps.contacts)
            )
        shore_search_rows = iter(shore_spans_by_row)
    elif scope.rule.get("land_shore_overrides"):
        raise ValueError("shore overrides require an earlier marine claim")
    else:
        shore_search_rows = eligible_rows

    first_shore_search_row = next(shore_search_rows, None)
    if first_shore_search_row is None and gaps is None:
        return write_layer(directory, scope.grid, ())
    reference_shores = context.shore_references_for_water(scope.starting_ownership)
    if first_shore_search_row is not None:
        claim_streams.append(
            nearest_water_rows(
                scope.grid,
                chain((first_shore_search_row,), shore_search_rows),
                reference_shores,
                distance_limit,
                column_windows=scope.assignment_column_windows,
            )
        )
    report = write_layer(directory, scope.grid, merge_rows(claim_streams))
    if gaps is not None and overridden_gap_numbers is not None:
        gaps.save(
            directory,
            overridden_gap_numbers,
            has_shores=bool(reference_shores.shore_owner_entity_ids),
        )
    return report
