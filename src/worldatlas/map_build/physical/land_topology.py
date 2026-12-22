"""Connect polygon interiors before sampling them on the physical grid.

Partitioning is for processing only. An unsampled neck of land can carry a
connection across an entire tile. A shared vertex cannot carry one. Preserve
intervals on tile edges until all neighboring pieces have been joined.
"""

from collections.abc import Callable, Iterator
from typing import NamedTuple

import numpy as np
import shapely as shp
from osgeo import gdal, ogr, osr
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components
from shapely.geometry.base import BaseGeometry

from worldatlas.map_build.core.grid import Grid


class Window(NamedTuple):
    """A half-open window of global columns and rows."""

    left: int
    right: int
    top: int
    bottom: int

    def tiles(self, side: int) -> Iterator["Window"]:
        """Partition the window in row order.

        Yields:
            Nonoverlapping tiles clipped at the last column and row.
        """
        for y in range(self.top, self.bottom, side):
            for x in range(self.left, self.right, side):
                yield Window(
                    x, min(x + side, self.right), y, min(y + side, self.bottom)
                )

    def polygon(self, grid: Grid) -> shp.Polygon:
        """Calculate shared edges from global indices.

        Returns:
            Geographic rectangle of the window in degrees.
        """
        return shp.box(
            grid.west + self.left * grid.step,
            grid.north - self.bottom * grid.step,
            grid.west + self.right * grid.step,
            grid.north - self.top * grid.step,
        )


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

    def __init__(self, window: Window, *, wrap: bool) -> None:
        """Wrap the first and last columns only for a complete longitude band."""
        self.window = window
        self.wrap = wrap
        self.count = 0
        self.offsets: dict[Window, int] = {}
        self._east: dict[tuple[int, int], Edge] = {}
        self._south: dict[tuple[int, int], Edge] = {}
        self._links: list[tuple[int, int]] = []
        self._outside = Borders([], [], [], [])

    def add(self, tile: Window, count: int, edges: Borders) -> None:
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


def _coverage(tree: shp.STRtree, box: shp.Polygon) -> BaseGeometry:
    """Dissolve overlapping provider polygons inside a processing window.

    Returns:
        Their union clipped to the window.
    """
    shapes = tree.geometries[tree.query(box)]
    clipped = shp.clip_by_rect(shapes, *box.bounds)
    # Fast rectangle clipping can produce invalid rings at a tile edge.
    invalid = ~shp.is_valid(clipped)
    if invalid.any():
        clipped[invalid] = shp.intersection(shapes[invalid], box)
    return shp.disjoint_subset_union_all(clipped)


def sample_polygons(
    parts: np.ndarray, grid: Grid, tile: Window, offset: int
) -> np.ndarray:
    """Burn one-based polygon IDs using the physical GDAL convention.

    Returns:
        A row by column array of offset polygon IDs with zeros for water.
    """
    x, r, y, b = tile
    ref = osr.SpatialReference()
    ref.SetFromUserInput('OGC:CRS84')
    source = ogr.GetDriverByName('Memory').CreateDataSource('')
    layer = source.CreateLayer('land', ref, geom_type=ogr.wkbPolygon)
    layer.CreateField(ogr.FieldDefn('id', ogr.OFTInteger))
    for identifier, wkb in enumerate(shp.to_wkb(parts), offset + 1):
        feature = ogr.Feature(layer.GetLayerDefn())
        feature.SetField('id', identifier)
        feature.SetGeometryDirectly(ogr.CreateGeometryFromWkb(wkb))
        layer.CreateFeature(feature)
    raster = gdal.GetDriverByName('MEM').Create('', r - x, b - y, 1, gdal.GDT_Int32)
    raster.SetGeoTransform(
        (
            grid.west + x * grid.step,
            grid.step,
            0,
            grid.north - y * grid.step,
            0,
            -grid.step,
        )
    )
    raster.SetSpatialRef(ref)
    gdal.RasterizeLayer(raster, [1], layer, options=['ATTRIBUTE=id'])
    return raster.ReadAsArray()


