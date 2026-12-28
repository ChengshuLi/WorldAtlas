"""Connect polygon interiors before sampling them on the physical grid.

Partitioning is for processing only. An unsampled neck of land can carry a
connection across an entire tile. A shared vertex cannot carry one. Preserve
intervals on tile edges until all neighboring pieces have been joined.
"""

from collections.abc import Callable, Iterator
from typing import NamedTuple

import numpy as np
import shapely as shp
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components
from shapely.geometry.base import BaseGeometry

from worldatlas.map_build.core.grid import Grid, GridWindow

type Edge = list[tuple[float, float, int]]


class Borders(NamedTuple):
    """Sorted (start, end, polygon ID) intervals in degrees along each side."""

    west: Edge
    south: Edge
    east: Edge
    north: Edge


class CutFaces(NamedTuple):
    """Keep each cut's polygons, open edges and exact centre decisions together."""

    parts: np.ndarray
    contacts: Borders
    ties: dict[tuple[int, int], int]


def polygon_contacts(
    parts: np.ndarray, box: shp.Polygon, *, cuts: BaseGeometry | None = None
) -> Borders:
    """Collect open polygon contacts along the edges of a window.

    Returns:
        Sorted intervals with one-based polygon IDs.
    """
    rings = shp.get_exterior_ring(parts)
    owners = None
    if cuts is not None:
        blocked = cuts.intersection(box.boundary)
        if blocked.length > 0:
            # Drop isolated point contacts before subtraction. A cut along the
            # edge can split one ring into several lines with the same owner.
            blocked = shp.line_merge(blocked)
            rings, owners = shp.get_parts(
                shp.difference(rings, blocked), return_index=True
            )
    points, ids = shp.get_coordinates(rings, return_index=True)
    a, b = points[:-1], points[1:]
    edges: list[Edge] = []
    for side, position in enumerate(box.bounds):
        axis = side % 2
        hit = (
            (ids[:-1] == ids[1:]) & (a[:, axis] == position) & (b[:, axis] == position)
        )
        u, v = a[hit, 1 - axis], b[hit, 1 - axis]
        polygons = ids[:-1][hit]
        if owners is not None:
            polygons = owners[polygons]
        edges.append(
            sorted(
                zip(
                    np.minimum(u, v).tolist(),
                    np.maximum(u, v).tolist(),
                    (polygons + 1).tolist(),
                    strict=True,
                )
            )
        )
    return Borders(*edges)


def _overlaps(first: Edge, second: Edge) -> Iterator[tuple[int, int]]:
    """Join only positive-length overlaps, including those across the dateline.

    Yields:
        Pairs of connected polygon IDs.
    """
    i = j = 0
    while i < len(first) and j < len(second):
        a, b, x = first[i]
        c, d, y = second[j]
        if max(a, c) < min(b, d):
            yield x, y
        if b <= d:
            i += 1
        if b >= d:
            j += 1


class TileGraph:
    """Stitch a row-ordered stream of tiles using just the active edge intervals."""

    def __init__(self, bounds: GridWindow, *, wrap: bool) -> None:
        """Wrap the first and last columns only for a complete longitude band."""
        self.bounds = bounds
        self.wrap = wrap
        self.count = 0
        self.offsets: dict[GridWindow, int] = {}
        self._east: dict[tuple[int, int], Edge] = {}
        self._south: dict[tuple[int, int], Edge] = {}
        self._links: list[tuple[int, int]] = []
        self._outside = Borders([], [], [], [])

    def add(self, tile: GridWindow, count: int, edges: Borders) -> None:
        """Reserve IDs for a tile and join its west and north edges to prior tiles."""
        self.offsets[tile] = self.count
        west, south, east, north = [
            [(a, b, k + self.count) for a, b, k in side] for side in edges
        ]
        self.count += count
        x, r, y, bottom = tile
        self._links.extend(_overlaps(self._east.pop((x, y), []), west))
        self._links.extend(_overlaps(self._south.pop((x, y), []), north))
        if x == self.bounds.left:
            self._outside.west.extend(west)
        if y == self.bounds.top:
            self._outside.north.extend(north)
        if r == self.bounds.right:
            self._outside.east.extend(east)
        else:
            self._east[r, y] = east
        if bottom == self.bounds.bottom:
            self._outside.south.extend(south)
        else:
            self._south[x, bottom] = south

    def resolve(self) -> tuple[np.ndarray, Borders]:
        """Resolve connections after adding the final tile.

        Returns:
            Connected IDs by offset polygon ID, and relabelled outer edges.
        """
        for edge in self._outside:
            edge.sort()
        if self.wrap:
            self._links.extend(_overlaps(self._outside.west, self._outside.east))
        indices = np.asarray(self._links, dtype=np.int32).reshape(-1, 2)
        size = self.count + 1
        graph = coo_matrix((np.ones(len(indices), bool), indices.T), shape=(size, size))
        # ID zero is isolated and remains reserved for water.
        _, groups = connected_components(graph, directed=False)
        return groups, Borders(
            *[[(a, b, int(groups[i])) for a, b, i in side] for side in self._outside]
        )


