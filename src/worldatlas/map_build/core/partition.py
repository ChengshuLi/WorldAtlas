"""Run-interval regions separated by boundary cuts between cell centres."""

import math
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from fractions import Fraction
from itertools import groupby, pairwise
from pathlib import Path

import numpy as np
from shapely import (
    STRtree,
    box,
    contains_xy,
    get_coordinates,
    get_parts,
    get_rings,
    line_merge,
    polygonize,
    remove_repeated_points,
    union_all,
)
from shapely.geometry import LineString, MultiLineString, Point, Polygon
from shapely.geometry.base import BaseGeometry

from worldatlas.geodesy.geojson import Position
from worldatlas.geodesy.longitude import edge_longitude_offset, split_at_dateline
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.rle import RowRunIndex, open_mapped_array
from worldatlas.map_build.core.run_components import RunComponents
from worldatlas.map_build.execution.control import check_cancelled


class CutEdges:
    """Store which adjacent cells a source line separates.

    Horizontal cuts separate columns on one row. Vertical cuts separate
    rows in one column. A seam cut separates the last and first columns.
    """

    def __init__(self) -> None:
        """Start with no cuts or source paths."""
        self.horizontal: defaultdict[int, set[int]] = defaultdict(set)
        self.vertical: defaultdict[int, set[int]] = defaultdict(set)
        self.wrap: set[int] = set()  # blocks (x=W-1) <-> (x=0) on this row
        self.paths: list[tuple[tuple[Fraction, Fraction], ...]] = []

    def add_h(self, y: int, x: int) -> None:
        """Block the move between neighbouring columns.

        Args:
            y: Row of the blocked move.
            x: Column on the left of the cut.
        """
        self.horizontal[int(y)].add(int(x))

    def add_v(self, y: int, x: int) -> None:
        """Block the move between neighbouring rows.

        Args:
            y: Row above the cut.
            x: Column of the blocked move.
        """
        self.vertical[int(y)].add(int(x))

    def add_wrap(self, y: int) -> None:
        """Block the move between the last and first columns.

        Args:
            y: Row of the blocked move.
        """
        self.wrap.add(int(y))


