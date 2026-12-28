"""The global cell-center grid, with longitude wrapping and native row alignment."""

import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import NamedTuple

import numpy as np
import shapely as shp


def column_windows(first: int, end: int, width: int) -> tuple[tuple[int, int], ...]:
    """Split a window no wider than one turn into ordinary column ranges.

    Args:
        first: First unwrapped column, which can be negative.
        end: Exclusive end column.
        width: Number of columns in the full grid.

    Returns:
        One or two (start, end) ranges in traversal order. For example, a
        width of 8 splits [6, 10) into [6, 8) followed by [0, 2).
    """
    start = first % width
    stop = start + end - first
    if stop <= width:
        return ((start, stop),)
    return ((start, width), (0, stop - width))


class GridWindow(NamedTuple):
    """A rectangle of map cells, excluding the right and bottom indices."""

    left: int
    right: int
    top: int
    bottom: int

    def tiles(self, side: int) -> Iterator["GridWindow"]:
        """Partition the window in row order.

        Yields:
            Nonoverlapping tiles clipped at the last column and row.
        """
        for y in range(self.top, self.bottom, side):
            for x in range(self.left, self.right, side):
                yield GridWindow(
                    x, min(x + side, self.right), y, min(y + side, self.bottom)
                )

    def slices_in(self, outer: "GridWindow") -> tuple[slice, slice]:
        """Locate this window in an array covering the enclosing window.

        Returns:
            Row and column slices relative to the top left of outer.
        """
        return (
            slice(self.top - outer.top, self.bottom - outer.top),
            slice(self.left - outer.left, self.right - outer.left),
        )

    def polygon(self, grid: "Grid") -> shp.Polygon:
        """Calculate shared edges from global indices.

        Returns:
            Geographic rectangle of the window in degrees.
        """
        return shp.box(
            grid.west + self.left * grid.step,
            grid.north - self.bottom * grid.step,
            grid.west + self.right * grid.step,
            grid.north - self.top * grid.step,
        )


@dataclass(frozen=True)
class Grid:
    """Describe where the cells of the world map sit in WGS84 coordinates.

    This object holds the dimensions, cell size, and starting coordinates.
    A ``RowRunGrid`` uses this layout to store values for the cells.

    Row zero starts at 90°N. The height counts the rows from there. Columns
    wrap at ±180°, and the cell size is 360 / width degrees.
    """

    width: int
    height: int
    step: float
    west: float = -180.0
    north: float = 90.0

    def __post_init__(self) -> None:
        """Require full longitude coverage and aligned rows starting at 90°N.

        Latitude spans half as many degrees as longitude, so twice the number
        of rows must fit within the number of columns.

        Raises:
            ValueError: The origin, dimensions, or cell step is invalid.
        """
        if (
            type(self.width) is not int
            or type(self.height) is not int
            or self.width <= 0
            or self.height <= 0
            or not math.isfinite(self.step)
            or self.step <= 0
            or self.step != 360 / self.width
            or 2 * self.height > self.width
            or self.west != -180
            or self.north != 90
        ):
            raise ValueError('expected an aligned global longitude/latitude grid')

    @property
    def bounds(self) -> GridWindow:
        """Return the full window in grid coordinates.

        Returns:
            (first_column, end_column, first_row, end_row). Ends are exclusive.
        """
        return GridWindow(0, self.width, 0, self.height)

    def geotransform(
        self, column: int, row: int
    ) -> tuple[float, float, int, float, int, float]:
        """Position a raster window on the native grid.

        Returns:
            GDAL transform from the upper-left corner of the given map cell.
        """
        return (
            self.west + column * self.step,
            self.step,
            0,
            self.north - row * self.step,
            0,
            -self.step,
        )

    def longitude(
        self, columns: int | Sequence[int] | np.ndarray
    ) -> float | np.ndarray:
        """Find the longitude at each given column centre.

        Args:
            columns: Column index or array of column indices. Indices wrap at the
                grid width.

        Returns:
            Longitude in degrees, as a scalar or an array shaped like the input.
        """
        return self.west + (np.asarray(columns) % self.width + 0.5) * self.step

    def latitude(self, rows: int | Sequence[int] | np.ndarray) -> float | np.ndarray:
        """Find the latitude at each given row centre.

        Args:
            rows: Row index or array of row indices, counted from the north.

        Returns:
            Latitude in degrees, as a scalar or an array shaped like the input.
        """
        return self.north - (np.asarray(rows) + 0.5) * self.step

    def exact_position(
        self, longitude: float, latitude: float, *, longitude_offset: int = 0
    ) -> tuple[Fraction, Fraction]:
        """Convert a WGS84 point to unrounded grid coordinates.

        Args:
            longitude: Source longitude in degrees.
            latitude: Source latitude in degrees.
            longitude_offset: Whole turns in degrees to follow a line across
                the date line without rounding the shifted longitude.

        Returns:
            Fractional column and row from the northwest corner. Cell
            centres lie at half-integers. Columns can extend past the seam.
        """
        step = Fraction(self.step)
        # Both grid origins are whole degrees by construction.
        return (
            (Fraction(longitude) - (int(self.west) - longitude_offset)) / step,
            (int(self.north) - Fraction(latitude)) / step,
        )

    def cell_at(self, longitude: float, latitude: float) -> tuple[int, int] | None:
        """Locate the cell that contains a geographic point.

        Args:
            longitude: WGS84 longitude in degrees. Both -180 and 180 select column
                zero.
            latitude: WGS84 latitude in degrees. The north edge is included and
                the south edge of the grid is excluded.

        Returns:
            (column, row), or None if the point is outside the retained grid.
        """
        if not (-180 <= longitude <= 180 and -90 < latitude <= 90):
            return None
        column, row = map(math.floor, self.exact_position(longitude, latitude))
        if 2 * self.height == self.width:
            # A rounded step can leave a gap before the exact southern edge
            # of a full-world grid. These points belong to its last row.
            row = min(row, self.height - 1)
        if 0 <= row < self.height:
            # The rounded step can also leave a gap just west of 180°E.
            return (0 if longitude == 180 else min(column, self.width - 1)), row

    def window_for_extent(
        self, extent: tuple[float, float, float, float]
    ) -> tuple[int, int, int, int] | None:
        """Find the grid rows and columns a geographic extent could touch.

        The last row or column can be included when the extent ends exactly
        at its edge. The rasterizer determines which cells are covered.

        A valid extent can lie outside the grid. For example, a polygon south
        of the last retained row has no candidate cells to rasterize.

        Args:
            extent: (west, south, east, north) in degrees, without wrapping.

        Returns:
            (first_column, end_column, first_row, end_row) with exclusive ends,
            clipped to the grid. Return None for an extent with no candidate cells.
        """
        west, south, east, north = extent
        first_column = max(0, math.floor((west - self.west) / self.step))
        end_column = min(self.width, math.floor((east - self.west) / self.step) + 1)
        first_row = max(0, math.floor((self.north - north) / self.step))
        end_row = min(self.height, math.floor((self.north - south) / self.step) + 1)
        if first_column >= end_column or first_row >= end_row:
            return None
        return first_column, end_column, first_row, end_row
