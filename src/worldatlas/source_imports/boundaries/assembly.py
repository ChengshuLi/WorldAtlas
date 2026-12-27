"""Resolve joins and assemble boundary sections into a continuous WGS84 line."""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from itertools import pairwise
from typing import TYPE_CHECKING, NamedTuple, TypedDict, cast

import numpy as np
from shapely import distance, get_coordinates, linestrings
from shapely import intersection as intersect_geometries
from shapely.geometry import LineString, Point
from shapely.geometry.base import BaseGeometry, BaseMultipartGeometry
from shapely.strtree import STRtree

from worldatlas.geodesy.geojson import GeoJSONLineString
from worldatlas.geodesy.wgs84 import (
    LongitudeOrigin,
    align_longitudes,
    fits_signed_grid,
    geodesic,
    geodesic_distance,
    geodesic_distances,
    geodesic_length,
    longitude_copies,
    longitude_in_range,
    longitude_offsets,
    longitude_shift,
)
from worldatlas.source_imports.boundaries.proximity import nearest_line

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
        positions: Contact positions on each participating source line.
        vertex: Explicit position on the section being trimmed, when selected by index.
    """

    point: tuple[float, float]
    edges: dict[Divide, tuple[tuple[int, int], tuple[int, int]]] = field(
        default_factory=dict
    )
    vertex: int | None = None
    positions: list[tuple[LineString, _LinePosition]] = field(default_factory=list)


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
    candidates: Iterable[Join]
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
    elif first.offsets.size:
        candidates = _grid_contacts(first, second)
    else:
        hit = left.intersection(cast(LineString, right))
        candidates = [Join(point) for point in _join_candidate_points(hit)]
    # At a repeated contact (e.g. the closing vertex of a ring), prefer
    # the first occurrence in source order, independent of tree traversal.
    chosen = min(
        candidates,
        key=lambda join: (
            geodesic_distance(join.point, near),
            join.point,
            tuple(p for _, p in join.positions),
        ),
        default=None,
    )
    if chosen is None:
        raise ValueError('adjacent sections have no source-supported intersection')
    return chosen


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
    """Locate a vertex or a fraction of the edge starting at that vertex."""

    vertex: int
    fraction: Fraction = Fraction(0)


type _ExactPoint = tuple[Fraction, Fraction]


def _edge_position(
    i: int, a: _ExactPoint, b: _ExactPoint, point: _ExactPoint
) -> _LinePosition:
    """Order contacts along one source edge without rounding their separation.

    Args:
        i: Index of the first vertex.
        a: First vertex on the working grid.
        b: Second vertex on the working grid.
        point: Contact on this edge.

    Returns:
        A vertex index or the exact fraction along the dominant axis.
    """
    if point == a:
        return _LinePosition(i)
    if point == b:
        return _LinePosition(i + 1)
    axis = 0 if abs(b[0] - a[0]) >= abs(b[1] - a[1]) else 1
    return _LinePosition(i, (point[axis] - a[axis]) / (b[axis] - a[axis]))


def _line_position(xy: np.ndarray, point: tuple[float, float]) -> _LinePosition:
    """Locate a GEOS contact without a source edge ID.

    Args:
        xy: N-by-2 array of aligned vertices.
        point: Join on that grid.

    Returns:
        The vertex or position along the nearest edge.
    """
    offsets = xy - point
    bounds = np.abs(offsets).sum(axis=1)
    nearest = int(bounds.argmin())
    radius = bounds[nearest]
    if radius == 0:
        return _LinePosition(nearest)

    # A nearest edge must meet the square bounded by the Manhattan
    # distance to any vertex, including the nearest one.
    low = np.minimum(offsets[:-1], offsets[1:])
    high = np.maximum(offsets[:-1], offsets[1:])
    candidates = np.flatnonzero(((low <= radius) & (high >= -radius)).all(axis=1))
    edges = _line_edges(offsets[candidates], offsets[candidates + 1])
    i = int(candidates[np.argmin(distance(edges, Point(0, 0)))])
    return _edge_position(
        i, _exact_point(xy[i]), _exact_point(xy[i + 1]), _exact_point(point)
    )


def align_sections(sections: Sequence[Section]) -> LongitudeOrigin:
    """Align a route once for intersections and cuts.

    Args:
        sections: Source lines and native divide graphs in route order.

    Returns:
        Western edge of the chosen longitude grid in degrees.

    Raises:
        ValueError: The route cannot share a grid with its terrain.
    """
    lines = [s for s in sections if isinstance(s.path, LineString)]
    paths = [cast(LineString, s.path) for s in lines]
    if all(map(fits_signed_grid, paths)):
        return -180
    coordinates = [get_coordinates(path) for path in paths]
    origin, shifts = align_longitudes([xy[:, 0] for xy in coordinates])
    if origin == 0 and len(lines) != len(sections):
        raise ValueError('a native terrain divide requires signed longitudes')
    for section, xy, offsets in zip(lines, coordinates, shifts, strict=True):
        if origin == 0:
            section.offsets = offsets
        elif offsets.any():
            xy[:, 0] += offsets
            section.path = LineString(xy)
    return origin


def _point_on_grid(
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
    if x in (origin, origin + 360):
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
    connector_start: int | None = None
    offsets: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))

    def aligned_coordinates(self) -> np.ndarray:
        """Align a copy of the source line for planar operations.

        Returns:
            N-by-2 working coordinates in degrees.
        """
        xy = get_coordinates(cast(LineString, self.path))
        if self.offsets.size:
            xy[:, 0] += self.offsets
        return xy


def _exact_point(
    source: np.ndarray | tuple[float, float], shift: int = 0
) -> _ExactPoint:
    """Apply an offset before rounding any constructed vertex.

    Args:
        source: Original longitude and latitude in degrees.
        shift: Whole-turn offset in degrees.

    Returns:
        Exact working longitude and latitude.
    """
    x, y = source
    return Fraction(x) + shift, Fraction(y)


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


def _candidate_vertices(
    xy: np.ndarray,
    shifts: np.ndarray,
    edges: np.ndarray,
) -> dict[int, _ExactPoint]:
    """Convert each candidate vertex once, even along a long shared edge.

    Args:
        xy: N-by-2 array of source vertices.
        shifts: Whole turns in degrees for those vertices.
        edges: Indices of edges selected by the spatial index.

    Returns:
        Exact working points keyed by source vertex index.
    """
    indices = set(edges.tolist())
    return {
        i: _exact_point(xy[i], int(shifts[i]))
        for i in indices | {j + 1 for j in indices}
    }


def _grid_contacts(
    first: Section, second: Section | tuple[float, float]
) -> Iterator[Join]:
    """Find contacts and positions before rounding shifted longitudes.

    Args:
        first: Aligned source line.
        second: Another aligned line or a point in signed degrees.

    Yields:
        Contacts with positions on the original source edges. Shifted
        floats are used only to prune disjoint bounding boxes.
    """
    left = cast(LineString, first.path)
    source = get_coordinates(left)
    aligned = first.aligned_coordinates()
    tree = STRtree(_line_edges(aligned[:-1], aligned[1:]))
    if isinstance(second, Section):
        right = cast(LineString, second.path)
        other = get_coordinates(right)
        shifts = second.offsets
        xy = second.aligned_coordinates()
        queries = _line_edges(xy[:-1], xy[1:])
    else:
        right = None
        point = _point_on_grid(second, LineString(aligned), 0)
        queries = np.array([Point(point)])
        other = np.array([second, second])
        shifts = np.full(2, longitude_shift(point[0], second[0]))
    rows, columns = tree.query(queries)
    first_points = _candidate_vertices(source, first.offsets, columns)
    second_points = _candidate_vertices(other, shifts, rows)
    for j, i in zip(rows.tolist(), columns.tolist(), strict=True):
        a, b = first_points[i], first_points[i + 1]
        c, d = second_points[j], second_points[j + 1]
        for hit in _edge_contacts(a, b, c, d):
            x, y = hit
            join = Join((float(longitude_in_range(x, -180)), float(y)))
            join.positions.append((left, _edge_position(i, a, b, hit)))
            if right is not None:
                join.positions.append((right, _edge_position(j, c, d, hit)))
            yield join


def covers_point(section: Section, join: Join, origin: LongitudeOrigin) -> bool:
    """Check a separately selected endpoint against the uncut source.

    Args:
        section: Aligned line being trimmed.
        join: Source endpoint to locate on the line.
        origin: Western edge of the working grid.

    Returns:
        Whether the source passes through the endpoint.
    """
    point = join.point
    if section.offsets.size:
        hit = min(
            _grid_contacts(section, point),
            key=lambda h: h.positions[0][1],
            default=None,
        )
        if hit is None:
            return False
        join.positions.extend(hit.positions)
        return True
    path = cast(LineString, section.path)
    return path.covers(Point(_point_on_grid(point, path, origin)))


class AssembledLine(NamedTuple):
    """Return the finished geometry, followed source lines and divide detours."""

    geometry: GeoJSONLineString
    followed_sources: list[LineString]
    connections: dict[str, WaypointConnection]
    connector_lengths: dict[int, float]
    after_edges: list[int]


def _trim_line(
    section: Section,
    first: Join,
    last: Join,
    origin: LongitudeOrigin,
) -> tuple[list[tuple[float, ...]], _LinePosition, _LinePosition]:
    """Cut a line by source index, retaining the original signed coordinates.

    Args:
        section: Published line, flow path or geodesic.
        first: Starting join.
        last: Ending join.
        origin: Western edge of the working grid in degrees.

    Returns:
        Signed vertices and the two cut positions in source order.

    Raises:
        ValueError: The cut is empty or the arc hint is ambiguous.
    """
    source = cast(LineString, section.path)
    xy = section.aligned_coordinates()
    line = LineString(xy) if section.offsets.size else source

    def position(join: Join, point: tuple[float, float]) -> _LinePosition:
        """Locate the cut in source order.

        Args:
            join: Resolved contact with any known edge or vertex.
            point: Aligned coordinates for a contact without an edge ID.

        Returns:
            The recorded position or the nearest point on the source.
        """
        if join.vertex is not None:
            return _LinePosition(join.vertex)
        for path, cut in join.positions:
            if path is source:
                return cut
        return _line_position(xy, point)

    start_point = _point_on_grid(first.point, line, origin)
    end_point = _point_on_grid(last.point, line, origin)
    start = position(first, start_point)
    end = position(last, end_point)
    through = section.arc_through
    low, high = sorted((start, end))
    # Include only vertices strictly between the two exact join points.
    left = low.vertex + 1
    right = high.vertex + int(bool(high.fraction))
    indices = np.arange(left, right)
    if through is not None:
        if not line.is_ring or start == end:
            raise ValueError('arc_through requires two distinct points on a ring')
        # Use the copy containing the signed hint. Shifting both −100.1
        # and its immediate western neighbor by 360 would make them equal.
        ring = xy
        cuts = np.array([start_point, end_point])
        if section.offsets.size and through[0] < 0:
            ring = get_coordinates(source)
            ring[:, 0] += section.offsets - 360
            for cut, join in zip(cuts, (first, last), strict=True):
                x = join.point[0]
                cut[0] = x + (longitude_shift(cut[0], x) - 360)
        # Both arcs share the same cuts, including off-vertex intersections.
        lo, hi = cuts if start < end else cuts[::-1]
        around = np.concatenate((np.arange(right, len(xy)), np.arange(1, left)))
        direct = LineString(np.vstack((lo, ring[left:right], hi)))
        other = LineString(np.vstack((hi, ring[around], lo)))
        arc = nearest_line(
            (direct, other), longitude_copies(through), 'arc for arc_through'
        )
        if arc is other:
            indices = around[::-1]
    elif start == end:
        raise ValueError('boundary section has coincident or invalid joins')
    if start > end:
        indices = indices[::-1]
    if origin == -180:
        return [start_point, *map(tuple, xy[indices]), end_point], start, end
    # Slice the original vertices directly. A shifted float cannot reliably
    # be converted back to the source longitude by subtracting 360.
    raw = get_coordinates(source)[indices]
    signed = [first.point, *map(tuple, raw), last.point]
    aligned = [start_point, *map(tuple, xy[indices]), end_point]
    result: list[tuple[float, ...]] = []
    for i, (x, y) in enumerate(signed):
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
    return result, start, end


def _connector_length(
    connector_start: int,
    points: list[tuple[float, ...]],
    start: _LinePosition,
    end: _LinePosition,
) -> float:
    """Measure only the connector edges retained in the boundary.

    Args:
        connector_start: Index of the first connector vertex in source order.
        points: Clipped coordinates in traversal order.
        start: Start position on the uncut line.
        end: End position on the uncut line.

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
    return geodesic_length(points)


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
    breaks: list[int] = []
    count = 1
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
                selected, first, last, longitude_origin
            )
            if selected.connector_start is not None:
                lengths[index] = _connector_length(
                    selected.connector_start, points, start_position, end_position
                )
        if collect_followed_sources and selected.source is not None:
            followed_sources.append(LineString(points))
        # The shared join is the last vertex of the preceding section.
        part = np.asarray(points)
        distinct = np.any(part[1:] != part[:-1], axis=1)
        if not distinct.any():
            raise ValueError('boundary section has coincident or invalid joins')
        if index:
            breaks.append(count - 1)
        else:
            coordinates.append(part[:1])
        retained = part[1:][distinct]
        coordinates.append(retained)
        count += len(retained)

    values = np.concatenate(coordinates)
    turns = longitude_offsets(values[:, 0])
    working = values
    if longitude_origin == 0:
        working = values.copy()
        # Keep the same continuous copy for the topology check. Never
        # recover saved coordinates from this temporary GEOS line.
        working[:, 0] += turns + (360 if values[0, 0] < 0 else 0)
        if np.any(np.all(working[1:] == working[:-1], axis=1)):
            raise ValueError('distinct vertices coincide on the working grid')
    elif turns.any():
        raise ValueError('assembled boundary is not a continuous WGS84 line')
    line = LineString(working)
    if (
        not line.is_simple
        or not line.is_valid
        or not np.isfinite(values).all()
        or np.any(np.abs(values[:, 0]) > 180)
        or np.any(np.abs(values[:, 1]) > 90)
    ):
        raise ValueError('assembled boundary is not a finite simple WGS84 line')
    geometry: GeoJSONLineString = {'type': 'LineString', 'coordinates': values.tolist()}
    return AssembledLine(geometry, followed_sources, connections, lengths, breaks)