def _scaled_segment(
    first: tuple[Fraction, Fraction], last: tuple[Fraction, Fraction]
) -> tuple[int, int, int, int, int]:
    """Put both endpoints and half-cell centres on one exact integer scale.

    Args:
        first: First endpoint in grid coordinates.
        last: Last endpoint in grid coordinates.

    Returns:
        (x0, y0, x1, y1, scale). Divide by scale to recover a coordinate.
    """
    coordinates = (*first, *last)
    scale = math.lcm(2, *(value.denominator for value in coordinates))
    x0, y0, x1, y1 = (
        value.numerator * (scale // value.denominator) for value in coordinates
    )
    return x0, y0, x1, y1, scale


def _crossings(
    x0: int, y0: int, x1: int, y1: int, scale: int, rows: range
) -> Iterator[tuple[int, int, int]]:
    """Intersect a segment with row centres after ordering it by increasing y.

    Yields:
        Row, column immediately west of the crossing, and division remainder.
        A zero remainder means the crossing is exactly at that column's centre.
    """
    dx, dy = x1 - x0, y1 - y0
    half = scale // 2
    denominator = scale * dy
    for row in rows:
        # Subtract half a cell before division to index centre-to-centre edges.
        offset = row * scale + half - y0
        edge, remainder = divmod((x0 - half) * dy + offset * dx, denominator)
        yield row, edge, remainder


def insert_segment_centres(segments: np.ndarray, grid: Grid) -> set[tuple[int, int]]:
    """Preserve hits and near misses before clipping the segments.

    Args:
        segments: Array of two-point WGS84 lines, updated in place.
        grid: Global map grid.

    Returns:
        Unique global (column, row) pairs exactly on the input lines.
    """

    def spans_centre(offsets: np.ndarray, size: int) -> np.ndarray:
        """Check segment bounds along one axis of the grid.

        Returns:
            One boolean per endpoint pair, true if it spans a cell centre.
        """
        start, end = offsets.T
        lo, hi = np.minimum(start, end), np.maximum(start, end)
        # Start in the cell containing lo. If its centre falls short, only
        # the next centre needs testing, regardless of the grid size.
        centre = np.floor(lo / grid.step) + 0.5
        centre += centre * grid.step < lo
        return (centre < size) & (centre * grid.step <= hi)

    # Compare offsets from the grid origin so equal positions round alike.
    endpoints = get_coordinates(segments).reshape(-1, 2, 2)
    candidates = spans_centre(endpoints[:, :, 0] - grid.west, grid.width)
    candidates &= spans_centre(grid.north - endpoints[:, :, 1], grid.height)
    hits: set[tuple[int, int]] = set()
    insertions = defaultdict(list)
    near_misses = []
    for i in map(int, np.flatnonzero(candidates)):
        a, b = map(tuple, endpoints[i])
        first, last = grid.exact_position(*a), grid.exact_position(*b)
        for point, cell in _centre_vertices(first, last, grid):
            if cell is not None:
                hits.add(cell)
            if point == a or point == b:
                continue
            insertions[i].append(point)
            if cell is None:
                near_misses.append((i, point))

    blocked = _blocked_vertices(segments, near_misses)
    for i, vertices in insertions.items():
        a, b = endpoints[i]
        interior = [point for point in vertices if (i, point) not in blocked]
        if interior:
            segments[i] = LineString([a, *interior, b])
    return hits


def _blocked_vertices(
    segments: np.ndarray, near_misses: list[tuple[int, Position]]
) -> set[tuple[int, Position]]:
    """Avoid closing a gap when rounding a proposed vertex.

    Returns:
        (Segment index, point) pairs where another original segment passes
        within one representable coordinate step of the proposed point.
    """
    if not near_misses:
        return set()
    # Index the few proposed vertices and query all original lines once.
    xy = np.array([point for _, point in near_misses])
    boxes = box(*np.nextafter(xy, -np.inf).T, *np.nextafter(xy, np.inf).T)
    lines, vertices = STRtree(boxes).query(segments, predicate="intersects")
    return {
        near_misses[j]
        for i, j in zip(lines, vertices, strict=True)
        if near_misses[j][0] != i
    }


def _centre_vertices(
    first: tuple[Fraction, Fraction],
    last: tuple[Fraction, Fraction],
    grid: Grid,
) -> Iterator[tuple[Position, tuple[int, int] | None]]:
    """Keep the side of a centre stable when an overlay clips the segment.

    Yields:
        Geographic vertex and, only for an exact hit, its column and row.
        Columns can extend into the adjacent copy across the date line.
    """
    x0, y0, x1, y1, scale = _scaled_segment(first, last)
    # Scan columns on shallow lines so interpolation always uses the
    # longer axis. This also handles horizontal lines without a separate scan.
    columns = abs(x1 - x0) > abs(y1 - y0)
    if columns:
        x0, y0, x1, y1 = y0, x0, y1, x1
    if y0 == y1:
        return  # Repeated source vertex.
    reverse = y0 > y1
    if reverse:
        x0, y0, x1, y1 = x1, y1, x0, y0
    half = scale // 2
    # Clipping keeps a horizontal or vertical line's constant coordinate.
    # Skip it unless it passes through cell centres.
    if x0 == x1 and x0 % scale != half:
        return
    rows = range((y0 + half - 1) // scale, (y1 + half) // scale)
    if reverse:
        rows = rows[::-1]
    denominator = (y1 - y0) * scale
    # One float step at a full turn bounds rounding on either geographic
    # axis. Only the integer remainder decides which side a centre is on.
    limit = math.ulp(360.0) / grid.step
    for row, col, remainder in _crossings(x0, y0, x1, y1, scale, rows):
        # Measure from the nearer centre, keeping the sign of the offset.
        if 2 * remainder > denominator:
            col += 1
            remainder -= denominator
        x, y = (row, col) if columns else (col, row)
        # Longitude wraps across the seam. Only latitude has a hard limit.
        if not 0 <= y < grid.height or abs(remainder) / denominator > limit:
            continue
        lon, lat = float(grid.longitude(x)), float(grid.latitude(y))
        if remainder == 0:
            yield (lon, lat), (x, y)
        else:
            # Round a near miss to the closest representable coordinate
            # on its true side, never onto the centre.
            origin = lat if columns else lon
            delta = -remainder if columns else remainder
            value = float(Fraction(origin) + Fraction(grid.step) * delta / denominator)
            if value == origin:
                value = math.nextafter(origin, math.inf if delta > 0 else -math.inf)
            yield ((lon, value) if columns else (value, lat)), None


def split_grid_line(line: LineString, grid: Grid) -> list[LineString]:
    """Preserve the side of nearby centres before splitting at the date line.

    Returns:
        Ordered line parts within the signed longitude range.
    """
    west, _, east, _ = line.bounds
    if not edge_longitude_offset(west, east):
        return [line]
    points = [line.coords[0]]
    for a, b in pairwise(line.coords):
        shift = edge_longitude_offset(a[0], b[0])
        if shift and a[1] != b[1]:
            first = grid.exact_position(*a)
            last = grid.exact_position(*b, longitude_offset=shift)
            for point, _ in _centre_vertices(first, last, grid):
                if point != a and point != b:
                    points.append(point)
        points.append(b)
    return [LineString(part) for part in split_at_dateline(points)]


def _scan_crossings(
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    scale: int,
    scanlines: range,
    edges: range,
    *,
    scan_rows: bool,
) -> Iterator[tuple[int, int]]:
    """Find which centre-to-centre edges a segment crosses.

    Resolve exact hits as if each centre moved south by t and west by t²
    as t tends to zero from above. The scan uses integers, including the
    exact sign of the segment's slope. It never moves the coordinates.

    Args:
        x0: Scaled first endpoint along the scanline.
        y0: Scaled first endpoint across scanlines.
        x1: Scaled last endpoint along the scanline.
        y1: Scaled last endpoint across scanlines.
        scale: Integer units in one cell.
        scanlines: Contiguous range of rows or columns to scan.
        edges: Edge indices to keep along each scanline.
        scan_rows: True for east-west edges, false for north-south edges
            with the input axes swapped.

    Yields:
        (scanline index, edge index). An edge index is the column to its
        west on a row scan or the row to its north on a column scan.
    """
    if y0 == y1:
        # A parallel segment cannot intersect the shifted scanline.
        return
    if y0 > y1:
        x0, y0, x1, y1 = x1, y1, x0, y0

    # At an endpoint exactly on a scanline, looking south includes the
    # northern end. Looking west includes the eastern end instead.
    half = scale // 2
    endpoint_adjustment = int(scan_rows)
    first_row = max(scanlines.start, (y0 + half - endpoint_adjustment) // scale)
    last_row = min(scanlines.stop - 1, (y1 - half - endpoint_adjustment) // scale)
    # When the crossing is exactly at a centre, the south step dominates.
    # On a row scan the crossing moves west only if the line slopes west as
    # it goes south. On a column scan the shifted centre is always farther
    # south than an exact centre crossing.
    use_previous_edge = not scan_rows or x1 < x0
    rows = range(first_row, last_row + 1)
    for row, edge, remainder in _crossings(x0, y0, x1, y1, scale, rows):
        if remainder == 0 and use_previous_edge:
            edge -= 1
        if edge in edges:
            yield row, edge


def face_at_centre(parts: np.ndarray, grid: Grid, x: int, y: int) -> int:
    """Resolve a centre on a boundary using the grid's exact crossing rule.

    Returns:
        Index of the polygon containing the centre under the grid's
        south-then-west rule, counting crossings eastward through all rings.
    """
    rings, faces = get_rings(parts, return_index=True)
    points, ids = get_coordinates(rings, return_index=True)
    # Exclude edges outside the eastward ray before exact arithmetic.
    east = points[:, 0] - grid.west
    south = grid.north - points[:, 1]
    row = (y + 0.5) * grid.step
    candidates = (
        (ids[:-1] == ids[1:])
        & (points[:-1, 1] != points[1:, 1])
        & (np.maximum(east[:-1], east[1:]) >= (x + 0.5) * grid.step)
        & (np.minimum(south[:-1], south[1:]) <= row)
        & (np.maximum(south[:-1], south[1:]) >= row)
    )
    # An odd number of crossings puts the centre inside a face. A hole
    # contributes its own crossings to the same polygon.
    inside = np.zeros(len(parts), dtype=bool)
    for i in np.flatnonzero(candidates):
        a = grid.exact_position(*points[i])
        b = grid.exact_position(*points[i + 1])
        for _ in _scan_crossings(
            *_scaled_segment(a, b),
            range(y, y + 1),
            range(x, grid.width),
            scan_rows=True,
        ):
            inside[faces[ids[i]]] ^= True
    (face,) = np.flatnonzero(inside)
    return int(face)


def rasterize_barriers(
    paths: Iterable[Iterable[tuple[Fraction | float, Fraction | float]]],
    width: int,
    height: int,
) -> CutEdges:
    """Block moves between adjacent cell centres that cross a source line.

    Args:
        paths: Polylines in grid coordinates, where each cell centre is at a
            half-integer.
        width: Number of grid columns.
        height: Number of grid rows.

    Returns:
        Horizontal, vertical and seam cuts using the south-then-west
        convention for exact hits.
    """
    cuts = CutEdges()
    rows, columns = range(height), range(width)
    horizontal, vertical = range(-1, width - 1), range(height - 1)

    for path in paths:
        check_cancelled()
        # Keep the intersection math exact, including when two points would
        # round to the same float. Only consecutive identical points disappear.
        points = tuple(
            point for point, _ in groupby((Fraction(x), Fraction(y)) for x, y in path)
        )
        if len(points) < 2:
            continue
        # Keep the path passed to the geometric face builder in a stable order.
        points = min(points, points[::-1])
        cuts.paths.append(points)
        for first, last in pairwise(points):
            x0, y0, x1, y1, scale = _scaled_segment(first, last)
            # Crossings on a row block moves between columns. Swap the axes
            # to find crossings on a column that block moves between rows.
            for y, x in _scan_crossings(
                x0, y0, x1, y1, scale, rows, horizontal, scan_rows=True
            ):
                if x == -1:
                    cuts.add_wrap(y)
                else:
                    cuts.add_h(y, x)
            for x, y in _scan_crossings(
                y0, x0, y1, x1, scale, columns, vertical, scan_rows=False
            ):
                cuts.add_v(y, x)
    return cuts


def split_eligible(
    intervals: Iterable[tuple[int, int]], blocked_edges: list[int], width: int
) -> list[tuple[int, int]]:
    """Cut open intervals into pieces at blocked horizontal connections.

    Args:
        intervals: Eligible (start, end) column pairs.
        blocked_edges: Sorted list of columns to the left of a cut.
        width: Number of grid columns.

    Returns:
        Smaller (start, end) pairs. For example, (0, 5) cut after column 2
        gives (0, 3) and (3, 5).

    Raises:
        ValueError: An input interval is outside the grid or empty.
    """
    out = []
    for a, b in intervals:
        if not (0 <= a < b <= width):
            raise ValueError(f"invalid eligible interval {(a, b)}")
        i = bisect_left(blocked_edges, a)
        j = bisect_left(blocked_edges, b - 1)
        start = a
        for edge in blocked_edges[i:j]:
            out.append((start, edge + 1))
            start = edge + 1
        out.append((start, b))
    return out


def geographic_cuts(geometries: Iterable[dict], grid: Grid) -> CutEdges:
    """Translate WGS84 lines into cuts in the cell grid.

    Args:
        geometries: GeoJSON LineString and MultiLineString objects.
        grid: Grid on which to block connections.

    Returns:
        Cuts between cells, including across the longitude seam.
    """
    lines = []
    for geometry in geometries:
        if geometry["type"] == "LineString":
            lines.append(geometry["coordinates"])
        else:
            lines.extend(geometry["coordinates"])
    if len(lines) > 1:
        # A bend split between files must supply the same tangent as an
        # interior vertex. Join exact endpoints and leave branches at junctions.
        joined = line_merge(MultiLineString(lines))
        lines = [part.coords for part in get_parts(joined)]

    copies = []
    for line in lines:
        coordinates = tuple(map(tuple, line))
        coordinates = min(coordinates, coordinates[::-1])
        path = []
        previous = None
        offset = 0
        for lon, lat in coordinates:
            if previous is not None:
                offset += edge_longitude_offset(previous, lon)
            path.append(grid.exact_position(lon, lat, longitude_offset=offset))
            previous = lon
        # A path can wrap around the globe more than once. Keep every copy
        # that reaches the grid or its one-column margin at the longitude seam.
        west_column = min(x for x, _ in path)
        east_column = max(x for x, _ in path)
        first_turn = math.ceil((-1 - east_column) / grid.width)
        last_turn = math.floor((grid.width + 1 - west_column) / grid.width)
        for turn in range(first_turn, last_turn + 1):
            shift = turn * grid.width
            copies.append([(x + shift, y) for x, y in path])
    return rasterize_barriers(copies, grid.width, grid.height)


def _extend_past_corridor(
    endpoint: np.ndarray,
    outward: np.ndarray,
    corridor: BaseGeometry,
    ray_length: float,
) -> np.ndarray:
    """Find a point beyond the first corridor exit from a line endpoint.

    Args:
        endpoint: Length-two array of endpoint grid coordinates.
        outward: Length-two array pointing away from the adjacent vertex.
        corridor: Area around the original boundary lines.
        ray_length: Length in cells sufficient to cross the whole corridor.

    Returns:
        Length-two array of grid coordinates one cell past the exit.
    """
    length = np.linalg.norm(outward)
    ray = LineString([endpoint, endpoint + ray_length * outward / length])
    endpoint_point = Point(endpoint)
    for part in get_parts(ray.intersection(corridor)):
        if part.geom_type == "LineString" and part.distance(endpoint_point) == 0:
            # The ray can re-enter the corridor. Use the part that starts at
            # the boundary endpoint and runs to the first exit.
            exit_point = max(
                part.coords,
                key=lambda point: np.linalg.norm(np.asarray(point) - endpoint),
            )
            return np.asarray(exit_point) + outward / length
    # The endpoint is already at the edge when the ray leaves immediately.
    return endpoint + outward / length


def _boundary_corridor_faces(
    paths: Iterable[Sequence[tuple[Fraction, Fraction]]],
    grid: Grid,
) -> Iterator[tuple[Polygon, Polygon]]:
    """Find connected parts of each boundary face inside the map.

    Args:
        paths: Lines in grid coordinates, with consecutive duplicates removed.
        grid: The map whose cells can be reconnected.

    Yields:
        Original face and the part through which runs can reconnect.
    """
    # Shapely uses floats. Distinct fractions can become identical upon
    # conversion. Drop exact duplicates in this representation as well.
    lines = [remove_repeated_points(LineString(path), tolerance=0) for path in paths]
    lines = [line for line in lines if line.length > 0]
    if not lines:
        return
    # Simplify only the shape used to find nearby cells. Draw the actual
    # divisions inside that shape using the full source lines.
    corridor = union_all(
        [line.simplify(0.25).buffer(2, cap_style="flat", quad_segs=1) for line in lines]
    )
    west, north, east, south = corridor.bounds
    ray_length = 2 * math.hypot(east - west, south - north)
    # Close faces against the corridor edge so a line that stops within
    # the corridor can still separate the cells on its two sides.
    extended = []
    for line in lines:
        points = np.asarray(line.coords)
        first = _extend_past_corridor(
            points[0], points[0] - points[1], corridor, ray_length
        )
        last = _extend_past_corridor(
            points[-1], points[-1] - points[-2], corridor, ray_length
        )
        extended.append(LineString([first, *points, last]))
    network = union_all([corridor.boundary, *extended])
    extent = box(0, 0, grid.width, grid.height)
    for face in get_parts(polygonize(get_parts(network))):
        if not corridor.covers(face.representative_point()):
            continue
        # A translated path can go around a branch outside the map. The
        # row scan already handles neighbours across the date line.
        if extent.covers(face):
            yield face, face
            continue
        for part in get_parts(face.intersection(extent)):
            if isinstance(part, Polygon) and not part.is_empty:
                yield face, part


def _face_rows(face: Polygon, row_index: RowRunIndex) -> Iterator[tuple[int, int, int]]:
    """Bound the columns worth testing on each row of a narrow face.

    Args:
        face: Corridor polygon in grid coordinates.
        row_index: Occupied row range of the division.

    Yields:
        Row, first column and exclusive end column. Bounds may include
        gaps and holes. Only the polygon test decides membership.
    """
    xmin, ymin, xmax, ymax = face.bounds
    rows = range(
        max(row_index.first_row, math.floor(ymin)),
        min(row_index.end_row, math.floor(ymax) + 1),
    )
    if not rows:
        return
    # A row through the interior must cross the exterior on both sides.
    # Bound each crossing by the edge endpoints without interpolating it.
    left = np.full(len(rows), math.floor(xmax))
    right = np.full(len(rows), math.floor(xmin))
    vertices = np.floor(get_coordinates(face.exterior)).astype(np.int64)
    low = np.minimum(vertices[:-1], vertices[1:])
    high = np.maximum(vertices[:-1], vertices[1:])
    for (x0, y0), (x1, y1) in zip(low, high, strict=True):
        if y1 < rows.start or y0 >= rows.stop:
            continue
        span = slice(max(0, y0 - rows.start), y1 + 1 - rows.start)
        left[span] = np.minimum(left[span], x0)
        right[span] = np.maximum(right[span], x1)
    for i, y in enumerate(rows):
        yield y, int(left[i]), int(right[i]) + 1


def reconnect_runs_within_faces(
    path: Path,
    row_index: RowRunIndex,
    faces: Iterable[tuple[Polygon, Polygon]],
    dsu: RunComponents,
    uncut: RunComponents,
) -> None:
    """Rejoin pieces of the same geometric face through a narrow passage.

    A passage may be too narrow to contain a path through neighbouring cell
    centres. Rejoin runs that touch the same face and belonged to the same
    connected part of the scope before applying the boundary.

    Args:
        path: Binary file of (first_column, end_column, node_id) records.
        row_index: Window of offsets into the run records.
        faces: Original faces paired with their connected parts inside the map.
        dsu: Sets of connected runs to update.
        uncut: Sets of connected scope runs before applying the boundary.
    """
    with open_mapped_array(path, "<u4") as node_values:
        nodes = node_values.reshape(-1, 3)
        for face, part in faces:
            scope_nodes: dict[int, int] = {}
            for y, xmin, xmax in _face_rows(part, row_index):
                check_cancelled()
                current = nodes[row_index.run_slice(y)]
                first = np.searchsorted(current[:, 1], xmin, side="right")
                last = np.searchsorted(current[:, 0], xmax, side="left")
                for left, right, node in current[first:last]:
                    node = int(node)
                    scope_root = uncut.find(node)
                    # A second hit in an already connected piece cannot
                    # join any new runs to this face.
                    first_hit = scope_nodes.get(scope_root)
                    if first_hit is not None and dsu.find(node) == dsu.find(first_hit):
                        continue
                    centre_columns = (
                        np.arange(
                            max(int(left), xmin), min(int(right), xmax), dtype=float
                        )
                        + 0.5
                    )
                    # Clipping can round a crossing onto the wrong side of a
                    # cell centre. Only the original face can admit a centre.
                    inside = contains_xy(face, centre_columns, y + 0.5)
                    if part is not face:
                        inside &= contains_xy(part, centre_columns, y + 0.5)
                    if inside.any():
                        dsu.union(scope_nodes.setdefault(scope_root, node), node)


def divide_regions(
    eligible_rows: Callable[[int], Iterable[tuple[int, int]]],
    grid: Grid,
    cuts: CutEdges,
    labels: Sequence[tuple[int, int, int]],
    directory: Path | str,
    *,
    rows: range | None = None,
) -> tuple[RowRunIndex, dict[int, int]]:
    """Build and label connected regions without expanding runs into cells.

    Args:
        eligible_rows: For each row, gives the sorted eligible column intervals.
        grid: Grid to divide.
        cuts: Connections blocked by boundaries.
        labels: (entity_id, column, row) for each label cell.
        directory: New directory for the temporary node records.
        rows: Global row range to consider. Omit to consider the whole grid.

    Returns:
        Compact row index and a mapping from region root IDs to owner IDs.
        Unlabelled regions are absent from the mapping.

    Raises:
        ValueError: A label falls outside the scope, labels disagree within
            a region, or an interval is invalid.
    """
    directory = Path(directory)
    directory.mkdir()
    labels_by_row = defaultdict(list)
    for index, (entity, x, y) in enumerate(labels):
        if (
            not 0 < entity < 2**32
            or not 0 <= x < grid.width
            or not 0 <= y < grid.height
        ):
            raise ValueError("invalid divided-face label")
        labels_by_row[y].append((index, entity, x))
    dsu = RunComponents()
    uncut = RunComponents() if cuts.paths else None
    offsets = [0]
    previous_runs = np.empty((0, 3), dtype=np.uint32)
    no_cuts = np.empty(0, dtype=np.int64)
    label_nodes = {}
    rows = range(grid.height) if rows is None else rows
    with (directory / "nodes.u32le").open("xb") as output:
        for y in rows:
            check_cancelled()
            raw = list(eligible_rows(y))
            if raw != sorted(raw) or any(a[1] > b[0] for a, b in zip(raw, raw[1:])):
                raise ValueError("partition scope intervals overlap or are unordered")
            horizontal_cuts = sorted(cuts.horizontal.get(y, ()))
            intervals = split_eligible(raw, horizontal_cuts, grid.width)
            current_runs = np.empty((len(intervals), 3), dtype=np.uint32)
            current_runs[:, :2] = np.asarray(intervals, dtype=np.uint32).reshape(-1, 2)
            current_runs[:, 2] = dsu.add_runs(len(intervals))
            if uncut is not None:
                # Keep the same run IDs in both versions of the scope.
                uncut.add_runs(len(intervals))
                uncut.connect_partition_row(
                    previous_runs, current_runs, no_cuts, no_cuts, grid.width, True
                )
            dsu.connect_partition_row(
                previous_runs,
                current_runs,
                np.asarray(horizontal_cuts, dtype=np.int64),
                np.asarray(sorted(cuts.vertical.get(y - 1, ())), dtype=np.int64),
                grid.width,
                y not in cuts.wrap,
            )
            for index, entity, column in labels_by_row.get(y, ()):
                # Exclusive end columns locate the first run that could contain the label.
                run = int(np.searchsorted(current_runs[:, 1], column, side="right"))
                if run < len(current_runs) and current_runs[run, 0] <= column:
                    label_nodes[index] = (entity, int(current_runs[run, 2]))
            current_runs.astype("<u4", copy=False).tofile(output)
            offsets.append(len(dsu))
            previous_runs = current_runs
    if len(label_nodes) != len(labels):
        raise ValueError("a divided-face label lies outside the computational scope")
    initial_roots = dsu.root_ids()
    distinct, inverse = np.unique(initial_roots, return_inverse=True)
    row_index = RowRunIndex(rows.start, np.asarray(offsets, dtype=np.uint64)).trimmed()
    # Join pieces in the same geometric face before checking its labels.
    if len(distinct) > 1 and uncut is not None:
        faces = _boundary_corridor_faces(cuts.paths, grid)
        reconnect_runs_within_faces(
            directory / "nodes.u32le", row_index, faces, dsu, uncut
        )
    roots = np.fromiter((dsu.find(int(root)) for root in distinct), dtype=np.uint32)[
        inverse
    ]
    owners = {}
    for entity, node in label_nodes.values():
        root = dsu.find(node)
        if root in owners and owners[root] != entity:
            raise ValueError(
                f"conflicting labels {owners[root]} and {entity} share a face"
            )
        owners[root] = entity
    # Save the final component ID in each run so readers can use it directly.
    with open_mapped_array(directory / "nodes.u32le", "<u4", writable=True) as nodes:
        records = nodes.reshape(-1, 3)
        records[:, 2] = roots[records[:, 2]]
    return row_index, owners
