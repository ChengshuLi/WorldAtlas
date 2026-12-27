"""Measure distances and sample paths on the WGS84 ellipsoid."""

import math
from collections.abc import Sequence
from fractions import Fraction
from typing import Literal, cast

import numpy as np
from numpy.typing import ArrayLike, NDArray
from pyproj import Geod
from shapely.geometry import LineString, Point
from shapely.geometry.base import BaseGeometry

_GEOD = Geod(ellps="WGS84")
MIN_RADIUS = _GEOD.a * (1 - _GEOD.f * (2 - _GEOD.f))
MAX_RADIUS = _GEOD.a / (1 - _GEOD.f)


type LongitudeOrigin = Literal[-180, 0]


def longitude_in_range[T: (float, Fraction, NDArray[np.float64])](
    longitude: T, origin: LongitudeOrigin
) -> T:
    """Convert one longitude or an array between the two supported global grids.

    Args:
        longitude: Degrees in either the −180 to 180 or 0 to 360 range.
            An input array is never modified.
        origin: Western edge of the desired range in degrees.

    Returns:
        The equivalent longitude, preserving exact values already in range.
        For example, −170 becomes 190 when the grid starts at zero.
    """
    if isinstance(longitude, np.ndarray):
        result = longitude.copy()
        result[result < origin] += 360
        result[result > origin + 360] -= 360
        return result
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
    return Fraction(x) + shift, Fraction(y)


def longitude_copies(
    point: Sequence[float], *, centre: int = 0, period: float = 360
) -> tuple[ExactPoint, ...]:
    """Place a geographic hint on a continuous grid and its neighboring turns.

    Args:
        point: Longitude and latitude in the grid's angular units.
        centre: Meridian subtracted from the path in degrees.
        period: One full turn in the raster's units, normally degrees.

    Returns:
        Three equivalent points for a planar distance query. Subtract the
        centre in the same operation as the turn to preserve nearby hints.
    """
    lon, lat = point
    x, y = Fraction(lon) - centre, Fraction(lat)
    turn = Fraction(period)
    return ((x - turn, y), (x, y), (x + turn, y))


