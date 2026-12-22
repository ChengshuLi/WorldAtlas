"""Cut continuous coastal landmasses before assigning dry map cells."""

from collections.abc import Sequence
from contextlib import ExitStack, closing
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import shapely as shp
from shapely.geometry.base import BaseGeometry

from worldatlas.geodesy.wgs84 import split_dateline
from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.geometry import PolygonRasterizer
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.partition import diagonal_centres
from worldatlas.map_build.core.rle import RowRunGrid, nonzero_row_spans
from worldatlas.map_build.division.contracts import CompiledFeature
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.execution.runtime import RunFilePins, task_scratch
from worldatlas.map_build.inputs.configuration import (
    InlandWaterSettings,
    LandSettings,
    PhysicalConfiguration,
)
from worldatlas.map_build.physical.components import write_component_grid
from worldatlas.map_build.physical.land_tiles import (
    INDEX,
    TILE_SIDE,
    LandSources,
    save_tile,
)
from worldatlas.map_build.physical.land_topology import (
    Borders,
    Window,
    land_tile,
    polygon_contacts,
    sample_polygons,
)
from worldatlas.map_build.physical.sources import checked_files
from worldatlas.shared.files import FilePin, read_json
from worldatlas.source_assets.cache import SourceCache
from worldatlas.source_assets.pins import R2ObjectPin


def resolve_sources(
    physical: Path, pins: RunFilePins, resources: ExitStack, *, dry: bool
) -> LandSources:
    """Resolve the shared polygon index and the raw files it addresses.

    Returns:
        Coastline layers and, only for dry land, the inland water shards.
    """
    report = read_json(physical / "report.json")
    pins.verify([report["land_config"], report["configuration"]])
    settings: LandSettings[FilePin] = read_json(report["land_config"]["path"])
    request: PhysicalConfiguration = read_json(report["configuration"]["path"])
    cache = resources.enter_context(
        closing(
            SourceCache(
                Path(request["source_directory"]), check_cancelled=check_cancelled
            )
        )
    )
    for i, layer in enumerate(settings["land"]):
        # Restore evicted files from the same ordered pins used to build the
        # layer. checked_files verifies the whole layer, including sidecars.
        for j, file in enumerate(layer["files"]):
            if not Path(file["path"]).exists():
                cache.acquire(request["land_config"]["land"][i]["files"][j])
        checked_files(layer, pins)
    index = physical / 'components' / INDEX
    if not dry:
        return LandSources(index, settings['land'], None)
    pins.verify([report["inland_water"]])
    config: InlandWaterSettings[R2ObjectPin] = read_json(report["inland_water"]["path"])

    def water_file(shard: int) -> Path:
        """Resolve only shards used by a clipped tile.

        Returns:
            The local file after the cache verifies it on first use.
        """
        return cache.acquire(config['files'][shard])

    return LandSources(index, settings['land'], water_file)


def _parent_area(parent: RowRunGrid, window: Window) -> BaseGeometry:
    """Clip to the inherited footprint, retaining paths through water cells.

    Returns:
        A polygonal mask in the source coordinate system.
    """
    grid = parent.grid
    left, right, top, bottom = window
    intervals = []
    for y in range(
        max(parent.stored_rows.start, top), min(parent.stored_rows.stop, bottom)
    ):
        ends, codes = parent.row(y)
        start = left
        i = int(np.searchsorted(ends, left, side="right"))
        while start < right:
            stop = min(right, int(ends[i]))
            if codes[i]:
                intervals.append((start, stop, y))
            start = stop
            i += 1
    if not intervals:
        return shp.Polygon()
    x0, x1, y = np.asarray(intervals).T
    if len(intervals) == bottom - top and (x0 == left).all() and (x1 == right).all():
        return window.polygon(grid)
    return shp.union_all(
        shp.box(
            grid.west + x0 * grid.step,
            grid.north - (y + 1) * grid.step,
            grid.west + x1 * grid.step,
            grid.north - y * grid.step,
        )
    )


