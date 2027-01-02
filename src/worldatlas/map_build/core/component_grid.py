"""Read saved components and answer geographic queries about them."""

from __future__ import annotations

import threading
from contextlib import ExitStack
from pathlib import Path
from types import TracebackType
from typing import Self

import numpy as np
from numpy.typing import ArrayLike
from shapely.geometry.base import BaseGeometry

from worldatlas.map_build.core.geometry import PolygonRasterizer
from worldatlas.map_build.core.grid import Grid, column_windows
from worldatlas.map_build.core.rle import open_mapped_array, open_row_index
from worldatlas.map_build.execution.control import check_cancelled


def match_component_runs(
    run_component_ids: np.ndarray, component_ids: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Find the runs that belong to the selected components.

    Args:
        run_component_ids: One component ID per run in the batch.
        component_ids: Selected IDs in ascending order.

    Returns:
        Two integer arrays in run order. The first indexes the matching
        runs within the batch. The second indexes their IDs in component_ids.
    """
    if not len(component_ids):
        empty = np.empty(0, dtype=np.int64)
        return empty, empty
    positions = component_ids.searchsorted(run_component_ids)
    # IDs above the last selection can safely compare against it and fail.
    np.minimum(positions, len(component_ids) - 1, out=positions)
    matches = np.flatnonzero(component_ids[positions] == run_component_ids)
    return matches, positions[matches]


class ComponentGrid:
    """Read connected components as horizontal runs.

    A run stores (first_column, exclusive_end_column, component_id).
    Component IDs are local to this build. The row index can omit empty rows
    above and below the components. Queries still use global row numbers.
    """

    def __init__(
        self,
        component_directory: Path | str,
        grid: Grid,
    ) -> None:
        """Open the component files and check that their layouts agree.

        Args:
            component_directory: Directory with component runs and row offsets.
            grid: Expected dimensions and coordinates.

        Raises:
            ValueError: The files have incomplete runs or invalid row offsets.
        """
        self.grid = grid
        self.directory = Path(component_directory)
        self._counts: dict[int, int] | None = None
        self._counts_lock = threading.Lock()
        self.resources = ExitStack()
        try:
            self.row_index = self.resources.enter_context(
                open_row_index(self.directory, grid.height)
            )
            offsets = self.row_index.offsets
            self.runs = self.resources.enter_context(
                open_mapped_array(self.directory / "runs.u32le", "<u4")
            )
            if (
                len(self.runs) % 3
                or offsets[0] != 0
                or int(offsets[-1]) != len(self.runs) // 3
                or np.any(offsets[1:] < offsets[:-1])
            ):
                raise ValueError("invalid component stream offsets")
            self.runs = self.runs.reshape(-1, 3)
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> Self:
        """Use the open component grid inside a context.

        Returns:
            This component grid.
        """
        return self

    def __exit__(
        self, *exception: type[BaseException] | BaseException | TracebackType | None
    ) -> None:
        """Close the component grid when the context exits.

        Args:
            exception: Exception details supplied by the context manager, if any.
        """
        self.close()

    def close(self) -> None:
        """Close all files mapped by this grid."""
        self.resources.close()

    def row(self, row_index: int) -> np.ndarray:
        """Read one row's component runs.

        Args:
            row_index: Zero-based row index.

        Returns:
            N-by-3 uint32 array of (first_column, exclusive_end_column, component_id).

        Raises:
            ValueError: The row is outside the grid.
        """
        if type(row_index) is not int or not 0 <= row_index < self.grid.height:
            raise ValueError("component row outside grid")
        return np.asarray(self.runs[self.row_index.run_slice(row_index)])

    @property
    def cell_counts_by_component(self) -> dict[int, int]:
        """Count all cells in each component once and cache the counts.

        Returns:
            Component IDs mapped to total cell counts.
        """
        with self._counts_lock:
            if self._counts is None:
                self._counts = self._count_cells()
            return self._counts

    def _count_cells(self) -> dict[int, int]:
        """Sum the lengths of the runs in each component.

        Returns:
            Component IDs mapped to total cell counts.
        """
        component_ids, count_indices = np.unique(self.runs[:, 2], return_inverse=True)
        cell_counts = np.zeros(len(component_ids), dtype=np.uint64)
        run_lengths = self.runs[:, 1].astype(np.uint64) - self.runs[:, 0]
        np.add.at(cell_counts, count_indices, run_lengths)
        return {
            int(component_id): int(cell_count)
            for component_id, cell_count in zip(component_ids, cell_counts)
        }

    def row_bounds(self, component_ids: ArrayLike) -> tuple[int, int]:
        """Find the full north-south extent of selected components.

        Args:
            component_ids: IDs of the components to include.

        Returns:
            (first_row, end_row), where the end is exclusive. An empty
            selection gives (0, 0).
        """
        positions = np.flatnonzero(np.isin(self.runs[:, 2], component_ids))
        if not len(positions):
            return 0, 0
        first, last = self.row_index.rows_for_runs(positions[[0, -1]])
        return int(first), int(last) + 1

    def component_id_at_point(self, longitude: float, latitude: float) -> int | None:
        """Find the component containing a geographic point.

        Args:
            longitude: Longitude in WGS84 degrees.
            latitude: Latitude in WGS84 degrees.

        Returns:
            Component ID, or None outside this grid or physical class.
        """
        cell = self.grid.cell_at(longitude, latitude)
        return self.component_id_at_cell(*cell) if cell is not None else None

    def component_id_at_cell(self, column: int, row_index: int) -> int | None:
        """Find the component ID at a map cell.

        Args:
            column: Zero-based column on the full grid.
            row_index: Zero-based row on the full grid.

        Returns:
            Component ID, or None when no component covers the cell.

        Raises:
            ValueError: The row is outside the grid.
        """
        runs = self.row(row_index)
        run_index = int(np.searchsorted(runs[:, 1], column, side="right"))
        if run_index == len(runs) or column < int(runs[run_index, 0]):
            return None
        return int(runs[run_index, 2])

    def cell_counts_in_polygon(self, polygon: BaseGeometry) -> dict[int, int]:
        """Count how many cells the polygon covers in each component.

        Args:
            polygon: Validated WGS84 polygon or multipolygon.

        Returns:
            Component IDs mapped to their counts of covered cells. Cells in
            polygon holes are excluded. A polygon crossing ±180° can cover
            cells on both sides of the map.
        """
        rasterizer = PolygonRasterizer(polygon, self.grid)
        first_column, end_column, first_row, end_row = rasterizer.bounds
        first_component_row = max(first_row, self.row_index.first_row)
        end_component_row = min(end_row, self.row_index.end_row)
        if first_component_row >= end_component_row:
            return {}

        rows_per_batch = 64
        # Keep the original batch boundaries. Moving a GDAL window can change
        # which cell centres exactly on a polygon edge are covered.
        skipped_batches = (first_component_row - first_row) // rows_per_batch
        first_batch = first_row + skipped_batches * rows_per_batch
        cell_counts: dict[int, int] = {}
        column_ranges = column_windows(first_column, end_column, self.grid.width)
        for batch_first_row in range(first_batch, end_component_row, rows_per_batch):
            check_cancelled()
            batch_end_row = min(batch_first_row + rows_per_batch, end_row)
            _, polygon_mask = rasterizer.rasterize(
                (first_column, end_column, batch_first_row, batch_end_row)
            )
            for row_index in range(
                max(batch_first_row, first_component_row),
                min(batch_end_row, end_component_row),
            ):
                component_runs = self.row(row_index)
                mask_row = polygon_mask[row_index - batch_first_row]
                for window_start, window_end in column_ranges:
                    overlapping_runs = component_runs[
                        (component_runs[:, 0] < window_end)
                        & (component_runs[:, 1] > window_start)
                    ]
                    # The second range can start at column 0 after longitude wraps.
                    mask_offset = (window_start - first_column) % self.grid.width
                    for run_start, run_end, component_id in overlapping_runs:
                        mask_start = (
                            mask_offset
                            + max(int(run_start), window_start)
                            - window_start
                        )
                        mask_end = (
                            mask_offset + min(int(run_end), window_end) - window_start
                        )
                        covered_cells = int(
                            np.count_nonzero(mask_row[mask_start:mask_end])
                        )
                        if covered_cells:
                            component_id = int(component_id)
                            cell_counts[component_id] = (
                                cell_counts.get(component_id, 0) + covered_cells
                            )
        return cell_counts
