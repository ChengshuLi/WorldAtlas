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
    """Collect open polygon contacts along the edges of a tile.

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

    def __init__(self, window: GridWindow, *, wrap: bool) -> None:
        """Wrap the first and last columns only for a complete longitude band."""
        self.window = window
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
        if x == self.window.left:
            self._outside.west.extend(west)
        if y == self.window.top:
            self._outside.north.extend(north)
        if r == self.window.right:
            self._outside.east.extend(east)
        else:
            self._east[r, y] = east
        if bottom == self.window.bottom:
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
    # Fast rectangle clipping can produce invalid rings at a tile edge.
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
    tile: GridWindow,
    mask: np.ndarray,
    ties: dict[tuple[int, int], int],
) -> np.ndarray:
    """Assign each masked cell once, using disjoint polygon interiors.

    Args:
        parts: Land polygons, optionally partitioned by a division.
        grid: Physical map grid.
        tile: Global columns and rows for this window.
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
    x = np.asarray(grid.longitude(np.arange(tile.left, tile.right)))
    y = np.asarray(grid.latitude(np.arange(tile.top, tile.bottom)))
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
            parts, grid, tile.left + int(col), tile.top + int(row)
        )
    return labels


class LandTile:
    """Share the clipped landmass geometry between the two component layers."""

    def __init__(self, grid: Grid, window: GridWindow, coastline: shp.STRtree) -> None:
        """Clip the original coastline once per overlay window.

        Args:
            grid: Physical map grid.
            window: Global columns and rows in this tile.
            coastline: Index of land polygons before subtracting inland water.
        """
        self.grid = grid
        self.window = window
        self._pieces: list[tuple[GridWindow, shp.Polygon, BaseGeometry]] = []
        for tile in window.tiles(128):
            box = tile.polygon(grid)
            land = _coverage(coastline, box)
            if not land.is_empty:
                self._pieces.append((tile, box, land))

    def components(
        self,
        water: shp.STRtree | None,
        *,
        mask: np.ndarray,
        cut: Callable[
            [BaseGeometry, Grid, GridWindow],
            CutFaces | None,
        ]
        | None = None,
    ) -> tuple[np.ndarray, int, Borders]:
        """Join connected pieces across windows, optionally subtracting water.

        Args:
            water: Inland-water polygons for dry land, or None for landmasses.
            mask: Physical cells to preserve, by row and column. Cuts can add
                scope polygons but cannot remove these cells.
            cut: Optional partition into labelled faces. A window without a
                dividing line uses the ordinary physical polygons.

        Returns:
            Local polygon IDs by row and column, component count including
            unsampled pieces, and land intervals on the four sides.
        """
        grid, window = self.grid, self.window
        graph = TileGraph(window, wrap=False)
        labels = np.zeros(
            (window.bottom - window.top, window.right - window.left), np.int32
        )
        for tile, box, land in self._pieces:
            surface = land
            if water is not None:
                inland = _coverage(water, box, masked_land=land)
                if not inland.is_empty:
                    surface = land.difference(inland)
            x, r, y, b = tile
            region = np.s_[
                y - window.top : b - window.top, x - window.left : r - window.left
            ]
            faces = cut(surface, grid, tile) if cut is not None else None
            if faces is None:
                # Both the physical build and windows away from a
                # dividing line use the uncut polygons.
                parts = polygon_parts(surface)
                if not len(parts):
                    continue
                contacts = polygon_contacts(parts, box)
                ties = {}
            else:
                # Only open edges may connect faces across a tile boundary.
                parts, contacts, ties = faces
            local = label_land(parts, grid, tile, mask[region], ties)
            graph.add(tile, len(parts), contacts)
            # Apply the same offset to cell and edge IDs. Zero stays water.
            np.add(local, graph.offsets[tile], out=labels[region], where=local != 0)
        groups, borders = graph.resolve()
        return groups[labels], int(groups.max()), borders
