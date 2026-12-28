"""Resolve joins and assemble boundary sections into a continuous WGS84 line."""

from __future__ import annotations

import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from functools import cache, cached_property
from itertools import pairwise
from typing import TYPE_CHECKING, NamedTuple, TypedDict, cast

import numpy as np
from shapely import get_coordinates
from shapely.geometry import LineString, Point
from shapely.strtree import STRtree

from worldatlas.geodesy.geojson import GeoJSONLineString
from worldatlas.geodesy.longitude import (
    ExactPoint,
    LongitudeOrigin,
    LongitudePath,
    can_skip_alignment,
    choose_longitude_grid,
    dateline_point_key,
    edge_longitude_offset,
    grid_edge_longitude,
    hint_point_copies,
    match_dateline_sign,
    preserve_section_direction,
    wrap_longitude,
)
from worldatlas.geodesy.topology import (
    edge_candidates,
    edge_contacts,
    line_edges,
    line_topology,
)
from worldatlas.geodesy.wgs84 import (
    geodesic_distance,
    geodesic_distances,
    geodesic_path_length,
    sample_geodesic,
)
from worldatlas.source_imports.boundaries.proximity import PlanarPath, nearest_line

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
    return section_join(Section(left), Section(right), near)


def section_join(first: Section, second: Section, near: Sequence[float]) -> Join:
    """Choose a join between two independently resolved sections.

    Args:
        first: First source section.
        second: Second source section.
        near: Signed WGS84 hint for choosing a meeting point.

    Returns:
        The nearest crossing or shared segment endpoint and its divide edges.

    Raises:
        ValueError: The two sections have no intersection.
    """
    # Keep contacts on the native terrain grid when one section is a divide.
    if isinstance(first.path, LineString) and not isinstance(second.path, LineString):
        first, second = second, first
    # At a repeated contact (e.g. the closing vertex of a ring), prefer
    # the first occurrence in source order, independent of tree traversal.
    chosen = min(
        _grid_contacts(first, second),
        key=lambda join: (
            geodesic_distance(join.point, near),
            dateline_point_key(join.point),
            tuple(p for _, p in join.positions),
            tuple(join.edges.values()),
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
        # Keep a waypoint on the same copy of the date line as its native corner.
        point = match_dateline_sign(point, coordinates[index, 0])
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
    edges = line_edges(coordinates)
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
                result.extend(sample_geodesic(first, last, max_step_m)[1:])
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
                'length_m': geodesic_path_length(curve),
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


def _edge_position(
    i: int, a: ExactPoint, b: ExactPoint, point: ExactPoint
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
    origin: LongitudeOrigin = field(init=False, default=-180)
    offsets: np.ndarray | None = field(init=False, default=None)
    edge_longitude: int | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        """Choose a continuous grid using only this source's directed edges."""
        if isinstance(self.path, LineString) and not can_skip_alignment(self.path):
            xy = get_coordinates(self.path)
            self.origin, (offsets,) = choose_longitude_grid([LongitudePath(xy[:, 0])])
            self.edge_longitude = grid_edge_longitude(xy[:, 0], offsets, self.origin)
            # Keep the original line so endpoint selections retain their edge IDs.
            if offsets.any():
                self.offsets = offsets

    def point_on_grid(self, point: tuple[float, float]) -> tuple[float, float]:
        """Use the same longitude copy for a cut as for its source path.

        Args:
            point: A resolved join in WGS84 degrees.

        Returns:
            The coordinates on this section's grid.
        """
        x, y = point
        if self.edge_longitude is not None and x in (self.origin, self.origin + 360):
            return self.edge_longitude, y
        return wrap_longitude(x, self.origin), y

    @cached_property
    def divide_edges(self) -> list[tuple[tuple[int, int], tuple[int, int]]]:
        """Return native graph edges in deterministic order for a terrain divide."""
        return sorted(cast('Divide', self.path).edges)

    def coordinates(self) -> PlanarPath:
        """Pair original vertices with their longitude offsets.

        Returns:
            Consecutive vertices for a line or independent pairs for a divide.
        """
        if isinstance(self.path, LineString):
            return PlanarPath(get_coordinates(self.path), self.offsets)
        xy = [self.path.coordinates[n] for edge in self.divide_edges for n in edge]
        return PlanarPath(np.asarray(xy, dtype=float).reshape(-1, 2))

    def record_contact(
        self, join: Join, i: int, a: ExactPoint, b: ExactPoint, hit: ExactPoint
    ) -> None:
        """Attach the source position to a join before rounding loses it.

        Args:
            join: Contact shared by the two sections.
            i: Index of the first endpoint in the vertex array.
            a: First endpoint on the working grid.
            b: Second endpoint on the working grid.
            hit: Exact contact on this edge.
        """
        if isinstance(self.path, LineString):
            join.positions.append((self.path, _edge_position(i, a, b, hit)))
        else:
            join.edges[self.path] = self.divide_edges[i // 2]


def _candidate_edges(
    section: Section, xy: np.ndarray, other: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Skip edges outside the other section's bounds before building a tree.

    Args:
        section: Source line or divide.
        xy: Aligned vertices for this section.
        other: Aligned vertices of the other section.

    Returns:
        Original start indices and corresponding Shapely edges.
    """
    # A divide stores independent pairs. Consecutive pairs may be disconnected.
    stride = 1 if isinstance(section.path, LineString) else 2
    a, b = xy[:-1:stride], xy[1::stride]
    keep = (np.minimum(a, b) <= other.max(axis=0)) & (
        np.maximum(a, b) >= other.min(axis=0)
    )
    indices = np.flatnonzero(keep.all(axis=1)) * stride
    return indices, line_edges(xy, indices)


def _grid_contacts(first: Section, second: Section) -> Iterator[Join]:
    """Intersect original edges and retain both positions before rounding.

    Args:
        first: Indexed line or divide.
        second: Line or divide to align with the first.

    Yields:
        Source contacts. Rounded coordinates only prune disjoint edge bounds.
    """
    source, other = first.coordinates(), second.coordinates()
    if not len(source.xy) or not len(other.xy):
        return
    first_point = cache(source.point)
    for copy in other.copies_on(first.origin):
        starts, edges = _candidate_edges(first, source.aligned, copy.aligned)
        query_starts, queries = _candidate_edges(second, copy.aligned, source.aligned)
        second_point = cache(copy.point)
        for index, candidates in edge_candidates(edges, queries):
            j = int(query_starts[index])
            for i in starts[candidates].tolist():
                a, b = first_point(i), first_point(i + 1)
                c, d = second_point(j), second_point(j + 1)
                for hit in edge_contacts(a, b, c, d):
                    x, y = hit
                    join = Join((float(wrap_longitude(x, -180)), float(y)))
                    first.record_contact(join, i, a, b, hit)
                    second.record_contact(join, j, c, d, hit)
                    yield join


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
) -> tuple[list[tuple[float, ...]], _LinePosition, _LinePosition]:
    """Cut a line by source index, retaining the original signed coordinates.

    Args:
        section: Published line, flow path or geodesic.
        first: Starting join.
        last: Ending join.

    Returns:
        Retained vertices and the two cut positions in source order.

    Raises:
        ValueError: An endpoint misses the source, the cut is empty or the arc
            hint is ambiguous.
    """
    source = cast(LineString, section.path)
    path = section.coordinates()
    xy = path.aligned

    origin = section.origin
    start_point = section.point_on_grid(first.point)
    end_point = section.point_on_grid(last.point)
    through = section.arc_through
    cut_offsets = np.array(
        [
            edge_longitude_offset(start_point[0], first.point[0]),
            edge_longitude_offset(end_point[0], last.point[0]),
        ]
    )
    cuts = PlanarPath(np.asarray([first.point, last.point], dtype=float), cut_offsets)

    def position(join: Join, point: ExactPoint) -> _LinePosition:
        """Locate a cut on the same plane as the section.

        Args:
            join: Resolved contact with any known edge or vertex.
            point: Aligned coordinates for a contact without an edge ID.

        Returns:
            The recorded position or a verified contact on the source.
        """
        if join.vertex is not None:
            return _LinePosition(join.vertex)
        for original, cut in join.positions:
            if original is source:
                return cut
        distance, i = path.nearest_edge(point)
        if distance:
            raise ValueError('boundary endpoint is not on its selected section')
        return _edge_position(i, path.point(i), path.point(i + 1), point)

    if through is not None:
        ring = line_topology(path.xy) if section.offsets is not None else source
        if not ring.is_ring:
            raise ValueError('arc_through requires a ring')
    start = position(first, cuts.point(0))
    end = position(last, cuts.point(1))
    low, high = sorted((start, end))
    # Include only vertices strictly between the two exact join points.
    left = low.vertex + 1
    right = high.vertex + int(bool(high.fraction))
    indices = np.arange(left, right)
    if through is not None:
        if start == end:
            raise ValueError('arc_through requires two distinct points on a ring')
        # Both arcs share the same cuts, including off-vertex intersections.
        lo, hi = (0, 1) if start < end else (1, 0)
        around = np.concatenate((np.arange(right, len(xy)), np.arange(1, left)))

        def arc_path(a: int, interior: np.ndarray, b: int) -> PlanarPath:
            """Bracket the interior source vertices with both cuts.

            Args:
                a: Starting cut index.
                interior: Source indices between the cuts, in ring order.
                b: Ending cut index.

            Returns:
                Arc on the same grid as the source.
            """
            vertices = np.vstack((cuts.xy[a], path.xy[interior], cuts.xy[b]))
            offsets = (
                path.offsets[interior]
                if path.offsets is not None
                else np.zeros(len(interior), dtype=int)
            )
            return PlanarPath(vertices, np.r_[cut_offsets[a], offsets, cut_offsets[b]])

        direct = arc_path(lo, indices, hi)
        other = arc_path(hi, around, lo)
        arc = nearest_line(
            (direct, other), hint_point_copies(through), 'arc for arc_through'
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
    raw = path.xy[indices]
    signed = [first.point, *map(tuple, raw), last.point]
    aligned = [start_point, *map(tuple, xy[indices]), end_point]
    return preserve_section_direction(signed, aligned), start, end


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
    return geodesic_path_length(points)


def assemble_boundary_line(
    sections: Sequence[Section],
    joins: Sequence[Join],
    start: Join,
    end: Join,
    *,
    for_drainage: bool = False,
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
        for_drainage: Keep the route on the signed grid and retain the published
            stretches needed to check it against mapped rivers.

    Returns:
        The WGS84 boundary, trimmed source lines and connector measurements.

    Raises:
        ValueError: Sections cannot meet at the declared joins or form an invalid line.
    """
    ends = [start, *joins, end]
    lengths: dict[int, float] = {}
    parts: list[np.ndarray] = []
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
            points, start_position, end_position = _trim_line(selected, first, last)
            if selected.connector_start is not None:
                lengths[index] = _connector_length(
                    selected.connector_start, points, start_position, end_position
                )
        parts.append(np.asarray(points))

    # The same join may end one section at +180 and start the next at
    # −180. Let both incident edges establish its sign before deduplication.
    line = line_topology(np.concatenate(parts), signed_only=for_drainage)
    values = line.vertices
    distinct = np.any(values[1:] != values[:-1], axis=1)
    section_ends = np.cumsum([len(part) for part in parts]) - 1
    counts = np.r_[0, np.cumsum(distinct)[section_ends - 1]]
    if np.any(np.diff(counts) == 0):
        raise ValueError('boundary section has coincident or invalid joins')
    values = values[np.r_[True, distinct]]
    breaks = counts[1:-1].tolist()
    followed_sources = []
    if for_drainage:
        followed_sources = [
            LineString(values[a : b + 1])
            for selected, (a, b) in zip(sections, pairwise(counts), strict=True)
            if selected.source is not None
        ]
    if (
        not line.is_simple
        or not np.isfinite(values).all()
        or np.any(np.abs(values[:, 0]) > 180)
        or np.any(np.abs(values[:, 1]) > 90)
    ):
        raise ValueError('assembled boundary is not a finite simple WGS84 line')
    geometry: GeoJSONLineString = {'type': 'LineString', 'coordinates': values.tolist()}
    return AssembledLine(geometry, followed_sources, connections, lengths, breaks)
