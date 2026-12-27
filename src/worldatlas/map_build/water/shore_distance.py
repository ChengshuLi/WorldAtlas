"""Index physical shores and find their WGS84 distances to individual points.

Measure distances in metres between cell centres. Build one shore index per
owner and use distance bounds to focus the exact search on possible winners.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import NamedTuple, TypedDict

import numpy as np

# SciPy publishes the compiled tree without type information.
from scipy.spatial import cKDTree  # pyright: ignore[reportAttributeAccessIssue]

from worldatlas.geodesy.wgs84 import earth_centered_points, geodesic_distances
from worldatlas.map_build.core.distances import DISTANCE_BOUND_ROUNDING_METRES

_SHORE_LOOKUP_ALLOWANCE_METRES = 0.01
_MEASURED_BOUND_ALLOWANCE_METRES = 0.000001
_SHORE_SEARCH_BATCH_CELLS = 4096


class ShoreCenterCoordinates(TypedDict):
    """Store matching arrays of shore latitudes and longitudes in degrees."""

    latitudes: np.ndarray
    longitudes: np.ndarray


class OwnedShoreCenters(ShoreCenterCoordinates):
    """Give the child entity ID that owns each of the N shore cells."""

    owner_entity_ids: np.ndarray


class IndexedShoreCoordinates(ShoreCenterCoordinates):
    """Store one entity's shore coordinates and a sample for starting distance bounds."""

    sample_index: tuple[np.ndarray, cKDTree]


# Each key is a child entity ID. The tree indexes every shore cell for that child.
type ShoreIndexes = dict[int, tuple[IndexedShoreCoordinates, cKDTree]]


def build_owner_shore_indexes(
    centers: OwnedShoreCenters, shore_owner_entity_ids: Sequence[int]
) -> ShoreIndexes:
    """Index all shore cells of each participating entity.

    Args:
        centers: Matching shore coordinates and owner entity IDs.
        shore_owner_entity_ids: Child entity IDs whose shores to index.

    Returns:
        Entity ID mapped to (coordinates, tree). The coordinates also include
        a sampled tree for finding a nearby starting shore cell quickly.

    Raises:
        ValueError: A participating entity has no shore cells.
    """
    indexes = {}
    for entity_id in shore_owner_entity_ids:
        owner_cells = centers["owner_entity_ids"] == entity_id
        if not np.any(owner_cells):
            raise ValueError(f"no shore cells for participating entity {entity_id}")
        latitudes = centers["latitudes"][owner_cells]
        longitudes = centers["longitudes"][owner_cells]
        points = earth_centered_points(latitudes, longitudes)
        # Keep one real shore cell per occupied degree tile. A measured
        # distance to any real cell gives a safe starting limit for the search.
        tile_ids = np.floor(latitudes + 90).astype(np.int64) * 360
        tile_ids += np.floor((longitudes + 180) % 360).astype(np.int64)
        _, sample_cell_indices = np.unique(tile_ids, return_index=True)
        del tile_ids
        coordinates = IndexedShoreCoordinates(
            latitudes=latitudes,
            longitudes=longitudes,
            sample_index=(sample_cell_indices, cKDTree(points[sample_cell_indices])),
        )
        # Midpoint splits avoid sorting millions of coastal cells into equal
        # halves. Exact distance comparisons still decide the winner.
        indexes[entity_id] = (
            coordinates,
            cKDTree(points, balanced_tree=False, compact_nodes=False),
        )
    return indexes


class ShoreDistanceBounds(NamedTuple):
    """Keep each query's lower bounds, candidate column, and measured upper bound."""

    lower_bounds: np.ndarray
    candidate_columns: np.ndarray
    upper_bounds: np.ndarray

    def closest_rival_lower_bounds(self) -> np.ndarray:
        """Find the smallest lower bound after excluding each query's candidate.

        Returns:
            One distance in metres per query, with infinity if it has no rival.
        """
        rival_bounds = self.lower_bounds.copy()
        rival_bounds[np.arange(len(self.candidate_columns)), self.candidate_columns] = (
            np.inf
        )
        return rival_bounds.min(axis=1)


