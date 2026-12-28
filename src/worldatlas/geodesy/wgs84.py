"""Measure distances and sample paths on the WGS84 ellipsoid."""

import math
from collections.abc import Iterator, Sequence
from fractions import Fraction
from typing import Literal, cast

import numpy as np
from numpy.typing import ArrayLike, NDArray
from pyproj import Geod, Transformer
from shapely import get_coordinates, get_rings, set_coordinates
from shapely.affinity import translate
from shapely.geometry import LineString, Point, Polygon
from shapely.geometry.base import BaseGeometry

_GEOD = Geod(ellps="WGS84")
_TO_ECEF = Transformer.from_crs(4979, 4978, always_xy=True)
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
    """Check whether a source shape needs no longitude alignment.

    Args:
        geometry: Source line or polygon before alignment.

    Returns:
        True if the entire shape lies within one unambiguous longitude span.
    """
    west, _, east, _ = geometry.bounds
    return fits_signed_range(west, east)


def fits_signed_range(west: float, east: float) -> bool:
    """Check whether the longitude range alone rules out a shift.

    Args:
        west: Minimum source longitude in degrees.
        east: Maximum source longitude in degrees.

    Returns:
        True when no edge can reach half a turn or touch either copy of 180°.
        Wider shapes need a decision for each edge.
    """
    return -180 < west and east < 180 and east - west < 180


def signed_grid_shifts(west: float, east: float) -> Iterator[int]:
    """Find the longitude shifts for a closed query on the signed grid.

    Args:
        west: Minimum longitude in degrees.
        east: Maximum longitude in degrees.

    Yields:
        Zero and the whole turns needed to include both signs of 180°.
    """
    yield 0
    if west <= -180:
        yield 360
    if east >= 180:
        yield -360


def signed_grid_copies[T: BaseGeometry](shape: T) -> Iterator[T]:
    """Place a continuous shape on each turn that touches the signed grid.

    Args:
        shape: WGS84 geometry, possibly extending past a projected crop edge.

    Yields:
        The original shape and a copy shifted one turn at either edge.
        Keeping the whole shape preserves direction at a stream contact.
    """
    west, _, east, _ = shape.bounds
    for shift in signed_grid_shifts(west, east):
        yield translate(shape, xoff=shift) if shift else shape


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


def shifts_on_grid(
    paths: Sequence[LongitudePath], origin: LongitudeOrigin
) -> list[NDArray[np.int64]] | None:
    """Find whole turns that preserve every path on a specific grid.

    Args:
        paths: Source longitudes and the turns along each path.
        origin: Western grid edge in degrees.

    Returns:
        One array of shifts per path, or None if the grid would split a path
        or separate a shared meridian.
    """
    # Test the two equivalent copies of a grid edge. Use the same copy
    # for all paths so that a shared meridian stays shared.
    for edge in (origin, origin + 360):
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
            return result
    return None


def align_longitudes(
    paths: Sequence[LongitudePath],
) -> tuple[LongitudeOrigin, list[NDArray[np.int64]]]:
    """Place lines or polygon rings on one continuous longitude grid.

    Args:
        paths: Source longitudes with their cumulative offsets in degrees.

    Returns:
        Western grid edge and whole-turn offsets to add to each path.
        An entire path moves together, including any run on a meridian.

    Raises:
        ValueError: Neither supported grid keeps every path continuous.
    """
    for origin in (-180, 0):
        shifts = shifts_on_grid(paths, origin)
        if shifts is not None:
            return origin, shifts
    raise ValueError('a date-line boundary cannot also cross Greenwich')


def source_polygon_copies(polygon: Polygon) -> Iterator[Polygon]:
    """Place a provider polygon and its holes on each turn of the signed grid.

    Args:
        polygon: One provider polygon in WGS84 degrees.

    Yields:
        Continuous copies in WGS84 degrees for stream contacts and terrain
        lookups. A ring enclosing a pole keeps its published closure.

    Raises:
        ValueError: The rings cannot be placed on a common grid.
    """
    if fits_signed_grid(polygon):
        yield polygon
        return
    rings = [get_coordinates(ring) for ring in get_rings(polygon)]
    paths = [LongitudePath(ring[:, 0]) for ring in rings]
    # Preserve continuous outlines, polar closures and full-width rectangles.
    if (
        not any(path.offsets.any() for path in paths)
        or paths[0].offsets[-1]
        or np.all(np.abs(paths[0].x) == 180)
    ):
        yield from signed_grid_copies(polygon)
        return

    _, shifts = align_longitudes(paths)
    turns = np.concatenate(shifts)
    xy = np.concatenate(rings)
    original = xy[:, 0].copy()
    aligned = original + turns
    for shift in signed_grid_shifts(aligned.min(), aligned.max()):
        # Combine integer offsets first. Adding and subtracting 360° separately
        # can move a bank away from a stream that starts exactly on it.
        xy[:, 0] = original + (turns + shift)
        yield set_coordinates(polygon, xy)


def longitude_key(point: Sequence[float]) -> tuple[float, float]:
    """Identify equivalent signed coordinates for ordering and comparisons.

    Args:
        point: WGS84 longitude and latitude in degrees.

    Returns:
        A common sort key for both signs of the date line.
    """
    x, y = point
    return (-180.0 if x == 180 else x), y


def on_native_meridian(point: Sequence[float], reference: float) -> tuple[float, float]:
    """Use the native terrain edge's sign for a point exactly on the date line.

    Args:
        point: Signed WGS84 longitude and latitude in degrees.
        reference: Longitude of a nearby vertex on the native grid.

    Returns:
        The original point with the local spelling of the date line.
    """
    x, y = longitude_key(point)
    return (180.0 if x == -180 and reference > 0 else x), y


def grid_edge(x: np.ndarray, turns: np.ndarray, origin: LongitudeOrigin) -> int | None:
    """Locate a path's copy of the meridian at the edge of its grid.

    Args:
        x: Original longitudes in degrees.
        turns: Whole-turn offsets chosen by align_longitudes.
        origin: Western edge of the grid in degrees.

    Returns:
        The edge the path touches, or None if it stays in the interior.
        Test the original values so rounding cannot create a contact.
    """
    hits = np.flatnonzero((x == origin) | (x == origin + 360))
    if not len(hits):
        return None
    i = hits[0]
    return int(x[i] + turns[i])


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


def ecef_points(longitudes: ArrayLike, latitudes: ArrayLike) -> NDArray[np.float64]:
    """Convert WGS84 surface points to Earth-centred, Earth-fixed (ECEF) coordinates.

    Args:
        longitudes: N longitudes in degrees.
        latitudes: N matching geodetic latitudes in degrees.

    Returns:
        An N-by-3 array of (x, y, z) positions in metres at zero ellipsoidal height.
    """
    heights = np.zeros_like(latitudes, dtype=np.float64)
    return np.column_stack(_TO_ECEF.transform(longitudes, latitudes, heights))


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