def polygon_parts(overlay: BaseGeometry | np.ndarray) -> np.ndarray:
    """Extract the area pieces of a polygon overlay.

    Returns:
        Polygons without point or line contacts along the clip boundary.
    """
    parts = shp.get_parts(overlay)
    return parts[shp.area(parts) > 0]


def _coverage(
    tree: shp.STRtree, box: shp.Polygon, *, masked_land: BaseGeometry | None = None
) -> BaseGeometry:
    """Dissolve overlapping source polygons in one processing window.

    Args:
        tree: Index of validated coastline or inland-water polygons.
        box: Processing window in degrees.
        masked_land: Land before subtracting water, only when a separate
            mask already determines which cell centres are dry.

    Returns:
        Clipped polygons needed to determine connectivity.
    """
    shapes = tree.geometries[tree.query(box)]
    if masked_land is not None and len(shapes):
        # A hole-free lake strictly inside the land cannot split it unless
        # it touches other water. A winding river can enclose thousands of
        # lakes in its bounding box without touching them.
        # The physical mask still removes every water cell in the lake.
        lakes = np.flatnonzero(
            (shp.get_type_id(shapes) == shp.GeometryType.POLYGON)
            & (shp.get_num_interior_rings(shapes) == 0)
        )
        shp.prepare(masked_land)
        inside = lakes[shp.contains_properly(masked_land, shapes[lakes])]
        # An isolated lake intersects only itself.
        _, hits = shp.STRtree(shapes[inside]).query(shapes, predicate="intersects")
        isolated = inside[np.bincount(hits, minlength=len(inside)) == 1]
        shapes = np.delete(shapes, isolated)
    clipped = shp.clip_by_rect(shapes, *box.bounds)
    # Fast rectangle clipping can produce invalid rings at a window edge.
    invalid = ~shp.is_valid(clipped)
    if invalid.any():
        # An exact clip can also return isolated lines or points. Keeping
        # them creates a mixed collection with no polygon boundary to cut.
        repaired = polygon_parts(shp.intersection(shapes[invalid], box))
        clipped = np.concatenate((clipped[~invalid], repaired))
    return shp.disjoint_subset_union_all(clipped)


def _shore_piece(parts: np.ndarray, grid: Grid, x: int, y: int) -> int:
    """Select the closest land piece occupying area inside a shore cell.

    Returns:
        One-based polygon ID. A polygon touching only the cell edge is ineligible.

    Raises:
        ValueError: The cell has no eligible piece or no unique nearest one.
    """
    cell = GridWindow(x, x + 1, y, y + 1).polygon(grid)
    pieces = shp.intersection(parts, cell)
    ids = np.flatnonzero(shp.area(pieces) > 0)
    centre = shp.Point(float(grid.longitude(x)), float(grid.latitude(y)))
    distances = shp.distance(pieces[ids], centre)
    candidates = ids[distances == distances.min(initial=np.inf)]
    if len(candidates) != 1:
        raise ValueError(f'cannot identify a unique land polygon at cell {x},{y}')
    return int(candidates[0]) + 1


