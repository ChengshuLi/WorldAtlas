"""Measure distances and sample paths on the WGS84 ellipsoid."""

import math
from collections.abc import Iterable, Sequence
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
    return Fraction(float(x)) + shift, Fraction(float(y))


def longitude_copies(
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


def longitudes_near_crop(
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
        for x, _ in longitude_copies(longitude_key(point))
        if west - 180 <= x <= east + 180
    ]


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


class LongitudePath:
    """Keep source longitudes paired with the whole turns along their path."""

    def __init__(self, x: NDArray[np.float64]) -> None:
        """Follow the path once without rounding its longitudes.

        Args:
            x: Source longitudes in degrees, in vertex order.
        """
        self.x = x
        # Only spans that could reach half a turn need a scalar decision.
        offsets = np.zeros(len(x), dtype=np.int64)
        for i in np.flatnonzero(np.abs(np.diff(x)) >= 180):
            offsets[i + 1] = longitude_shift(x[i], x[i + 1])
        self.offsets = offsets.cumsum()


def align_longitudes(
    paths: Sequence[LongitudePath], *, fixed_longitudes: Iterable[float] | None = None
) -> tuple[LongitudeOrigin, list[NDArray[np.int64]]]:
    """Place lines or polygon rings on one continuous longitude grid.

    Args:
        paths: Source longitudes with their cumulative offsets in degrees.
        fixed_longitudes: Coordinates that must stay on the signed grid.
            These can be unordered vertices of a native terrain graph.

    Returns:
        Western grid edge and whole-turn offsets to add to each path.
        An entire path moves together, including any run on a meridian.

    Raises:
        ValueError: Neither supported grid keeps every path continuous.
    """
    # Only vertices on a grid edge constrain which copy all paths must use.
    fixed_edges = (
        set()
        if fixed_longitudes is None
        else {x for x in fixed_longitudes if abs(x) == 180}
    )
    for origin in (-180, 0):
        if origin == 0 and fixed_longitudes is not None:
            raise ValueError('native terrain requires a common signed longitude grid')
        for edge in (origin, origin + 360):
            if fixed_edges and fixed_edges != {edge}:
                continue
            result = []
            for path in paths:
                x = path.x
                # Decide membership before shifting. A longitude just west
                # of Greenwich can round to 360 without touching Greenwich.
                shifts = np.zeros(len(x), dtype=np.int64)
                shifts[x < origin] = 360
                shifts[x > origin + 360] = -360
                shifts[x == origin] = edge - origin
                shifts[x == origin + 360] = edge - origin - 360
                if not np.array_equal(shifts - shifts[0], path.offsets):
                    break
                result.append(shifts)
            else:
                return origin, result
    raise ValueError('a date-line boundary cannot also cross Greenwich')


def longitude_key(point: Sequence[float]) -> tuple[float, float]:
    """Identify equivalent signed coordinates for ordering and comparisons.

    Args:
        point: WGS84 longitude and latitude in degrees.

    Returns:
        A common sort key for both signs of the date line.
    """
    x, y = point
    return (-180.0 if x == 180 else x), y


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


def section_vertices(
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
        lon = longitude_in_range(x, -180)
        if lon == 0 or abs(lon) == 180:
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


def sign_meridians(longitudes: NDArray[np.float64]) -> None:
    """Use one date-line sign for the entire retained boundary in place.

    Args:
        longitudes: Joined section longitudes with Greenwich still at
            its location on the continuous grid.
    """
    # A half-turn between 180 and 360 must become −180 to 0. The shared
    # vertex at 180 may have come from the preceding section.
    greenwich = longitudes == 360
    if greenwich.any():
        longitudes[longitudes == 180] = -180
        longitudes[greenwich] = 0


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
