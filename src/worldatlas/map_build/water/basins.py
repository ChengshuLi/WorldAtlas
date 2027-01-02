"""Find land owners whose shores touch a basin's water."""

from __future__ import annotations

from collections.abc import Iterable, MutableMapping
from typing import TYPE_CHECKING

import numpy as np
from numba import njit
from numba.core.types import int64, uint64
from numba.typed.typeddict import Dict as NumbaDict
from typing_extensions import TypedDict

from worldatlas.map_build.core.rle import edge_contacts, row_intervals

if TYPE_CHECKING:
    from worldatlas.map_build.division.shores import OwnedShoreRuns


class BasinShoreCounts(TypedDict):
    """Store the total basin water cells and shore edge counts by land owner."""

    water_cell_count: int
    shore_edge_counts_by_entity_id: dict[int, int]


@njit(cache=True, boundscheck=True)
def _count_shore_edges(
    water: np.ndarray,
    width: int,
    first_row: int,
    offsets: np.ndarray,
    starts: np.ndarray,
    ends: np.ndarray,
    owners: np.ndarray,
    counts: MutableMapping[int, np.uint64],
) -> int:
    """Accumulate edge lengths in cells where water runs touch labelled shores.

    Args:
        water: (row, start column, exclusive end) for each basin water run.
        width: Map width in cells.
        first_row: Global row at the start of the compact shore index.
        offsets: First shore run per row, with one final stop offset.
        starts: Inclusive start column of each shore run.
        ends: Exclusive end column of each shore run.
        owners: Entity ID for each shore run.
        counts: Edge counts per land owner, updated in place.

    Returns:
        Total number of physical water cells in the basin.
    """
    total = 0
    for row, first, stop in water:
        total += stop - first
        for run, left, right in edge_contacts(
            row, first, stop, width, first_row, offsets, starts, ends
        ):
            owner = int(owners[run])
            counts[owner] = counts.get(owner, np.uint64(0)) + np.uint64(right - left)
    return total


def count_basin_water_cells_and_shore_edges(
    basin_water_rows: Iterable[tuple[int, np.ndarray]],
    shores: OwnedShoreRuns,
) -> BasinShoreCounts:
    """Count basin water cells and shared edges with eligible shore owners.

    Args:
        basin_water_rows: Rows of disjoint (start, exclusive end, 1) spans
            inside the basin, including water with an owner.
        shores: Land runs bordering physical water, labelled by eligible owner.

    Returns:
        The physical water count and shared edge counts by owner.
    """
    water = row_intervals(basin_water_rows)
    counts = NumbaDict.empty(int64, uint64)
    total = _count_shore_edges(
        water,
        shores.grid.width,
        shores.row_index.first_row,
        shores.row_index.offsets,
        shores.starts,
        shores.ends,
        shores.owner_entity_ids_by_run,
        counts,
    )
    return {
        "water_cell_count": int(total),
        "shore_edge_counts_by_entity_id": {
            owner_id: int(count) for owner_id, count in counts.items()
        },
    }
