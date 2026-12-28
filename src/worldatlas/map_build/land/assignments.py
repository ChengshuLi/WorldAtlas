"""Assign a whole component by its minimum WGS84 distance to a reference shore."""

from collections.abc import Set

import numpy as np

from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.tiles import tile_centers_and_radii
from worldatlas.map_build.land.component_runs import (
    component_bounds,
    iter_component_query_runs,
)
from worldatlas.map_build.land.exact_search import ShoreSearch
from worldatlas.map_build.land.reference_index import ShoreReferenceIndex


def assign_components(
    components: ComponentGrid,
    shore_index: ShoreReferenceIndex,
    *,
    component_ids_to_assign: Set[int],
) -> tuple[np.ndarray, np.ndarray]:
    """Assign each selected component to the owner of its nearest reference shore.

    Args:
        components: Physical component runs within the parent.
        shore_index: Reference runs grouped into spatial tiles.
        component_ids_to_assign: Nonempty set of component IDs.

    Returns:
        Sorted uint32 component IDs and their owner IDs. Lower IDs win exact ties.
    """
    ids = np.asarray(sorted(component_ids_to_assign), dtype=np.uint32)
    left, right, first_rows, bottom, first_columns = component_bounds(components, ids)
    with shore_index.open_runs(components.grid) as runs:
        search = ShoreSearch(components.grid, shore_index, runs)
        lon, lat, radius = tile_centers_and_radii(
            components.grid, left, right, first_rows, bottom
        )
        owners, upper_bounds, needs_exact_search = search.initial_owners(
            lon, lat, radius, first_rows, first_columns
        )
        if needs_exact_search.any():
            remaining_ids = ids[needs_exact_search]
            remaining_bounds = upper_bounds[needs_exact_search]
            # The last run can give the tightest bound for the whole island.
            # Scan twice so even the first exact comparison can use that bound.
            for y, left, right, component_positions in iter_component_query_runs(
                components, remaining_ids
            ):
                np.minimum.at(
                    remaining_bounds,
                    component_positions,
                    search.upper_bounds(y, left, right),
                )

            best_distances = np.full(len(remaining_ids), np.inf)
            winners = np.zeros(len(remaining_ids), np.uint32)
            for y, left, right, component_positions in iter_component_query_runs(
                components, remaining_ids
            ):
                search.compare_runs(
                    y,
                    left,
                    right,
                    component_positions,
                    remaining_bounds,
                    best_distances,
                    winners,
                )
            if not winners.all():
                raise ValueError("no reference shore within measured distance")
            owners[needs_exact_search] = winners
    return ids, owners