def label_land(
    parts: np.ndarray,
    grid: Grid,
    window: GridWindow,
    mask: np.ndarray,
    ties: dict[tuple[int, int], int],
) -> np.ndarray:
    """Assign each masked cell once, using disjoint polygon interiors.

    Args:
        parts: Land polygons, optionally partitioned by a division.
        grid: Physical map grid.
        window: Global columns and rows for this window.
        mask: Land cells by local row and column.
        ties: One-based face IDs for exact cut hits by local row and column.

    Returns:
        One-based polygon IDs, with zero outside the mask.

    Raises:
        ValueError: A shore cell has no unique nearest piece within the cell.
    """
    if len(parts) == 1:
        return mask.astype(np.int32)

    pending = mask.astype(bool)
    labels = np.zeros(mask.shape, dtype=np.int32)
    for cell, face in ties.items():
        if pending[cell]:
            labels[cell] = face
            pending[cell] = False

    # A centre strictly inside a polygon has distance zero to that piece
    # alone. Test these in batches, restricted to each polygon's bounds.
    x = np.asarray(grid.longitude(np.arange(window.left, window.right)))
    y = np.asarray(grid.latitude(np.arange(window.top, window.bottom)))
    west, south, east, north = shp.bounds(parts).T
    left = x.searchsorted(west)
    right = x.searchsorted(east, side="right")
    top = (-y).searchsorted(-north)
    bottom = (-y).searchsorted(-south, side="right")
    for i in np.flatnonzero((left < right) & (top < bottom)):
        rows = slice(top[i], bottom[i])
        cols = slice(left[i], right[i])
        inside = shp.contains_xy(parts[i], x[cols], y[rows, None])
        inside &= pending[rows, cols]
        labels[rows, cols][inside] = i + 1
        pending[rows, cols][inside] = False

    # The mask includes shore cells whose centres can lie on or just
    # outside a clipped coastline. Only these need an in-cell distance.
    for row, col in zip(*np.nonzero(pending), strict=True):
        labels[row, col] = _shore_piece(
            parts, grid, window.left + int(col), window.top + int(row)
        )
    return labels


WINDOW_SIDE = 128
type LandPartition = Callable[[BaseGeometry, Grid, GridWindow], CutFaces | None]


class WindowComponents(NamedTuple):
    """Local polygon IDs, polygon count and open edges before joining windows."""

    labels: np.ndarray
    polygon_count: int
    borders: Borders


class WindowIndex:
    """Preserve dry polygon IDs and contacts before joining across windows."""

    def __init__(self, tile: GridWindow) -> None:
        """Allocate the overlay's label grid and index its windows in map order."""
        self.labels = np.zeros(
            (tile.bottom - tile.top, tile.right - tile.left), np.int32
        )
        self.windows = {w: i for i, w in enumerate(tile.tiles(WINDOW_SIDE))}
        self.counts = np.zeros(len(self.windows), np.int32)
        self.edges: list[tuple[int, int, float, float, int]] = []

    def add(self, window: GridWindow, count: int, borders: Borders) -> None:
        """Keep contacts even for polygons with no map cell centre."""
        index = self.windows[window]
        self.counts[index] = count
        for side, edge in enumerate(borders):
            self.edges.extend((index, side, a, b, k) for a, b, k in edge)


def restore_whole_windows(
    tile: GridWindow,
    parent: np.ndarray,
    labels: np.ndarray,
    counts: np.ndarray,
    edges: np.ndarray,
) -> dict[GridWindow, WindowComponents]:
    """Recover dry-land components in windows fully inside the parent.

    Args:
        tile: Physical tile containing the windows in map order.
        parent: Tile-sized mask of the parent's land and water cells.
        labels: Pre-join polygon IDs. Reused windows are renumbered in place.
        counts: Number of polygons in each window, including those without cells.
        edges: Rows of window index, side, start, end and local polygon ID.

    Returns:
        Local labels and edge contacts for joining the surviving windows.
    """
    contacts = [Borders([], [], [], []) for _ in counts]
    for i, side, a, b, k in edges.tolist():
        contacts[int(i)][int(side)].append((a, b, int(k)))
    result = {}
    offset = 0
    for window, count, borders in zip(
        tile.tiles(WINDOW_SIDE), counts.tolist(), contacts, strict=True
    ):
        region = window.slices_in(tile)
        if parent[region].all():
            # Adjacent windows can disappear after clipping. Remove the old
            # offset before TileGraph numbers the surviving pieces again.
            local = labels[region]
            np.subtract(local, offset, out=local, where=local != 0)
            result[window] = WindowComponents(local, count, borders)
        offset += count
    return result


