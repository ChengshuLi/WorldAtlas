"""Find physical shores and attach owner IDs for nearest-shore searches."""

import threading
from collections.abc import Collection, Iterator

import numpy as np
from numba import njit

from worldatlas.geodesy.wgs84 import unit_sphere
from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.rle import (
    RowRunGrid,
    RowRunIndex,
    concatenate_uint32_parts,
)
from worldatlas.map_build.division.channels import Channel
from worldatlas.map_build.division.scope import selected
from worldatlas.map_build.water.shore_distance import (
    OwnedShoreCenters,
    ShoreIndexes,
    build_owner_shore_indexes,
)
from worldatlas.map_build.water.shore_index import PhysicalShoreRuns


class OwnedShoreRuns:
    """Store shore runs labelled with the owners of the adjacent land."""

    def __init__(
        self,
        grid: Grid,
        row_index: RowRunIndex,
        starts: np.ndarray,
        ends: np.ndarray,
        owner_entity_ids_by_run: np.ndarray,
    ) -> None:
        """Keep labelled runs and prepare the search order.

        Args:
            grid: Dimensions and coordinates of the source grid.
            row_index: Compact window of rows that contain labelled shores.
            starts: First column of each run.
            ends: Exclusive end column of each run.
            owner_entity_ids_by_run: Child entity ID of each stored run.
        """
        self.grid = grid
        self.row_index = row_index
        self.starts = starts
        self.ends = ends
        self.owner_entity_ids_by_run = owner_entity_ids_by_run
        self.shore_owner_entity_ids = tuple(
            map(int, np.unique(owner_entity_ids_by_run))
        )
        self.channels: dict[int, list[Channel]] = {}
        self._indexes = None
        self._index_lock = threading.Lock()

    @property
    def indexes(self) -> ShoreIndexes:
        """Build or read the complete shore indexes for the participating owners.

        Returns:
            Entity ID mapped to its shore coordinates and complete spatial index.

        Raises:
            ValueError: There are no eligible shores.
        """
        with self._index_lock:
            if self._indexes is None:
                if not self.shore_owner_entity_ids:
                    raise ValueError("no eligible physical shores")
                centers = self.shore_cell_centers()
                self._indexes = build_owner_shore_indexes(
                    centers, self.shore_owner_entity_ids
                )
            return self._indexes

    def shore_cell_centers(self) -> OwnedShoreCenters:
        """Expand the stored shore runs to one center per cell in row order.

        Returns:
            An ``OwnedShoreCenters`` dictionary for N shore cells.
            ``unit_sphere_points`` has shape (N, 3) with one (x, y, z) per cell.
            ``latitudes`` and ``longitudes`` in degrees and ``owner_entity_ids``
            each have shape (N,). The same index refers to the same cell in
            all four arrays.
        """
        cells_per_run = self.ends - self.starts
        cell_offsets = np.empty(len(cells_per_run) + 1, dtype=np.intp)
        cell_offsets[0] = 0
        np.cumsum(cells_per_run, out=cell_offsets[1:])

        # Convert run offsets into cell offsets so each row gets one latitude
        # per shore cell. Empty rows have equal offsets and add no cells.
        rows = np.arange(self.row_index.first_row, self.row_index.end_row)
        cells_per_row = np.diff(cell_offsets[self.row_index.offsets])
        latitudes = np.repeat(self.grid.latitude(rows), cells_per_row)

        # A run starting at column 9 and output index 2 needs a shift of 7.
        # Adding that shift to indices 2, 3, 4 gives columns 9, 10, 11.
        columns = np.repeat(self.starts - cell_offsets[:-1], cells_per_run)
        columns += np.arange(len(columns))
        longitudes = np.asarray(self.grid.longitude(columns))
        del columns, cell_offsets
        return {
            "unit_sphere_points": unit_sphere(latitudes, longitudes),
            "latitudes": latitudes,
            "longitudes": longitudes,
            "owner_entity_ids": np.repeat(self.owner_entity_ids_by_run, cells_per_run),
        }

    def iter_shore_runs_by_row(self) -> Iterator[tuple[int, np.ndarray]]:
        """Read labelled runs in row order without expanding the cells.

        Yields:
            (row, records), where records is an N-by-3 array of
            (start_column, end_column, owner_entity_id).
        """
        for y in range(self.row_index.first_row, self.row_index.end_row):
            runs = self.row_index.run_slice(y)
            if runs.start != runs.stop:
                yield (
                    y,
                    np.column_stack(
                        (
                            self.starts[runs],
                            self.ends[runs],
                            self.owner_entity_ids_by_run[runs],
                        )
                    ),
                )


