"""Resolve joins and assemble boundary sections into a continuous WGS84 line."""

from __future__ import annotations

import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast

import numpy as np
from shapely import get_coordinates, linestrings, remove_repeated_points
from shapely import intersection as intersect_geometries
from shapely.geometry import LineString, Point
from shapely.geometry.base import BaseGeometry, BaseMultipartGeometry
from shapely.ops import substring
from shapely.strtree import STRtree

from worldatlas.geodesy.geojson import GeoJSONLineString, Geometry
from worldatlas.geodesy.wgs84 import (
    LongitudeOrigin,
    geodesic,
    geodesic_distance,
    geodesic_distances,
    has_longitude_jump,
    longitude_in_range,
    split_dateline,
)

if TYPE_CHECKING:
    from worldatlas.source_imports.watersheds.boundary import (
        Divide,
        StreamHeadConnection,
    )


@dataclass
class Join:
    """Remember where two boundary sections meet.

    A join in the middle of a terrain edge stores that edge so the route
    can start at the exact meeting point.

    Args:
        point: WGS84 longitude and latitude of the join.
        edges: Optional mapping from each participating divide to its edge ID.
    """

    point: tuple[float, ...]
    edges: dict = field(default_factory=dict)


def _join_candidate_points(geometry: BaseGeometry) -> list[tuple[float, ...]]:
    """Collect possible meeting points from an intersection.

    Args:
        geometry: Intersection of two boundary lines.

    Returns:
        Coordinate tuples for isolated intersections and both ends of shared stretches.
    """
    if geometry.is_empty:
        return []
    if geometry.geom_type == 'Point':
        return [tuple(geometry.coords[0])]
    if geometry.geom_type == 'LineString':
        return [tuple(geometry.coords[0]), tuple(geometry.coords[-1])]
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
    if not isinstance(left, LineString):
        edges, lines = left.edge_ids_and_lines()
        if not isinstance(right, LineString):
            other_edges, other_lines = right.edge_ids_and_lines()
            first, second = STRtree(other_lines).query(lines, predicate='intersects')
            hits = intersect_geometries(lines[first], other_lines[second])
            candidates = [
                Join(point, {left: edges[i], right: other_edges[j]})
                for i, j, hit in zip(first, second, hits, strict=True)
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
    elif not isinstance(right, LineString):
        return choose_intersection_join(right, left, near)
    else:
        candidates = [
            Join(point) for point in _join_candidate_points(left.intersection(right))
        ]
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
                'length_m': sum(geodesic_distance(a, b) for a, b in pairwise(curve)),
            }
        )
    result.extend(map(tuple, coordinates[position:]))
    connected = LineString(result)
    if not connected.is_simple:
        raise ValueError(
            'geographic waypoint connections do not form a simple ordered line'
        )
    return connected, receipts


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


def continuous_longitudes(
    lines: Sequence[LineString | Divide],
) -> tuple[Sequence[LineString | Divide], LongitudeOrigin]:
    """Find one continuous longitude range for intersections and trimming.

    Prefer signed longitudes. For a crossing at 180°, try the 0–360° grid
    instead. A line can touch or follow a grid edge from either side, so
    try both representations of that meridian before changing grids.

    Args:
        lines: Selected lines, sampled connectors or native divide graphs.

    Returns:
        Lines in source order and the western edge of the working grid.

    Raises:
        ValueError: The lines cannot share a continuous working grid.
    """
    for origin in (-180, 0):
        for edge in (origin, origin + 360):
            aligned = _lines_on_grid(lines, origin, edge)
            if aligned is not None:
                return aligned, origin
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


