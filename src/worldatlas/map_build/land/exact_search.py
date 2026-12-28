"""Use one ECEF index to bound whole islands and search individual runs."""

from collections.abc import Iterator
from itertools import chain

import numpy as np
from scipy.spatial import cKDTree  # pyright: ignore[reportAttributeAccessIssue]

from worldatlas.geodesy.wgs84 import MAX_RADIUS, ecef_points, geodesic_distances
from worldatlas.map_build.core.distances import (
    DISTANCE_BOUND_ROUNDING_METRES,
    measure_run_pairs,
    wrapped_column_gap,
)
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.tiles import expand_index_ranges, tile_centers_and_radii
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.land.reference_index import ShoreReferenceIndex


class ShoreSearch:
    """Index each occupied tile once, regardless of the number of owners."""

    def __init__(
        self, grid: Grid, index: ShoreReferenceIndex, runs: np.ndarray
    ) -> None:
        """Record one real shore cell and the owner range of every tile.

        Args:
            grid: Full physical grid.
            index: Start offsets and tile size of the reference runs.
            runs: Verified (row, first column, end column, owner) records.
        """
        self.grid = grid
        self.runs = runs
        self.offsets = index.offsets
        self.samples = runs[index.offsets[:-1]].astype(np.int64)
        row, col, _, _ = self.samples.T
        side = index.side
        left = col // side * side
        top = row // side * side
        lon, lat, radius = tile_centers_and_radii(
            grid,
            left,
            np.minimum(left + side, grid.width),
            top,
            np.minimum(top + side, grid.height),
        )
        self.tree = cKDTree(ecef_points(lon, lat))
        self.tile_radius = float(radius.max())
        self.mixed = np.maximum.reduceat(
            runs[:, 3], index.offsets[:-1]
        ) != np.minimum.reduceat(runs[:, 3], index.offsets[:-1])

    def _neighbors(
        self, points: np.ndarray, radii: np.ndarray, limits: np.ndarray
    ) -> Iterator[tuple[np.ndarray, np.ndarray]]:
        """Find all tiles that could match or beat a measured distance.

        Args:
            points: Query centres in ECEF metres.
            radii: Query radii in metres.
            limits: Upper distance bounds in metres.

        Yields:
            Matching arrays of query and tile indices.
        """
        # The straight line between centres cannot be longer than a path
        # through the closest cells. Allow both radii to reach those cells.
        reach = limits + radii + self.tile_radius + DISTANCE_BOUND_ROUNDING_METRES
        for first in range(0, len(points), 4096):
            check_cancelled()
            batch = slice(first, first + 4096)
            nearby = self.tree.query_ball_point(
                points[batch], reach[batch], return_sorted=False
            )
            counts = np.fromiter(map(len, nearby), np.intp)
            yield (
                first + np.repeat(np.arange(len(nearby)), counts),
                np.fromiter(chain.from_iterable(nearby), np.intp, count=counts.sum()),
            )

    def initial_owners(
        self,
        longitudes: np.ndarray,
        latitudes: np.ndarray,
        radii: np.ndarray,
        rows: np.ndarray,
        columns: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Prove an owner when all possible shores belong to that owner.

        Args:
            longitudes: Component rectangle centre longitudes in degrees.
            latitudes: Matching latitudes in degrees.
            radii: Upper bounds on rectangle radii in metres.
            rows: First cell row of each component.
            columns: Matching first cell columns.

        Returns:
            Candidate owners, distance limits in metres, and a mask of
            components with possible competitors.
        """
        centers = ecef_points(longitudes, latitudes)
        _, nearest = self.tree.query(centers)
        owners = self.samples[nearest, 3].astype(np.uint32)
        limits = self._sample_distances(rows, columns, columns + 1, nearest)
        needs_exact_search = np.zeros(len(rows), dtype=bool)
        for query, tile in self._neighbors(centers, radii, limits):
            rival = self.mixed[tile] | (self.samples[tile, 3] != owners[query])
            needs_exact_search[query[rival]] = True
        return owners, limits, needs_exact_search

    def _sample_distances(
        self, rows: np.ndarray, left: np.ndarray, right: np.ndarray, tiles: np.ndarray
    ) -> np.ndarray:
        """Measure from each query run to a real cell of its selected tile.

        Returns:
            WGS84 upper bounds in metres.
        """
        y, x, _, _ = self.samples[tiles].T
        gap = wrapped_column_gap(left, right, x, x + 1, self.grid.width)
        return geodesic_distances(
            0.0, self.grid.latitude(rows), gap * self.grid.step, self.grid.latitude(y)
        )

    def _run_centers(
        self, rows: np.ndarray, left: np.ndarray, right: np.ndarray
    ) -> np.ndarray:
        """Locate run midpoints in ECEF metres.

        Returns:
            One Cartesian point per run.
        """
        return ecef_points(
            self.grid.longitude((left + right - 1) * 0.5), self.grid.latitude(rows)
        )

    def upper_bounds(
        self, rows: np.ndarray, left: np.ndarray, right: np.ndarray
    ) -> np.ndarray:
        """Measure a nearby reference distance for each query run.

        Returns:
            WGS84 distances in metres to one reference cell per run.
        """
        _, nearest = self.tree.query(self._run_centers(rows, left, right))
        return self._sample_distances(rows, left, right, nearest)

    def _candidate_run_pairs(
        self, rows: np.ndarray, left: np.ndarray, right: np.ndarray, limits: np.ndarray
    ) -> Iterator[tuple[np.ndarray, np.ndarray]]:
        """Expand nearby tiles into batches of candidate shore runs.

        Args:
            rows: Query map rows.
            left: Inclusive first columns.
            right: Exclusive end columns.
            limits: Upper distance bound in metres for each query run.

        Yields:
            Matching query and reference run indices.
        """
        centers = self._run_centers(rows, left, right)
        radii = (right - left - 1) * (MAX_RADIUS * np.deg2rad(self.grid.step) / 2)
        for query, tiles in self._neighbors(centers, radii, limits):
            for first in range(0, len(tiles), 2048):
                check_cancelled()
                batch = slice(first, first + 2048)
                selected = tiles[batch]
                yield expand_index_ranges(
                    query[batch], self.offsets[selected], self.offsets[selected + 1]
                )

    def compare_runs(
        self,
        rows: np.ndarray,
        left: np.ndarray,
        right: np.ndarray,
        component_positions: np.ndarray,
        upper_bounds: np.ndarray,
        best_distances: np.ndarray,
        winners: np.ndarray,
    ) -> None:
        """Update the best measured owner across all competitive run pairs.

        Args:
            rows: Query map rows.
            left: Inclusive first columns.
            right: Exclusive end columns.
            component_positions: Component position for each query run.
            upper_bounds: Previously measured upper bounds per component in metres.
            best_distances: Best exact distances in metres, updated in place.
            winners: Corresponding owner IDs, updated in place.
        """
        for query, reference in self._candidate_run_pairs(
            rows, left, right, upper_bounds[component_positions]
        ):
            components = component_positions[query]
            keep, distances = measure_run_pairs(
                self.grid,
                rows[query],
                left[query],
                right[query],
                self.runs[reference],
                np.minimum(upper_bounds[components], best_distances[components]),
            )
            matched = components[keep]
            owners = self.runs[reference[keep], 3]
            # Clear the old winner only for a strict improvement. Reduce
            # ties across the entire batch, including the previous winner.
            improved = distances < best_distances[matched]
            winners[matched[improved]] = np.iinfo(np.uint32).max
            np.minimum.at(best_distances, matched, distances)
            tied = distances == best_distances[matched]
            np.minimum.at(winners, matched[tied], owners[tied])
