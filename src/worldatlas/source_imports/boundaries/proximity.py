"""Select a boundary path by its distance from a recipe hint."""

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from fractions import Fraction
from functools import cached_property

import numpy as np

from worldatlas.geodesy.longitude import ExactPoint, LongitudeOrigin, exact_point


def _squared_distance(a: ExactPoint, b: ExactPoint, point: ExactPoint) -> Fraction:
    """Measure the squared distance to a closed segment without rounding.

    Args:
        a: First endpoint in native units.
        b: Last endpoint in native units.
        point: Query point in the same coordinates.

    Returns:
        Squared distance to the nearer endpoint or the perpendicular foot.
    """
    dx, dy = b[0] - a[0], b[1] - a[1]
    x, y = point[0] - a[0], point[1] - a[1]
    dot = x * dx + y * dy
    if dot <= 0:
        return x * x + y * y
    length = dx * dx + dy * dy
    if dot >= length:
        return (x - dx) ** 2 + (y - dy) ** 2
    return (x * dy - y * dx) ** 2 / length


@dataclass(frozen=True, eq=False)
class PlanarPath:
    """Keep original vertices and whole-turn offsets for a planar query."""

    xy: np.ndarray
    offsets: np.ndarray | None = None

    def point(self, i: int) -> ExactPoint:
        """Read one point without rounding the longitude shift.

        Args:
            i: Source vertex index.

        Returns:
            Exact point on the working grid.
        """
        return exact_point(
            self.xy[i], 0 if self.offsets is None else int(self.offsets[i])
        )

    @cached_property
    def aligned(self) -> np.ndarray:
        """Place vertices on the working grid for bounding-box searches.

        Returns:
            N-by-2 coordinates in native units, possibly rounded.
        """
        if self.offsets is None:
            return self.xy
        return np.column_stack((self.xy[:, 0] + self.offsets, self.xy[:, 1]))

    def copies_on(self, origin: LongitudeOrigin) -> Iterator['PlanarPath']:
        """Place this path beside another independently aligned path.

        Args:
            origin: Western edge of the target longitude grid in degrees.

        Yields:
            Whole turns whose bounds reach the closed target interval.
            Shift the integer offsets so the source digits stay intact.
        """
        x = self.aligned[:, 0]
        west, east = x.min(), x.max()
        for turn in (-360, 0, 360):
            if east < origin - turn or west > origin + 360 - turn:
                continue
            if turn == 0:
                yield self
            else:
                offsets = (
                    np.full(len(x), turn)
                    if self.offsets is None
                    else self.offsets + turn
                )
                yield PlanarPath(self.xy, offsets)

    def nearest_edge(self, point: ExactPoint) -> tuple[Fraction, int]:
        """Locate the closest edge, breaking exact ties in source order.

        Args:
            point: Exact query point in working coordinates.

        Returns:
            Squared distance and the zero-based index of the edge's first vertex.
        """
        xy = self.aligned
        # The closest vertex bounds the distance from above. A segment can
        # only win if its bounding box reaches that distance.
        q = np.asarray(point, dtype=float)
        i = int(((xy - q) ** 2).sum(axis=1).argmin())
        x, y = self.point(i)
        limit = (x - point[0]) ** 2 + (y - point[1]) ** 2

        # Round outwards at each operation. A close call only adds a candidate.
        # Exact segment distances below decide all winners and ties.
        a, b = xy[:-1], xy[1:]
        left = np.nextafter(np.minimum(a, b), -np.inf) - np.nextafter(q, np.inf)
        right = np.nextafter(q, -np.inf) - np.nextafter(np.maximum(a, b), np.inf)
        delta = np.nextafter(np.maximum(np.maximum(left, right), 0), 0)
        squares = np.nextafter(delta**2, 0)
        lower = np.nextafter(squares.sum(axis=1), 0)
        candidates = np.flatnonzero(lower <= float(limit))
        return min(
            (_squared_distance(self.point(k), self.point(k + 1), point), k)
            for k in candidates.tolist()
        )


def nearest_line(
    lines: Iterable[PlanarPath], hints: Sequence[ExactPoint], description: str
) -> PlanarPath:
    """Select one closest path without relying on source order.

    Args:
        lines: Arcs or contours in one continuous coordinate system.
        hints: Equivalent hint positions in the same units as the paths.
        description: Name of the requested path for recipe errors.

    Returns:
        The original line closest to the hint in the grid's native units.

    Raises:
        ValueError: No line exists or the nearest lines are equally close.
    """
    best = None
    winner = None
    tied = False
    for line in lines:
        xy = line.aligned
        west, south = map(Fraction, np.nextafter(xy.min(axis=0), -np.inf))
        east, north = map(Fraction, np.nextafter(xy.max(axis=0), np.inf))
        # Try the closest copy first. The bounding box can then discard
        # distant copies and whole contours before inspecting individual segments.
        centre = float(west + east) / 2
        for point in sorted(hints, key=lambda p: abs(float(p[0]) - centre)):
            x, y = point
            dx = max(west - x, x - east, 0)
            dy = max(south - y, y - north, 0)
            if best is not None and dx * dx + dy * dy > best:
                continue
            distance, _ = line.nearest_edge(point)
            if best is None or distance < best:
                best, winner, tied = distance, line, False
            elif distance == best and line is not winner:
                tied = True
    if winner is None:
        raise ValueError(f'no {description}')
    if tied:
        raise ValueError(f'hint must select a unique {description}')
    return winner