@njit(cache=True, boundscheck=True)
def _label_shore_spans(
    shore_starts: np.ndarray,
    shore_ends: np.ndarray,
    owner_run_ends: np.ndarray,
    owner_entity_ids: np.ndarray,
    excluded_owner_ids: np.ndarray,
) -> np.ndarray:
    """Split the shore spans at owner changes and keep the allowed owners.

    Args:
        shore_starts: Inclusive starts of the row's shore spans, in order.
        shore_ends: Matching exclusive end columns.
        owner_run_ends: Exclusive ends of the runs covering the ownership row.
        owner_entity_ids: Entity ID for each ownership run. Zero is unassigned.
        excluded_owner_ids: Sorted IDs of owners whose shore spans are skipped.

    Returns:
        An (N, 3) uint32 array of (start column, exclusive end, owner ID) rows.
        For example, shore [2, 6) crossing an owner change at 4 yields two spans.
    """
    # Each ownership boundary can add at most one piece to the shore spans.
    labelled = np.empty((len(shore_starts) + len(owner_run_ends), 3), dtype=np.uint32)
    owner_run = count = 0
    for shore_start, shore_end in zip(shore_starts, shore_ends):
        first_column = shore_start
        while first_column < shore_end:
            while owner_run_ends[owner_run] <= first_column:
                owner_run += 1
            end_column = min(shore_end, owner_run_ends[owner_run])
            owner_id = owner_entity_ids[owner_run]
            excluded_index = np.searchsorted(excluded_owner_ids, owner_id)
            if owner_id and (
                excluded_index == len(excluded_owner_ids)
                or excluded_owner_ids[excluded_index] != owner_id
            ):
                labelled[count, 0] = first_column
                labelled[count, 1] = end_column
                labelled[count, 2] = owner_id
                count += 1
            first_column = end_column
    # Keep only the used records while the next rows are scanned.
    return labelled[:count].copy()


@njit(cache=True, boundscheck=True)
def _channel_banks(
    row: np.ndarray, north: np.ndarray, south: np.ndarray, width: int
) -> np.ndarray:
    """Find adjacent land centres separated by a channel with no water centre.

    Args:
        row: Sorted (start, exclusive end, dry component ID) runs.
        north: The preceding row in the same format.
        south: The following row in the same format.
        width: Column count, including both sides of the longitude seam.

    Returns:
        Unmerged (start, exclusive end) spans in the current row. A gap
        in the parent or a change of owner alone never creates a bank.
    """
    # Each horizontal contact adds one span except at the seam. Each
    # overlap with a neighbouring row consumes at least one input run.
    banks = np.empty((3 * len(row) + len(north) + len(south) + 1, 2), np.uint32)
    count = 0
    for i in range(1, len(row)):
        x = int(row[i, 0])
        if row[i - 1, 1] == x and row[i - 1, 2] != row[i, 2]:
            banks[count] = x - 1, x + 1
            count += 1
    if len(row) and row[0, 0] == 0 and row[-1, 1] == width and row[0, 2] != row[-1, 2]:
        banks[count] = 0, 1
        banks[count + 1] = width - 1, width
        count += 2
    for neighbour in (north, south):
        j = 0
        for start, end, component in row:
            while j < len(neighbour) and neighbour[j, 0] < end:
                left, right, other = neighbour[j]
                if right > start and component != other:
                    banks[count] = max(start, left), min(end, right)
                    count += 1
                if right > end:
                    break
                j += 1
    return banks[:count]


