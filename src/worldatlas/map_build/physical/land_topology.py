"""Connect polygon interiors before sampling them on the physical grid.

Partitioning is for processing only. An unsampled neck of land can carry a
connection across an entire tile. A shared vertex cannot carry one. Preserve
intervals on tile edges until all neighboring pieces have been joined.
"""

from collections.abc import Callable, Iterator
from typing import NamedTuple

import numpy as np
import shapely as shp
from osgeo import gdal, ogr
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components
from shapely.geometry.base import BaseGeometry

from worldatlas.map_build.core.geometry import sample_polygons
from worldatlas.map_build.core.grid import Grid, GridWindow

type Edge = list[tuple[float, float, int]]


class Borders(NamedTuple):
    """Sorted (start, end, polygon ID) intervals in degrees along each side."""

    west: Edge
    south: Edge
    east: Edge
    north: Edge


def polygon_contacts(parts: np.ndarray, box: shp.Polygon) -> Borders:
    """Collect polygon segments on the rectangle.

    Returns:
        Sorted intervals with one-based polygon IDs.
    """
    points, ids = shp.get_coordinates(shp.get_exterior_ring(parts), return_index=True)
    a, b = points[:-1], points[1:]
    edges: list[Edge] = []
    for side, position in enumerate(box.bounds):
        axis = side % 2
        hit = (
            (ids[:-1] == ids[1:]) & (a[:, axis] == position) & (b[:, axis] == position)
        )
        u, v = a[hit, 1 - axis], b[hit, 1 - axis]
        edges.append(
            sorted(
                zip(
                    np.minimum(u, v).tolist(),
                    np.maximum(u, v).tolist(),
                    (ids[:-1][hit] + 1).tolist(),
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
        # it touches other water. Require even its bounding box to be isolated.
        # The physical mask still removes every water cell in the lake.
        lakes = np.flatnonzero(
            (shp.get_type_id(shapes) == shp.GeometryType.POLYGON)
            & (shp.get_num_interior_rings(shapes) == 0)
        )
        hits, _ = tree.query(shapes[lakes])
        isolated = lakes[np.bincount(hits, minlength=len(lakes)) == 1]
        shp.prepare(masked_land)
        inside = shp.contains_properly(masked_land, shapes[isolated])
        shapes = np.delete(shapes, isolated[inside])
    clipped = shp.clip_by_rect(shapes, *box.bounds)
    # Fast rectangle clipping can produce invalid rings at a tile edge.
    invalid = ~shp.is_valid(clipped)
    if invalid.any():
        # An exact clip can also return isolated lines or points. Keeping
        # them creates a mixed collection with no polygon boundary to cut.
        repaired = polygon_parts(shp.intersection(shapes[invalid], box))
        clipped = np.concatenate((clipped[~invalid], repaired))
    return shp.disjoint_subset_union_all(clipped)


def _restore_cells(
    labels: np.ndarray,
    parts: np.ndarray,
    grid: Grid,
    tile: GridWindow,
    rows: np.ndarray,
    cols: np.ndarray,
) -> None:
    """Restore missing local labels in place using the physical cell centres.

    Raises:
        ValueError: No piece covers any area in the cell or two are equally close.
    """
    for row, col in zip(rows, cols, strict=True):
        x, y = tile.left + int(col), tile.top + int(row)
        # An edge through the centre can move slightly during an overlay.
        # Consider only actual pieces of this cell. A second piece in the
        # same cell need not touch the centre at all.
        cell = GridWindow(x, x + 1, y, y + 1).polygon(grid)
        pieces = shp.intersection(parts, cell)
        ids = np.flatnonzero(shp.area(pieces) > 0)
        centre = shp.Point(float(grid.longitude(x)), float(grid.latitude(y)))
        distances = shp.distance(pieces[ids], centre)
        candidates = ids[distances == distances.min(initial=np.inf)]
        if len(candidates) != 1:
            raise ValueError(f'cannot identify a unique land polygon at cell {x},{y}')
        labels[row, col] = 1 + candidates[0]


def _masked_labels(
    parts: np.ndarray, grid: Grid, tile: GridWindow, mask: np.ndarray
) -> np.ndarray:
    """Keep the physical mask authoritative when labelling clipped polygons.

    Returns:
        Local polygon IDs, with zeros outside the mask.

    Raises:
        ValueError: A dry cell missed by rasterization has no unique local piece.
    """
    if len(parts) == 1:
        return mask.astype(np.int32)
    # Drawing a complex polygon with thousands of holes is expensive in
    # GDAL. Test the remaining centres against that polygon in one batch.
    largest = int(shp.get_num_coordinates(parts).argmax())
    labels = sample_polygons(np.delete(parts, largest), grid, tile)
    labels[labels > largest] += 1
    labels[mask == 0] = 0
    rows, cols = np.nonzero((labels == 0) & (mask != 0))
    inside = shp.contains_xy(
        parts[largest], grid.longitude(tile.left + cols), grid.latitude(tile.top + rows)
    )
    labels[rows[inside], cols[inside]] = largest + 1
    _restore_cells(labels, parts, grid, tile, rows[~inside], cols[~inside])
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
            tuple[np.ndarray, Borders, np.ndarray] | None,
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
        with ogr.ExceptionMgr(), gdal.ExceptionMgr():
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
                    local = _masked_labels(parts, grid, tile, mask[region])
                else:
                    # Keep the cut's labels and open edges so we don't
                    # reconnect faces across a cut along a tile edge.
                    parts, contacts, local = faces
                    # Rounding a new intersection can shift the coastline
                    # past a cell centre. The mask still decides which
                    # cells need a label.
                    local[mask[region] == 0] = 0
                    rows, cols = np.nonzero((local == 0) & (mask[region] != 0))
                    _restore_cells(local, parts, grid, tile, rows, cols)
                graph.add(tile, len(parts), contacts)
                # Apply the same offset to cell and edge IDs. Zero stays water.
                np.add(local, graph.offsets[tile], out=labels[region], where=local != 0)
        groups, borders = graph.resolve()
        return groups[labels], int(groups.max()), borders
