"""Resolve joins and assemble boundary sections into a continuous WGS84 line."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from typing import TYPE_CHECKING, Literal, NamedTuple, TypedDict, cast

import numpy as np
from shapely import get_coordinates, linestrings, remove_repeated_points
from shapely import intersection as intersect_geometries
from shapely.geometry import LineString, MultiLineString, Point
from shapely.geometry.base import BaseGeometry, BaseMultipartGeometry
from shapely.ops import substring
from shapely.strtree import STRtree

from worldatlas.geodesy.geojson import GeoJSONLineString, Geometry
from worldatlas.geodesy.wgs84 import (
    LongitudeOrigin,
    geodesic,
    geodesic_distance,
    geodesic_distances,
    geodesic_length,
    has_longitude_jump,
    longitude_in_range,
    split_dateline,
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
        Coordinate tuples for isolated intersections and both ends of shared stretches.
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
        The nearest crossing or end of a shared stretch and its divide edges.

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
    else:
        points = _join_candidate_points(left.intersection(cast(LineString, right)))
        if first.original is not None and second.original is not None:
            # Splitting an overlap at 180° creates artificial ends. Only the
            # continuous paths establish contacts on that meridian. Elsewhere
            # use the signed source values to avoid closing gaps by rounding.
            signed = signed_path(first.original).intersection(
                signed_path(second.original)
            )
            points = [p for p in points if p[0] == 180]
            points.extend(p for p in _join_candidate_points(signed) if abs(p[0]) != 180)
        candidates = [Join(point) for point in points]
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
    edges = cast(
        np.ndarray, linestrings(np.stack((coordinates[:-1], coordinates[1:]), axis=1))
    )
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


def _line_position(
    line: LineString, join: Join, through: Sequence[float] | None
) -> float:
    """Locate a cut in provider order, preserving a closing vertex's position.

    Args:
        line: Source path on the working longitude grid.
        join: Selected endpoint or intersection.
        through: Optional arc hint which chooses the side of a ring explicitly.

    Returns:
        Planar distance from the start in coordinate degrees.
    """
    if through is None and join.vertex is not None:
        if join.vertex == 0:
            return 0.0
        if join.vertex == len(line.coords) - 1:
            return line.length
        return LineString(get_coordinates(line)[: join.vertex + 1]).length
    return line.project(Point(join.point))


def _trim_closed_source_arc(
    line: LineString, start: float, end: float, through: Sequence[float]
) -> LineString | Point:
    """Keep the arc of a closed source that passes nearest a reviewed point.

    For a ring ordered A–B–C–D–A, a cut from B to D can go through C or A.
    A hint near C keeps B–C–D. A hint near A keeps B–A–D.

    Args:
        line: Complete closed source line.
        start: Distance along the source to the first endpoint, in degrees.
        end: Distance along the source to the last endpoint, in degrees.
        through: WGS84 position nearest the desired arc between the endpoints.

    Returns:
        The selected arc, ordered from the first endpoint to the last.

    Raises:
        ValueError: The line has no two distinct arcs or the hint selects an endpoint.
    """
    hint_distance = line.project(Point(through))
    if not line.is_ring or start == end or hint_distance in (start, end):
        raise ValueError('arc_through must select one arc between two points on a ring')
    low, high = sorted((start, end))
    if low < hint_distance < high:
        return substring(line, start, end)

    # The alternative passes through the closing vertex of the provider's ring.
    after = substring(line, high, line.length)
    before = substring(line, 0, low)
    coordinates = [*after.coords, *list(before.coords)[1:]]
    return LineString(coordinates if start > end else coordinates[::-1])


type BoundaryGeometry = (
    GeoJSONLineString | Geometry[Literal['MultiLineString'], list[list[list[float]]]]
)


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
        x = xy[:, 0].copy()
        x[x < origin] += 360
        x[x > origin + 360] -= 360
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


def signed_path(line: LineString) -> MultiLineString:
    """Keep signed source vertices when checking a date-line contact.

    Args:
        line: Original line before longitude alignment.

    Returns:
        Ordered pieces in the signed WGS84 range.
    """
    return MultiLineString(split_dateline(list(line.coords)))


def _signed_parts(
    points: Sequence[Sequence[float]], originals: dict[tuple[float, float], float]
) -> list[list[list[float]]]:
    """Split at 180° and restore retained source longitudes exactly.

    Args:
        points: Trimmed coordinates on the 0–360° grid.
        originals: Signed longitude keyed by the corresponding working vertex.

    Returns:
        Ordered signed parts meeting at the date line.
    """
    parts = split_dateline(points)
    for part in parts:
        for point in part:
            x, y = point
            if -180 < x <= 0:
                point[0] = originals.get((x + 360, y), x)
    return parts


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


class AssembledLine(NamedTuple):
    """Return the finished geometry, followed source lines and divide detours."""

    geometry: BoundaryGeometry
    followed_sources: list[LineString]
    connections: dict[str, WaypointConnection]
    connector_lengths: dict[int, float]


def _trim_line(
    line: LineString,
    first: Join,
    last: Join,
    through: Sequence[float] | None,
    original: LineString | None,
    originals: dict[tuple[float, float], float],
) -> tuple[list[tuple[float, ...]], float, float]:
    """Cut an aligned line, keeping the original longitude of each retained vertex.

    Args:
        line: Aligned source line, flow path or geodesic.
        first: Starting join on the working grid.
        last: Ending join on the working grid.
        through: Optional arc hint on the working grid.
        original: Unshifted source when working across the date line.
        originals: Record signed longitudes for restoring the final geometry.

    Returns:
        Clipped coordinates and planar start and end positions in degrees.

    Raises:
        ValueError: The cut is empty or shifting collapses distinct vertices.
    """
    start = _line_position(line, first, through)
    end = _line_position(line, last, through)
    if original is not None:
        # Shapely clips in XY and carries a third ordinate through substring.
        # Use it locally to keep each source longitude attached to its vertex.
        # Ignore interpolated ordinates at the ends, which have exact joins.
        line = LineString(
            np.column_stack((get_coordinates(line), get_coordinates(original)[:, 0]))
        )
    cut = (
        substring(line, start, end)
        if through is None
        else _trim_closed_source_arc(line, start, end, through)
    )
    if not isinstance(cut, LineString) or cut.is_empty:
        raise ValueError('boundary section has coincident or invalid joins')
    points = list(cut.coords)
    if original is not None:
        for x, y, source_x in points[1:-1]:
            if x > 180:
                signed = longitude_in_range(source_x, -180)
                if originals.setdefault((x, y), signed) != signed:
                    raise ValueError('distinct vertices coincide on the working grid')
        points = [p[:2] for p in points]
    points[0], points[-1] = first.point, last.point
    return points, start, end


def _connector_length(
    line: LineString,
    connector_start: int,
    points: list[tuple[float, ...]],
    start: float,
    end: float,
    origin: LongitudeOrigin,
    originals: dict[tuple[float, float], float],
) -> float:
    """Measure only the connector edges retained in the boundary.

    Args:
        line: Full geodesic or flow path on the working grid.
        connector_start: Index of the first connector vertex in source order.
        points: Clipped coordinates in traversal order.
        start: Planar start position in degrees.
        end: Planar end position in degrees.
        origin: Western edge of the working grid.
        originals: Signed longitudes to restore after splitting at 180°.

    Returns:
        Retained length in metres, or zero if the cut excludes the connector.
    """
    if connector_start:
        # Flow paths only connect beyond their last cell center.
        center = line.coords[connector_start]
        offset = line.project(Point(center))
        if max(start, end) <= offset:
            return 0.0
        if min(start, end) < offset:
            pivot = points.index(center)
            points = points[pivot:] if start < end else points[: pivot + 1]
    if origin == 0:
        return sum(geodesic_length(part) for part in _signed_parts(points, originals))
    return geodesic_length(points)


def assemble_boundary_line(
    sections: Sequence[Section],
    joins: Sequence[Join],
    start: Join,
    end: Join,
    longitude_origin: LongitudeOrigin,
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

    Returns:
        The WGS84 boundary, trimmed source lines and connector measurements.

    Raises:
        ValueError: Sections cannot meet at the declared joins or form an invalid line.
    """
    ends = [start, *joins, end]
    originals = {
        (x + 360, y): x for x, y in (join.point for join in ends) if -180 < x < 0
    }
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
            first = Join(
                point_on_grid(first.point, section, longitude_origin),
                vertex=first.vertex,
            )
            last = Join(
                point_on_grid(last.point, section, longitude_origin), vertex=last.vertex
            )
            through = selected.arc_through
            if through is not None:
                through = point_on_grid(through, section, longitude_origin)
            points, start_distance, end_distance = _trim_line(
                section, first, last, through, selected.original, originals
            )
            if selected.connector_start is not None:
                lengths[index] = _connector_length(
                    section,
                    selected.connector_start,
                    points,
                    start_distance,
                    end_distance,
                    longitude_origin,
                    originals,
                )
        coordinates.extend(points)
        if selected.source is not None:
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
    geometry: BoundaryGeometry
    if longitude_origin == 0:
        parts = _signed_parts(values.tolist(), originals)
        if len(parts) > 1:
            geometry = {'type': 'MultiLineString', 'coordinates': parts}
        else:
            geometry = {'type': 'LineString', 'coordinates': parts[0]}
    else:
        geometry = {'type': 'LineString', 'coordinates': values.tolist()}
    return AssembledLine(geometry, followed_sources, connections, lengths)
