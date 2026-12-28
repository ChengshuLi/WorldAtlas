"""Align geographic paths and polygons across longitude grids and the date line."""

from collections.abc import Iterator, Sequence
from fractions import Fraction
from math import ceil, floor, isfinite
from typing import Literal, cast

import numpy as np
from numpy.typing import NDArray
from shapely import get_coordinates, get_rings, set_coordinates
from shapely.affinity import translate
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box
from shapely.geometry.base import BaseGeometry

type LongitudeOrigin = Literal[-180, 0]


def wrap_longitude[T: (float, Fraction)](longitude: T, origin: LongitudeOrigin) -> T:
    """Wrap one longitude onto the requested grid.

    Args:
        longitude: Degrees in either the −180 to 180 or 0 to 360 range.
        origin: Western edge of the desired range in degrees.

    Returns:
        The equivalent longitude, preserving exact values already in range.
        For example, −170 becomes 190 when the grid starts at zero.
    """
    if longitude < origin:
        return longitude + 360
    if longitude > origin + 360:
        return longitude - 360
    return longitude


type ExactPoint = tuple[Fraction, Fraction]


def exact_point(source: np.ndarray | tuple[float, float], shift: int = 0) -> ExactPoint:
    """Apply a longitude offset without rounding a coordinate.

    Args:
        source: Original coordinate pair in native units.
        shift: Whole-turn offset in degrees.

    Returns:
        Exact coordinates on the working grid.
    """
    x, y = source
    return Fraction(float(x)) + shift, Fraction(float(y))


def hint_point_copies(
    point: Sequence[float], *, period: float = 360
) -> tuple[ExactPoint, ...]:
    """Place a geographic hint on a continuous grid and its neighboring turns.

    Args:
        point: Longitude and latitude in the grid's angular units.
        period: One full turn in the raster's units, normally degrees.

    Returns:
        Three equivalent points for a planar distance query.
    """
    lon, lat = point
    x, y = Fraction(lon), Fraction(lat)
    turn = Fraction(period)
    return ((x - turn, y), (x, y), (x + turn, y))


def hint_longitudes_for_crop(
    point: Sequence[float], west: float, east: float
) -> list[float]:
    """Select the longitude copies that can be nearest to a projected crop.

    Args:
        point: WGS84 hint in degrees.
        west: Western longitude of the native extent in degrees.
        east: Eastern longitude, possibly beyond the date line.

    Returns:
        Copies within half a turn of some longitude in the crop.
    """
    if east < west:
        east += 360
    return [
        float(x)
        for x, _ in hint_point_copies(dateline_point_key(point))
        if west - 180 <= x <= east + 180
    ]


def edge_longitude_offset(first: float, last: float) -> int:
    """Return the offset that follows the shorter span of one edge.

    Args:
        first: Starting longitude in degrees.
        last: Ending longitude on the same grid.

    Returns:
        Degrees to add to the second longitude. Exactly half a turn
        preserves the direction supplied by the source.
    """
    delta = last - first
    # A difference just over half a turn can round to exactly 180°.
    if abs(delta) == 180:
        delta = Fraction(last) - Fraction(first)
    if delta > 180:
        return -360
    if delta < -180:
        return 360
    return 0


def can_skip_alignment(geometry: BaseGeometry) -> bool:
    """Check whether the shape bounds alone rule out longitude wrapping.

    Args:
        geometry: Source line or polygon before alignment.

    Returns:
        True if the entire shape lies within one unambiguous longitude span.
    """
    west, _, east, _ = geometry.bounds
    return bounds_rule_out_wrap(west, east)


def bounds_rule_out_wrap(west: float, east: float) -> bool:
    """Check whether the longitude range alone rules out a shift.

    Args:
        west: Minimum source longitude in degrees.
        east: Maximum source longitude in degrees.

    Returns:
        True when no edge can reach half a turn or touch either copy of 180°.
        Wider shapes need a decision for each edge.
    """
    return -180 < west and east < 180 and east - west < 180


