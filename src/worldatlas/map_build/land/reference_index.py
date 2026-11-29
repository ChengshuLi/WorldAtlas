"""Write reference shore runs and prepare tile geometry for distance searches."""

import hashlib
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, Self

import numpy as np

from worldatlas.geodesy.wgs84 import unit_sphere
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.tiles import (
    split_runs_into_tile_columns,
    tile_center_and_angular_radius,
)


class ReferenceTile(NamedTuple):
    """Locate one tile file and describe the shore runs stored in it."""

    tile_row: int
    tile_column: int
    owner_entity_ids: list[int]
    run_count: int
    sha256: str


class ShoreTileGeometry(NamedTuple):
    """Keep occupied tiles' centres, radii, and owners in the same order."""

    unit_sphere_centers: np.ndarray
    angular_radii: np.ndarray
    owner_entity_ids_by_tile: tuple[Collection[int], ...]

    @classmethod
    def from_cell_bounds(
        cls,
        grid: Grid,
        bounds_and_owners: Iterable[tuple[tuple[int, int, int, int], Collection[int]]],
    ) -> Self:
        """Convert occupied tiles' cell bounds into geometry for distance searches.

        Args:
            grid: Layout of the full map.
            bounds_and_owners: Pairs of (first column, end column, first row,
                end row) and the IDs of all owners with shore cells in the
                tile. End columns and rows are exclusive.

        Returns:
            An N-by-3 array of centres on the unit sphere, N radii in radians,
            and N collections of owner IDs, all in the order of the input tiles.
        """
        centers_and_radii = []
        owner_entity_ids_by_tile = []
        for bounds, owner_entity_ids in bounds_and_owners:
            centers_and_radii.append(tile_center_and_angular_radius(grid, bounds))
            owner_entity_ids_by_tile.append(owner_entity_ids)
        geometry = np.asarray(centers_and_radii).reshape(-1, 3)
        return cls(
            unit_sphere(geometry[:, 0], geometry[:, 1]),
            geometry[:, 2].copy(),
            tuple(owner_entity_ids_by_tile),
        )


@dataclass(frozen=True)
class ShoreReferenceIndex:
    """Keep the tile lookup and sampled shore cells for one distance search."""

    directory: Path
    tile_side_cells: int
    tile_metadata: list[ReferenceTile]
    sampled_shore_cells: np.ndarray


def build_reference_index(
    rows: Iterable[tuple[int, np.ndarray]],
    directory: Path | str,
    *,
    tile_side_cells: int = 1024,
    max_samples_per_owner_per_tile: int = 32,
) -> ShoreReferenceIndex:
    """Store reference shore runs in tiles for distance lookups.

    Each occupied tile gets one binary file. A run is stored as four
    little-endian uint32 values in order (map row, start column, exclusive
    end column, owner entity ID).

    Args:
        rows: (row, runs) pairs in strictly increasing map row order. Each row
            has a nonempty N-by-3 integer array of (start column, exclusive end
            column, owner entity ID). Runs are sorted, disjoint, and within the
            grid. Owner IDs are positive and fit in uint32.
        directory: New directory for the temporary tile files.
        tile_side_cells: Number of cells along each side of a tile.
        max_samples_per_owner_per_tile: Maximum number of sampled shore cells
            for each owner entity within each tile.

    Returns:
        Tile file metadata and an N-by-3 uint32 array of sampled shore cells
        in (map row, map column, owner entity ID) order.

    Raises:
        ValueError: A size is nonpositive or there are no owned shore runs.
    """
    if tile_side_cells <= 0 or max_samples_per_owner_per_tile <= 0:
        raise ValueError("reference index needs positive tile and sample sizes")
    directory = Path(directory)
    directory.mkdir()
    tile_metadata: list[ReferenceTile] = []
    sampled_shore_cells, buffered_runs = [], []
    # Tile rows start at zero. -1 means the scan has yet to reach the first tile.
    current_tile_row = -1

    def write_buffered_tile_row() -> None:
        """Write one file per occupied tile and collect its sample cells."""
        if not buffered_runs:
            return
        runs = np.concatenate(buffered_runs)
        tile_columns = runs[:, 1] // tile_side_cells
        # Group by tile column while keeping the map row order inside each tile.
        tile_order = np.argsort(tile_columns, kind="stable")
        runs, tile_columns = runs[tile_order], tile_columns[tile_order]
        tile_starts = np.r_[
            0, np.flatnonzero(tile_columns[1:] != tile_columns[:-1]) + 1
        ]
        for first, end in zip(tile_starts, np.r_[tile_starts[1:], len(runs)]):
            tile_column = int(tile_columns[first])
            records = runs[first:end].astype("<u4", copy=False)
            data = records.tobytes()
            tile_path = directory / f"{current_tile_row:05d}-{tile_column:05d}.bin"
            tile_path.write_bytes(data)
            owner_entity_ids = list(map(int, np.unique(records[:, 3])))
            tile_metadata.append(
                ReferenceTile(
                    current_tile_row,
                    tile_column,
                    owner_entity_ids,
                    len(records),
                    hashlib.sha256(data).hexdigest(),
                )
            )
            for owner_entity_id in owner_entity_ids:
                owner_run_indices = np.flatnonzero(records[:, 3] == owner_entity_id)
                sample_positions = np.linspace(
                    0,
                    len(owner_run_indices) - 1,
                    min(max_samples_per_owner_per_tile, len(owner_run_indices)),
                    dtype=int,
                )
                for map_row, start_column, end_column, _ in records[
                    owner_run_indices[sample_positions]
                ]:
                    sample_column = (int(start_column) + int(end_column) - 1) // 2
                    sampled_shore_cells.append(
                        (int(map_row), sample_column, owner_entity_id)
                    )
        buffered_runs.clear()

    for map_row, shore_runs in rows:
        tile_row = map_row // tile_side_cells
        if tile_row != current_tile_row:
            write_buffered_tile_row()
            current_tile_row = tile_row
        starts, ends, owner_entity_ids = shore_runs.T
        pieces = split_runs_into_tile_columns(starts, ends, tile_side_cells)
        buffered_runs.append(
            np.column_stack(
                (
                    np.full(len(pieces.source_run_indices), map_row),
                    pieces.starts,
                    pieces.ends,
                    owner_entity_ids[pieces.source_run_indices],
                )
            )
        )
    write_buffered_tile_row()
    if not tile_metadata:
        raise ValueError("reference index has no owned shore runs")
    return ShoreReferenceIndex(
        directory=directory,
        tile_side_cells=tile_side_cells,
        tile_metadata=tile_metadata,
        sampled_shore_cells=np.asarray(sampled_shore_cells, dtype=np.uint32),
    )
