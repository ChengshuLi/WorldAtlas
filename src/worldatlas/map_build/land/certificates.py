"""Use sampled shore cells and occupied tiles to check candidate owners."""

import math
from collections import defaultdict
from collections.abc import Sequence
from typing import NamedTuple

import numpy as np

# SciPy publishes the compiled tree without type information.
from scipy.spatial import cKDTree  # pyright: ignore[reportAttributeAccessIssue]

from worldatlas.geodesy.wgs84 import MIN_RADIUS, geodesic_distances, unit_sphere
from worldatlas.map_build.core.distances import (
    CHORD_BOUND_ROUNDING,
    DISTANCE_BOUND_ROUNDING_METRES,
)
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.land.reference_index import ShoreTileGeometry


class _OwnerTileBounds(NamedTuple):
    """Store an owner's tile centres and their largest angular radius."""

    center_tree: cKDTree
    max_angular_radius: float


def _index_tile_bounds(
    geometry: ShoreTileGeometry,
) -> dict[int, _OwnerTileBounds]:
    """Build one tree of occupied tile centres per shore owner.

    Args:
        geometry: Centres, radii, and owner IDs for the occupied tiles.

    Returns:
        Owner entity IDs mapped to trees of unit-sphere tile centres and
        maximum tile radii in radians.
    """
    tile_positions_by_owner: dict[int, list[int]] = defaultdict(list)
    for tile_position, owner_entity_ids in enumerate(geometry.owner_entity_ids_by_tile):
        for owner_entity_id in owner_entity_ids:
            tile_positions_by_owner[owner_entity_id].append(tile_position)

    return {
        owner_entity_id: _OwnerTileBounds(
            cKDTree(geometry.unit_sphere_centers[tile_positions]),
            float(geometry.angular_radii[tile_positions].max()),
        )
        for owner_entity_id, tile_positions in tile_positions_by_owner.items()
    }


