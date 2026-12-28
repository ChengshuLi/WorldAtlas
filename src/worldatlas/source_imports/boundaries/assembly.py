"""Resolve joins and assemble boundary sections into a continuous WGS84 line."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from functools import cache, cached_property
from itertools import pairwise
from typing import TYPE_CHECKING, NamedTuple, cast

import numpy as np
from shapely import get_coordinates
from shapely.geometry import LineString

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
    preserve_section_direction,
    wrap_longitude,
)
from worldatlas.geodesy.topology import (
    edge_candidates,
    edge_contacts,
    line_edges,
    line_topology,
)
from worldatlas.geodesy.wgs84 import geodesic_distance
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


def section_join(first: Section, second: Section, near: Sequence[float]) -> Join:
    """Choose a join between two independently resolved sections.

    Args:
        first: First source section.
        second: Second source section.
        near: Signed WGS84 hint for choosing a meeting point.

    Returns:
        The nearest contact and its position on each line or divide edge.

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


def first_stream_contact(flow: Section, stream: Section) -> Join:
    """Select the first river contact in downhill order in either traversal direction.

    Args:
        flow: Ordered terrain centres starting across the divide.
        stream: Adjacent mapped stream.

    Returns:
        The first contact on or after the first inside cell centre.
    """
    return min(
        (j for j in _grid_contacts(flow, stream) if j.positions[0][1].vertex >= 1),
        key=lambda j: (j.positions[0][1], j.positions[1][1]),
    )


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


@dataclass
class Section:
    """Keep a resolved path with its source name and optional ring hint."""

    path: LineString | Divide
    source: str | None = None
    arc_through: Sequence[float] | None = None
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


type Vertex = tuple[float, ...]
type SourceCuts = dict[frozenset[Vertex], set[Vertex]]


class AssembledLine(NamedTuple):
    """Return the finished geometry, followed source lines and join indices."""

    geometry: GeoJSONLineString
    followed_sources: list[LineString]
    source_cuts: SourceCuts
    after_edges: list[int]


def _interior_indices(
    path: PlanarPath,
    cuts: PlanarPath,
    start: _LinePosition,
    end: _LinePosition,
    through: Sequence[float] | None,
) -> np.ndarray:
    """Select the original vertices strictly between two cuts in traversal order.

    Args:
        path: Source vertices with their longitude offsets.
        cuts: The two endpoints on the same grid, in traversal order.
        start: First cut along the requested route.
        end: Last cut along the requested route.
        through: Optional hint choosing one of the two arcs on a ring.

    Returns:
        Indices into the source, excluding both cuts.
    """
    if start == end:
        if through is not None:
            raise ValueError('arc_through requires two distinct points on a ring')
        raise ValueError('boundary section has coincident or invalid joins')
    low, high = sorted((start, end))
    left = low.vertex + 1
    right = high.vertex + int(bool(high.fraction))
    step = 1 if start < end else -1
    direct = np.arange(left, right)[::step]
    if through is None:
        return direct

    # The other arc goes the opposite way around the ring. Include the
    # closing vertex only once, even when a cut falls inside an edge.
    around = np.r_[right : len(path.xy), 1:left][::-step]

    def arc(indices: np.ndarray) -> PlanarPath:
        """Bracket the selected vertices with the same two endpoints.

        Args:
            indices: Interior vertices in traversal order.

        Returns:
            The complete arc on the source grid.
        """
        vertices = np.vstack((cuts.xy[0], path.xy[indices], cuts.xy[1]))
        if cuts.offsets is None and path.offsets is None:
            return PlanarPath(vertices)
        offsets = np.zeros(len(vertices), dtype=int)
        if cuts.offsets is not None:
            offsets[[0, -1]] = cuts.offsets
        if path.offsets is not None:
            offsets[1:-1] = path.offsets[indices]
        return PlanarPath(vertices, offsets)

    first, second = arc(direct), arc(around)
    chosen = nearest_line(
        (first, second), hint_point_copies(through), 'arc for arc_through'
    )
    return direct if chosen is first else around


def _trim_line(
    section: Section,
    first: Join,
    last: Join,
) -> list[tuple[float, ...]]:
    """Cut a line by source index, retaining the original signed coordinates.

    Args:
        section: Published line, flow path or geodesic.
        first: Starting join.
        last: Ending join.

    Returns:
        Retained vertices in traversal order.

    Raises:
        ValueError: An endpoint misses the source, the cut is empty or the arc
            hint is ambiguous.
    """
    source = cast(LineString, section.path)
    path = section.coordinates()
    start_point = section.point_on_grid(first.point)
    end_point = section.point_on_grid(last.point)
    through = section.arc_through
    cut_offsets = np.array(
        [
            edge_longitude_offset(start_point[0], first.point[0]),
            edge_longitude_offset(end_point[0], last.point[0]),
        ]
    )
    cuts = PlanarPath(
        np.asarray([first.point, last.point], dtype=float),
        cut_offsets if cut_offsets.any() else None,
    )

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
    indices = _interior_indices(path, cuts, start, end, through)
    aligned = [start_point, *map(tuple, path.aligned[indices]), end_point]
    if section.origin == -180:
        return aligned
    # Slice the original vertices directly. A shifted float cannot reliably
    # be converted back to the source longitude by subtracting 360.
    raw = path.xy[indices]
    signed = [first.point, *map(tuple, raw), last.point]
    return preserve_section_direction(signed, aligned)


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
    parts: list[np.ndarray] = []
    for selected, (first, last) in zip(sections, pairwise(ends), strict=True):
        if isinstance(selected.path, LineString):
            parts.append(np.asarray(_trim_line(selected, first, last)))
        else:
            parts.append(
                get_coordinates(selected.path.shortest_divide_path(first, last))
            )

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
    source_cuts: SourceCuts = {}
    if for_drainage:
        # Split matching stream edges at the very same rounded joins. A
        # second intersection of the saved line with the unsplit stream
        # can invent a short crossing just before the shared stretch.
        for i, section in enumerate(sections):
            if section.source is None:
                continue
            for join in ends[i : i + 2]:
                for line_source, position in join.positions:
                    if line_source is section.path and position.fraction:
                        a, b = line_source.coords[position.vertex : position.vertex + 2]
                        source_cuts.setdefault(frozenset((a, b)), set()).add(join.point)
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
    return AssembledLine(geometry, followed_sources, source_cuts, breaks)
