"""Measure exact WGS84 distances between land runs and reference shore runs."""

import hashlib
import math
from dataclasses import dataclass
from functools import cached_property

import numpy as np

# SciPy publishes the compiled tree without type information.
from scipy.spatial import cKDTree  # pyright: ignore[reportAttributeAccessIssue]

from worldatlas.geodesy.wgs84 import MIN_RADIUS, unit_sphere
from worldatlas.map_build.core.distances import (
    CHORD_BOUND_ROUNDING,
    DISTANCE_BOUND_ROUNDING_METRES,
    best_reference_run_match,
)
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.tiles import tile_cell_bounds
from worldatlas.map_build.land.reference_index import (
    ReferenceTile,
    ShoreReferenceIndex,
    ShoreTileGeometry,
)

MAX_SMALL_TILE_SIDE_CELLS = 128


@dataclass(frozen=True)
class _SmallShoreTile:
    """Locate and clip a small tile's runs within its verified source array."""

    first_column: int
    end_column: int
    source_runs: np.ndarray
    run_positions: np.ndarray


@dataclass(frozen=True)
class _SmallShoreTileIndex:
    """Keep occupied small tiles in the same order as their search arrays."""

    tiles: list[_SmallShoreTile]
    geometry: ShoreTileGeometry
    center_tree: cKDTree
    max_angular_radius: float