def _tile_key(grid: Grid, x: int, y: int) -> int:
    """Locate a map cell in the shared physical tile archive.

    Returns:
        Row-major tile number, including the partial final column.
    """
    columns = (grid.width + TILE_SIDE - 1) // TILE_SIDE
    return y // TILE_SIDE * columns + x // TILE_SIDE


def _parent_tiles(grid: Grid, parent: RowRunGrid) -> set[int]:
    """Locate only tiles with inherited map cells, including water.

    Returns:
        Row-major tile numbers covered by the parent.
    """
    keys: set[int] = set()
    for y in parent.stored_rows:
        for start, end, _ in nonzero_row_spans(*parent.row(y)):
            keys.update(
                range(_tile_key(grid, start, y), _tile_key(grid, end - 1, y) + 1)
            )
    return keys


def _open_edges(parts: np.ndarray, box: shp.Polygon, cuts: BaseGeometry) -> Borders:
    """Exclude shared tile edges that are themselves a division line.

    Returns:
        Contacts that permit crossing the edge without crossing a cut.
    """
    edges = polygon_contacts(parts, box)
    blocked = cuts.intersection(box.boundary)
    for segment in shp.get_parts(blocked):
        coords = shp.get_coordinates(segment)
        for p, q in zip(coords, coords[1:]):
            for side, value in enumerate(box.bounds):
                axis = side % 2
                if p[axis] == q[axis] == value:
                    left, right = sorted((p[1 - axis], q[1 - axis]))
                    edges[side][:] = [
                        (lo, hi, k)
                        for a, b, k in edges[side]
                        for lo, hi in ((a, min(left, b)), (max(right, a), b))
                        if lo < hi
                    ]
    return edges


class LandCut:
    """Index the linework once and cut each small overlay window independently."""

    def __init__(
        self, lines: np.ndarray, areas: Sequence[CompiledFeature], components: Path
    ) -> None:
        """Index the cuts and scope polygons over the parent's clipped tiles."""
        self.clipped = components / 'clipped'
        self.areas = shp.STRtree(
            [shp.geometry.shape(dict(f['geometry'])) for f in areas]
        )
        coords, ids = shp.get_coordinates(lines, return_index=True)
        keep = ids[1:] == ids[:-1]
        self.lines = shp.STRtree(
            np.asarray(
                shp.linestrings(np.stack((coords[:-1][keep], coords[1:][keep]), axis=1))
            )
        )

    def __call__(
        self, land: BaseGeometry, grid: Grid, tile: Window, offset: int
    ) -> tuple[np.ndarray, Borders, np.ndarray]:
        """Cut the footprint and sample its faces with the grid's tie rule.

        Returns:
            Face polygons, open edge intervals and offset labels for this window.
        """
        box = tile.polygon(grid)
        lines = self.lines.geometries[self.lines.query(box)]
        if not len(lines):
            parts = shp.get_parts(land)
            parts = parts[shp.area(parts) > 0]
            return (
                parts,
                polygon_contacts(parts, box),
                sample_polygons(parts, grid, tile, offset),
            )
        cuts = shp.union_all(lines)
        outline = land.boundary
        network = shp.union(outline, cuts)
        polygons = shp.get_parts(shp.polygonize([network]))
        parts = polygons[shp.contains(land, shp.point_on_surface(polygons))]
        labels = sample_polygons(parts, grid, tile, offset)
        # GDAL fills horizontal and vertical edges consistently. For diagonals,
        # clipping can round an exact centre crossing to either side. Use the
        # original segment and the same south-then-west convention as grid cuts.
        endpoints = shp.get_coordinates(lines).reshape(-1, 2, 2)
        hits = set(diagonal_centres(endpoints, grid, tile))
        edges = [outline, *lines]
        for x, y in hits:
            lon, lat = float(grid.longitude(x)), float(grid.latitude(y))
            if not shp.contains_xy(land, lon, lat):
                continue
            south = _first_interval(edges, (lon, lat), (lon, box.bounds[1]))
            west = _first_interval(edges, (lon, south), (box.bounds[0], south))
            (face,) = np.flatnonzero(shp.contains_xy(parts, west, south))
            labels[y - tile.top, x - tile.left] = offset + 1 + face
        return parts, _open_edges(parts, box, cuts), labels