def longitude_shift(first: float, last: float) -> int:
    """Choose the shorter span between consecutive longitudes.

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


def fits_signed_grid(geometry: BaseGeometry) -> bool:
    """Check whether the bounds alone rule out a longitude shift.

    Args:
        geometry: Source line or polygon before alignment.

    Returns:
        True when no edge can reach half a turn or touch either copy of 180°.
        Wider shapes need a decision for each edge.
    """
    west, _, east, _ = geometry.bounds
    return -180 < west and east < 180 and east - west < 180


def longitude_offsets(x: NDArray[np.float64]) -> NDArray[np.int64]:
    """Follow a path without rounding its longitudes.

    Args:
        x: Source longitudes in degrees, in path order.

    Returns:
        Cumulative whole turns in degrees, starting at zero. Only spans
        that could reach half a turn need a scalar direction decision.
    """
    offsets = np.zeros(len(x), dtype=np.int64)
    for i in np.flatnonzero(np.abs(np.diff(x)) >= 180):
        offsets[i + 1] = longitude_shift(x[i], x[i + 1])
    return offsets.cumsum()


def align_longitudes(
    paths: Sequence[NDArray[np.float64]],
) -> tuple[LongitudeOrigin, list[NDArray[np.int64]]]:
    """Place lines or polygon rings on one continuous longitude grid.

    Args:
        paths: Source longitude arrays in vertex order, one per path.

    Returns:
        Western grid edge and whole-turn offsets to add to each path.
        An entire path moves together, including any run on a meridian.

    Raises:
        ValueError: Neither supported grid keeps every path continuous.
    """
    turns = [longitude_offsets(x) for x in paths]
    # Test the two equivalent copies of a grid edge. Use the same copy
    # for all paths so that a shared meridian stays shared.
    for origin in (-180, 0):
        for edge in (origin, origin + 360):
            result = []
            for x, offsets in zip(paths, turns, strict=True):
                # Decide membership before shifting. A longitude just west
                # of Greenwich can round to 360 without touching Greenwich.
                shifts = np.zeros(len(x), dtype=np.int64)
                shifts[x < origin] = 360
                shifts[x > origin + 360] = -360
                shifts[x == origin] = edge - origin
                shifts[x == origin + 360] = edge - origin - 360
                if not np.array_equal(shifts - shifts[0], offsets):
                    break
                result.append(shifts)
            else:
                return origin, result
    raise ValueError('a date-line boundary cannot also cross Greenwich')


def planar_coordinates(paths: Sequence[np.ndarray]) -> tuple[np.ndarray, int]:
    """Place paths on one plane without rounding any source longitude.

    Args:
        paths: Ordered N-by-2 arrays of longitude and latitude in degrees.
            Each ring, line or isolated point is a separate array.

    Returns:
        Concatenated coordinates in input order and the meridian subtracted
        from the aligned longitudes. The input arrays are unchanged.

    Raises:
        ValueError: No common grid preserves the edges and vertices.
    """
    origin, offsets = align_longitudes([path[:, 0] for path in paths])
    xy = np.concatenate(paths)
    x = xy[:, 0]
    turns = np.concatenate(offsets)
    # Near the date line, subtracting 180 from eastern longitudes and adding
    # 180 to western ones keeps both sides exact. Near Greenwich a different
    # meridian may be needed. Choose once for the whole operation.
    for centre in (0,) if origin == -180 else (180, 0, 360):
        shifts = turns - centre
        moved = x + shifts
        if np.array_equal(moved - shifts, x):
            xy[:, 0] = moved
            return xy, centre
    raise ValueError('cannot align source vertices exactly on one longitude grid')


def signed_longitudes(x: np.ndarray, centre: int) -> np.ndarray:
    """Restore signed longitudes from a reversible planar operation.

    Args:
        x: Longitudes relative to the working meridian in degrees.
        centre: Meridian returned by planar_coordinates.

    Returns:
        Longitudes in the signed WGS84 range, without a rounded intermediate.
    """
    return x + np.where(x > 180 - centre, centre - 360, centre)


def point_on_grid(
    point: Sequence[float], section: LineString, origin: LongitudeOrigin
) -> tuple[float, float]:
    """Use the same representation of a meridian as the line being trimmed.

    Args:
        point: Source endpoint as longitude and latitude.
        section: Line in the working grid.
        origin: Western edge of that grid in degrees.

    Returns:
        Longitude and latitude on the section's side of the grid edge.
    """
    x = longitude_in_range(point[0], origin)
    if point[0] in (origin, origin + 360):
        x = min(
            (origin, origin + 360),
            key=lambda edge: section.distance(Point(edge, point[1])),
        )
    return x, point[1]


def signed_path(
    source: Sequence[tuple[float, ...]], aligned: Sequence[tuple[float, ...]]
) -> list[tuple[float, ...]]:
    """Encode a continuous date-line path as signed WGS84 vertices.

    Args:
        source: Retained original vertices and cuts in traversal order.
        aligned: Corresponding points on the continuous 0 to 360 grid.

    Returns:
        Signed vertices, inserting a midpoint only to preserve the direction
        of an exact half-turn.
    """
    result: list[tuple[float, ...]] = []
    for i, (x, y) in enumerate(source):
        lon = longitude_in_range(x, -180)
        if abs(lon) == 180:
            lon = aligned[i][0]
        if i and abs(lon - result[-1][0]) == 180:
            # A half-turn from 90 to 270 goes east. Its signed endpoints
            # alone would send the map west through Greenwich.
            before, latitude = aligned[i - 1]
            previous = result[-1][0]
            if (aligned[i][0] > before) != (
                lon + longitude_shift(previous, lon) > previous
            ):
                result.append(
                    (
                        longitude_in_range((before + aligned[i][0]) / 2, -180),
                        (latitude + y) / 2,
                    )
                )
        result.append((lon, y))
    return result


def split_dateline(points: Sequence[Sequence[float]]) -> list[list[list[float]]]:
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
        offset += longitude_shift(previous, x)
        if x > 180 - offset or x < -180 - offset:
            edge = 180.0 if x > 180 - offset else -180.0
            offset -= 2 * edge
            start, latitude = parts[-1][-1]
            if start != edge:
                segment = LineString(
                    [
                        (longitude_in_range(start, 0), latitude),
                        (longitude_in_range(x, 0), y),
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


def unit_sphere(latitudes: ArrayLike, longitudes: ArrayLike) -> np.ndarray:
    """Convert paired coordinates into Cartesian positions on a unit sphere.

    Args:
        latitudes: Latitudes in degrees.
        longitudes: Matching longitudes in degrees.

    Returns:
        N-by-3 float array, one XYZ position per input point.
    """
    lat, lon = np.deg2rad(latitudes), np.deg2rad(longitudes)
    cosine = np.cos(lat)
    return np.column_stack((cosine * np.cos(lon), cosine * np.sin(lon), np.sin(lat)))


def geodesic_distance(first: Sequence[float], second: Sequence[float]) -> float:
    """Measure the shortest distance along the WGS84 surface.

    Args:
        first: First point as (longitude, latitude) in degrees.
        second: Second point in the same format.

    Returns:
        Distance in metres. Coincident points are zero metres apart.

    Raises:
        ValueError: The coordinates do not yield a finite distance.
    """
    lon1, lat1 = first
    lon2, lat2 = second
    value = _GEOD.inv(lon1, lat1, lon2, lat2)[2]
    if not math.isfinite(value):
        raise ValueError("invalid WGS84 coordinates")
    return value


def geodesic_length(points: Sequence[Sequence[float]]) -> float:
    """Measure a path on WGS84, including each intermediate vertex.

    Args:
        points: Ordered longitude and latitude pairs in degrees.

    Returns:
        Total geodesic length of the consecutive edges in metres.
    """
    lon, lat = np.asarray(points, dtype=np.float64).T
    return float(_GEOD.line_length(lon, lat))


def geodesic_distances(
    lon1: ArrayLike, lat1: ArrayLike, lon2: ArrayLike, lat2: ArrayLike
) -> NDArray[np.float64]:
    """Measure WGS84 surface distances for pairs of points.

    Args:
        lon1: Starting longitudes in degrees.
        lat1: Starting latitudes in degrees.
        lon2: Ending longitudes in degrees.
        lat2: Ending latitudes in degrees.

    Returns:
        A float64 array of distances in metres, in the common broadcast shape
        of the four inputs. For example, length-N starting arrays and scalar
        ending coordinates give N distances to the same point.

    Raises:
        ValueError: The inputs cannot be broadcast to a common shape or a
            pair of coordinates does not yield a finite distance.
    """
    lon1, lat1, lon2, lat2 = np.broadcast_arrays(lon1, lat1, lon2, lat2)
    distances = np.asarray(_GEOD.inv(lon1, lat1, lon2, lat2)[2], dtype=np.float64)
    if not np.isfinite(distances).all():
        raise ValueError("invalid WGS84 coordinates")
    return distances


def geodesic(
    first: Sequence[float],
    last: Sequence[float],
    max_step_m: float,
) -> list[tuple[float, float]]:
    """Sample points along a shortest path on the WGS84 surface.

    Args:
        first: Starting (longitude, latitude) in degrees.
        last: Ending (longitude, latitude) in degrees.
        max_step_m: Largest distance allowed between adjacent points, in metres.

    Returns:
        (longitude, latitude) pairs in path order, including both endpoints.

    Raises:
        ValueError: Spacing is nonpositive or nonfinite, or the endpoints
            coincide or do not define a finite path.
    """
    if not math.isfinite(max_step_m) or max_step_m <= 0:
        raise ValueError("positive geodesic spacing is required")
    lon1, lat1 = first
    lon2, lat2 = last
    azimuth, _, length = _GEOD.inv(lon1, lat1, lon2, lat2)
    if not math.isfinite(length) or length == 0:
        raise ValueError("distinct finite connector endpoints are required")
    count = max(1, math.ceil(length / max_step_m))
    return (
        [(lon1, lat1)]
        + [
            _GEOD.fwd(lon1, lat1, azimuth, length * i / count)[:2]
            for i in range(1, count)
        ]
        + [(lon2, lat2)]
    )
