"""Use one spherical index to bound whole islands and search individual runs."""

from collections.abc import Iterator
from itertools import chain

import numpy as np
from scipy.spatial import cKDTree  # pyright: ignore[reportAttributeAccessIssue]

from worldatlas.geodesy.wgs84 import MIN_RADIUS, geodesic_distances, unit_sphere
from worldatlas.map_build.core.distances import (
    CHORD_BOUND_ROUNDING,
    DISTANCE_BOUND_ROUNDING_METRES,
    measure_run_pairs,
    wrapped_column_gap,
)
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.tiles import tile_centers_and_angular_radii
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
        lat, lon, radius = tile_centers_and_angular_radii(
            grid,
            left,
            np.minimum(left + side, grid.width),
            top,
            np.minimum(top + side, grid.height),
        )
        self.tree = cKDTree(unit_sphere(lat, lon))
        self.tile_radius = float(radius.max())
        self.mixed = np.maximum.reduceat(
            runs[:, 3], index.offsets[:-1]
        ) != np.minimum.reduceat(runs[:, 3], index.offsets[:-1])

    def _neighbors(
        self, points: np.ndarray, radii: np.ndarray, limits: np.ndarray
    ) -> Iterator[tuple[np.ndarray, np.ndarray]]:
        """Find all tiles that could match or beat a measured distance.

        Args:
            points: Query centres on the unit sphere.
            radii: Angular radii of the queries in radians.
            limits: Upper distance bounds in metres.

        Yields:
            Matching arrays of query and tile indices.
        """
        # The triangle inequality covers both the query and the entire tile.
        # A wide component across the date line can conservatively cover Earth.
        angle = (
            radii
            + self.tile_radius
            + (limits + DISTANCE_BOUND_ROUNDING_METRES) / MIN_RADIUS
        )
        chord = 2 * np.sin(np.minimum(np.pi, angle) / 2) + CHORD_BOUND_ROUNDING
        for first in range(0, len(points), 4096):
            check_cancelled()
            batch = slice(first, first + 4096)
            nearby = self.tree.query_ball_point(
                points[batch], chord[batch], return_sorted=False
            )
            counts = np.fromiter(map(len, nearby), np.intp)
            yield (
                first + np.repeat(np.arange(len(nearby)), counts),
                np.fromiter(chain.from_iterable(nearby), np.intp, count=counts.sum()),
            )

    def initial_owners(
        self,
        latitudes: np.ndarray,
        longitudes: np.ndarray,
        radii: np.ndarray,
        rows: np.ndarray,
        columns: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Prove an owner when all possible shores belong to that owner.

        Args:
            latitudes: Component rectangle centre latitudes in degrees.
            longitudes: Matching longitudes in degrees.
            radii: Angular bounds for the rectangles in radians.
            rows: First cell row of each component.
            columns: Matching first cell columns.

        Returns:
            Candidate owners, distance limits in metres, and a mask of
            components with possible competitors.
        """
        centers = unit_sphere(latitudes, longitudes)
        _, nearest = self.tree.query(centers)
        owners = self.samples[nearest, 3].astype(np.uint32)
        limits = self._sample_distances(rows, columns, columns + 1, nearest)
        pending = np.zeros(len(rows), dtype=bool)
        for query, tile in self._neighbors(centers, radii, limits):
            rival = self.mixed[tile] | (self.samples[tile, 3] != owners[query])
            pending[query[rival]] = True
        return owners, limits, pending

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
        """Locate run midpoints on the unit sphere.

        Returns:
            One Cartesian point per run.
        """
        return unit_sphere(
            self.grid.latitude(rows), self.grid.longitude((left + right - 1) * 0.5)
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

    def compare_runs(
        self,
        rows: np.ndarray,
        left: np.ndarray,
        right: np.ndarray,
        positions: np.ndarray,
        limits: np.ndarray,
        best: np.ndarray,
        winners: np.ndarray,
    ) -> None:
        """Update the best measured owner across all competitive run pairs.

        Args:
            rows: Query map rows.
            left: Inclusive first columns.
            right: Exclusive end columns.
            positions: Component position for each query run.
            limits: Previously measured upper bounds per component in metres.
            best: Best exact distances so far in metres, updated in place.
            winners: Corresponding owner IDs, updated in place.
        """
        centers = self._run_centers(rows, left, right)
        radii = (right - left - 1) * (np.deg2rad(self.grid.step) / 2)
        for query, tiles in self._neighbors(centers, radii, limits[positions]):
            for first in range(0, len(tiles), 2048):
                check_cancelled()
                batch = slice(first, first + 2048)
                selected = tiles[batch]
                counts = self.offsets[selected + 1] - self.offsets[selected]
                # Expand each tile to its contiguous slice of reference runs.
                q = np.repeat(query[batch], counts)
                starts = self.offsets[selected] - np.cumsum(counts) + counts
                ref = np.arange(len(q)) + np.repeat(starts, counts)
                component = positions[q]
                keep, distances = measure_run_pairs(
                    self.grid,
                    rows[q],
                    left[q],
                    right[q],
                    self.runs[ref],
                    np.minimum(limits[component], best[component]),
                )
                ids = component[keep]
                owners = self.runs[ref[keep], 3]
                # Clear the old winner only for a strict improvement. Reduce
                # ties across the entire batch, including the previous winner.
                winners[ids[distances < best[ids]]] = np.iinfo(np.uint32).max
                np.minimum.at(best, ids, distances)
                tied = distances == best[ids]
                np.minimum.at(winners, ids[tied], owners[tied])
