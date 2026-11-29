"""Group grid runs without expanding them into individual cells."""

from array import array

import numpy as np
from numba import njit
from numba.extending import register_jitable

type RunIdArray = array[int] | np.ndarray


@register_jitable
def find_run_root(parents: RunIdArray, run_id: int) -> int:
    """Find the run ID that represents this connected set.

    If run 5 points to 3 and 3 points to 1, redirect 5 to 1. Future lookups
    can skip 3. When a run points to itself, its ID is the root of the set.

    Args:
        parents: Array of links between run IDs, updated in place.
        run_id: Run to look up.

    Returns:
        The ID at the end of the parent chain. A root is its own parent.
    """
    while parents[run_id] != run_id:
        parents[run_id] = parents[parents[run_id]]
        run_id = int(parents[run_id])
    return run_id


@register_jitable
def join_run_sets(
    parents: RunIdArray, sizes: RunIdArray, first_run: int, second_run: int
) -> None:
    """Join two runs' sets, keeping the larger set's root.

    Args:
        parents: Mutable array mapping run IDs to parent run IDs.
        sizes: Mutable array holding the run count of each root.
        first_run: Run whose root wins when the sets have the same size.
        second_run: Run to join to the first run.
    """
    first_root = find_run_root(parents, first_run)
    second_root = find_run_root(parents, second_run)
    if first_root == second_root:
        return
    if sizes[first_root] < sizes[second_root]:
        first_root, second_root = second_root, first_root
    parents[second_root] = first_root
    sizes[first_root] += sizes[second_root]


@njit(cache=True, boundscheck=True)
def connect_component_rows(
    spans: np.ndarray,
    row_offsets: np.ndarray,
    component_sizes: np.ndarray,
    width: int,
    first_row: int,
    end_row: int,
) -> None:
    """Join runs that share an edge, recording their parent IDs in place.

    Args:
        spans: (N, 3) uint32 array of (start column, exclusive end column,
            parent run ID). The third column changes in place as runs join.
        row_offsets: Run offsets for the supplied rows, plus the final offset.
        component_sizes: Run counts for the current roots, updated when joined.
        width: Full row width in cells.
        first_row: First row in this batch, relative to the supplied rows.
        end_row: Exclusive end row in this batch.
    """
    parents = spans[:, 2]
    for row in range(first_row, end_row):
        first_run, end_run = int(row_offsets[row]), int(row_offsets[row + 1])
        # Overlapping columns in consecutive rows share a north/south edge.
        above_run = int(row_offsets[max(0, row - 1)])
        current_run = first_run
        while above_run < first_run and current_run < end_run:
            above_end = spans[above_run, 1]
            current_end = spans[current_run, 1]
            if spans[above_run, 0] < current_end and spans[current_run, 0] < above_end:
                join_run_sets(parents, component_sizes, above_run, current_run)
            # Move past the shorter remaining stretch. The other run may
            # still overlap the next run in this row.
            if above_end < current_end:
                above_run += 1
            else:
                current_run += 1
        # The first and last cells of a row can also share an edge.
        if (
            first_run < end_run
            and spans[first_run, 0] == 0
            and spans[end_run - 1, 1] == width
        ):
            join_run_sets(parents, component_sizes, first_run, end_run - 1)


@njit(cache=True, boundscheck=True)
def resolve_component_ids(parents: np.ndarray, first_run: int, end_run: int) -> None:
    """Replace each run's parent ID with its final component ID.

    Args:
        parents: Mutable array of parent IDs after connecting all rows.
        first_run: First run ID to resolve.
        end_run: Exclusive end run ID.
    """
    for run_id in range(first_run, end_run):
        parents[run_id] = find_run_root(parents, run_id)