def bound_nearest_shore_distances(
    latitudes: np.ndarray,
    longitudes: np.ndarray,
    points: np.ndarray,
    owner_entity_ids: Sequence[int],
    indexes: ShoreIndexes,
    *,
    upper_limit: float | np.ndarray | None = None,
) -> ShoreDistanceBounds:
    """Find bounds on the distance from each query to each owner's shore.

    Args:
        latitudes: Nonempty array of query latitudes in degrees.
        longitudes: Matching query longitudes in degrees.
        points: Matching (query count, 3) Earth-centred coordinates in metres.
        owner_entity_ids: Entity IDs in the order of the output columns.
        indexes: Complete shore indexes keyed by owner entity ID.
        upper_limit: Optional distance cutoff in metres, either one value
            for the batch or one per query.

    Returns:
        Lower bounds in metres with shape (query count, owner count), plus
        the candidate column and its measured upper bound for each query.
        The upper bound is infinity when the smallest lower bound exceeds the cutoff.
    """
    query_count = len(points)
    lower_bounds = np.empty((query_count, len(owner_entity_ids)), dtype=np.float64)
    if upper_limit is None:
        # Any real shore cell gives a safe distance limit. Use the nearest
        # sample from each owner to get a tight starting limit for each query.
        starting_limits = np.full(query_count, np.inf)
        for entity_id in owner_entity_ids:
            coordinates, _ = indexes[entity_id]
            sample_cell_indices, sample_tree = coordinates["sample_index"]
            _, sample_positions = sample_tree.query(points, k=1, workers=1)
            cell_indices = sample_cell_indices[sample_positions]
            measured = geodesic_distances(
                longitudes,
                latitudes,
                coordinates["longitudes"][cell_indices],
                coordinates["latitudes"][cell_indices],
            )
            starting_limits = np.minimum(
                starting_limits, measured + _MEASURED_BOUND_ALLOWANCE_METRES
            )
        upper_limit = starting_limits

    # The tree accepts one cutoff per batch. The largest limit covers every
    # query, and a missed lookup supplies a finite lower bound at this cutoff.
    search_limit = float(np.max(upper_limit)) + _SHORE_LOOKUP_ALLOWANCE_METRES
    expanded_limit = search_limit + DISTANCE_BOUND_ROUNDING_METRES
    target_longitudes = np.zeros_like(lower_bounds)
    target_latitudes = np.zeros_like(lower_bounds)
    for owner_column, entity_id in enumerate(owner_entity_ids):
        coordinates, tree = indexes[entity_id]
        chords, cell_indices = tree.query(
            points, k=1, workers=1, distance_upper_bound=expanded_limit
        )
        found = np.isfinite(chords)
        # A straight line through the ellipsoid cannot be longer than a
        # path along its surface. Both distances are already in metres.
        lower_bounds[:, owner_column] = np.maximum(
            0, chords - DISTANCE_BOUND_ROUNDING_METRES
        )
        lower_bounds[~found, owner_column] = search_limit
        target_longitudes[found, owner_column] = coordinates["longitudes"][
            cell_indices[found]
        ]
        target_latitudes[found, owner_column] = coordinates["latitudes"][
            cell_indices[found]
        ]

    candidate_columns = np.argmin(lower_bounds, axis=1)
    query_indices = np.arange(query_count)
    active = lower_bounds[query_indices, candidate_columns] <= upper_limit
    upper_bounds = np.full(query_count, np.inf)
    if np.any(active):
        targets = (query_indices[active], candidate_columns[active])
        upper_bounds[active] = (
            geodesic_distances(
                longitudes[active],
                latitudes[active],
                target_longitudes[targets],
                target_latitudes[targets],
            )
            + _MEASURED_BOUND_ALLOWANCE_METRES
        )
    return ShoreDistanceBounds(lower_bounds, candidate_columns, upper_bounds)


def _scan_shore_for_closer_cell(
    point: np.ndarray,
    longitude: float,
    latitude: float,
    coordinates: ShoreCenterCoordinates,
    shore_points: np.ndarray,
    best_distance: float,
) -> float:
    """Search one shore in blocks for a closer cell.

    Args:
        point: Earth-centred query point in metres, with shape (3,).
        longitude: Query longitude in degrees.
        latitude: Query latitude in degrees.
        coordinates: Indexed shore coordinates.
        shore_points: Earth-centred shore coordinates in tree order, in metres.
        best_distance: Already measured distance in metres.

    Returns:
        Smallest exact distance found, in metres.
    """
    for first in range(0, len(shore_points), _SHORE_SEARCH_BATCH_CELLS):
        last = first + _SHORE_SEARCH_BATCH_CELLS
        chord = best_distance + DISTANCE_BOUND_ROUNDING_METRES
        delta = shore_points[first:last] - point
        candidate_indices = first + np.flatnonzero(
            np.einsum("ij,ij->i", delta, delta) <= chord * chord
        )
        if len(candidate_indices):
            distances = geodesic_distances(
                longitude,
                latitude,
                coordinates["longitudes"][candidate_indices],
                coordinates["latitudes"][candidate_indices],
            )
            best_distance = min(best_distance, float(distances.min()))
    return best_distance


