"""Work with continuous WGS84 paths and polygon overlays."""

from collections.abc import Iterator, Sequence
from itertools import pairwise
from typing import NamedTuple, cast

import numpy as np
from shapely import STRtree, area, get_parts, linestrings
from shapely.geometry import LineString
from shapely.geometry.base import BaseGeometry

from worldatlas.geodesy.longitude import (
    ExactPoint,
    LongitudeOrigin,
    LongitudePath,
    choose_longitude_grid,
    exact_point,
    grid_edge_longitude,
)


class Topology(NamedTuple):
    """Keep planar paths for GEOS and the source vertices of a shared edge."""

    paths: list[np.ndarray]
    vertices: dict[tuple[float, float], tuple[float, float]] | None = None

    def source_line(self, edge: LineString) -> LineString:
        """Read a shared boundary in source order without inverting a projection.

        Args:
            edge: Continuous intersection of two non-overlapping polygon groups.

        Returns:
            Original vertices along the overlap, excluding temporary subdivisions.
        """
        if self.vertices is None:
            return edge
        return LineString(
            [self.vertices[x, y] for x, y in edge.coords if (x, y) in self.vertices]
        )


def polygon_parts(overlay: BaseGeometry | np.ndarray) -> np.ndarray:
    """Keep the area pieces of a polygon overlay.

    Args:
        overlay: A Shapely overlay result or an array of results.

    Returns:
        A flat array of polygons, excluding empty parts and contacts along
        a point or line.
    """
    parts = get_parts(overlay)
    return parts[area(parts) > 0]


def line_edges(xy: np.ndarray, starts: np.ndarray | slice = slice(None)) -> np.ndarray:
    """Create straight edges in source order.

    Args:
        xy: N-by-2 array of continuous planar coordinates.
        starts: Indices of first vertices, or all consecutive pairs by default.

    Returns:
        One Shapely line per selected edge.
    """
    return cast(
        np.ndarray, linestrings(np.stack((xy[:-1][starts], xy[1:][starts]), axis=1))
    )


def edge_candidates(
    edges: np.ndarray, queries: np.ndarray
) -> Iterator[tuple[int, np.ndarray]]:
    """Query one bounding box at a time to keep candidate storage linear.

    Args:
        edges: Shapely edges of the indexed path in source order.
        queries: Edges or points on the same continuous grid.

    Yields:
        Each query index and the indices of potentially touching edges.
    """
    tree = STRtree(edges)
    for i, query in enumerate(queries):
        yield i, tree.query(query)


def edge_contacts(
    a: ExactPoint, b: ExactPoint, c: ExactPoint, d: ExactPoint
) -> set[ExactPoint]:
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


class LineTopology(NamedTuple):
    """Describe a path without adding vertices to the stored line."""

    vertices: np.ndarray
    is_simple: bool
    is_closed: bool

    @property
    def is_ring(self) -> bool:
        """Check whether the path is a simple closed line.

        Returns:
            True when the two arcs of a ring can be selected.
        """
        return self.is_closed and self.is_simple


def _exact_plane(
    paths: Sequence[np.ndarray],
    origin: LongitudeOrigin,
    path_offsets: Sequence[np.ndarray],
) -> list[np.ndarray] | None:
    """Place paths together when translation preserves every coordinate.

    Args:
        paths: Original longitude and latitude arrays.
        origin: Western edge of the continuous grid in degrees.
        path_offsets: Per-vertex whole-turn offsets for each path.

    Returns:
        Paths relative to the grid centre, or None when rounding is possible.
    """
    plane = []
    for xy, offsets in zip(paths, path_offsets, strict=True):
        centred_offsets = offsets - (origin + 180)
        moved = xy.copy()
        moved[:, 0] += centred_offsets
        # Subtracting 180 from [90, 360] is exact. For smaller magnitudes
        # the inverse is exact instead, so a round trip detects any loss.
        if origin == 0 and not np.array_equal(moved[:, 0] - centred_offsets, xy[:, 0]):
            return None
        plane.append(moved)
    return plane


def line_topology(xy: np.ndarray, *, signed_only: bool = False) -> LineTopology:
    """Check a line or ring without subdividing its edges.

    Args:
        xy: N-by-2 longitude and latitude pairs.
        signed_only: Require a continuous line on the signed grid.

    Returns:
        Source vertices and the line's simplicity and closure. If trimming
        removed a crossing, 180° takes the sign of the retained side.

    Raises:
        ValueError: The line cannot use the required grid.
    """
    working = xy
    path = LongitudePath(xy[:, 0])
    # Keep both copies of a shared endpoint until the incident edges
    # have determined its sign. This also preserves directed half-turns.
    if path.offsets.any() or np.any(np.abs(path.longitudes) >= 180):
        origin, path_offsets = choose_longitude_grid([path])
        if signed_only and origin == 0:
            raise ValueError('terrain drainage requires a continuous signed WGS84 line')
        plane = _exact_plane([xy], origin, path_offsets)
        stored = xy
        if origin == 0 and np.any(
            (np.abs(path.longitudes) == 180) | (path.longitudes == 360)
        ):
            # Preserve all other source digits. A directed half-turn from
            # 180 to 360 must be written as −180 to 0.
            stored = xy.copy()
            edge = grid_edge_longitude(path.longitudes, path_offsets[0], origin)
            stored[np.abs(path.longitudes) == 180, 0] = -180 if edge == 360 else 180
            stored[path.longitudes == 360, 0] = 0
        if plane is None:
            return _indexed_line(xy, path_offsets[0])._replace(vertices=stored)
        working = plane[0]
        xy = working if origin == -180 else stored
    line = LineString(working)
    return LineTopology(xy, line.is_valid and line.is_simple, line.is_closed)


