"""Represent continuous WGS84 paths for planar topology operations."""

from collections.abc import Sequence
from fractions import Fraction
from itertools import pairwise
from typing import NamedTuple

import numpy as np
from shapely.geometry import LineString

from worldatlas.geodesy.wgs84 import (
    ExactPoint,
    LongitudeOrigin,
    align_longitudes,
    exact_point,
    longitude_offsets,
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


def continuous_line(
    xy: np.ndarray, origin: LongitudeOrigin
) -> tuple[np.ndarray, LineString]:
    """Separate the retained signed route from the line used to check simplicity.

    Args:
        xy: N-by-2 signed coordinates of the retained vertices.
        origin: Western edge of the route's working grid in degrees.

    Returns:
        Coordinates for storage and a continuous line for GEOS. When a
        crossing was trimmed away, a vertex on 180° takes the sign of
        the retained side.

    Raises:
        ValueError: An edge crosses the cut of the signed grid unexpectedly.
    """
    if not longitude_offsets(xy[:, 0]).any():
        return xy, LineString(xy)
    if origin == -180:
        raise ValueError('assembled boundary is not a continuous WGS84 line')
    plane = topology_paths([xy])
    working = plane.paths[0]
    if plane.vertices is None:
        # Only the sign at 180° can differ on a continuous signed grid.
        xy = working
    return xy, LineString(working)


def topology_paths(paths: Sequence[np.ndarray]) -> Topology:
    """Represent paths for incidence, simplicity and polygon overlay only.

    Args:
        paths: N-by-2 arrays of original coordinates, one per line or ring.

    Returns:
        Continuous planar paths and a lookup for the original vertices.
        Distances and positions must use the original coordinates instead.
    """
    origin, shifts = align_longitudes([path[:, 0] for path in paths])
    if origin == -180:
        return Topology(
            [
                np.column_stack((xy[:, 0] + turn, xy[:, 1]))
                for xy, turn in zip(paths, shifts, strict=True)
            ]
        )

    # Within a quarter turn of the date line, subtracting 180 from a
    # longitude in [90, 360] (or adding it in [-180, -90]) is exact by
    # Sterbenz's lemma. No precision test or inverse transform is needed.
    if all(np.all(np.abs(xy[:, 0]) >= 90) for xy in paths):
        plane = [
            np.column_stack((xy[:, 0] + (turn - 180), xy[:, 1]))
            for xy, turn in zip(paths, shifts, strict=True)
        ]
        return Topology(
            plane,
            {
                (u, v): (x, y)
                for xy, moved in zip(paths, plane, strict=True)
                for (x, y), (u, v) in zip(xy, moved, strict=True)
            },
        )

    points = [
        [exact_point(p, int(t)) for p, t in zip(xy, turns, strict=True)]
        for xy, turns in zip(paths, shifts, strict=True)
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
    columns: list[set[Fraction]] = [set() for _ in rows]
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
                trace.append((a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])))
            trace.append(b)
        for p in trace:
            columns[index[p[row]]].add(p[col])
        traces.append(trace)
    ranks = [{x: j for j, x in enumerate(sorted(xs))} for xs in columns]

    def label(p: ExactPoint) -> tuple[float, float]:
        """Identify a vertex by row and rank along that row.

        Args:
            p: Exact working coordinates.

        Returns:
            Integer coordinates with the original axis order.
        """
        i = index[p[row]]
        j = ranks[i][p[col]]
        return (i, j) if row == 0 else (j, i)

    return Topology(
        [np.array(list(map(label, trace))) for trace in traces],
        {label(p): vertex for p, vertex in originals.items()},
    )