def _land_shores(
    components: ComponentGrid, row: int, starts: np.ndarray, ends: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Combine water-facing shores with banks of narrower channels.

    Returns:
        Sorted, disjoint start columns and exclusive ends for this row.
    """
    banks = _channel_banks(
        components.row(row),
        components.row(max(row - 1, 0)),
        components.row(min(row + 1, components.grid.height - 1)),
        components.grid.width,
    )
    if not len(banks):
        return starts, ends
    starts = np.concatenate((starts, banks[:, 0]))
    ends = np.concatenate((ends, banks[:, 1]))
    order = starts.argsort()
    starts = starts[order]
    ends = np.maximum.accumulate(ends[order])
    gaps = starts[1:] > ends[:-1]
    return starts[np.r_[True, gaps]], ends[np.r_[gaps, True]]


@njit(cache=True, boundscheck=True)
def _reference_spans(
    shores: np.ndarray, components: np.ndarray, included: np.ndarray
) -> np.ndarray:
    """Split owned shores at component boundaries, even within a single owner.

    A narrow channel can separate neighboring land centres without occupying
    a cell. Only the selected bank may supply a distance reference.

    Args:
        shores: Sorted (start, end, owner) runs on one row.
        components: Sorted (start, end, physical component) runs on that row.
        included: One Boolean per component run.

    Returns:
        The portions of the shore that lie on selected components.

    Raises:
        ValueError: A shore cell has no physical land component.
    """
    output = np.empty((len(shores) + len(components), 3), dtype=np.uint32)
    index = count = 0
    for start, end, owner in shores:
        while start < end:
            while index < len(components) and components[index, 1] <= start:
                index += 1
            if index == len(components) or components[index, 0] > start:
                raise ValueError("owned shore is outside parent land components")
            stop = min(end, components[index, 1])
            if included[index]:
                output[count, 0] = start
                output[count, 1] = stop
                output[count, 2] = owner
                count += 1
            start = stop
    return output[:count].copy()


class ShoreGeometry:
    """Keep one copy of the physical shores for all divisions of this grid."""

    def __init__(
        self,
        physical: RowRunGrid,
        *,
        rows_per_batch: int = 256,
    ) -> None:
        """Find land cells touching water along a grid edge.

        Args:
            physical: Physical row offsets and run data.
            rows_per_batch: Number of rows to process at a time.
        """
        self.grid = physical.grid
        self.physical_shore_runs = PhysicalShoreRuns(
            physical, rows_per_batch=rows_per_batch
        )

    def label_by_land_owner(
        self,
        ownership: RowRunGrid,
        *,
        excluded_owner_entity_ids: Collection[int] = (),
        reference_components: tuple[ComponentGrid, Collection[int]] | None = None,
    ) -> OwnedShoreRuns:
        """Split shore runs where land ownership changes and keep selected runs.

        Args:
            ownership: Current ownership grid, with adjacent runs of the same
                owner already merged.
            excluded_owner_entity_ids: IDs whose shores to omit. Water rules
                pass the land-only children.
            reference_components: Pair of the parent land component grid and
                the IDs of the components whose shores to keep.

        Returns:
            An ``OwnedShoreRuns`` with one owner ID per retained run.

        Raises:
            ValueError: An owned shore falls outside the supplied land component grid.
        """
        offsets = [0]
        starts, ends, owner_entity_id_parts = [], [], []
        excluded_owner_ids = np.asarray(
            sorted(excluded_owner_entity_ids), dtype=np.uint32
        )
        component_filter = None
        if reference_components is not None:
            component_grid, component_ids = reference_components
            component_filter = (
                component_grid,
                np.asarray(sorted(component_ids), dtype=np.uint32),
            )

        for row in ownership.stored_rows:
            shore_runs = self.physical_shore_runs.row_index.run_slice(row)
            shore_starts = self.physical_shore_runs.start_columns[shore_runs]
            shore_ends = self.physical_shore_runs.end_columns[shore_runs]
            if component_filter is not None:
                shore_starts, shore_ends = _land_shores(
                    component_filter[0], row, shore_starts, shore_ends
                )
            if not len(shore_starts):
                offsets.append(offsets[-1])
                continue
            owner_run_ends, row_owner_entity_ids = ownership.row(row)
            labelled_runs = _label_shore_spans(
                shore_starts,
                shore_ends,
                owner_run_ends,
                row_owner_entity_ids,
                excluded_owner_ids,
            )
            if component_filter is not None and len(labelled_runs):
                component_grid, selected_component_ids = component_filter
                component_runs = component_grid.row(row)
                labelled_runs = _reference_spans(
                    labelled_runs,
                    component_runs,
                    selected(component_runs[:, 2], selected_component_ids),
                )
            starts.append(labelled_runs[:, 0])
            ends.append(labelled_runs[:, 1])
            owner_entity_id_parts.append(labelled_runs[:, 2])
            offsets.append(offsets[-1] + len(starts[-1]))

        return OwnedShoreRuns(
            self.grid,
            RowRunIndex(
                ownership.row_index.first_row, np.asarray(offsets, dtype=np.uint64)
            ).trimmed(),
            concatenate_uint32_parts(starts),
            concatenate_uint32_parts(ends),
            concatenate_uint32_parts(owner_entity_id_parts),
        )
