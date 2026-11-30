"""Assign selected water cells by testing their nearest shore in rectangles.

Prove when one owner is nearest throughout a rectangle. For cells where that
test leaves the owner unresolved, search at each cell centre.
"""

import math
from dataclasses import dataclass
from typing import NamedTuple

import numpy as np
from numba import njit

from worldatlas.geodesy.wgs84 import MAX_RADIUS, MIN_RADIUS, unit_sphere
from worldatlas.map_build.core.distances import DISTANCE_BOUND_ROUNDING_METRES
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.water import shore_distance
from worldatlas.map_build.water.shore_distance import ShoreDistanceBounds, ShoreIndexes


@njit(cache=True)
def build_rectangle_count_table(mask: np.ndarray, tile_side_cells: int) -> np.ndarray:
    """Build one cumulative count table per tile of the mask.

    Args:
        mask: Nonempty two-dimensional Boolean grid of selected cells.
        tile_side_cells: Maximum width and height of a tile in cells.

    Returns:
        An int32 array of shape (tile rows, tile columns, tile height + 1,
        tile width + 1). Within each tile, entry [r, c] counts selected
        cells in rows [0, r) and columns [0, c).
    """
    mask_rows, mask_columns = mask.shape
    tile_height = min(tile_side_cells, mask_rows)
    tile_width = min(tile_side_cells, mask_columns)
    tile_rows = (mask_rows + tile_height - 1) // tile_height
    tile_columns = (mask_columns + tile_width - 1) // tile_width
    # A 64-by-64 tile in the build holds at most 4,096 selected cells.
    table = np.zeros(
        (tile_rows, tile_columns, tile_height + 1, tile_width + 1), dtype=np.int32
    )
    for tile_row in range(tile_rows):
        for tile_column in range(tile_columns):
            first_row = tile_row * tile_height
            first_column = tile_column * tile_width
            sums = table[tile_row, tile_column]
            for row in range(tile_height):
                mask_row = first_row + row
                row_sum = 0
                for column in range(tile_width):
                    mask_column = first_column + column
                    # Pad partial tiles with unselected cells.
                    if mask_row < mask_rows and mask_column < mask_columns:
                        row_sum += int(mask[mask_row, mask_column])
                    # Add this row's count to the rectangle above it.
                    sums[row + 1, column + 1] = sums[row, column + 1] + row_sum
    return table


def count_selected_cells(
    table: np.ndarray, rectangles: "_RectangleBatch"
) -> np.ndarray:
    """Count selected cells in rectangles that each lie in a single tile.

    Args:
        table: Cumulative cell counts from ``build_rectangle_count_table()``.
        rectangles: Matching arrays of start and exclusive end bounds in mask
            coordinates. Each rectangle must fit within one tile.

    Returns:
        A one-dimensional integer array with one count per rectangle.
    """
    first_rows, end_rows, first_columns, end_columns = rectangles
    tile_height, tile_width = table.shape[2] - 1, table.shape[3] - 1
    tile_row, tile_column = first_rows // tile_height, first_columns // tile_width
    row_offset, column_offset = tile_row * tile_height, tile_column * tile_width
    top, bottom = first_rows - row_offset, end_rows - row_offset
    left, right = first_columns - column_offset, end_columns - column_offset
    # Subtract the cells above and to the left of the rectangle. Add back
    # the top-left corner, which both subtractions removed.
    return (
        table[tile_row, tile_column, bottom, right]
        - table[tile_row, tile_column, top, right]
        - table[tile_row, tile_column, bottom, left]
        + table[tile_row, tile_column, top, left]
    )