def _first_interval(
    edges: list[BaseGeometry], start: tuple[float, float], end: tuple[float, float]
) -> float:
    """Find an interior coordinate directly south or west without crossing an edge.

    Returns:
        The midpoint of the first open interval along the decreasing axis.
    """
    axis = int(start[0] == end[0])
    ray = shp.LineString([start, end])
    hits = shp.get_coordinates(shp.intersection(edges, ray))[:, axis]
    stop = hits[hits < start[axis]].max(initial=end[axis])
    return float((stop + start[axis]) / 2)


def _coastal_terminals(
    grid: Grid, lines: np.ndarray, sources: LandSources
) -> np.ndarray:
    """Close a land endpoint to open water within its own terminal map cell.

    Returns:
        Source paths with a short end inside a coastal cell continued to the
        water centre only when there is exactly one coastline crossing.
    """
    result = []
    boundaries = shp.STRtree(lines)
    with np.load(sources.index_path) as index:
        for line in lines:
            if line.is_closed:
                result.append(line)
                continue
            points = list(line.coords)
            for i in [0, -1]:
                xy = points[i]
                cell = grid.cell_at(*xy)
                if cell is None:
                    continue
                x, y = cell
                key = str(_tile_key(grid, x, y))
                if key not in index:
                    continue
                centre = (float(grid.longitude(x)), float(grid.latitude(y)))
                link = shp.LineString([xy, centre])
                # The link must touch only its own line, at the endpoint.
                # A T junction can meet the middle of another boundary.
                if len(boundaries.query(link, predicate='intersects')) != 1:
                    continue
                polygons, _ = sources.polygons(index[key])
                tree = shp.STRtree(polygons)
                coast = shp.union_all(tree.geometries[tree.query(link)])
                if (
                    coast.contains(shp.Point(xy))
                    and coast.disjoint(shp.Point(centre))
                    and link.intersection(line).equals(shp.Point(xy))
                    and isinstance(link.intersection(coast.boundary), shp.Point)
                ):
                    if i == 0:
                        points.insert(0, centre)
                    else:
                        points.append(centre)
            result.append(shp.LineString(points))
    return np.asarray(result)


def cut_landmasses(
    grid: Grid,
    sources: LandSources,
    parent: RowRunGrid | None,
    boundaries: Sequence[CompiledFeature],
    areas: Sequence[CompiledFeature],
    directory: Path,
    *,
    components: Path,
) -> None:
    """Build connected face runs for the coastal footprints cut by this rule.

    Landmasses extend across inland water. The final claim still filters
    these faces by the selected landmasses and eligible dry map cells.
    Reuse the parent's clipped tiles from its component directory unless
    a boundary or scope polygon requires a new overlay.
    """
    lines = []
    for feature in boundaries:
        for line in shp.get_parts(shp.geometry.shape(dict(feature['geometry']))):
            west, _, east, _ = line.bounds
            if east - west > 180:
                lines.extend(
                    shp.LineString(part) for part in split_dateline(line.coords)
                )
            else:
                lines.append(line)
    cut = LandCut(
        _coastal_terminals(grid, np.asarray(lines), sources), areas, components
    )
    _render_faces(grid, sources, parent, directory, cut=cut)


def scoped_components(
    grid: Grid, sources: LandSources, parent: RowRunGrid | None, directory: Path
) -> None:
    """Recompute local IDs after intersecting the parent with source land.

    The outline includes the parent's water cells, which can carry a narrow
    land bridge with no dry map cell centre. Only the original water polygons
    remove dry land. A path through a different parent never joins two pieces.
    """
    _render_faces(grid, sources, parent, directory)