class ShoreTileBoundsIndex:
    """Find candidate owners, measure shore distances, and check competitors."""

    def __init__(
        self,
        grid: Grid,
        sampled_shore_cells: np.ndarray,
        tile_geometry_by_size: Sequence[ShoreTileGeometry],
    ) -> None:
        """Index the shore samples once and each tile size separately.

        Args:
            grid: Layout of the map cells.
            sampled_shore_cells: N-by-3 array of (map row, map column, owner ID)
                from the validated shore runs.
            tile_geometry_by_size: Occupied tile geometry in largest-to-smallest
                order. Each tile size covers the same shore cells.

        Raises:
            ValueError: There are no samples, or a tile layout covers different
                owners from the samples.
        """
        if not len(sampled_shore_cells):
            raise ValueError("shore bounds need at least one sample")
        self.grid = grid
        sample_rows, sample_columns, sample_owner_entity_ids = sampled_shore_cells.T
        sample_latitudes = grid.latitude(sample_rows)
        sample_longitudes = grid.longitude(sample_columns)
        sample_coordinates = np.column_stack((sample_latitudes, sample_longitudes))
        sample_points = unit_sphere(sample_latitudes, sample_longitudes)
        # Search all samples to pick a candidate, then only that owner's samples
        # to find a distance to beat.
        self._sample_owner_entity_ids = sample_owner_entity_ids
        self._all_samples_tree = cKDTree(sample_points)
        self.samples_by_owner: dict[int, tuple[np.ndarray, cKDTree]] = {}
        for owner_entity_id in map(int, np.unique(sample_owner_entity_ids)):
            owner_samples = sample_owner_entity_ids == owner_entity_id
            self.samples_by_owner[owner_entity_id] = (
                sample_coordinates[owner_samples],
                cKDTree(sample_points[owner_samples]),
            )

        self.tile_bounds_by_size = tuple(
            _index_tile_bounds(geometry) for geometry in tile_geometry_by_size
        )
        if any(
            bounds_by_owner.keys() != self.samples_by_owner.keys()
            for bounds_by_owner in self.tile_bounds_by_size
        ):
            raise ValueError("shore tiles and samples cover different owners")

    def nearest_sample_owner_ids(
        self, rows: np.ndarray, columns: np.ndarray
    ) -> np.ndarray:
        """Pick a starting owner per cell using the nearest shore sample on a sphere.

        Args:
            rows: One map row per starting cell.
            columns: Matching map columns.

        Returns:
            One uint32 candidate owner ID per starting cell, in input order.
        """
        candidate_owner_entity_ids = np.empty(len(rows), dtype=np.uint32)
        cells_per_batch = 8192
        for first_cell_position in range(0, len(rows), cells_per_batch):
            check_cancelled()
            cell_batch = slice(
                first_cell_position, first_cell_position + cells_per_batch
            )
            starting_points = unit_sphere(
                self.grid.latitude(rows[cell_batch]),
                self.grid.longitude(columns[cell_batch]),
            )
            _, sample_positions = self._all_samples_tree.query(starting_points)
            candidate_owner_entity_ids[cell_batch] = self._sample_owner_entity_ids[
                sample_positions
            ]
        return candidate_owner_entity_ids

    def distances_to_sampled_shores(
        self,
        rows: np.ndarray,
        columns: np.ndarray,
        candidate_owner_entity_ids: np.ndarray,
    ) -> np.ndarray:
        """Measure WGS84 distances to nearby samples of the candidate owners.

        Args:
            rows: One map row per query cell.
            columns: Matching map columns.
            candidate_owner_entity_ids: One sampled owner ID per query cell.

        Returns:
            One float distance in metres per query cell. The closest shore
            cell of that owner can only be as far or closer.

        Raises:
            ValueError: A candidate has no samples or a distance is invalid.
        """
        latitudes = np.asarray(self.grid.latitude(rows))
        longitudes = np.asarray(self.grid.longitude(columns))
        query_points = unit_sphere(latitudes, longitudes)
        distances = np.full(len(rows), np.nan)
        for owner_entity_id, (
            sample_coordinates,
            sample_tree,
        ) in self.samples_by_owner.items():
            query_positions = np.flatnonzero(
                candidate_owner_entity_ids == owner_entity_id
            )
            if not len(query_positions):
                continue
            _, sample_positions = sample_tree.query(query_points[query_positions])
            shore_latitudes, shore_longitudes = sample_coordinates[sample_positions].T
            distances[query_positions] = geodesic_distances(
                longitudes[query_positions],
                latitudes[query_positions],
                shore_longitudes,
                shore_latitudes,
            )
        if np.isnan(distances).any():
            raise ValueError("missing sampled shore for a candidate owner")
        return distances

    def prove_run_owners(
        self,
        rows: np.ndarray,
        start_columns: np.ndarray,
        end_columns: np.ndarray,
        distance_upper_bounds: np.ndarray,
        candidate_owner_entity_ids: np.ndarray,
    ) -> np.ndarray:
        """Check if every competing shore is farther than the candidate's bound.

        Args:
            rows: One map row per query run.
            start_columns: Matching inclusive start columns.
            end_columns: Matching exclusive end columns.
            distance_upper_bounds: One measured distance to beat per run, in metres.
            candidate_owner_entity_ids: One candidate owner ID per run.

        Returns:
            One bool per run. True means every competing owner was ruled out.

        Raises:
            ValueError: A distance bound is invalid.
        """
        if not np.all(np.isfinite(distance_upper_bounds)) or np.any(
            distance_upper_bounds < 0
        ):
            raise ValueError("invalid shore distance bound")

        # Use signed columns so finding the centre cannot wrap in uint32.
        center_columns = (start_columns.astype(np.int64) + end_columns - 1) / 2
        query_centers = unit_sphere(
            self.grid.latitude(rows), self.grid.longitude(center_columns)
        )
        query_angular_radii = (
            (end_columns - start_columns - 1) * self.grid.step * math.pi / 360
        )
        angular_upper_bounds = (
            distance_upper_bounds + DISTANCE_BOUND_ROUNDING_METRES
        ) / MIN_RADIUS

        owners_are_proven = np.ones(len(rows), dtype=bool)
        for competing_owner in self.samples_by_owner:
            query_positions = np.flatnonzero(
                owners_are_proven & (candidate_owner_entity_ids != competing_owner)
            )
            for bounds_by_owner in self.tile_bounds_by_size:
                if not len(query_positions):
                    break
                tile_bounds = bounds_by_owner[competing_owner]
                chords, _ = tile_bounds.center_tree.query(
                    query_centers[query_positions]
                )
                # Include the whole query run and the whole tile around their centres.
                angular_limits = (
                    angular_upper_bounds[query_positions]
                    + tile_bounds.max_angular_radius
                    + query_angular_radii[query_positions]
                )
                chord_limits = (
                    2 * np.sin(np.minimum(math.pi, angular_limits) / 2)
                    + CHORD_BOUND_ROUNDING
                )
                query_positions = query_positions[
                    (angular_limits >= math.pi) | (chords <= chord_limits)
                ]
            # A single possible competitor is enough to require an exact search.
            owners_are_proven[query_positions] = False
        return owners_are_proven
