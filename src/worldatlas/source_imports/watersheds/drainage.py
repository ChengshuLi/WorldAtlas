"""Find where water goes on an elevation grid.

Each cell can send water to one of its eight neighbors. A mapped river
can carry that water to more than one destination after the river splits.
"""

import heapq
import os
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from numba import njit
from numpy.typing import ArrayLike
from pyproj import CRS, Transformer

from worldatlas.geodesy.wgs84 import geodesic_distances
from worldatlas.source_imports.watersheds.terrain import TerrainGrid

UNKNOWN = -1


def _check_cell_coordinates(lon: ArrayLike, lat: ArrayLike) -> None:
    """Check WGS84 cell centers, including cells without neighbors.

    Args:
        lon: Longitudes in degrees.
        lat: Latitudes in degrees.

    Raises:
        ValueError: A coordinate is nonfinite or a latitude is out of range.
    """
    if (
        not np.isfinite(lon).all()
        or not np.isfinite(lat).all()
        or np.any(np.abs(lat) > 90)
    ):
        raise ValueError('invalid WGS84 cell coordinates')


def _neighbor_lengths(
    lon1: ArrayLike, lat1: ArrayLike, lon2: ArrayLike, lat2: ArrayLike
) -> np.ndarray:
    """Measure the distance used as the denominator of each slope.

    Args:
        lon1: Starting longitudes in degrees.
        lat1: Starting latitudes in degrees.
        lon2: Neighbor longitudes in degrees.
        lat2: Neighbor latitudes in degrees.

    Returns:
        Positive WGS84 distances in metres.

    Raises:
        ValueError: Neighboring cell centers coincide or the distance is invalid.
    """
    length = geodesic_distances(lon1, lat1, lon2, lat2)
    if np.any(length <= 0):
        raise ValueError('invalid neighboring-cell distance')
    return length


def neighbor_distances_metres(grid: TerrainGrid) -> np.ndarray:
    """Measure distances between all horizontally, vertically, or diagonally adjacent cells.

    Args:
        grid: Terrain grid with its native coordinates and coordinate reference.

    Returns:
        One grid of WGS84 distances in metres for each of four directions:
        east, south, southeast, and southwest. The distance from A to B
        equals the distance from B to A, so four grids cover all eight neighbors.

    Raises:
        ValueError: A transformed coordinate or neighboring-cell distance is invalid.
    """
    height, width = grid.elevation.shape
    distances = np.zeros((4, height, width), dtype='float64')
    crs = CRS.from_user_input(grid.crs)
    wgs84 = CRS.from_epsg(4326)
    _, dx, row_skew, _, column_skew, _ = grid.native_origin or grid.transform

    if row_skew == column_skew == 0 and crs.equals(wgs84, ignore_axis_order=True):
        # Each row on the WGS84 ellipsoid has one east-west spacing. Using
        # rounded absolute longitudes can break a tie between equal slopes.
        lon, lat = grid.cell_coordinates(np.arange(height), 0)
        _check_cell_coordinates(lon, lat)
        rows = np.asarray(lat)[:, None]
        distances[1, :-1, :] = _neighbor_lengths(0.0, rows[:-1], 0.0, rows[1:])
        if width > 1:
            distances[0, :, :-1] = _neighbor_lengths(0.0, rows, dx, rows)
            diagonal = _neighbor_lengths(0.0, rows[:-1], dx, rows[1:])
            distances[2, :-1, :-1] = diagonal
            distances[3, :-1, 1:] = diagonal
        return distances

    to_geo = Transformer.from_crs(crs, wgs84, always_xy=True)

    def calculate_rows(first: int) -> None:
        """Fill one batch of the grid's adjacent-cell distances.

        Args:
            first: First terrain row in the batch.
        """
        last = min(height, first + 128)
        # A block ending at row 127 needs row 128 to measure the distances
        # from the last row to its neighbors below.
        stop = min(height, last + 1)
        columns, rows = np.meshgrid(np.arange(width), np.arange(first, stop))
        lon, lat = to_geo.transform(
            *grid.cell_coordinates(rows, columns), errcheck=True
        )
        _check_cell_coordinates(lon, lat)
        count = last - first
        for plane, dr, dc in ((0, 0, 1), (1, 1, 0), (2, 1, 1), (3, 1, -1)):
            n = min(count, height - first - dr)
            a = slice(max(0, -dc), min(width, width - dc))
            b = slice(max(0, dc), min(width, width + dc))
            if n == 0 or width <= abs(dc):
                continue
            distances[plane, first : first + n, a] = _neighbor_lengths(
                lon[:n, a], lat[:n, a], lon[dr : n + dr, b], lat[dr : n + dr, b]
            )

    with ThreadPoolExecutor(max_workers=os.cpu_count() or 1) as executor:
        # Consume every result so errors in a worker reach the caller.
        list(executor.map(calculate_rows, range(0, height, 128)))
    return distances