@njit(cache=True)
def _exact_distances_could_prove_owner(
    lower_bounds_by_owner: np.ndarray,
    candidate_owner_columns: np.ndarray,
    candidate_upper_bounds: np.ndarray,
    rectangle_radii: np.ndarray,
) -> np.ndarray:
    """Check whether exact distances could prove one owner for a rectangle.

    A cell can be up to one radius farther from the candidate's shore and
    one radius closer to a competitor's shore than the rectangle's centre is.
    To prove one owner using the centre, the gap must therefore exceed twice
    the radius.

    If the lookup finds no shore within its cutoff, it returns the cutoff
    as a lower bound. Scaling that cutoff gives an estimate for this test
    and can send a rectangle to splitting sooner. The assignment itself
    uses the measured distance bounds.

    Args:
        lower_bounds_by_owner: (rectangles, owners) array of lower distance
            bounds in metres from each centre to each owner's shore.
        candidate_owner_columns: One column index per rectangle, for the owner
            with the smallest lower bound at its centre.
        candidate_upper_bounds: Measured upper distance bound in metres for
            each rectangle's candidate owner.
        rectangle_radii: One radius in metres per rectangle.

    Returns:
        One Boolean per rectangle, true when exact distances might establish
        a single owner. The caller still has to measure those distances.
    """
    can_prove_owner = np.zeros(len(lower_bounds_by_owner), dtype=np.bool_)
    for rectangle_index in range(len(lower_bounds_by_owner)):
        smallest_upper = second_smallest_upper = np.inf
        smallest_upper_owner_column = -1
        for owner_column in range(lower_bounds_by_owner.shape[1]):
            lower_bound = lower_bounds_by_owner[rectangle_index, owner_column]
            # Scale the spherical distance estimate to WGS84. Near opposite
            # points, use the bound for half a turn.
            owner_upper_bound = (
                MAX_RADIUS / MIN_RADIUS * (lower_bound + DISTANCE_BOUND_ROUNDING_METRES)
                + 0.01
                if lower_bound < MIN_RADIUS * 1.98
                else math.pi * MAX_RADIUS + 0.01
            )
            if owner_column == candidate_owner_columns[rectangle_index]:
                owner_upper_bound = min(
                    owner_upper_bound, candidate_upper_bounds[rectangle_index]
                )
            if owner_upper_bound < smallest_upper:
                second_smallest_upper, smallest_upper = (
                    smallest_upper,
                    owner_upper_bound,
                )
                smallest_upper_owner_column = owner_column
            elif owner_upper_bound < second_smallest_upper:
                second_smallest_upper = owner_upper_bound

        # Compare each entity against the smallest upper bound among its rivals.
        # Use the second-smallest bound when the smallest is the entity's own.
        required_gap = 2 * rectangle_radii[rectangle_index]
        for owner_column in range(lower_bounds_by_owner.shape[1]):
            rival_upper_bound = (
                second_smallest_upper
                if owner_column == smallest_upper_owner_column
                else smallest_upper
            )
            if (
                rival_upper_bound - lower_bounds_by_owner[rectangle_index, owner_column]
                > required_gap
            ):
                can_prove_owner[rectangle_index] = True
                break
    return can_prove_owner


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


