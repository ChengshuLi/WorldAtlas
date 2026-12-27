"""Assign selected water cells by testing their nearest shore in rectangles.

Prove when one owner is nearest throughout a rectangle. For cells where that
test leaves the owner unresolved, search at each cell centre.
"""

from dataclasses import dataclass
from typing import NamedTuple

import numpy as np
from numba import njit

from worldatlas.geodesy.wgs84 import MAX_RADIUS, earth_centered_points
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.water import shore_distance
from worldatlas.map_build.water.shore_distance import ShoreIndexes


class _RectangleBatch(NamedTuple):
    """Hold four matching arrays of rectangle bounds in mask coordinates."""

    first_rows: np.ndarray
    end_rows: np.ndarray
    first_columns: np.ndarray
    end_columns: np.ndarray

    def select(self, selected: np.ndarray) -> "_RectangleBatch":
        """Keep the rectangles marked by a Boolean array.

        Args:
            selected: One Boolean per rectangle.

        Returns:
            Four matching bound arrays with only the selected rectangles.
        """
        return _RectangleBatch(
            self.first_rows[selected],
            self.end_rows[selected],
            self.first_columns[selected],
            self.end_columns[selected],
        )

    def split(self) -> "_RectangleBatch":
        """Split at the middle of each axis with more than one cell.

        Returns:
            The nonempty child rectangles. A strip one cell wide splits
            along its length only.
        """
        top, bottom, left, right = self
        middle_rows = np.where(bottom - top > 1, (top + bottom) // 2, bottom)
        middle_columns = np.where(right - left > 1, (left + right) // 2, right)
        children = _RectangleBatch(
            np.r_[top, top, middle_rows, middle_rows],
            np.r_[middle_rows, middle_rows, bottom, bottom],
            np.r_[left, middle_columns, left, middle_columns],
            np.r_[middle_columns, right, middle_columns, right],
        )
        return children.select(
            (children.first_rows < children.end_rows)
            & (children.first_columns < children.end_columns)
        )


@njit(cache=True)
def count_selected_cells(mask: np.ndarray, rectangles: _RectangleBatch) -> np.ndarray:
    """Count water directly within each rectangle still under consideration.

    Args:
        mask: Two-dimensional Boolean grid of selected water.
        rectangles: Matching arrays of start and exclusive end bounds.

    Returns:
        One count per rectangle.
    """
    top, bottom, left, right = rectangles
    counts = np.zeros(len(top), dtype=np.int64)
    for i in range(len(top)):
        count = 0
        for y in range(top[i], bottom[i]):
            for x in range(left[i], right[i]):
                count += int(mask[y, x])
        counts[i] = count
    return counts


@njit(cache=True)
def _assign_rectangles(
    output: np.ndarray,
    mask: np.ndarray,
    rectangles: _RectangleBatch,
    owners: np.ndarray,
) -> None:
    """Write only the eligible cells in rectangles with a proven owner.

    Args:
        output: Owner grid to update in place.
        mask: Selected water cells.
        rectangles: Bounds of classified rectangles.
        owners: One owner per rectangle, or zero to leave it untouched.
    """
    top, bottom, left, right = rectangles
    for i in range(len(top)):
        if owners[i]:
            for y in range(top[i], bottom[i]):
                for x in range(left[i], right[i]):
                    if mask[y, x]:
                        output[y, x] = owners[i]


@dataclass(frozen=True)
class _ShoreSearch:
    """Keep the mask position, grid and shore indexes for both search steps."""

    first_column: int
    first_row: int
    grid: Grid
    owner_entity_ids: np.ndarray
    indexes: ShoreIndexes
    band: float | None

    def classify(self, rectangles: _RectangleBatch) -> tuple[np.ndarray, np.ndarray]:
        """Decide which rectangles can be settled without checking each cell.

        Args:
            rectangles: Bounds of the current rectangles in mask coordinates.

        Returns:
            A uint32 owner ID array, with zero when no single owner was
            proven, and a Boolean array marking rectangles beyond the band.
        """
        top, bottom, left, right = rectangles
        step = self.grid.step
        latitudes = 90 - (self.first_row + (top + bottom) / 2) * step
        longitudes = -180 + (self.first_column + (left + right) / 2) * step

        # Longitude steps are widest at the latitude nearest the equator.
        half_lat = (bottom - top - 1) * step / 2
        half_lon = (right - left - 1) * step / 2
        closest_to_equator = np.maximum(0, np.abs(latitudes) - half_lat)
        radii = (
            np.hypot(
                MAX_RADIUS * np.deg2rad(half_lat),
                MAX_RADIUS
                * np.cos(np.deg2rad(closest_to_equator))
                * np.deg2rad(half_lon),
            )
            + 0.01
        )

        owners = np.zeros(len(top), dtype=np.uint32)
        band = self.band
        owner_ids = self.owner_entity_ids
        points = earth_centered_points(latitudes, longitudes)
        distances = shore_distance.bound_nearest_shore_distances(
            latitudes,
            longitudes,
            points,
            owner_ids.tolist(),
            self.indexes,
            upper_limit=None if band is None else band + radii,
        )
        # Moving from the centre to a cell can add one radius to the
        # candidate's distance and subtract one from a rival's. If the
        # bounds overlap, subdivide. Only individual cells need a winner.
        upper = distances.upper_bounds
        assign = upper + 2 * radii < distances.closest_rival_lower_bounds()
        beyond_band = np.zeros(len(radii), dtype=bool)
        if band is not None:
            assign &= upper + radii <= band
            beyond_band = distances.lower_bounds.min(axis=1) - radii > band
        owners[assign] = owner_ids[distances.candidate_columns[assign]]
        return owners, beyond_band

    def assign_cells(
        self, rows: np.ndarray, columns: np.ndarray, output: np.ndarray
    ) -> None:
        """Assign the cells whose owners could not be settled in rectangles.

        Args:
            rows: Row indices in mask coordinates.
            columns: Matching column indices in mask coordinates.
            output: Owner grid to update in place at those cells.
        """
        grid = self.grid
        for first in range(0, len(rows), 5000):
            check_cancelled()
            batch = slice(first, first + 5000)
            query_rows, query_columns = rows[batch], columns[batch]
            output[query_rows, query_columns] = (
                shore_distance.assign_points_to_nearest_shore(
                    np.asarray(grid.latitude(self.first_row + query_rows)),
                    np.asarray(grid.longitude(self.first_column + query_columns)),
                    self.indexes,
                    band=self.band,
                )
            )


def assign_water_cells_to_nearest_shore(
    water: np.ndarray,
    first_column: int,
    first_row: int,
    grid: Grid,
    indexes: ShoreIndexes,
    block: int = 64,
    *,
    band: float | None = None,
) -> np.ndarray:
    """Assign selected water cells by settling rectangles and then single cells.

    Args:
        water: Two-dimensional Boolean mask of cells to assign.
        first_column: Map column of the mask's top left corner.
        first_row: Map row of the mask's top left corner.
        grid: Shared grid for the mask and the complete shore indexes.
        indexes: Complete shore indexes for the participating owners only,
            keyed by entity ID. The caller supplies at least one. The lowest
            entity ID wins exact ties.
        block: Number of cells along each side of an initial tile.
        band: Optional maximum distance to shore in metres.

    Returns:
        A uint32 grid shaped like water, with zero where no cell was assigned.

    Raises:
        ValueError: The mask or tile size is invalid.
    """
    water = np.asarray(water)
    if water.ndim != 2 or water.dtype != np.bool_:
        raise ValueError("boolean selection grid required")
    mask_rows, mask_columns = water.shape
    if not (
        0 <= first_row <= grid.height - mask_rows
        and 0 <= first_column <= grid.width - mask_columns
    ):
        raise ValueError("water mask extends outside the grid")
    if block <= 0:
        raise ValueError("tile side length must be positive")
    output = np.zeros(water.shape, dtype=np.uint32)
    total_selected_cells = np.count_nonzero(water)
    if not total_selected_cells:
        return output
    search = _ShoreSearch(
        first_column,
        first_row,
        grid,
        np.array(sorted(indexes), dtype=np.uint32),
        indexes,
        band,
    )
    rows, columns = np.meshgrid(
        np.arange(0, mask_rows, block), np.arange(0, mask_columns, block), indexing="ij"
    )
    rectangles = _RectangleBatch(
        rows.ravel(),
        np.minimum(rows.ravel() + block, mask_rows),
        columns.ravel(),
        np.minimum(columns.ravel() + block, mask_columns),
    )
    resolved_cell_count = 0
    unresolved_rows, unresolved_columns = [], []
    while len(rectangles.first_rows):
        counts = count_selected_cells(water, rectangles)
        active = counts > 0
        rectangles = rectangles.select(active)
        if not len(rectangles.first_rows):
            break
        check_cancelled()
        owners, beyond_band = search.classify(rectangles)
        _assign_rectangles(output, water, rectangles, owners)
        resolved = (owners != 0) | beyond_band
        resolved_cell_count += int(counts[active][resolved].sum())

        pending = rectangles.select(~resolved)
        top, bottom, left, right = pending
        single_cells = (bottom - top == 1) & (right - left == 1)
        if np.any(single_cells):
            unresolved_rows.append(top[single_cells])
            unresolved_columns.append(left[single_cells])
        rectangles = pending.select(~single_cells).split()

    if unresolved_rows:
        rows = np.concatenate(unresolved_rows)
        columns = np.concatenate(unresolved_columns)
        search.assign_cells(rows, columns, output)
        resolved_cell_count += len(rows)
    # Zero is a valid result beyond the coastal limit. Verify coverage by count.
    if resolved_cell_count != total_selected_cells:
        raise RuntimeError("rectangle classification accounting mismatch")
    return output