def overlapping_grid_shifts(
    west: float, east: float, origin: LongitudeOrigin = -180
) -> Iterator[int]:
    """Find the copies of a continuous longitude interval that meet a grid.

    Args:
        west: Minimum longitude in degrees.
        east: Maximum longitude in degrees.
        origin: Western edge of the target grid in degrees.

    Yields:
        Whole-turn shifts in degrees, preferring the original interval when
        it overlaps. Both grid edges count so contacts at either edge survive.
    """
    if not (isfinite(west) and isfinite(east)):
        return
    # A continuous ring can wind across the date line more than once.
    # Grid edges are integers. Round the source bounds inward before
    # subtraction so a near miss cannot round to an exact edge contact.
    first = -((floor(east) - origin) // 360)
    last = (origin + 360 - ceil(west)) // 360
    if first <= 0 <= last:
        yield 0
    for turn in range(last, first - 1, -1):
        if turn:
            yield 360 * turn


def copies_on_signed_grid[T: BaseGeometry](shape: T) -> Iterator[T]:
    """Copy an already continuous shape to either edge of the signed grid.

    Args:
        shape: WGS84 geometry, possibly extending past a projected crop edge.

    Yields:
        Whole copies intersecting the signed grid. Keeping the whole shape
        preserves direction at a stream contact.
    """
    west, _, east, _ = shape.bounds
    for shift in overlapping_grid_shifts(west, east):
        yield translate(shape, xoff=shift) if shift else shape


class LongitudePath:
    """Pair source longitudes with cumulative offsets in degrees along the path."""

    def __init__(self, longitudes: NDArray[np.float64]) -> None:
        """Follow the path once without rounding its longitudes.

        Args:
            longitudes: Source longitudes in degrees, in vertex order.
        """
        self.longitudes = longitudes
        # Only spans that could reach half a turn need a scalar decision.
        offsets = np.zeros(len(longitudes), dtype=np.int64)
        for i in np.flatnonzero(np.abs(np.diff(longitudes)) >= 180):
            offsets[i + 1] = edge_longitude_offset(longitudes[i], longitudes[i + 1])
        self.offsets = offsets.cumsum()


def rectangles_from_wgs84_bounds(
    bounds: tuple[float, float, float, float],
) -> tuple[Polygon, ...]:
    """Split a WGS84 crop into non-wrapping rectangles.

    Args:
        bounds: (west, south, east, north) in degrees.

    Returns:
        One rectangle for increasing bounds or two for a wrapped crop.
    """
    west, south, east, north = bounds
    if west <= east:
        return (box(west, south, east, north),)
    # A search from 179°E to 179°W needs two narrow strips next to 180°.
    # One box between those numbers would run through 0° instead.
    return (box(west, south, 180, north), box(-180, south, east, north))


def line_envelope(points: Sequence[Sequence[float]]) -> Polygon | MultiPolygon:
    """Bound one continuous line on the signed longitude grid.

    Args:
        points: WGS84 longitude and latitude pairs in path order.

    Returns:
        A rectangle, split at the date line when necessary.

    Raises:
        ValueError: The line spans no area.
    """
    x, y = np.asarray(points, dtype=np.float64).T
    offsets = LongitudePath(x).offsets
    # The extreme turns contain the extreme coordinates. Keep the original
    # values so adding and subtracting 360° cannot move a scope edge.
    first, last = offsets.min(), offsets.max()
    west = float(x[offsets == first].min())
    east = float(x[offsets == last].max())
    if last - first > 360 or (last > first and west <= east):
        west, east = -180.0, 180.0

    bounds = west, float(y.min()), east, float(y.max())
    # A line ending exactly on the date line can leave a zero-width strip.
    parts = [part for part in rectangles_from_wgs84_bounds(bounds) if part.is_valid]
    if not parts:
        raise ValueError("a boundary envelope must span longitude and latitude")
    return parts[0] if len(parts) == 1 else MultiPolygon(parts)


def path_offsets_on_grid(
    paths: Sequence[LongitudePath], origin: LongitudeOrigin
) -> list[NDArray[np.int64]] | None:
    """Find whole turns that preserve every path on a specific grid.

    Args:
        paths: Source longitudes and cumulative offsets along each path.
        origin: Western grid edge in degrees.

    Returns:
        One array of offsets per path, or None if the grid would split a path
        or separate a shared meridian.
    """
    # Test the two equivalent copies of a grid edge. Use the same copy
    # for all paths so that a shared meridian stays shared.
    for edge in (origin, origin + 360):
        result = []
        for path in paths:
            x = path.longitudes
            # Decide membership before shifting. A longitude just west
            # of Greenwich can round to 360 without touching Greenwich.
            offsets = np.zeros(len(x), dtype=np.int64)
            offsets[x < origin] = 360
            offsets[x > origin + 360] = -360
            offsets[x == origin] = edge - origin
            offsets[x == origin + 360] = edge - origin - 360
            if not np.array_equal(offsets - offsets[0], path.offsets):
                break
            result.append(offsets)
        else:
            return result
    return None


def choose_longitude_grid(
    paths: Sequence[LongitudePath],
) -> tuple[LongitudeOrigin, list[NDArray[np.int64]]]:
    """Place lines or polygon rings on one continuous longitude grid.

    Args:
        paths: Source longitudes with their cumulative offsets in degrees.

    Returns:
        Western grid edge and per-vertex offsets in degrees for each path.
        An entire path moves together, including any run on a meridian.

    Raises:
        ValueError: Neither supported grid keeps every path continuous.
    """
    for origin in (-180, 0):
        path_offsets = path_offsets_on_grid(paths, origin)
        if path_offsets is not None:
            return origin, path_offsets
    raise ValueError('a date-line boundary cannot also cross Greenwich')


def align_polygon_to_signed_grid(polygon: Polygon) -> Iterator[Polygon]:
    """Align a provider polygon and its holes before copying it to the signed grid.

    Args:
        polygon: One provider polygon in WGS84 degrees.

    Yields:
        Continuous copies in WGS84 degrees for stream contacts and terrain
        lookups. A ring enclosing a pole keeps its published closure.

    Raises:
        ValueError: The rings cannot be placed on a common grid.
    """
    if can_skip_alignment(polygon):
        yield polygon
        return
    rings = [get_coordinates(ring) for ring in get_rings(polygon)]
    paths = [LongitudePath(ring[:, 0]) for ring in rings]
    # Preserve continuous outlines, polar closures and full-width rectangles.
    if (
        not any(path.offsets.any() for path in paths)
        or paths[0].offsets[-1]
        or np.all(np.abs(paths[0].longitudes) == 180)
    ):
        yield from copies_on_signed_grid(polygon)
        return

    _, path_offsets = choose_longitude_grid(paths)
    offsets = np.concatenate(path_offsets)
    xy = np.concatenate(rings)
    original = xy[:, 0].copy()
    aligned = original + offsets
    for shift in overlapping_grid_shifts(aligned.min(), aligned.max()):
        # Combine integer offsets first. Adding and subtracting 360° separately
        # can move a bank away from a stream that starts exactly on it.
        xy[:, 0] = original + (offsets + shift)
        yield set_coordinates(polygon, xy)


def dateline_point_key(point: Sequence[float]) -> tuple[float, float]:
    """Identify equivalent signed coordinates for ordering and comparisons.

    Args:
        point: WGS84 longitude and latitude in degrees.

    Returns:
        The same (longitude, latitude) key for both signs of the date line.
    """
    x, y = point
    return (-180.0 if x == 180 else x), y


def match_dateline_sign(
    point: Sequence[float], reference: float
) -> tuple[float, float]:
    """Use the native terrain edge's sign for a point exactly on the date line.

    Args:
        point: Signed WGS84 longitude and latitude in degrees.
        reference: Longitude of a nearby vertex on the native grid.

    Returns:
        The original point with the local spelling of the date line.
    """
    x, y = dateline_point_key(point)
    return (180.0 if x == -180 and reference > 0 else x), y


def grid_edge_longitude(
    longitudes: np.ndarray, offsets: np.ndarray, origin: LongitudeOrigin
) -> int | None:
    """Locate a path's copy of the meridian at the edge of its grid.

    Args:
        longitudes: Original longitudes in degrees.
        offsets: Per-vertex offsets in degrees on the chosen grid.
        origin: Western edge of the grid in degrees.

    Returns:
        The edge the path touches, or None if it stays in the interior.
        Test the original values so rounding cannot create a contact.
    """
    hits = np.flatnonzero((longitudes == origin) | (longitudes == origin + 360))
    if not len(hits):
        return None
    i = hits[0]
    return int(longitudes[i] + offsets[i])


def preserve_section_direction(
    source: Sequence[tuple[float, ...]], aligned: Sequence[tuple[float, ...]]
) -> list[tuple[float, ...]]:
    """Preserve edge directions while trimming a section on the 0° to 360° grid.

    Args:
        source: Retained original vertices and cuts in traversal order.
        aligned: Corresponding points on the continuous 0 to 360 grid.

    Returns:
        Original signed vertices with Greenwich kept at 0° or 360° until
        all sections meet. Only an otherwise ambiguous half-turn needs
        a midpoint.
    """
    result: list[tuple[float, ...]] = []
    for i, (x, y) in enumerate(source):
        lon = wrap_longitude(x, -180)
        if lon == 0 or abs(lon) == 180:
            lon = aligned[i][0]
        if i and abs(lon - result[-1][0]) == 180:
            # A half-turn from 90 to 270 goes east. Its signed endpoints
            # alone would send the map west through Greenwich.
            before, latitude = aligned[i - 1]
            previous = result[-1][0]
            source_eastward = aligned[i][0] > before
            signed_eastward = lon + edge_longitude_offset(previous, lon) > previous
            if source_eastward != signed_eastward:
                result.append(
                    (
                        wrap_longitude((before + aligned[i][0]) / 2, -180),
                        (latitude + y) / 2,
                    )
                )
        result.append((lon, y))
    return result


def split_at_dateline(points: Sequence[Sequence[float]]) -> list[list[list[float]]]:
    """Split a line at 180° without moving its original signed coordinates.

    Args:
        points: Ordered longitude and latitude pairs in either supported
            longitude range. Each segment takes the shorter longitude span.

    Returns:
        Signed parts in order. Adjacent parts meet at the same latitude on
        opposite sides of the map. A run along the seam stays with the
        incoming part, or the departing part if the line starts there.
    """
    dateline = LineString([(180, -90), (180, 90)])
    vertices = iter(points)
    previous, latitude = next(vertices)
    offset = -360.0 if previous > 180 else 0.0
    parts = [[[previous + offset, latitude]]]
    for x, y in vertices:
        # Follow the source direction before converting to signed longitudes.
        # A half-turn from 90 to 270 crosses the seam, but 90 to −90 does not.
        offset += edge_longitude_offset(previous, x)
        if x > 180 - offset or x < -180 - offset:
            edge = 180.0 if x > 180 - offset else -180.0
            offset -= 2 * edge
            start, latitude = parts[-1][-1]
            if start != edge:
                segment = LineString(
                    [
                        (wrap_longitude(start, 0), latitude),
                        (wrap_longitude(x, 0), y),
                    ]
                )
                latitude = cast(Point, segment.intersection(dateline)).y
                parts[-1].append([edge, latitude])
            # An initial run on the seam belongs to the departing side.
            if len(parts) == 1 and all(lon == edge for lon, _ in parts[0]):
                for point in parts[0]:
                    point[0] = -edge
            else:
                parts.append([[-edge, latitude]])
        parts[-1].append([x + offset, y])
        previous = x
    return parts
