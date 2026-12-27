"""Assign a whole component by its minimum WGS84 distance to a reference shore."""

from collections.abc import Set

import numpy as np

from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.tiles import tile_centers_and_angular_radii
from worldatlas.map_build.land.exact_search import ShoreSearch
from worldatlas.map_build.land.reference_index import ShoreReferenceIndex
from worldatlas.map_build.land.search_engine import (
    component_bounds,
    iter_component_query_runs,
)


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
    left, right, rows, bottom, cols = component_bounds(components, ids)
    with shore_index.open_runs(components.grid) as runs:
        search = ShoreSearch(components.grid, shore_index, runs)
        lat, lon, radius = tile_centers_and_angular_radii(
            components.grid, left, right, rows, bottom
        )
        owners, limits, pending = search.initial_owners(lat, lon, radius, rows, cols)
        if pending.any():
            # A large island may approach a shore far from its first cell.
            # Get a tighter limit from all its runs before listing nearby tiles.
            remaining = ids[pending]
            bounds = limits[pending]
            for y, left, right, i in iter_component_query_runs(components, remaining):
                np.minimum.at(bounds, i, search.upper_bounds(y, left, right))
            best = np.full(len(remaining), np.inf)
            winners = np.zeros(len(remaining), np.uint32)
            for y, left, right, i in iter_component_query_runs(components, remaining):
                search.compare_runs(y, left, right, i, bounds, best, winners)
            if not winners.all():
                raise ValueError("no reference shore within measured distance")
            owners[pending] = winners
    return ids, owners
