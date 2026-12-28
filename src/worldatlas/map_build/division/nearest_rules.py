"""Prepare cells and shore references for the four nearest-assignment rules."""

from __future__ import annotations

import math
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING

from worldatlas.geodesy.wgs84 import MIN_RADIUS
from worldatlas.map_build.core.layers import LayerReport, write_layer, write_run_rows
from worldatlas.map_build.division.coastal import coastal_rows
from worldatlas.map_build.division.nearest_shore_claims import (
    eligible_land_component_ids,
    write_nearest_land_component_claims,
    write_nearest_water_cell_claims,
)
from worldatlas.map_build.division.scope import Scope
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
    claim_layer_report = write_nearest_water_cell_claims(
        scope.grid,
        chain((first_eligible_row,), eligible_rows),
        shores,
        column_windows=scope.assignment_column_windows,
        directory=directory,
        eligible_shore_owner_entity_ids=shore_edges_by_entity_id.keys(),
    )
    return {
        **claim_layer_report,
        "participant_shore_edges": shore_edges_by_entity_id,
        "physical_water_cells": basin_shore_counts["water_cell_count"],
    }


def nearest_water(
    context: ParentDivision,
    scope: Scope,
    directory: Path | str,
    *,
    distance_limit: float | None = None,
) -> LayerReport:
    """Assign eligible water to the nearest participating shore.

    Args:
        context: Parent's land owners and their shores.
        scope: Water cells eligible for assignment.
        directory: New output directory.
        distance_limit: Maximum distance from shore in metres, if limited.

    Returns:
        Claim layer report with counts by owner. Water past the distance
        limit stays available to later rules.
    """
    eligible_rows = scope.iter_eligible_cell_rows()
    first_eligible_row = next(eligible_rows, None)
    if first_eligible_row is None:
        # Skip loading the shore data when there are no claims to write.
        return write_layer(directory, scope.grid, ())
    shores = context.shore_references_for_water(scope.starting_ownership)
    if distance_limit is not None and shores.shore_owner_entity_ids:
        # Compare the cost of expanding each run into nearby rows with the
        # number of cells in the search window. Use rectangles for small
        # scopes and bands beyond the short-arc chord bound.
        step = MIN_RADIUS * math.radians(scope.grid.step)
        projected = (2 * distance_limit / step + 1) * len(shores.starts)
        columns = sum(end - start for start, end in scope.assignment_column_windows)
        if distance_limit < MIN_RADIUS and projected <= columns * len(
            scope.assignment_row_range
        ):
            return write_run_rows(
                directory,
                scope.grid,
                coastal_rows(scope, shores, distance_limit),
                trim_empty_rows=True,
            )
    return write_nearest_water_cell_claims(
        scope.grid,
        chain((first_eligible_row,), eligible_rows),
        shores,
        distance_limit,
        column_windows=scope.assignment_column_windows,
        directory=directory,
    )
