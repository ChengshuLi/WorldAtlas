"""Select a boundary path by its distance from a recipe hint."""

from collections.abc import Iterable
from heapq import nsmallest
from operator import itemgetter

from shapely.geometry import LineString, MultiPoint, Point


def nearest_line(
    lines: Iterable[LineString], hint: Point | MultiPoint, description: str
) -> LineString:
    """Select a single closest path without relying on source order.

    Args:
        lines: Arcs or contours in one continuous coordinate system.
        hint: Longitude copies for geographic paths or one projected point.
        description: Name of the requested path for recipe errors.

    Returns:
        The original line closest to the hint in the grid's native units.

    Raises:
        ValueError: No line exists or the nearest lines are equally close.
    """
    # Keep only the two best candidates while streaming GDAL contours.
    distances = ((hint.distance(line), line) for line in lines)
    closest = nsmallest(2, distances, key=itemgetter(0))
    if not closest:
        raise ValueError(f'no {description}')
    distance, line = closest[0]
    if len(closest) == 2 and distance == closest[1][0]:
        raise ValueError(f'hint must select a unique {description}')
    return line