def _restore_cells(
    labels: np.ndarray,
    parts: np.ndarray,
    grid: Grid,
    tile: Window,
    rows: np.ndarray,
    cols: np.ndarray,
    offset: int = 0,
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
        cell = Window(x, x + 1, y, y + 1).polygon(grid)
        pieces = shp.intersection(parts, cell)
        ids = np.flatnonzero(shp.area(pieces) > 0)
        centre = shp.Point(float(grid.longitude(x)), float(grid.latitude(y)))
        distances = shp.distance(pieces[ids], centre)
        candidates = ids[distances == distances.min(initial=np.inf)]
        if len(candidates) != 1:
            raise ValueError(f'cannot identify a unique land polygon at cell {x},{y}')
        labels[row, col] = offset + 1 + candidates[0]


def _masked_labels(
    parts: np.ndarray, grid: Grid, tile: Window, offset: int, mask: np.ndarray
) -> np.ndarray:
    """Keep the physical mask authoritative when labelling clipped polygons.

    Returns:
        Local polygon IDs, with zeros outside the mask.

    Raises:
        ValueError: A dry cell missed by rasterization has no unique local piece.
    """
    if len(parts) == 1:
        return mask.astype(np.int32) * (offset + 1)
    # Drawing a complex polygon with thousands of holes is expensive in
    # GDAL. Test the remaining centres against that polygon in one batch.
    largest = int(shp.get_num_coordinates(parts).argmax())
    labels = sample_polygons(np.delete(parts, largest), grid, tile, 0)
    labels[labels > largest] += 1
    labels[mask == 0] = 0
    rows, cols = np.nonzero((labels == 0) & (mask != 0))
    inside = shp.contains_xy(
        parts[largest], grid.longitude(tile.left + cols), grid.latitude(tile.top + rows)
    )
    labels[rows[inside], cols[inside]] = largest + 1
    _restore_cells(labels, parts, grid, tile, rows[~inside], cols[~inside])
    labels[mask != 0] += offset
    return labels


def land_tile(
    grid: Grid,
    window: Window,
    coastline: shp.STRtree,
    water: shp.STRtree,
    *,
    mask: np.ndarray | None = None,
    cut: Callable[
        [BaseGeometry, Grid, Window, int], tuple[np.ndarray, Borders, np.ndarray]
    ]
    | None = None,
) -> tuple[np.ndarray, int, Borders]:
    """Subtract inland water and connect land across small overlay windows.

    Args:
        grid: Physical sample grid.
        window: Global extent to process.
        coastline: Index of land polygons before removing inland water.
        water: Index of inland-water polygons selected by the physical build.
        mask: Physical cells to preserve, by row and column. Cuts can add
            scope polygons but cannot remove these cells.
        cut: Optional partition of a window into labelled geographic faces.

    Returns:
        Local polygon IDs by row and column, component count including
        unsampled pieces, and land intervals on the four sides.
    """
    graph = TileGraph(window, wrap=False)
    labels = np.zeros(
        (window.bottom - window.top, window.right - window.left), np.int32
    )
    with ogr.ExceptionMgr(), gdal.ExceptionMgr():
        for tile in window.tiles(128):
            box = tile.polygon(grid)
            land = _coverage(coastline, box)
            if land.is_empty:
                continue
            dry = land.difference(_coverage(water, box))
            x, r, y, b = tile
            region = np.s_[
                y - window.top : b - window.top, x - window.left : r - window.left
            ]
            if cut is None:
                parts = shp.get_parts(dry)
                parts = parts[shp.area(parts) > 0]
                if not len(parts):
                    continue
                contacts = polygon_contacts(parts, box)
                local = (
                    sample_polygons(parts, grid, tile, graph.count)
                    if mask is None
                    else _masked_labels(parts, grid, tile, graph.count, mask[region])
                )
            else:
                parts, contacts, local = cut(dry, grid, tile, graph.count)
                if mask is not None:
                    # Noding a shoreline can round it past a land centre.
                    local[mask[region] == 0] = 0
                    rows, cols = np.nonzero((local == 0) & (mask[region] != 0))
                    _restore_cells(local, parts, grid, tile, rows, cols, graph.count)
            labels[region] = local
            graph.add(tile, len(parts), contacts)
    groups, borders = graph.resolve()
    return groups[labels], int(groups.max()), borders