def _point_on_grid(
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


def _split_dateline(
    points: list[list[float]],
    start: Sequence[float] | Join,
    end: Sequence[float] | Join,
) -> BoundaryGeometry:
    """Return a line traced in 0–360 degrees as standard WGS84 GeoJSON.

    Args:
        points: Continuous longitude and latitude pairs after checking all joins.
        start: First endpoint before shifting to the working grid.
        end: Last endpoint before shifting to the working grid.

    Returns:
        One line or ordered parts meeting at exactly the same latitude at ±180°.
    """
    parts = split_dateline(points)
    # A 360° round trip can change the last digit and break an exact join.
    # At ±180° the adjoining line part determines which sign to keep.
    for source, saved in ((start, parts[0][0]), (end, parts[-1][-1])):
        if not isinstance(source, Join) and -180 < source[0] < 0:
            saved[0] = source[0]
    if len(parts) == 1:
        return {'type': 'LineString', 'coordinates': parts[0]}
    return {'type': 'MultiLineString', 'coordinates': parts}


def assemble_boundary_line(
    sections: Sequence[LineString | Divide],
    joins: Sequence[Join],
    start: Sequence[float] | Join,
    end: Sequence[float] | Join,
    *,
    waypoints: dict[int, dict[str, Any]] | None = None,
    arc_points: Mapping[int, Sequence[float]] | None = None,
    connections: dict[str, StreamHeadConnection | WaypointConnection] | None = None,
    source_sections: Collection[int] = (),
    longitude_origin: LongitudeOrigin = -180,
) -> tuple[BoundaryGeometry, list[LineString]]:
    """Trim each section at its joins and put the pieces together.

    If the source line is A–B–C–D and the joins are B and C, keep B–C.
    A calculated divide may offer several routes between those points,
    so use its shortest connected route.

    Args:
        sections: Ordered source lines, connectors, or divide graphs.
        joins: One resolved join for each consecutive pair of sections.
        start: First point, supplied as coordinates or a resolved join.
        end: Last point, supplied as coordinates or a resolved join.
        waypoints: Points to include and connector spacing for each selected section.
        arc_points: Position hints for choosing between two arcs of closed lines,
            keyed by section index.
        connections: Optional report. Add the waypoint attachment points and lengths.
        source_sections: Indices of sections that deliberately follow a source line.
        longitude_origin: Western edge of the continuous longitude grid in degrees.

    Returns:
        The completed WGS84 boundary and trimmed sections in the working grid.

    Raises:
        ValueError: Sections cannot meet at the declared joins or form an invalid line.
    """
    if not sections or len(joins) != len(sections) - 1:
        raise ValueError('one join is required between each pair of sections')
    # Interior joins were computed on this grid. Endpoints can come from
    # a different pair of source lines or a named vertex on another grid.
    ends = [
        start
        if isinstance(start, Join)
        else Join(_point_on_grid(start, sections[0], longitude_origin)),
        *joins,
        end
        if isinstance(end, Join)
        else Join(_point_on_grid(end, sections[-1], longitude_origin)),
    ]
    coordinates, followed_sources = [], []
    for index, section in enumerate(sections):
        first, last = ends[index], ends[index + 1]
        if not isinstance(section, LineString):
            cut = section.shortest_divide_path(first, last)
        else:
            start_distance = section.project(Point(first.point))
            end_distance = section.project(Point(last.point))
            through = arc_points.get(index) if arc_points else None
            if through is not None:
                through = _point_on_grid(through, section, longitude_origin)
            cut = (
                substring(section, start_distance, end_distance)
                if through is None
                else _trim_closed_source_arc(
                    section, start_distance, end_distance, through
                )
            )
        if cut.geom_type != 'LineString' or cut.is_empty:
            raise ValueError('boundary section has coincident or invalid joins')
        if waypoints and index in waypoints:
            choice = waypoints[index]
            cut, receipts = route_line_through_waypoints(
                cast(LineString, cut), choice['points'], choice['max_step_m']
            )
            if connections is not None:
                connections[str(index)] = {'waypoints': receipts}
        points = list(cut.coords)
        points[0], points[-1] = first.point, last.point
        coordinates.extend(points)
        if index in source_sections:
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
    if longitude_origin == 0:
        return _split_dateline(values.tolist(), start, end), followed_sources
    return {'type': 'LineString', 'coordinates': values.tolist()}, followed_sources
