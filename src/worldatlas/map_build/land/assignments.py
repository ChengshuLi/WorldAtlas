"""Assign non-mainland components by complete WGS84 minimum-distance search."""

from collections.abc import Set

import numpy as np

from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.tiles import tile_cell_bounds
from worldatlas.map_build.land import search_engine as engine
from worldatlas.map_build.land.certificates import ShoreTileBoundsIndex
from worldatlas.map_build.land.exact_search import ExactShoreSearch
from worldatlas.map_build.land.reference_index import (
    ShoreReferenceIndex,
    ShoreTileGeometry,
)


def assign_components(
    components: ComponentGrid,
    shore_index: ShoreReferenceIndex,
    *,
    component_ids_to_assign: Set[int],
) -> tuple[np.ndarray, np.ndarray]:
    """Assign each selected component to the owner of its nearest shore.

    Args:
        components: Physical component runs.
        shore_index: Temporary shore tiles, metadata, and sampled cells for the
            component grid.
        component_ids_to_assign: Nonempty set of IDs from the component grid.

    Returns:
        Two uint32 arrays of sorted component IDs and their matching owner IDs.
    """
    grid = components.grid

    # Use the complete shore runs for exact distance measurements.
    exact_shore_search = ExactShoreSearch(grid, shore_index)
    large_tile_geometry = ShoreTileGeometry.from_cell_bounds(
        grid,
        (
            (
                tile_cell_bounds(
                    grid, tile.tile_row, tile.tile_column, shore_index.tile_side_cells
                ),
                tile.owner_entity_ids,
            )
            for tile in shore_index.tile_metadata
        ),
    )
    # Check the original tiles first, then use the exact search's smaller tiles.
    reference_tile_bounds_index = ShoreTileBoundsIndex(
        grid,
        shore_index.sampled_shore_cells,
        (large_tile_geometry, exact_shore_search.small_tile_geometry),
    )
    # These sorted IDs define the order of every per-component result below.
    component_ids = np.asarray(sorted(component_ids_to_assign), dtype=np.uint32)

    # Find one starting cell per component. first_rows and first_columns
    # are parallel arrays with one value per component.
    first_rows, first_columns = engine.first_component_cells(components, component_ids)
    # A nearby sample gives us a starting candidate. The WGS84 distance checks
    # below decide which owner is closest to the whole component.
    candidate_owner_entity_ids = reference_tile_bounds_index.nearest_sample_owner_ids(
        first_rows, first_columns
    )

    # Keep the shortest measured pair for each component's candidate owner.
    # These upper bounds are in metres, one per component. An unmeasured
    # pair of cells could still be closer.
    distance_upper_bounds = engine.component_shore_distance_upper_bounds(
        components,
        component_ids,
        reference_tile_bounds_index,
        candidate_owner_entity_ids,
    )
    # True marks a component for which a competing owner could still tie
    # or win. The bounds check covers all the runs in each component.
    needs_exact_search = engine.find_components_needing_exact_search(
        components,
        component_ids,
        reference_tile_bounds_index,
        distance_upper_bounds,
        candidate_owner_entity_ids,
    )
    if not needs_exact_search.any():
        return component_ids, candidate_owner_entity_ids

    # The exact search starts with one measured distance and owner per component.
    # It can replace them as it finds closer shores for unresolved components.
    owner_entity_ids = engine.resolve_owners_by_exact_shore_distance(
        components,
        component_ids,
        exact_shore_search,
        candidate_owner_entity_ids,
        needs_exact_search,
        distance_upper_bounds,
    )
    return component_ids, owner_entity_ids