def _whole_rectangle_decisions(
    distances: ShoreDistanceBounds,
    radii: np.ndarray,
    band: float | None,
) -> tuple[np.ndarray, np.ndarray]:
    """Find rectangles that can be assigned or are entirely beyond the band.

    Args:
        distances: One row of lower bounds per rectangle, with its candidate's
            column and upper bound. Bounds are in metres from the centre.
        radii: Maximum distance in metres from each centre to any cell in it.
        band: Optional maximum distance to shore in metres.

    Returns:
        Two Boolean arrays, one for assigning the candidate and one for
        leaving the whole rectangle unassigned beyond the band.
    """
    candidate_upper = distances.upper_bounds
    # A competitor can gain one radius while the candidate loses one radius.
    assign = candidate_upper + 2 * radii < distances.closest_rival_lower_bounds()
    beyond_band = np.zeros(len(radii), dtype=bool)
    if band is not None:
        assign &= candidate_upper + radii <= band
        beyond_band = distances.lower_bounds.min(axis=1) - radii > band
    return assign, beyond_band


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
        points = unit_sphere(latitudes, longitudes)
        distances = shore_distance.bound_nearest_shore_distances(
            latitudes,
            longitudes,
            points,
            owner_ids.tolist(),
            self.indexes,
            upper_limit=None if band is None else band + radii,
        )
        assign, beyond_band = _whole_rectangle_decisions(distances, radii, band)
        owners[assign] = owner_ids[distances.candidate_columns[assign]]

        # Measure exact distances only for unresolved rectangles larger than
        # one cell whose best possible bounds could settle the whole rectangle.
        try_exact = _exact_distances_could_prove_owner(*distances, radii)
        if band is not None:
            try_exact &= distances.lower_bounds.min(axis=1) + radii <= band
            try_exact |= distances.upper_bounds > band + radii
        candidates = np.flatnonzero(
            ~(assign | beyond_band) & try_exact & ((bottom - top) * (right - left) > 1)
        )
        if len(candidates):
            candidate_radii = radii[candidates]
            exact = self.measure_exact_distances(
                latitudes[candidates],
                longitudes[candidates],
                points[candidates],
                candidate_radii,
                distances.lower_bounds[candidates],
                distances.upper_bounds[candidates],
            )
            exact_assign, exact_beyond_band = _whole_rectangle_decisions(
                exact, candidate_radii, band
            )
            owners[candidates[exact_assign]] = owner_ids[
                exact.candidate_columns[exact_assign]
            ]
            beyond_band[candidates] = exact_beyond_band
        return owners, beyond_band

    def measure_exact_distances(
        self,
        latitudes: np.ndarray,
        longitudes: np.ndarray,
        points: np.ndarray,
        radii: np.ndarray,
        lower_by_owner: np.ndarray,
        candidate_upper: np.ndarray,
    ) -> ShoreDistanceBounds:
        """Tighten the centre-to-shore bounds where a contender can matter.

        Args:
            latitudes: One centre latitude in degrees per rectangle.
            longitudes: Matching centre longitudes in degrees.
            points: Matching N-by-3 unit sphere points.
            radii: Maximum distance in metres from each centre to a cell in it.
            lower_by_owner: Lower bounds in metres, one row per rectangle
                and one column per owner. The passed-in array is updated.
            candidate_upper: Upper distance bound in metres for each candidate.

        Returns:
            Updated lower bounds, a candidate column per rectangle, and its
            upper bound. Unmeasured owners keep their original lower bounds.
        """
        upper_by_owner = np.full_like(lower_by_owner, np.inf)
        search_limit = candidate_upper + 2 * radii
        for owner_column, entity_id in enumerate(self.owner_entity_ids):
            needed = lower_by_owner[:, owner_column] <= search_limit
            if self.band is not None:
                needed &= (
                    lower_by_owner[:, owner_column]
                    <= self.band + radii + DISTANCE_BOUND_ROUNDING_METRES
                )
            measured = shore_distance.measure_nearest_shore_distances(
                points[needed],
                longitudes[needed],
                latitudes[needed],
                *self.indexes[int(entity_id)],
            )
            lower_by_owner[needed, owner_column] = np.maximum(
                0, measured - DISTANCE_BOUND_ROUNDING_METRES
            )
            upper_by_owner[needed, owner_column] = (
                measured + DISTANCE_BOUND_ROUNDING_METRES
            )
        candidate_columns = np.argmin(upper_by_owner, axis=1)
        return ShoreDistanceBounds(
            lower_by_owner,
            candidate_columns,
            upper_by_owner[np.arange(len(radii)), candidate_columns],
        )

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
    total_selected_cells = int(water.sum())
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
    count_table = build_rectangle_count_table(water, block)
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
        rectangles = rectangles.select(
            count_selected_cells(count_table, rectangles) > 0
        )
        if not len(rectangles.first_rows):
            break
        check_cancelled()
        owners, beyond_band = search.classify(rectangles)
        assigned = owners != 0
        for top, bottom, left, right, owner in zip(
            *rectangles.select(assigned), owners[assigned], strict=True
        ):
            output[top:bottom, left:right] = owner
        resolved = assigned | beyond_band
        resolved_cell_count += int(
            count_selected_cells(count_table, rectangles.select(resolved)).sum()
        )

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
    output[~water] = 0
    return output