class ExactShoreSearch:
    """Read tile runs and find exact WGS84 distances to reference shores."""

    def __init__(self, grid: Grid, shore_index: ShoreReferenceIndex) -> None:
        """Keep the map layout and tile files for the exact search.

        Args:
            grid: Layout of the full map.
            shore_index: Directory, tile size, and metadata from the shore writer.
        """
        self.grid = grid
        self.shore_index = shore_index
        # Each small tile must fit inside its original tile.
        self.small_tile_side_cells = math.gcd(
            shore_index.tile_side_cells, MAX_SMALL_TILE_SIDE_CELLS
        )
        self.clipped_runs_by_small_tile: dict[int, np.ndarray] = {}

    def _read_tile_runs(
        self, tile: ReferenceTile, bounds: tuple[int, int, int, int]
    ) -> np.ndarray:
        """Read a tile and check that its bytes and runs match its metadata.

        Args:
            tile: Tile address, owner IDs, run count and checksum from the writer.
            bounds: (first column, end column, first row, end row), with exclusive ends.

        Returns:
            Read-only N-by-4 uint32 array of (row, first column, exclusive end
            column, owner entity ID).

        Raises:
            ValueError: The bytes differ from the metadata or a run is invalid.
        """
        first_column, end_column, first_row, end_row = bounds
        path = (
            self.shore_index.directory
            / f"{tile.tile_row:05d}-{tile.tile_column:05d}.bin"
        )
        raw = path.read_bytes()
        if len(raw) != tile.run_count * 16:
            raise ValueError("shore tile run count does not match its file size")
        if hashlib.sha256(raw).hexdigest() != tile.sha256:
            raise ValueError("shore tile checksum mismatch")

        runs = np.frombuffer(raw, dtype="<u4").reshape(-1, 4)
        rows, starts, ends, owner_entity_ids = runs.T
        if np.any(
            (rows < first_row)
            | (rows >= end_row)
            | (starts < first_column)
            | (starts >= ends)
            | (ends > end_column)
        ):
            raise ValueError("shore run outside tile or empty")
        owners_in_file = set(map(int, np.unique(owner_entity_ids)))
        if 0 in owners_in_file or owners_in_file != set(tile.owner_entity_ids):
            raise ValueError("shore tile owner IDs do not match its metadata")
        return runs

    @cached_property
    def _small_tile_index(self) -> _SmallShoreTileIndex:
        """Find occupied small tiles and index their centres.

        Returns:
            Small-tile records, their unit-sphere centre tree and radius bounds.
        """
        tiles = []
        bounds_and_owners = []
        small_tile_side_cells = self.small_tile_side_cells
        for tile in self.shore_index.tile_metadata:
            bounds = tile_cell_bounds(
                self.grid,
                tile.tile_row,
                tile.tile_column,
                self.shore_index.tile_side_cells,
            )
            source_runs = self._read_tile_runs(tile, bounds)
            tile_first_column, tile_end_column, tile_first_row, tile_end_row = bounds
            for first_row in range(tile_first_row, tile_end_row, small_tile_side_cells):
                end_row = min(tile_end_row, first_row + small_tile_side_cells)
                row_run_positions = np.flatnonzero(
                    (source_runs[:, 0] >= first_row) & (source_runs[:, 0] < end_row)
                )
                if not len(row_run_positions):
                    continue
                row_runs = source_runs[row_run_positions]
                for first_column in range(
                    tile_first_column, tile_end_column, small_tile_side_cells
                ):
                    end_column = min(
                        tile_end_column, first_column + small_tile_side_cells
                    )
                    run_positions = row_run_positions[
                        (row_runs[:, 1] < end_column) & (row_runs[:, 2] > first_column)
                    ]
                    if not len(run_positions):
                        continue
                    owner_entity_ids = tuple(
                        map(int, np.unique(source_runs[run_positions, 3]))
                    )
                    # Neighbouring small tiles can share the same source run.
                    # Save positions now and clip to the column bounds on demand.
                    tiles.append(
                        _SmallShoreTile(
                            first_column,
                            end_column,
                            source_runs,
                            run_positions,
                        )
                    )
                    bounds_and_owners.append(
                        (
                            (first_column, end_column, first_row, end_row),
                            owner_entity_ids,
                        )
                    )

        geometry = ShoreTileGeometry.from_cell_bounds(self.grid, bounds_and_owners)
        return _SmallShoreTileIndex(
            tiles,
            geometry,
            cKDTree(geometry.unit_sphere_centers),
            float(geometry.angular_radii.max()),
        )

    @property
    def small_tile_geometry(self) -> ShoreTileGeometry:
        """Share the exact search's small-tile geometry with the bounds check.

        Returns:
            The centres, radii, and entity IDs with shore cells for each tile,
            in the order used by the exact search.
        """
        return self._small_tile_index.geometry

    def _clipped_small_tile_runs(self, tile_position: int) -> np.ndarray:
        """Get a small tile's runs, clipping and caching them on first use.

        Args:
            tile_position: Position in the small-tile index.

        Returns:
            N-by-4 uint32 array of (row, first column, exclusive end
            column, owner entity ID).
        """
        if tile_position not in self.clipped_runs_by_small_tile:
            tile = self._small_tile_index.tiles[tile_position]
            runs = tile.source_runs[tile.run_positions]
            runs[:, 1] = np.maximum(runs[:, 1], tile.first_column)
            runs[:, 2] = np.minimum(runs[:, 2], tile.end_column)
            self.clipped_runs_by_small_tile[tile_position] = runs
        return self.clipped_runs_by_small_tile[tile_position]

    def best_shore_match_for_run(
        self,
        query_row: int,
        first_column: int,
        end_column: int,
        best_match: tuple[float, int],
    ) -> tuple[float, int]:
        """Update the closest known shore match using one component run.

        Args:
            query_row: Map row of the validated component run.
            first_column: Inclusive first column.
            end_column: Exclusive end column.
            best_match: (measured distance in metres, owner entity ID) from the
                samples or an earlier run of this component.

        Returns:
            The best (distance in metres, owner entity ID) after searching this
            run. An exact tie goes to the lower owner ID.

        Raises:
            ValueError: A shore tile or measured distance is invalid.
        """
        center_column = np.asarray((first_column + end_column - 1) / 2)
        query_center = unit_sphere(
            self.grid.latitude(query_row),
            self.grid.longitude(center_column),
        )[0]
        query_angular_radius = (
            (end_column - first_column - 1) * self.grid.step * math.pi / 360
        )
        small_tiles = self._small_tile_index
        search_angle = (
            (best_match[0] + DISTANCE_BOUND_ROUNDING_METRES) / MIN_RADIUS
            + small_tiles.max_angular_radius
            + query_angular_radius
        )
        tile_positions = (
            np.arange(len(small_tiles.tiles), dtype=np.int64)
            if search_angle >= math.pi
            else np.asarray(
                small_tiles.center_tree.query_ball_point(
                    query_center, 2 * math.sin(search_angle / 2) + CHORD_BOUND_ROUNDING
                ),
                dtype=np.int64,
            )
        )
        center_chords = np.linalg.norm(
            small_tiles.geometry.unit_sphere_centers[tile_positions] - query_center,
            axis=1,
        )
        # Try the closest centre first to tighten the distance bound early.
        if len(tile_positions) > 1:
            nearest_position = int(np.argmin(center_chords))
            if nearest_position:
                tile_positions[[0, nearest_position]] = tile_positions[
                    [nearest_position, 0]
                ]
                center_chords[[0, nearest_position]] = center_chords[
                    [nearest_position, 0]
                ]

        for tile_position, center_chord in zip(tile_positions, center_chords):
            tile_search_angle = (
                (best_match[0] + DISTANCE_BOUND_ROUNDING_METRES) / MIN_RADIUS
                + small_tiles.geometry.angular_radii[tile_position]
                + query_angular_radius
            )
            if (
                tile_search_angle < math.pi
                and center_chord
                > 2 * math.sin(tile_search_angle / 2) + CHORD_BOUND_ROUNDING
            ):
                continue
            tile_match = best_reference_run_match(
                query_row,
                first_column,
                end_column,
                self._clipped_small_tile_runs(int(tile_position)),
                self.grid.width,
                north=self.grid.north,
                distance_upper_bound=best_match[0],
            )
            if tile_match is not None and tile_match < best_match:
                best_match = tile_match
        return best_match