def measure_nearest_shore_distances(
    points: np.ndarray,
    longitudes: np.ndarray,
    latitudes: np.ndarray,
    coordinates: ShoreCenterCoordinates,
    tree: cKDTree,
) -> np.ndarray:
    """Find the exact WGS84 distance to the same shore for many points.

    Try a few nearby cells first. Expand the search only when a farther
    cell could still be closer on WGS84.

    Args:
        points: (query count, 3) Earth-centred coordinates in metres.
        longitudes: Matching query longitudes in degrees.
        latitudes: Matching query latitudes in degrees.
        coordinates: Shore coordinates indexed by the tree.
        tree: Full shore cell index.

    Returns:
        Float array of minimum WGS84 distances in metres.
    """
    query_count = len(points)
    best_distances = np.full(query_count, np.inf)
    shore_cell_count = int(tree.n)
    pending = np.arange(query_count)
    measure_count = 1
    while len(pending):
        lookup_count = min(shore_cell_count, measure_count + 1)
        chords, cell_indices = tree.query(points[pending], k=lookup_count, workers=1)
        lookup_shape = (len(pending), lookup_count)
        cell_indices = np.asarray(cell_indices).reshape(lookup_shape)
        # A longer lookup can reorder tied chords. Measure its whole prefix.
        measured_cells = cell_indices[:, :measure_count].ravel()
        distances = geodesic_distances(
            np.repeat(longitudes[pending], measure_count),
            np.repeat(latitudes[pending], measure_count),
            coordinates["longitudes"][measured_cells],
            coordinates["latitudes"][measured_cells],
        )
        best_distances[pending] = np.minimum(
            best_distances[pending], distances.reshape(-1, measure_count).min(axis=1)
        )
        if measure_count == shore_cell_count:
            break
        # The first unmeasured chord bounds all the remaining shore cells.
        next_chords = np.asarray(chords).reshape(lookup_shape)[:, measure_count]
        pending = pending[
            next_chords <= best_distances[pending] + DISTANCE_BOUND_ROUNDING_METRES
        ]
        if measure_count >= _SHORE_SEARCH_BATCH_CELLS:
            for query_index in pending:
                best_distances[query_index] = _scan_shore_for_closer_cell(
                    points[query_index],
                    float(longitudes[query_index]),
                    float(latitudes[query_index]),
                    coordinates,
                    tree.data,
                    float(best_distances[query_index]),
                )
            break
        measure_count = min(shore_cell_count, measure_count * 2)
    return best_distances


def assign_points_to_nearest_shore(
    latitudes: np.ndarray,
    longitudes: np.ndarray,
    indexes: ShoreIndexes,
    *,
    band: float | None = None,
) -> np.ndarray:
    """Choose the nearest eligible shore owner for each query point.

    Args:
        latitudes: Nonempty one-dimensional array of cell-center latitudes in degrees.
        longitudes: Matching array of cell-center longitudes in degrees.
        indexes: Complete shore indexes for the competing entity IDs.
        band: Optional maximum distance to shore in metres, validated by the rule.

    Returns:
        One uint32 entity ID per query, with zero beyond the distance limit.
        The lower entity ID wins when measured distances are equal.
    """
    owners = np.zeros(len(latitudes), dtype=np.uint32)

    # Distance columns follow entity ID order, so argmin breaks exact ties.
    owner_entity_ids = sorted(indexes)
    entity_ids_by_column = np.asarray(owner_entity_ids, dtype=np.uint32)
    points = earth_centered_points(latitudes, longitudes)
    bounds = bound_nearest_shore_distances(
        latitudes,
        longitudes,
        points,
        owner_entity_ids,
        indexes,
        upper_limit=band,
    )
    assigned = bounds.upper_bounds < bounds.closest_rival_lower_bounds()
    if band is not None:
        assigned &= bounds.upper_bounds <= band
        beyond_band = bounds.lower_bounds.min(axis=1) > band
        pending = np.flatnonzero(~(assigned | beyond_band))
    else:
        pending = np.flatnonzero(~assigned)
    owners[assigned] = entity_ids_by_column[bounds.candidate_columns[assigned]]
    if not len(pending):
        return owners

    # The starting candidate always passes the search limit. Its lower bound
    # is at most its upper bound, and a pending cell's lowest bound is within
    # the coastal cutoff when there is one.
    search_limits = bounds.upper_bounds[pending] + _MEASURED_BOUND_ALLOWANCE_METRES
    if band is not None:
        search_limits = np.minimum(
            search_limits, band + _MEASURED_BOUND_ALLOWANCE_METRES
        )
    exact_distances = np.full((len(pending), len(owner_entity_ids)), np.inf)
    for owner_column, entity_id in enumerate(owner_entity_ids):
        relevant = bounds.lower_bounds[pending, owner_column] <= search_limits
        queries = pending[relevant]
        if len(queries):
            exact_distances[relevant, owner_column] = measure_nearest_shore_distances(
                points[queries],
                longitudes[queries],
                latitudes[queries],
                *indexes[entity_id],
            )
    winner_columns = np.argmin(exact_distances, axis=1)
    if band is not None:
        nearest_distances = exact_distances[np.arange(len(pending)), winner_columns]
        within_band = nearest_distances <= band
        pending, winner_columns = pending[within_band], winner_columns[within_band]
    owners[pending] = entity_ids_by_column[winner_columns]
    return owners
