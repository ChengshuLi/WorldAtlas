"""Resolve joins and assemble boundary sections into a continuous WGS84 line."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from itertools import pairwise
from typing import TYPE_CHECKING, NamedTuple, TypedDict, cast

import numpy as np
from shapely import distance, get_coordinates, linestrings, remove_repeated_points
from shapely import intersection as intersect_geometries
from shapely.geometry import LineString, Point
from shapely.geometry.base import BaseGeometry, BaseMultipartGeometry
from shapely.ops import nearest_points
from shapely.strtree import STRtree

from worldatlas.geodesy.geojson import GeoJSONLineString
from worldatlas.geodesy.wgs84 import (
    LongitudeOrigin,
    geodesic,
    geodesic_distance,
    geodesic_distances,
    geodesic_length,
    has_longitude_jump,
    longitude_in_range,
    longitude_shift,
)

if TYPE_CHECKING:
    from worldatlas.source_imports.watersheds.boundary import Divide


@dataclass
class Join:
    """Remember where two boundary sections meet.

    A join in the middle of a terrain edge stores that edge so the route
    can start at the exact meeting point.

    Args:
        point: WGS84 longitude and latitude of the join.
        edges: Optional mapping from each participating divide to its edge ID.
        vertex: Explicit position on the section being trimmed, when selected by index.
    """

    point: tuple[float, float]
    edges: dict[Divide, tuple[tuple[int, int], tuple[int, int]]] = field(
        default_factory=dict
    )
    vertex: int | None = None


def _join_candidate_points(geometry: BaseGeometry) -> list[tuple[float, float]]:
    """Collect possible meeting points from an intersection.

    Args:
        geometry: Intersection of two boundary lines.

    Returns:
        Isolated crossings and endpoints of each shared segment, including
        source vertices inside a longer overlap.
    """
    if geometry.is_empty:
        return []
    if geometry.geom_type == 'Point':
        x, y = geometry.coords[0]
        return [(x, y)]
    if geometry.geom_type == 'LineString':
        start, end = geometry.coords[0], geometry.coords[-1]
        return [(x, y) for x, y in (start, end)]
    return [
        point
        for part in cast(BaseMultipartGeometry, geometry).geoms
        for point in _join_candidate_points(part)
    ]


def choose_intersection_join(
    left: LineString | Divide, right: LineString | Divide, near: Sequence[float]
) -> Join:
    """Pick the meeting point closest to the coordinate given in the recipe.

    A line can cross a divide twice. The nearby coordinate tells us which
    crossing to use. If it lands inside a divide edge, save the exact
    point and the edge so the route can start there.

    Args:
        left: First source line or divide graph.
        right: Second source line or divide graph.
        near: WGS84 point used to choose among the intersections.

    Returns:
        The chosen point and its edge on each participating divide.

    Raises:
        ValueError: The two sections have no intersection.
    """
    first, second = Section(left), Section(right)
    align_sections((first, second))
    return section_join(first, second, near)


def section_join(first: Section, second: Section, near: Sequence[float]) -> Join:
    """Choose a join between two sections already on the same grid.

    Args:
        first: First aligned section.
        second: Second aligned section.
        near: Signed WGS84 hint for choosing a meeting point.

    Returns:
        The nearest crossing or shared segment endpoint and its divide edges.

    Raises:
        ValueError: The two sections have no intersection.
    """
    left, right = first.path, second.path
    if isinstance(left, LineString) and not isinstance(right, LineString):
        left, right = right, left
    if not isinstance(left, LineString):
        edges, lines = left.edge_ids_and_lines()
        if not isinstance(right, LineString):
            other_edges, other_lines = right.edge_ids_and_lines()
            rows, columns = STRtree(other_lines).query(lines, predicate='intersects')
            hits = intersect_geometries(lines[rows], other_lines[columns])
            candidates = [
                Join(point, {left: edges[i], right: other_edges[j]})
                for i, j, hit in zip(rows, columns, hits, strict=True)
                for point in _join_candidate_points(hit)
            ]
        else:
            indices = STRtree(lines).query(right, predicate='intersects')
            hits = intersect_geometries(lines[indices], right)
            candidates = [
                Join(point, {left: edges[i]})
                for i, hit in zip(indices, hits, strict=True)
                for point in _join_candidate_points(hit)
            ]
    elif first.original is not None and second.original is not None:
        candidates = [Join(point) for point in _grid_contacts(first, second)]
    else:
        hit = left.intersection(cast(LineString, right))
        candidates = [Join(point) for point in _join_candidate_points(hit)]
    if not candidates:
        raise ValueError('adjacent sections have no source-supported intersection')
    return min(
        candidates, key=lambda join: (geodesic_distance(join.point, near), join.point)
    )


class _WaypointAttachments(TypedDict):
    """Record the part of the old divide replaced by an ordered set of points."""

    first: int
    last: int
    points: list[tuple[float, ...]]


def _nearest_waypoint_attachments(
    coordinates: np.ndarray, points: Sequence[Sequence[float]]
) -> list[_WaypointAttachments]:
    """Find the initial span of the divide to replace for each waypoint.

    Args:
        coordinates: Original (longitude, latitude) pairs in line order.
        points: Reviewed points in their intended order along that line.

    Returns:
        One span per waypoint, with inclusive indices into the original
        coordinate array. A waypoint on a vertex can use that vertex twice.

    Raises:
        ValueError: A waypoint is invalid or goes backward along the line.
    """
    groups: list[_WaypointAttachments] = []
    previous = -1
    for point in points:
        point = tuple(map(float, point))
        if (
            len(point) != 2
            or not np.isfinite(point).all()
            or abs(point[0]) > 180
            or abs(point[1]) > 90
        ):
            raise ValueError('waypoints require finite WGS84 coordinates')
        lengths = geodesic_distances(
            coordinates[:, 0], coordinates[:, 1], point[0], point[1]
        )
        index = int(np.argmin(lengths))
        if index < previous:
            raise ValueError('waypoints must follow the ordered divide')
        previous = index
        # A waypoint already on a saved corner can use that corner for
        # both attachments. Otherwise start with the neighboring corners.
        first, last = (
            (index, index)
            if tuple(coordinates[index]) == point
            else (max(0, index - 1), min(len(coordinates) - 1, index + 1))
        )
        groups.append({'first': first, 'last': last, 'points': [point]})
    return groups


class WaypointConnector(TypedDict):
    """Describe a geodesic detour through one or more waypoints on the divide."""

    points: list[list[float]]
    start: list[float]
    end: list[float]
    length_m: float


class WaypointConnection(TypedDict):
    """List the detours added to one boundary section."""

    waypoints: list[WaypointConnector]


def _line_edges(starts: np.ndarray, ends: np.ndarray) -> np.ndarray:
    """Create straight edges in source order.

    Args:
        starts: N-by-2 array of starting vertices.
        ends: N-by-2 array of corresponding ending vertices.

    Returns:
        One Shapely line per pair of vertices.
    """
    return cast(np.ndarray, linestrings(np.stack((starts, ends), axis=1)))


def route_line_through_waypoints(
    line: LineString, points: Sequence[Sequence[float]], max_step_m: float
) -> tuple[LineString, list[WaypointConnector]]:
    """Make the divide pass through the points named in the recipe.

    Say the divide runs A–B–C–D and we want to pass through P near B.
    Choose two points on the divide and draw a new stretch through P.
    If that stretch cuts the old divide farther away, move the
    attachments outward until the cut falls inside the part being replaced.

    Args:
        line: The ordered divide line to modify.
        points: WGS84 waypoints in their intended order along the divide.
        max_step_m: Maximum spacing between samples on the added geodesics.

    Returns:
        The connected line and a report of chosen attachments and connector lengths.

    Raises:
        ValueError: The waypoints are invalid, out of order, or produce a self-crossing line.
    """
    if not math.isfinite(max_step_m) or max_step_m <= 0:
        raise ValueError('positive geodesic spacing is required')
    coordinates = np.asarray(line.coords)
    groups = _nearest_waypoint_attachments(coordinates, points)
    edges = _line_edges(coordinates[:-1], coordinates[1:])
    tree = STRtree(edges)

    def connector(group: _WaypointAttachments) -> list[tuple[float, ...]]:
        """Join a group of waypoints to their attachments on the divide.

        Args:
            group: Attachment indices and intermediate points.

        Returns:
            Longitude and latitude pairs along the sampled connections.
        """
        chain = [
            tuple(coordinates[group['first']]),
            *group['points'],
            tuple(coordinates[group['last']]),
        ]
        result = [chain[0]]
        for first, last in pairwise(chain):
            if first != last:
                result.extend(geodesic(first, last, max_step_m)[1:])
        return result

    changed = True
    while changed:
        changed = False
        for group in groups:
            curve = connector(group)
            geometry = LineString(curve) if len(curve) > 1 else Point(curve[0])
            first, last = group['first'], group['last']
            for index in tree.query(geometry, predicate='intersects'):
                index = int(index)
                if first <= index < last:
                    continue
                allowed = Point(coordinates[first if index < first else last])
                if edges[index].intersection(geometry).difference(allowed).is_empty:
                    continue
                # Replace the old edge we crossed as well. Leaving it in
                # place could make the finished line cross itself.
                group['first'] = min(group['first'], index)
                group['last'] = max(group['last'], index + 1)
            changed |= (first, last) != (group['first'], group['last'])
        merged = []
        for group in groups:
            # If two replacements touch or overlap, use one connector
            # through both sets of waypoints in recipe order.
            if merged and merged[-1]['last'] >= group['first']:
                merged[-1]['first'] = min(merged[-1]['first'], group['first'])
                merged[-1]['last'] = max(merged[-1]['last'], group['last'])
                merged[-1]['points'].extend(group['points'])
                changed = True
            else:
                merged.append(group)
        groups = merged
    result, position = [], 0
    receipts: list[WaypointConnector] = []
    for group in groups:
        curve = connector(group)
        result.extend(map(tuple, coordinates[position : group['first'] + 1]))
        result.extend(curve[1:])
        position = group['last'] + 1
        receipts.append(
            {
                'points': [list(p) for p in group['points']],
                'start': list(curve[0]),
                'end': list(curve[-1]),
                'length_m': geodesic_length(curve),
            }
        )
    result.extend(map(tuple, coordinates[position:]))
    connected = LineString(result)
    if not connected.is_simple:
        raise ValueError(
            'geographic waypoint connections do not form a simple ordered line'
        )
    return connected, receipts


class _LinePosition(NamedTuple):
    """Order cuts by vertex, then by position along the following edge."""

    vertex: int
    inside_edge: bool = False
    order: float = 0.0


def _line_position(
    xy: np.ndarray,
    point: tuple[float, float],
    join: Join | None = None,
    source_x: np.ndarray | None = None,
) -> _LinePosition:
    """Locate a point on a line in source order.

    Args:
        xy: N-by-2 coordinates on the working longitude grid.
        point: Join or projected arc hint on that grid.
        join: Original endpoint or intersection, absent for an arc hint.
        source_x: Exact signed source longitudes for a date-line section.

    Returns:
        The exact vertex or the preceding vertex and order within its edge.
    """
    if join is not None and join.vertex is not None:
        return _LinePosition(join.vertex)
    offsets = xy - point
    if source_x is not None and join is not None and -180 < join.point[0] <= 0:
        # Subtract on the signed side before a 360° shift can erase the
        # separation between a join and a nearby source vertex.
        same_side = xy[:, 0] > 180 if point[0] > 180 else xy[:, 0] == 0
        offsets[same_side, 0] = source_x[same_side] - join.point[0]
    bounds = np.abs(offsets).sum(axis=1)
    nearest = int(bounds.argmin())
    radius = bounds[nearest]
    if radius == 0:
        return _LinePosition(nearest)

    # The nearest edge is at most as far away as any vertex. Use the
    # vertex's Manhattan distance as a conservative search radius, then
    # compare exact distances only for edges whose bounds meet the square.
    low = np.minimum(offsets[:-1], offsets[1:])
    high = np.maximum(offsets[:-1], offsets[1:])
    candidates = np.flatnonzero(((low <= radius) & (high >= -radius)).all(axis=1))
    edges = _line_edges(offsets[candidates], offsets[candidates + 1])
    index = int(candidates[np.argmin(distance(edges, Point(0, 0)))])
    # Order points on this edge by its dominant coordinate. Converting to
    # distance from either end can round distinct crossings to the same value.
    delta = xy[index + 1] - xy[index]
    axis = int(np.argmax(np.abs(delta)))
    coordinate = point[axis]
    order = coordinate if delta[axis] > 0 else -coordinate
    return _LinePosition(index, inside_edge=True, order=order)


def align_sections(sections: Sequence[Section]) -> LongitudeOrigin:
    """Align a route once for its intersections and cuts.

    Args:
        sections: Resolved sections to align in place. Retain original lines
            when shifting to the date-line grid.

    Returns:
        Western edge of the chosen longitude grid in degrees.

    Raises:
        ValueError: The lines cannot share a continuous working grid.
    """
    lines = [section.path for section in sections]
    # Prefer signed longitudes. Try both copies of a grid edge for lines
    # that touch or follow the meridian before changing grids.
    for origin in (-180, 0):
        for edge in (origin, origin + 360):
            paths = _lines_on_grid(lines, origin, edge)
            if paths is None:
                continue
            for section, path in zip(sections, paths, strict=True):
                if origin == 0 and isinstance(section.path, LineString):
                    section.original = section.path
                section.path = path
            return origin
    raise ValueError('a date-line boundary cannot also cross Greenwich')


def _lines_on_grid(
    lines: Sequence[LineString | Divide], origin: LongitudeOrigin, edge: int
) -> list[LineString | Divide] | None:
    """Align all source vertices without changing the path between them.

    Args:
        lines: Original source lines and native divide graphs.
        origin: Western edge of the grid in degrees.
        edge: Common longitude for vertices on either edge of the grid.

    Returns:
        Aligned lines, or None if a segment would jump across the grid.
    """
    aligned: list[LineString | Divide] = []
    for line in lines:
        if not isinstance(line, LineString):
            if origin == 0:
                raise ValueError('a native terrain divide requires signed longitudes')
            aligned.append(line)
            continue
        low, _, high, _ = line.bounds
        if origin < low and high < origin + 360 and high - low < 180:
            aligned.append(line)
            continue
        xy = get_coordinates(line)
        x = longitude_in_range(xy[:, 0], origin)
        x[(x == origin) | (x == origin + 360)] = edge
        if has_longitude_jump(x, xy[:, 0]):
            return None
        xy[:, 0] = x
        aligned.append(LineString(xy))
    return aligned


def point_on_grid(
    point: Sequence[float], section: LineString | Divide, origin: LongitudeOrigin
) -> tuple[float, float]:
    """Use the same representation of a meridian as the line being trimmed.

    Args:
        point: Source endpoint or arc hint as longitude and latitude.
        section: Line or divide in the working grid.
        origin: Western edge of that grid in degrees.

    Returns:
        Longitude and latitude on the section's side of the grid edge.
    """
    x = longitude_in_range(point[0], origin)
    if isinstance(section, LineString) and x in (origin, origin + 360):
        # An arc hint can lie just off the line. Use the closer copy of
        # the meridian for the same planar projection used when trimming.
        x = min(
            (origin, origin + 360),
            key=lambda edge: section.distance(Point(edge, point[1])),
        )
    return x, point[1]


class Waypoints(NamedTuple):
    """Locate the source points and sampling interval for a divide detour."""

    points: list[tuple[float, float]]
    max_step_m: float


@dataclass
class Section:
    """Keep a resolved path with its source name, ring hint or divide waypoints."""

    path: LineString | Divide
    source: str | None = None
    arc_through: Sequence[float] | None = None
    waypoints: Waypoints | None = None
    original: LineString | None = None
    connector_start: int | None = None


type _ExactPoint = tuple[Fraction, Fraction]


def _exact_point(source: np.ndarray, aligned_x: float) -> _ExactPoint:
    """Apply a whole-turn shift without rounding a source longitude.

    Args:
        source: Original longitude and latitude in degrees.
        aligned_x: Copy of the longitude on the continuous working grid.

    Returns:
        Exact coordinates on that copy of the grid.
    """
    x, y = source
    return Fraction(x) + longitude_shift(aligned_x, x), Fraction(y)


def _edge_contacts(
    a: _ExactPoint, b: _ExactPoint, c: _ExactPoint, d: _ExactPoint
) -> set[_ExactPoint]:
    """Intersect two closed edges before rounding any constructed vertex.

    Args:
        a: Start of the first edge.
        b: End of the first edge.
        c: Start of the second edge.
        d: End of the second edge, equal to c for a point query.

    Returns:
        An isolated contact, both ends of an overlap, or an empty set.
    """
    # Solve a + t (b - a) = c + u (d - c) on the two unit intervals.
    dx, dy = b[0] - a[0], b[1] - a[1]
    ex, ey = d[0] - c[0], d[1] - c[1]
    x, y = c[0] - a[0], c[1] - a[1]
    det = dx * ey - dy * ex
    t, u = x * ey - y * ex, x * dy - y * dx
    if det:
        t /= det
        if 0 <= t <= 1 and 0 <= u / det <= 1:
            return {(a[0] + dx * t, a[1] + dy * t)}
        return set()
    if t or u:
        return set()
    # Lexicographic order follows any straight segment, including a vertical one.
    first = max(min(a, b), min(c, d))
    last = min(max(a, b), max(c, d))
    return {first, last} if first <= last else set()


def _grid_contacts(
    first: Section, second: Section | tuple[float, float]
) -> set[tuple[float, float]]:
    """Find contacts on the continuous date-line grid using original edges.

    The spatial index only filters bounding boxes. The shifted doubles can
    hide a gap, and cutting at 180° first can move a sloping edge.

    Args:
        first: Aligned path with its original coordinates.
        second: Another such path or a point in signed degrees.

    Returns:
        Source contacts rounded once, after returning to signed longitude.
    """
    left = get_coordinates(cast(LineString, first.path))
    source = get_coordinates(cast(LineString, first.original))
    tree = STRtree(_line_edges(left[:-1], left[1:]))
    if isinstance(second, Section):
        right = get_coordinates(cast(LineString, second.path))
        other = get_coordinates(cast(LineString, second.original))
        queries = _line_edges(right[:-1], right[1:])
    else:
        point = point_on_grid(second, first.path, 0)
        right = np.array([point, point])
        other = np.array([second, second])
        queries = np.array([Point(point)])
    contacts: set[_ExactPoint] = set()
    for j, i in tree.query(queries).T:
        contacts.update(
            _edge_contacts(
                _exact_point(source[i], left[i, 0]),
                _exact_point(source[i + 1], left[i + 1, 0]),
                _exact_point(other[j], right[j, 0]),
                _exact_point(other[j + 1], right[j + 1, 0]),
            )
        )
    return {(float(longitude_in_range(x, -180)), float(y)) for x, y in contacts}


def covers_point(
    section: Section, point: tuple[float, float], origin: LongitudeOrigin
) -> bool:
    """Check a separately selected endpoint against the uncut source.

    Args:
        section: Aligned line being trimmed.
        point: Signed source endpoint in degrees.
        origin: Western edge of the working grid.

    Returns:
        Whether the source passes through the endpoint.
    """
    if section.original is not None:
        return bool(_grid_contacts(section, point))
    path = cast(LineString, section.path)
    return path.covers(Point(point_on_grid(point, path, origin)))


class AssembledLine(NamedTuple):
    """Return the finished geometry, followed source lines and divide detours."""

    geometry: GeoJSONLineString
    followed_sources: list[LineString]
    connections: dict[str, WaypointConnection]
    connector_lengths: dict[int, float]


def _record_longitude(
    originals: dict[tuple[float, float], float], x: float, y: float, source_x: float
) -> None:
    """Preserve a retained vertex's signed longitude on the shifted grid.

    Args:
        originals: Update the mapping from working coordinates to longitude.
        x: Longitude on the continuous grid in degrees.
        y: Latitude in degrees.
        source_x: Exact signed longitude before alignment.

    Raises:
        ValueError: Two distinct longitudes would become the same vertex.
    """
    if -180 < source_x <= 0 and originals.setdefault((x, y), source_x) != source_x:
        raise ValueError('distinct vertices coincide on the working grid')


def _trim_line(
    line: LineString,
    first: Join,
    last: Join,
    through: Sequence[float] | None,
    origin: LongitudeOrigin,
    original: LineString | None,
    originals: dict[tuple[float, float], float],
) -> tuple[list[tuple[float, ...]], _LinePosition, _LinePosition]:
    """Cut an aligned line by index so short edges survive long paths.

    Args:
        line: Aligned source line, flow path or geodesic.
        first: Starting join before longitude alignment.
        last: Ending join before longitude alignment.
        through: Optional signed arc hint.
        origin: Western edge of the working grid in degrees.
        original: Unshifted source when working across the date line.
        originals: Record signed longitudes for restoring the final geometry.

    Returns:
        Clipped coordinates and their start and end positions in source order.

    Raises:
        ValueError: The cut is empty, the hint is ambiguous or shifting collapses
            distinct vertices.
    """
    xy = get_coordinates(line)
    source_x = (
        longitude_in_range(get_coordinates(original)[:, 0], -180)
        if original is not None
        else None
    )
    start_point = point_on_grid(first.point, line, origin)
    end_point = point_on_grid(last.point, line, origin)
    if source_x is not None:
        _record_longitude(originals, *start_point, first.point[0])
        _record_longitude(originals, *end_point, last.point[0])
    start = _line_position(xy, start_point, first, source_x)
    end = _line_position(xy, end_point, last, source_x)
    low, high = sorted((start, end))
    # Include only vertices strictly between the two exact join points.
    left = low.vertex + 1
    right = high.vertex + int(high.inside_edge)
    wrap = False
    if through is not None:
        projected, _ = nearest_points(line, Point(point_on_grid(through, line, origin)))
        hint = _line_position(xy, (projected.x, projected.y))
        if not line.is_ring or start == end or hint in (start, end):
            raise ValueError(
                'arc_through must select one arc between two points on a ring'
            )
        wrap = not low < hint < high
    elif start == end:
        raise ValueError('boundary section has coincident or invalid joins')
    if wrap:
        # The closing vertex and vertex zero denote the same point.
        indices = np.concatenate((np.arange(right, len(xy)), np.arange(1, left)))
    else:
        indices = np.arange(left, right)
    if (start > end) != wrap:
        indices = indices[::-1]
    interior = xy[indices]
    if source_x is not None:
        for (x, y), longitude in zip(interior, source_x[indices], strict=True):
            _record_longitude(originals, x, y, float(longitude))
    return [start_point, *map(tuple, interior), end_point], start, end


def _signed_vertices(
    points: Sequence[Sequence[float]], originals: dict[tuple[float, float], float]
) -> list[list[float]]:
    """Express continuous 0–360° edges in signed degrees without splitting them.

    Args:
        points: Ordered working vertices.
        originals: Exact signed source longitudes at the retained vertices.

    Returns:
        A single path. Only an ambiguous half turn needs a midpoint to
        distinguish the two directions in signed coordinates.
    """
    result: list[list[float]] = []
    for i, (x, y) in enumerate(points):
        lon = originals.get((x, y), longitude_in_range(x, -180))
        if i and abs(lon - result[-1][0]) == 180:
            # 90 → 270 goes east through 180. Writing just 90 → −90
            # would take the same length west through Greenwich.
            before, latitude = points[i - 1]
            previous = result[-1][0]
            eastward = lon + longitude_shift(previous, lon) > previous
            if (x > before) != eastward:
                result.append(
                    [longitude_in_range((before + x) / 2, -180), (latitude + y) / 2]
                )
        result.append([lon, y])
    return result


def _connector_length(
    connector_start: int,
    points: list[tuple[float, ...]],
    start: _LinePosition,
    end: _LinePosition,
    origin: LongitudeOrigin,
    originals: dict[tuple[float, float], float],
) -> float:
    """Measure only the connector edges retained in the boundary.

    Args:
        connector_start: Index of the first connector vertex in source order.
        points: Clipped coordinates in traversal order.
        start: Start position on the uncut line.
        end: End position on the uncut line.
        origin: Western edge of the working grid.
        originals: Signed longitudes of the retained source vertices.

    Returns:
        Retained length in metres, or zero if the cut excludes the connector.
    """
    if connector_start:
        # Flow paths only connect beyond their last cell center.
        center = _LinePosition(connector_start)
        if max(start, end) <= center:
            return 0.0
        if min(start, end) < center:
            pivot = connector_start - min(start, end).vertex
            points = points[pivot:] if start < end else points[:-pivot]
    return geodesic_length(
        _signed_vertices(points, originals) if origin == 0 else points
    )


def assemble_boundary_line(
    sections: Sequence[Section],
    joins: Sequence[Join],
    start: Join,
    end: Join,
    longitude_origin: LongitudeOrigin,
    *,
    collect_followed_sources: bool = False,
) -> AssembledLine:
    """Trim each section at its joins and put the pieces together.

    If the source line is A–B–C–D and the joins are B and C, keep B–C.
    A calculated divide may offer several routes between those points,
    so use its shortest connected route.

    Args:
        sections: Ordered source lines, connectors, or divide graphs.
        joins: One resolved join for each consecutive pair of sections.
        start: First endpoint before shifting to the working grid.
        end: Last endpoint before shifting to the working grid.
        longitude_origin: Western edge of the continuous longitude grid in degrees.
        collect_followed_sources: Keep published stretches for river crossing checks.

    Returns:
        The WGS84 boundary, trimmed source lines and connector measurements.

    Raises:
        ValueError: Sections cannot meet at the declared joins or form an invalid line.
    """
    ends = [start, *joins, end]
    originals: dict[tuple[float, float], float] = {}
    lengths: dict[int, float] = {}
    coordinates, followed_sources = [], []
    connections: dict[str, WaypointConnection] = {}
    for index, selected in enumerate(sections):
        section = selected.path
        first, last = ends[index], ends[index + 1]
        if not isinstance(section, LineString):
            cut = section.shortest_divide_path(first, last)
            if selected.waypoints:
                cut, receipts = route_line_through_waypoints(cut, *selected.waypoints)
                connections[str(index)] = {'waypoints': receipts}
            points = list(cut.coords)
        else:
            points, start_position, end_position = _trim_line(
                section,
                first,
                last,
                selected.arc_through,
                longitude_origin,
                selected.original,
                originals,
            )
            if selected.connector_start is not None:
                lengths[index] = _connector_length(
                    selected.connector_start,
                    points,
                    start_position,
                    end_position,
                    longitude_origin,
                    originals,
                )
        coordinates.extend(points)
        if collect_followed_sources and selected.source is not None:
            followed_sources.append(LineString(points))
    # Both sections contribute the same shared point. Keep it once.
    line = remove_repeated_points(LineString(coordinates), tolerance=0)
    values = get_coordinates(line)
    if (
        not line.is_simple
        or not line.is_valid
        or not np.isfinite(values).all()
        or np.any(values[:, 0] < longitude_origin)
        or np.any(values[:, 0] > longitude_origin + 360)
        or np.any(np.abs(values[:, 1]) > 90)
        or has_longitude_jump(values[:, 0])
    ):
        raise ValueError(
            'assembled boundary is not a finite simple WGS84 line without a longitude discontinuity'
        )
    vertices = (
        _signed_vertices(values.tolist(), originals)
        if longitude_origin == 0
        else values.tolist()
    )
    geometry: GeoJSONLineString = {'type': 'LineString', 'coordinates': vertices}
    return AssembledLine(geometry, followed_sources, connections, lengths)