@njit(cache=True, boundscheck=True)
def _connect_partition_row(
    previous_runs: np.ndarray,
    current_runs: np.ndarray,
    horizontal_cuts: np.ndarray,
    vertical_cuts: np.ndarray,
    width: int,
    seam_is_open: bool,
    parents: RunIdArray,
    sizes: RunIdArray,
) -> None:
    """Join adjacent partition runs wherever the cut leaves a connection open.

    If two rows both cover columns 3 and 4, either column can join their
    runs. Blocking the edge at column 3 alone still leaves column 4 open.

    Args:
        previous_runs: Above row as (start, end, run ID) records.
        current_runs: Current row in the same format. End columns are exclusive.
        horizontal_cuts: Sorted left columns of blocked edges in the current row.
        vertical_cuts: Sorted columns with a blocked edge to the row above.
        width: Number of columns in a complete row.
        seam_is_open: Whether the cut leaves the longitude seam open on this row.
        parents: Parent run IDs, updated in place.
        sizes: Number of runs in each set, updated in place.
    """
    # Within this row, only runs that meet with no gap can join.
    for run in range(1, len(current_runs)):
        first_column = current_runs[run, 0]
        if current_runs[run - 1, 1] == first_column:
            cut = first_column - 1
            cut_index = np.searchsorted(horizontal_cuts, cut)
            if cut_index == len(horizontal_cuts) or horizontal_cuts[cut_index] != cut:
                join_run_sets(
                    parents,
                    sizes,
                    int(current_runs[run - 1, 2]),
                    int(current_runs[run, 2]),
                )

    previous_run = current_run = 0
    while previous_run < len(previous_runs) and current_run < len(current_runs):
        previous_start, previous_end, previous_id = previous_runs[previous_run]
        current_start, current_end, current_id = current_runs[current_run]
        overlap_start = max(previous_start, current_start)
        overlap_end = min(previous_end, current_end)
        if overlap_start < overlap_end:
            # Each overlapping column gives one possible route to the row above.
            first_cut = np.searchsorted(vertical_cuts, overlap_start)
            end_cut = np.searchsorted(vertical_cuts, overlap_end)
            if overlap_end - overlap_start > end_cut - first_cut:
                join_run_sets(parents, sizes, int(previous_id), int(current_id))
        if previous_end <= current_end:
            previous_run += 1
        if current_end <= previous_end:
            current_run += 1
    if (
        seam_is_open
        and len(current_runs)
        and current_runs[0, 0] == 0
        and current_runs[-1, 1] == width
    ):
        join_run_sets(parents, sizes, int(current_runs[0, 2]), int(current_runs[-1, 2]))


class RunComponents:
    """Group connected runs by a common root ID."""

    def __init__(self) -> None:
        """Start without any runs to connect."""
        self._parents = array("I")
        self._sizes = array("I")

    def __len__(self) -> int:
        """Count the runs tracked by this instance.

        Returns:
            Number of runs added, including runs joined into the same set.
        """
        return len(self._parents)

    def add_runs(self, count: int) -> np.ndarray:
        """Add each run as its own connected set.

        Args:
            count: Number of runs to add.

        Returns:
            Contiguous uint32 IDs in the order they were allocated.
        """
        first_run = len(self._parents)
        end_run = first_run + count
        # Reaching this limit requires materializing over four billion nodes.
        if end_run > 0xFFFFFFFF:  # pragma: no cover
            raise ValueError("too many connected runs for uint32 IDs")
        run_ids = np.arange(first_run, end_run, dtype=np.uint32)
        self._parents.frombytes(run_ids.tobytes())
        self._sizes.extend(array("I", [1]) * count)
        return run_ids

    def connect_partition_row(
        self,
        previous_runs: np.ndarray,
        current_runs: np.ndarray,
        horizontal_cuts: np.ndarray,
        vertical_cuts: np.ndarray,
        width: int,
        seam_is_open: bool,
    ) -> None:
        """Connect the already allocated runs in a partition row.

        Args:
            previous_runs: Above row as (start, exclusive end, run ID) records.
            current_runs: Current row in the same format.
            horizontal_cuts: Sorted columns with a blocked move to the right.
            vertical_cuts: Sorted columns with a blocked move to the row above.
            width: Number of columns in a complete row.
            seam_is_open: Whether the first and last columns may connect.
        """
        _connect_partition_row(
            previous_runs,
            current_runs,
            horizontal_cuts,
            vertical_cuts,
            width,
            seam_is_open,
            self._parents,
            self._sizes,
        )

    def root_ids(self) -> np.ndarray:
        """Resolve all runs to their current roots.

        Returns:
            Independent uint32 array with one root ID per run.
        """
        roots = np.asarray(self._parents).copy()
        resolve_component_ids(roots, 0, len(roots))
        return roots

    def find(self, run_id: int) -> int:
        """Find the root of a run's connected set.

        Args:
            run_id: Run ID.

        Returns:
            Current root ID. Shorten the parent chain along the way.
        """
        return find_run_root(self._parents, run_id)

    def union(self, first_run: int, second_run: int) -> None:
        """Join the connected sets of two runs if they are distinct.

        Args:
            first_run: ID of the first run.
            second_run: ID of the second run.
        """
        join_run_sets(self._parents, self._sizes, first_run, second_run)
