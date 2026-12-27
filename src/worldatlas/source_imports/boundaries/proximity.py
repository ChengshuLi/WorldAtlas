"""Select a boundary path by its distance from a recipe hint."""

from collections.abc import Iterable, Sequence
from fractions import Fraction

import numpy as np
from shapely import get_coordinates
from shapely.geometry import LineString

from worldatlas.geodesy.wgs84 import ExactPoint, exact_point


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


def nearest_edge(xy: np.ndarray, point: ExactPoint) -> tuple[Fraction, int]:
    """Locate the closest edge, breaking exact ties in source order.

    Args:
        xy: N-by-2 vertices of a line in native units.
        point: Exact query point in the same coordinates.

    Returns:
        Squared distance and the zero-based index of the edge's first vertex.
    """
    # The closest vertex bounds the distance from above. A segment can
    # only win if its bounding box reaches that distance.
    q = np.asarray(point, dtype=float)
    i = int(((xy - q) ** 2).sum(axis=1).argmin())
    x, y = exact_point(xy[i])
    limit = (x - point[0]) ** 2 + (y - point[1]) ** 2

    # Round outwards at each operation. A close call only adds a candidate.
    # Exact segment distances below decide all winners and ties.
    a, b = xy[:-1], xy[1:]
    left = np.minimum(a, b) - np.nextafter(q, np.inf)
    right = np.nextafter(q, -np.inf) - np.maximum(a, b)
    delta = np.nextafter(np.maximum(np.maximum(left, right), 0), 0)
    squares = np.nextafter(delta**2, 0)
    lower = np.nextafter(squares.sum(axis=1), 0)
    candidates = np.flatnonzero(lower <= float(limit))
    return min(
        (_squared_distance(exact_point(a[k]), exact_point(b[k]), point), int(k))
        for k in candidates
    )


def nearest_line(
    lines: Iterable[LineString], hints: Sequence[ExactPoint], description: str
) -> LineString:
    """Select one closest path without relying on source order.

    Args:
        lines: Arcs or contours in one continuous coordinate system.
        hints: Equivalent geographic points or a single projected point.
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
        west, south, east, north = line.bounds
        # Try the closest copy first. The bounding box can then discard
        # distant copies and whole contours before reading their vertices.
        for point in sorted(hints, key=lambda p: abs(float(p[0]) - (west + east) / 2)):
            x, y = point
            dx = max(Fraction(west) - x, x - Fraction(east), 0)
            dy = max(Fraction(south) - y, y - Fraction(north), 0)
            if best is not None and dx * dx + dy * dy > best:
                continue
            distance, _ = nearest_edge(get_coordinates(line), point)
            if best is None or distance < best:
                best, winner, tied = distance, line, False
            elif distance == best and line is not winner:
                tied = True
    if winner is None:
        raise ValueError(f'no {description}')
    if tied:
        raise ValueError(f'hint must select a unique {description}')
    return winner