def _indexed_line(xy: np.ndarray, offsets: np.ndarray) -> LineTopology:
    """Check exact edge contacts in a wide path crossing the date line.

    Args:
        xy: N-by-2 original coordinates.
        offsets: Whole-turn offsets in degrees for the source vertices.

    Returns:
        Original vertices and the topology of the continuous path.
    """
    # Keep duplicate vertices in storage, but omit zero-length edges when
    # determining adjacency. Rounded coordinates only prune disjoint boxes.
    points = [exact_point(p, int(t)) for p, t in zip(xy, offsets, strict=True)]
    keep = [i for i, point in enumerate(points) if i == 0 or point != points[i - 1]]
    points = [points[i] for i in keep]
    closed = points[0] == points[-1]
    edges = line_edges(np.column_stack((xy[:, 0] + offsets, xy[:, 1]))[keep])
    for i, candidates in edge_candidates(edges, edges):
        a, b = points[i], points[i + 1]
        for j in candidates[candidates > i].tolist():
            c, d = points[j], points[j + 1]
            # Consecutive edges meet at b. They can only overlap if they
            # reverse direction, including on vertical runs.
            if j == i + 1 and (a < b < d or d < b < a):
                continue
            adjacent = j == i + 1 or (closed and i == 0 and j == len(edges) - 1)
            if len(edge_contacts(a, b, c, d)) > int(adjacent):
                return LineTopology(xy, False, closed)
    return LineTopology(xy, True, closed)


def topology_paths(paths: Sequence[np.ndarray]) -> Topology:
    """Align all rings of a polygon selection for GEOS validation or overlay.

    Args:
        paths: N-by-2 arrays of original coordinates, one per line or ring.

    Returns:
        Continuous planar paths and a lookup for the original vertices.
        Distances and positions must use the original coordinates instead.
    """
    origin, path_offsets = choose_longitude_grid(
        [LongitudePath(xy[:, 0]) for xy in paths]
    )
    plane = _exact_plane(paths, origin, path_offsets)
    if plane is not None:
        if origin == -180:
            return Topology(plane)
        return Topology(
            plane,
            {
                (u, v): (x, y)
                for xy, moved in zip(paths, plane, strict=True)
                for (x, y), (u, v) in zip(xy, moved, strict=True)
            },
        )

    points = [
        [exact_point(p, int(t)) for p, t in zip(xy, offsets, strict=True)]
        for xy, offsets in zip(paths, path_offsets, strict=True)
    ]
    originals = {
        point: (x, y)
        for path, xy in zip(points, paths, strict=True)
        for point, (x, y) in zip(path, xy, strict=True)
    }
    return _ordered_paths(points, originals)


def _ordered_paths(
    paths: list[list[ExactPoint]],
    originals: dict[ExactPoint, tuple[float, float]],
) -> Topology:
    """Preserve exact incidence when a single floating-point shift can lose digits.

    Args:
        paths: Original vertices with whole turns added exactly.
        originals: Provider coordinates keyed by their aligned position.

    Returns:
        Integer vertex labels usable for topology checks in GEOS.
    """
    # Sweep in the direction with fewer subdivisions. A long coastline
    # can cross one latitude thousands of times while advancing east.
    axes = [
        {value: i for i, value in enumerate(sorted({p[d] for p in originals}))}
        for d in (0, 1)
    ]
    cost = [
        sum(abs(index[a[d]] - index[b[d]]) for path in paths for a, b in pairwise(path))
        for d, index in enumerate(axes)
    ]
    row = cost.index(min(cost))
    col = 1 - row
    index = axes[row]
    rows = list(index)
    by_row: list[set[ExactPoint]] = [set() for _ in rows]
    traces = []
    # Between consecutive rows two straight edges cross iff their order
    # reverses. Equal positions retain touches and shared segments.
    for path in paths:
        trace = [path[0]]
        for a, b in pairwise(path):
            first, last = index[a[row]], index[b[row]]
            step = 1 if first < last else -1
            for i in range(first + step, last, step):
                t = (rows[i] - a[row]) / (b[row] - a[row])
                value = a[col] + t * (b[col] - a[col])
                trace.append((rows[i], value) if row == 0 else (value, rows[i]))
            trace.append(b)
        for point in trace:
            by_row[index[point[row]]].add(point)
        traces.append(trace)

    # Each row has one fixed coordinate, so sorting its points ranks the other.
    labels = {
        point: (i, j) if row == 0 else (j, i)
        for i, points in enumerate(by_row)
        for j, point in enumerate(sorted(points))
    }
    return Topology(
        [np.array([labels[p] for p in trace]) for trace in traces],
        {labels[p]: vertex for p, vertex in originals.items()},
    )