@njit(cache=True)
def _fill_depressions(
    elevation: np.ndarray, closed: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Raise pits to their lowest outlet height and remember the way out.

    Start at crop edges and known stopping points and visit cells in order
    of the lowest water level that can reach them. For a 3 m pit whose
    lowest outlet is 5 m, the working height becomes 5 m.

    Args:
        elevation: Two-dimensional grid of original heights in metres.
        closed: Boolean grid marking where water must stop.

    Returns:
        A float64 grid of filled heights in metres and a flat int64 array of
        next-cell indices that lead to the edge or a stopping point. Those
        starting cells have a next-cell index of -1.
    """
    height, width = elevation.shape
    filled_heights = np.full(elevation.shape, np.inf)
    # A cell starts at -2 until the search finds its lowest way out.
    outlet_links = np.full(elevation.size, -2, dtype=np.int64)
    # Give Numba the (height, cell index) tuple type for this empty heap.
    lowest_cells = [(0.0, 0)]
    lowest_cells.pop()
    # Start the search at the crop edges and places where the recipe says
    # water stops. Work inward, starting with the lowest available cell.
    for row in range(height):
        for column in range(width):
            if (
                row == 0
                or column == 0
                or row == height - 1
                or column == width - 1
                or closed[row, column]
            ):
                cell_index = row * width + column
                filled_heights[row, column] = elevation[row, column]
                outlet_links[cell_index] = -1
                heapq.heappush(
                    lowest_cells, (float(filled_heights[row, column]), cell_index)
                )
    while lowest_cells:
        height_metres, cell_index = heapq.heappop(lowest_cells)
        row, column = cell_index // width, cell_index % width
        for row_offset in range(-1, 2):
            for column_offset in range(-1, 2):
                neighbor_row, neighbor_column = row + row_offset, column + column_offset
                if (
                    (row_offset or column_offset)
                    and 0 <= neighbor_row < height
                    and 0 <= neighbor_column < width
                ):
                    neighbor_index = neighbor_row * width + neighbor_column
                    if outlet_links[neighbor_index] == -2:
                        # This cell drains through the cell we just took from
                        # the heap, so its filled height is at least that high.
                        outlet_links[neighbor_index] = cell_index
                        filled_heights[neighbor_row, neighbor_column] = max(
                            height_metres, elevation[neighbor_row, neighbor_column]
                        )
                        heapq.heappush(
                            lowest_cells,
                            (
                                float(filled_heights[neighbor_row, neighbor_column]),
                                neighbor_index,
                            ),
                        )
    return filled_heights, outlet_links


@njit(cache=True)
def _route_cell_flow(
    filled_heights: np.ndarray,
    distances: np.ndarray,
    closed: np.ndarray,
    outlet_links: np.ndarray,
) -> np.ndarray:
    """Pick the steepest downhill neighbor, or follow the known way off a flat.

    Args:
        filled_heights: Two-dimensional grid of filled heights in metres.
        distances: (4, height, width) distances in metres. The four planes
            store east, south, southeast, and southwest in that order.
        closed: Boolean grid marking where water must stop.
        outlet_links: Flat next-cell indices from the pit-filling search.
            Overwritten wherever a lower neighbor gives a downhill route.

    Returns:
        A view of outlet_links shaped like filled_heights, with -1 at stops.
    """
    height, width = filled_heights.shape
    flow = outlet_links.reshape(filled_heights.shape)
    # Keep the path from pit filling when all neighboring heights are equal
    # or higher. An edge cell can still drain inward to a lower neighbor.
    for row in range(height):
        for column in range(width):
            if closed[row, column]:
                continue
            steepest_drop = 0.0
            for row_offset in range(-1, 2):
                for column_offset in range(-1, 2):
                    neighbor_row, neighbor_column = (
                        row + row_offset,
                        column + column_offset,
                    )
                    if (
                        (row_offset or column_offset)
                        and 0 <= neighbor_row < height
                        and 0 <= neighbor_column < width
                    ):
                        # For a direction that is not stored, read the same edge
                        # from its other end. The west edge is the neighbor's east.
                        if row_offset == 0:
                            distance = distances[
                                0, row, column if column_offset > 0 else column - 1
                            ]
                        elif column_offset == 0:
                            distance = distances[
                                1, row if row_offset > 0 else row - 1, column
                            ]
                        elif row_offset == column_offset:
                            distance = distances[
                                2,
                                row if row_offset > 0 else row - 1,
                                column if column_offset > 0 else column - 1,
                            ]
                        else:
                            distance = distances[
                                3,
                                row if row_offset > 0 else row - 1,
                                column if row_offset > 0 else column + 1,
                            ]
                        drop_per_metre = (
                            filled_heights[row, column]
                            - filled_heights[neighbor_row, neighbor_column]
                        ) / distance
                        if drop_per_metre > steepest_drop:
                            steepest_drop = drop_per_metre
                            flow[row, column] = neighbor_row * width + neighbor_column
    return flow


def compute_cell_flow(
    grid: TerrainGrid,
    closed_sinks: Iterable[tuple[int, int]] = (),
    *,
    outlets: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Calculate terrain flow using the elevation grid and known stopping points.

    Args:
        grid: Terrain grid with a finite elevation at each cell.
        closed_sinks: Row and column pairs where water stops inland.
        outlets: Optional Boolean grid marking other terminals, such as the shore.

    Returns:
        The working heights and the next cell for each position. In a
        four-column grid, row 1 column 2 is cell 6. A value of -1 means
        flow stops there.

    Raises:
        ValueError: The terrain, terminal mask, or selected sink cell is invalid.
    """
    elevation = np.asarray(grid.elevation, dtype='float64')
    if elevation.ndim != 2 or not elevation.size or not np.isfinite(elevation).all():
        raise ValueError('a complete finite two-dimensional elevation grid is required')
    closed = np.zeros(elevation.shape, dtype='bool')
    if outlets is not None:
        if np.asarray(outlets).shape != elevation.shape:
            raise ValueError('outlets and terrain grid must match')
        closed |= np.asarray(outlets, dtype=bool)
    for row, column in closed_sinks:
        if not (0 <= row < elevation.shape[0] and 0 <= column < elevation.shape[1]):
            raise ValueError('closed sink is outside the elevation grid')
        closed[row, column] = True
    distances = neighbor_distances_metres(grid)
    working, routes_out = _fill_depressions(elevation, closed)
    return working, _route_cell_flow(working, distances, closed, routes_out)


@njit(cache=True)
def _trace_cell_group_labels(
    flow: np.ndarray, seeds: np.ndarray, terminals: np.ndarray
) -> np.ndarray:
    """Follow each cell until it reaches a known group or the route ends.

    Args:
        flow: Two-dimensional grid of flattened next-cell indices.
        seeds: Known groups along mapped streams, with -1 elsewhere.
        terminals: Known groups at stopping cells, with -1 elsewhere.

    Returns:
        Grid of destination IDs with the same shape as flow.
    """
    links = flow.ravel()
    labels = seeds.ravel().copy()
    stopped = links == -1
    labels[stopped & (labels < 0)] = terminals.ravel()[stopped & (labels < 0)]
    return _follow_destinations(flow, labels)


@njit(cache=True)
def _follow_destinations(flow: np.ndarray, labels: np.ndarray) -> np.ndarray:
    """Propagate labels backwards from the first known destination on each path.

    Args:
        flow: Grid of next-cell indices, with -1 where flow stops.
        labels: Flat array of destination values already known, with -1 elsewhere.
            Updated in place with the resolved labels.

    Returns:
        A view of the completed labels with the same shape as flow.
    """
    next_cell_indices = flow.ravel()
    unvisited, on_current_path, resolved = 0, 1, 2
    state = np.zeros(next_cell_indices.size, np.uint8)
    path = np.empty(next_cell_indices.size, np.int64)
    # A cell with a label or no downstream link already has its final answer.
    for cell_index in range(next_cell_indices.size):
        if labels[cell_index] >= 0 or next_cell_indices[cell_index] == -1:
            state[cell_index] = resolved
    for start_cell in range(next_cell_indices.size):
        if state[start_cell] == resolved:
            continue
        cell_index, path_length = start_cell, 0
        while cell_index >= 0 and state[cell_index] == unvisited:
            state[cell_index] = on_current_path
            path[path_length] = cell_index
            path_length += 1
            cell_index = next_cell_indices[cell_index]
        # If A → B → C reaches group 3 at C, give both A and B group 3.
        # Returning to a cell on the current path means a loop, which gives -1.
        destination = (
            labels[cell_index]
            if cell_index >= 0 and state[cell_index] == resolved
            else -1
        )
        for path_index in range(path_length):
            labels[path[path_index]] = destination
            state[path[path_index]] = resolved
    return labels.reshape(flow.shape)


def trace_cell_group_labels(
    flow: ArrayLike, seeds: ArrayLike, terminals: ArrayLike | None = None
) -> np.ndarray:
    """Give each cell the group found by following its flow.

    A river with a known destination gives that answer to cells that reach
    it. If flow stops first, the outlet or sink supplies the answer if
    known. A loop or an unlabeled stopping point gives -1.

    Args:
        flow: Next-cell indices in row order, with -1 for terminal cells.
        seeds: Group IDs already known at some cells, such as mapped rivers.
            Use -1 where the trace should keep going.
        terminals: Group IDs at known exits, with -1 where no destination is known.

    Returns:
        The group ID at each cell, with -1 where flow did not establish one.

    Raises:
        ValueError: The inputs contain invalid indices or labels, or have mismatched shapes.
    """
    flow, seeds = np.asarray(flow), np.asarray(seeds)
    if terminals is None:
        terminals = np.full(flow.shape, UNKNOWN, dtype='int64')
    terminals = np.asarray(terminals)
    if flow.ndim != 2 or seeds.shape != flow.shape or terminals.shape != flow.shape:
        raise ValueError('flow, seed and terminal grids must have matching shapes')
    if any(a.dtype.kind not in 'iu' for a in (flow, seeds, terminals)):
        raise ValueError('flow links and destination IDs must be integers')
    if (
        np.any(flow < -1)
        or np.any(flow >= flow.size)
        or np.any(seeds < -1)
        or np.any(terminals < -1)
    ):
        raise ValueError('invalid flow link or destination ID')
    return _trace_cell_group_labels(
        flow.astype('int64'), seeds.astype('int64'), terminals.astype('int64')
    )


def count_destinations(
    memberships: Mapping[int, np.ndarray], shape: tuple[int, int]
) -> np.ndarray:
    """Count how many drainage groups each cell reaches.

    Args:
        memberships: Boolean cell masks by destination group.
        shape: Grid dimensions in rows and columns, even when no groups exist.

    Returns:
        A grid of counts sized for the number of groups, regardless of their IDs.
    """
    counts = np.zeros(shape, dtype=np.min_scalar_type(len(memberships)))
    for cells in memberships.values():
        counts += cells
    return counts


def unique_destination_labels(
    memberships: Mapping[int, np.ndarray], counts: np.ndarray
) -> np.ndarray:
    """Return a group only where exactly one destination is known.

    A cell marked for both groups 3 and 7 gets -1 in this single-label grid.
    The original two group grids still hold both destinations.

    Args:
        memberships: Mapping from group IDs to Boolean grids marking their catchments.
        counts: Per-cell counts from count_destinations for these same masks.

    Returns:
        A grid of group IDs, with -1 for both unknown and shared drainage.
    """
    labels = np.full(counts.shape, UNKNOWN, dtype='int64')
    for group, cells in memberships.items():
        labels[cells] = group
    labels[counts != 1] = UNKNOWN
    return labels


def trace_destination_masks(
    flow: ArrayLike, seeds: Mapping[int, np.ndarray], terminals: ArrayLike
) -> dict[int, np.ndarray]:
    """Follow all known river destinations, including genuine split flow.

    If a river splits and drains to groups 3 and 7, every cell that reaches
    that river before another known destination is True in both group grids.
    A cell that cannot reach a known destination is False in every grid.

    Args:
        flow: Next-cell indices in row order, with -1 for terminal cells.
        seeds: Mapping from known group IDs to cells touched by their mapped rivers.
        terminals: Grid of known group IDs at outlets, with -1 elsewhere.

    Returns:
        A Boolean catchment grid for each known group.

    Raises:
        ValueError: A flow or destination grid contains invalid values or has the wrong shape.
    """
    flow, terminals = np.asarray(flow), np.asarray(terminals)
    shape = flow.shape
    if (
        flow.ndim != 2
        or terminals.shape != shape
        or flow.dtype.kind not in 'iu'
        or terminals.dtype.kind not in 'iu'
        or np.any(flow < -1)
        or np.any(flow >= flow.size)
        or np.any(terminals < -1)
    ):
        raise ValueError(
            'flow links and terminal IDs require matching valid integer grids'
        )
    if any(
        not isinstance(group, (int, np.integer))
        or group < 0
        or np.asarray(cells).shape != shape
        or np.asarray(cells).dtype != bool
        for group, cells in seeds.items()
    ):
        raise ValueError(
            'destination memberships require known IDs and matching Boolean grids'
        )
    known = np.zeros(shape, dtype=bool)
    for cells in seeds.values():
        known |= cells
    groups = sorted(set(seeds) | {int(g) for g in np.unique(terminals) if g >= 0})
    # Trace to the first known cell once. Its position lets us recover every
    # group there, including a stream that reaches more than one destination.
    stop = (flow == -1) & ~known
    reference = np.full(shape, UNKNOWN, dtype=np.int64)
    positions = np.flatnonzero(known | (stop & (terminals >= 0)))
    reference.ravel()[positions] = positions
    destinations = _follow_destinations(flow, reference.ravel())
    assigned = destinations >= 0
    cells = destinations[assigned]
    result = {}
    for group in groups:
        at_destination = stop & (terminals == group)
        if group in seeds:
            at_destination |= seeds[group]
        mask = np.zeros(shape, dtype=bool)
        mask[assigned] = at_destination.ravel()[cells]
        result[group] = mask
    return result


@njit(cache=True)
def index_incoming_flow(flow: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Record which cells send water directly into each cell.

    Args:
        flow: Grid of next-cell indices, with -1 for terminal cells.

    Returns:
        Two flat int64 arrays, (first_upstream_cell, next_upstream_cell), each
        with one entry per cell. If only cells 2 and 7 flow into cell 4, then
        first_upstream_cell[4] is 7 and next_upstream_cell[7] is 2. An entry of
        -1 means there are no more cells that flow directly into cell 4.
    """
    downstream_cells = flow.ravel()
    first_upstream_cell = np.full(downstream_cells.size, -1, np.int64)
    next_upstream_cell = np.full(downstream_cells.size, -1, np.int64)
    for cell_index in range(downstream_cells.size):
        downstream_cell = downstream_cells[cell_index]
        if downstream_cell >= 0:
            # Put this cell before the previous first cell feeding the target.
            next_upstream_cell[cell_index] = first_upstream_cell[downstream_cell]
            first_upstream_cell[downstream_cell] = cell_index
    return first_upstream_cell, next_upstream_cell


@njit(cache=True)
def cells_draining_to(flow: np.ndarray, terminal: int) -> np.ndarray:
    """Start at one cell and work backward through all cells that feed it.

    Args:
        flow: Grid of next-cell indices, with -1 for terminal cells.
        terminal: Flat index of the cell to start from, in row order.

    Returns:
        Flat int64 array of cell indices in visit order, including terminal.
        For A → B → C, starting at C visits C, then B, then A.
    """
    downstream_cells = flow.ravel()
    first_upstream_cell, next_upstream_cell = index_incoming_flow(flow)
    queue = np.empty(downstream_cells.size, np.int64)
    visited = np.zeros(downstream_cells.size, np.bool_)
    queue[0], visited[terminal] = terminal, True
    next_queue_index, queued_count = 0, 1
    while next_queue_index < queued_count:
        upstream_cell = first_upstream_cell[queue[next_queue_index]]
        next_queue_index += 1
        while upstream_cell >= 0:
            if not visited[upstream_cell]:
                visited[upstream_cell] = True
                queue[queued_count] = upstream_cell
                queued_count += 1
            upstream_cell = next_upstream_cell[upstream_cell]
    return queue[:queued_count]