class LandTile:
    """Share the clipped landmass geometry between the two component layers."""

    def __init__(
        self,
        grid: Grid,
        tile: GridWindow,
        coastline: shp.STRtree,
        *,
        reuse: dict[GridWindow, WindowComponents] | None = None,
    ) -> None:
        """Clip the original coastline once per overlay window.

        Args:
            grid: Physical map grid.
            tile: Global columns and rows of the physical tile.
            coastline: Index of land polygons before subtracting inland water.
            reuse: Dry windows fully covered by the parent footprint.
        """
        self.grid = grid
        self.tile = tile
        self._pieces: dict[
            GridWindow, tuple[shp.Polygon, BaseGeometry] | WindowComponents
        ] = {}
        for window in tile.tiles(WINDOW_SIDE):
            if reuse is not None and window in reuse:
                self._pieces[window] = reuse[window]
                continue
            box = window.polygon(grid)
            land = _coverage(coastline, box)
            if not land.is_empty:
                self._pieces[window] = (box, land)

    def components(
        self,
        water: shp.STRtree | None,
        *,
        mask: np.ndarray,
        record: WindowIndex | None = None,
        cut: LandPartition | None = None,
    ) -> tuple[np.ndarray, int, Borders]:
        """Join connected pieces across windows, optionally subtracting water.

        Args:
            water: Inland-water polygons for dry land, or None for landmasses.
            mask: Physical cells to preserve, by row and column. Cuts can add
                scope polygons but cannot remove these cells.
            record: Collect dry windows for reuse inside smaller parents.
            cut: Optional partition into labelled faces. A window without a
                dividing line uses the ordinary physical polygons.

        Returns:
            Local polygon IDs by row and column, component count including
            unsampled pieces, and land intervals on the four sides.
        """
        graph = TileGraph(self.tile, wrap=False)
        labels = record.labels if record is not None else np.zeros(mask.shape, np.int32)
        for window, piece in self._pieces.items():
            region = window.slices_in(self.tile)
            result = (
                piece
                if isinstance(piece, WindowComponents)
                else self._overlay(window, *piece, water, mask[region], cut)
            )
            if result is None:
                continue
            local, count, contacts = result
            if record is not None:
                record.add(window, count, contacts)
            graph.add(window, count, contacts)
            # Apply the same offset to cell and edge IDs. Zero stays water.
            np.add(local, graph.offsets[window], out=labels[region], where=local != 0)
        groups, borders = graph.resolve()
        return groups[labels], int(groups.max()), borders

    def _overlay(
        self,
        window: GridWindow,
        box: shp.Polygon,
        land: BaseGeometry,
        water: shp.STRtree | None,
        mask: np.ndarray,
        cut: LandPartition | None,
    ) -> WindowComponents | None:
        """Calculate polygon connectivity inside one window.

        Returns:
            Local labels and contacts, or None for an empty surface.
        """
        surface = land
        if water is not None:
            inland = _coverage(water, box, masked_land=land)
            if not inland.is_empty:
                surface = land.difference(inland)
        faces = cut(surface, self.grid, window) if cut is not None else None
        if faces is None:
            # Both the physical build and windows away from a
            # dividing line use the uncut polygons.
            parts = polygon_parts(surface)
            if not len(parts):
                return None
            contacts = polygon_contacts(parts, box)
            ties = {}
        else:
            # Only open edges may connect faces across a window boundary.
            parts, contacts, ties = faces
        local = label_land(parts, self.grid, window, mask, ties)
        return WindowComponents(local, len(parts), contacts)