def _parent_land_mask(
    archive: ZipFile,
    key: int | None,
    tile: Window,
    parent: RowRunGrid | None,
    expansion: np.ndarray | None = None,
) -> np.ndarray:
    """Restrict the physical tile and any additional scope cells to the parent.

    Returns:
        A row by column mask. Clipping can break connections between land
        cells but cannot change which cell centres are on land.
    """
    left, right, top, bottom = tile
    if key is None:
        mask = np.zeros((bottom - top, right - left), dtype=np.int8)
    else:
        with np.load(BytesIO(archive.read(f'{key}.npz'))) as saved:
            rows, starts, stops, _ = saved['runs']
        # Adjacent runs may have different component IDs. Their common endpoint
        # cancels because both cells are land.
        edges = np.zeros((bottom - top, right - left + 1), dtype=np.int8)
        edges[rows, starts] += 1
        edges[rows, stops] -= 1
        mask = edges[:, :-1].cumsum(axis=1, dtype=np.int8)
    if expansion is not None:
        mask |= expansion
    if parent is not None:
        for y, row in enumerate(mask, top):
            row[parent.crop(y, left, right) == 0] = 0
    return mask


def _render_faces(
    grid: Grid,
    sources: LandSources,
    parent: RowRunGrid | None,
    directory: Path,
    *,
    cut: LandCut | None = None,
) -> None:
    """Clip the source polygons, process each tile, then stitch open edges."""
    windows = list(Window(*grid.bounds).tiles(TILE_SIDE))
    name = 'land' if sources.water is not None else 'coast'
    with (
        np.load(sources.index_path) as index,
        ZipFile(sources.index_path.with_name(f'{name}.zip')) as archive,
        task_scratch(directory) as scratch,
    ):
        tiles = scratch / 'tiles'
        tiles.mkdir()
        patches: dict[int, Path] = {}
        keys = {int(key) for key in index.files}
        if cut is not None:
            patches = {int(path.stem): path for path in cut.clipped.glob('*.npz')}
            keys.update(
                i
                for i, tile in enumerate(windows)
                if len(cut.areas.query(tile.polygon(grid)))
            )
        if parent is not None:
            keys.intersection_update(_parent_tiles(grid, parent))
        for k in sorted(keys):
            check_cancelled()
            tile = windows[k]
            box = tile.polygon(grid)
            # The first pass clips the parent once. Later cuts only replace
            # tiles touched by this rule, retaining the parent's open edges.
            additions = cut.areas.query(box) if cut is not None else ()
            if cut is not None and not len(additions) and not len(cut.lines.query(box)):
                continue
            mask = _parent_area(parent, tile) if parent is not None else box
            complete = mask.equals(box)
            if cut is None and complete:
                continue
            shapes, holes = sources.polygons(
                index.get(str(k), np.empty((3, 0), dtype=np.int64))
            )
            expansion = None
            if cut is not None and len(additions):
                areas = cut.areas.geometries[additions]
                shapes = np.concatenate((shapes, areas))
                rasterizer = PolygonRasterizer(shp.union_all(areas), grid)
                expansion = rasterizer.rasterize(tile)[1]
            if not complete:
                shapes = shp.intersection(shapes, mask)
                shapes = shp.get_parts(shapes)
                shapes = shapes[shp.area(shapes) > 0]
            # A scope polygon can extend into a tile with no physical land.
            # Every other tile retains its original centres inside the parent.
            land = _parent_land_mask(
                archive, k if str(k) in index else None, tile, parent, expansion
            )
            result = land_tile(
                grid, tile, shp.STRtree(shapes), holes, mask=land, cut=cut
            )
            patches[k] = tiles / f'{k}.npz'
            save_tile(patches[k], *result)
        write_component_grid(grid, archive, patches, sorted(keys), directory)
        if cut is None:
            # The parent owns these files until its temporary checkpoints
            # are removed. Concurrent rules only read the clipped tiles.
            tiles.rename(directory / 'clipped')


def label_faces(
    faces: ComponentGrid, labels: list[tuple[int, int, int]]
) -> dict[int, int]:
    """Apply target labels to the cut polygons.

    Returns:
        Entity IDs keyed by cut polygon ID.

    Raises:
        ValueError: A label misses land or two entities claim the same face.
    """
    owners: dict[int, int] = {}
    for entity, x, y in labels:
        face = faces.component_id_at_cell(x, y)
        if face is None:
            raise ValueError(f'land label {x},{y} is outside the coastal footprint')
        if owners.setdefault(face, entity) != entity:
            raise ValueError(f'conflicting land labels on the same face at {x},{y}')
    return owners
