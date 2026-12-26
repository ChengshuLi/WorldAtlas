"""Cut continuous landmasses before assigning dry map cells."""

from collections.abc import Iterator, Sequence
from contextlib import ExitStack, closing
from io import BytesIO
from itertools import groupby, pairwise
from pathlib import Path
from threading import Lock
from typing import cast
from zipfile import ZipFile

import numpy as np
import shapely as shp
from shapely.geometry.base import BaseGeometry

from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.geometry import PolygonRasterizer
from worldatlas.map_build.core.grid import Grid, GridWindow
from worldatlas.map_build.core.partition import (
    face_at_centre,
    insert_segment_centres,
    split_grid_line,
)
from worldatlas.map_build.core.rle import RowRunGrid, nonzero_row_spans
from worldatlas.map_build.core.tiles import split_runs_into_tile_columns
from worldatlas.map_build.division.contracts import CompiledFeature
from worldatlas.map_build.execution.control import check_cancelled, run_threaded
from worldatlas.map_build.execution.runtime import RunFilePins, task_scratch
from worldatlas.map_build.inputs.configuration import (
    InlandWaterSettings,
    LandSettings,
    PhysicalConfiguration,
)
from worldatlas.map_build.physical.components import write_component_grid
from worldatlas.map_build.physical.land_tiles import (
    DRY_LAND_ARCHIVE,
    LANDMASS_ARCHIVE,
    SOURCE_INDEX,
    TILE_SIDE,
    LandSources,
    save_tile,
)
from worldatlas.map_build.physical.land_topology import (
    Borders,
    LandTile,
    polygon_contacts,
)
from worldatlas.map_build.physical.sources import checked_files
from worldatlas.shared.files import FilePin, read_json
from worldatlas.source_assets.cache import SourceCache
from worldatlas.source_assets.pins import R2ObjectPin


def resolve_sources(
    physical: Path, pins: RunFilePins, resources: ExitStack, *, dry_land: bool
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
    source_index = physical / 'components' / SOURCE_INDEX
    if not dry_land:
        return LandSources(source_index, settings['land'], None)
    pins.verify([report["inland_water"]])
    config: InlandWaterSettings[R2ObjectPin] = read_json(report["inland_water"]["path"])

    # Several tiles may need the same shard. Acquire and verify it once,
    # then let each reader open its own Parquet handle outside the lock.
    cache_lock = Lock()

    def water_file(shard: int) -> Path:
        """Resolve only shards used by a clipped tile.

        Returns:
            The local file after the cache verifies it on first use.
        """
        with cache_lock:
            return cache.acquire(config['files'][shard])

    return LandSources(source_index, settings['land'], water_file)


def _parent_area(grid: Grid, spans: np.ndarray) -> BaseGeometry:
    """Convert a partial tile's parent cells into a geographic clip.

    Returns:
        The union of the parent's row spans, including water cells.
    """
    y, x0, x1 = spans
    # Collapse runs with the same endpoints on consecutive rows into
    # rectangles before asking GEOS to dissolve their shared boundaries.
    split = (np.diff(y) != 1) | (np.diff(x0) != 0) | (np.diff(x1) != 0)
    first = np.r_[True, split]
    last = np.r_[split, True]
    return shp.union_all(
        shp.box(
            grid.west + x0[first] * grid.step,
            grid.north - (y[last] + 1) * grid.step,
            grid.west + x1[first] * grid.step,
            grid.north - y[first] * grid.step,
        )
    )


def _tile_key(grid: Grid, x: int, y: int) -> int:
    """Locate a map cell in the shared physical tile archive.

    Returns:
        Row-major tile number, including the partial final column.
    """
    columns = (grid.width + TILE_SIDE - 1) // TILE_SIDE
    return y // TILE_SIDE * columns + x // TILE_SIDE


def _parent_tiles(
    parent: RowRunGrid | None, keys: set[int], windows: list[GridWindow]
) -> Iterator[tuple[int, np.ndarray | None]]:
    """Split inherited rows once for both polygon clipping and cell masking.

    Yields:
        Tile number and global (row, start, stop) arrays in map order.
        A complete tile needs no clipping and yields None for its spans.
    """
    if parent is None:
        for key in sorted(keys):
            yield key, None
        return
    for band, rows in groupby(parent.stored_rows, key=lambda y: y // TILE_SIDE):
        spans = [
            (y, start, stop)
            for y in rows
            for start, stop, _ in nonzero_row_spans(*parent.row(y))
        ]
        if not spans:
            continue
        y, left, right = np.asarray(spans).T
        source, columns, starts, stops = split_runs_into_tile_columns(
            left, right, TILE_SIDE
        )
        order = columns.argsort(kind="stable")
        first = _tile_key(parent.grid, 0, band * TILE_SIDE)
        for ids in np.split(order, np.flatnonzero(np.diff(columns[order])) + 1):
            key = first + int(columns[ids[0]])
            if key not in keys:
                continue
            tile = windows[key]
            size = (tile.right - tile.left) * (tile.bottom - tile.top)
            if (stops[ids] - starts[ids]).sum() == size:
                yield key, None
            else:
                yield key, np.stack((y[source[ids]], starts[ids], stops[ids]))


def _open_edges(parts: np.ndarray, box: shp.Polygon, cuts: BaseGeometry) -> Borders:
    """Exclude shared tile edges that are themselves a division line.

    Returns:
        Contacts that permit crossing the edge without crossing a cut.
    """
    edges = polygon_contacts(parts, box)
    blocked = cuts.intersection(box.boundary)
    for segment in shp.get_parts(blocked):
        coords = shp.get_coordinates(segment)
        for p, q in pairwise(coords):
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


def _face_labels(parts: np.ndarray, grid: Grid, tile: GridWindow) -> np.ndarray:
    """Test cell centres against the cut faces in geographic coordinates.

    Converting a cut to pixel coordinates can round it onto a nearby
    centre. Restrict each Shapely query to the face's bounding box.

    Returns:
        One-based polygon IDs by row and column, with zero outside land.
        The caller resolves centres shared by multiple faces.
    """
    x = np.asarray(grid.longitude(np.arange(tile.left, tile.right)))
    y = np.asarray(grid.latitude(np.arange(tile.top, tile.bottom)))
    labels = np.zeros((len(y), len(x)), dtype=np.int32)
    west, south, east, north = shp.bounds(parts).T
    left = x.searchsorted(west)
    right = x.searchsorted(east, side="right")
    # Latitudes decrease as row numbers increase.
    top = (-y).searchsorted(-north)
    bottom = (-y).searchsorted(-south, side="right")
    for i in np.flatnonzero((left < right) & (top < bottom)):
        rows = slice(top[i], bottom[i])
        cols = slice(left[i], right[i])
        inside = shp.intersects_xy(parts[i], x[cols], y[rows, None])
        labels[rows, cols][inside] = i + 1
    return labels


class LandCut:
    """Index the linework once and cut each small overlay window independently."""

    def __init__(
        self,
        grid: Grid,
        lines: np.ndarray,
        areas: Sequence[CompiledFeature],
        components: Path,
    ) -> None:
        """Index the cuts and scope polygons over the parent's clipped tiles."""
        self.clipped = components / 'clipped'
        self.areas = shp.STRtree(
            [shp.geometry.shape(dict(f['geometry'])) for f in areas]
        )
        # Pyright ships Shapely 2.1 stubs. get_segments is public in 2.2.
        segments = shp.get_segments(lines)  # pyright: ignore[reportAttributeAccessIssue]
        # Prepare each segment once. Inserting a vertex independently per
        # window can change where that segment crosses the shared edge.
        self.hits = insert_segment_centres(segments, grid)
        self.lines = shp.STRtree(segments)

    def __call__(
        self, land: BaseGeometry, grid: Grid, tile: GridWindow
    ) -> tuple[np.ndarray, Borders, np.ndarray] | None:
        """Cut the footprint and sample its faces with the grid's tie rule.

        Returns:
            Face polygons, open edge intervals and local labels, or None if
            the window needs no cut.
        """
        box = tile.polygon(grid)
        lines = self.lines.geometries[self.lines.query(box)]
        if not len(lines):
            return None
        # Intersect the cuts and the land boundary in one overlay. Splitting
        # the cuts first can round their crossing with a shared tile edge
        # differently on each side, opening a gap between adjacent tiles.
        cuts = cast(shp.MultiLineString, shp.multilinestrings(lines))
        network = shp.union(land.boundary, cuts)
        polygons = shp.get_parts(shp.polygonize([network]))
        # A face can be too narrow for a representable interior point.
        # If its sample lands on the coast, check the whole face so we
        # keep narrow land connections and exclude adjacent holes.
        samples = shp.point_on_surface(polygons)
        inside = shp.contains(land, samples)
        on_coast = ~inside & shp.intersects(land, samples)
        inside[on_coast] = shp.covers(land, polygons[on_coast])
        parts = polygons[inside]
        labels = _face_labels(parts, grid, tile)
        # Both faces cover a shared edge. Break ties independently of
        # polygon order, even when no float fits between adjacent cuts.
        for x, y in self.hits:
            if not (tile.left <= x < tile.right and tile.top <= y < tile.bottom):
                continue
            if shp.contains_xy(land, grid.longitude(x), grid.latitude(y)):
                labels[y - tile.top, x - tile.left] = (
                    face_at_centre(parts, grid, x, y) + 1
                )
        return parts, _open_edges(parts, box, cuts), labels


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
    with np.load(sources.source_index) as index:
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
                polygons = sources.coastline_polygons(index[key])
                landmass = shp.union_all(polygons[shp.intersects(polygons, link)])
                if (
                    landmass.contains(shp.Point(xy))
                    and landmass.disjoint(shp.Point(centre))
                    and link.intersection(line).equals(shp.Point(xy))
                    and isinstance(link.intersection(landmass.boundary), shp.Point)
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
    workers: int = 1,
) -> None:
    """Build connected face runs for the landmasses cut by this rule.

    Landmasses extend across inland water. The final claim still filters
    these faces by the selected landmasses and eligible dry map cells.
    Reuse the parent's clipped tiles from its component directory unless
    a boundary or scope polygon requires a new overlay.
    """
    lines = []
    for feature in boundaries:
        for line in shp.get_parts(shp.geometry.shape(dict(feature['geometry']))):
            lines.extend(split_grid_line(line, grid))
    cut = LandCut(
        grid, _coastal_terminals(grid, np.asarray(lines), sources), areas, components
    )
    _render_faces(grid, sources, parent, directory, workers, cut=cut)


def scoped_components(
    grid: Grid,
    sources: LandSources,
    parent: RowRunGrid | None,
    directory: Path,
    *,
    workers: int = 1,
) -> None:
    """Recompute local IDs after intersecting the parent with source land.

    The outline includes the parent's water cells, which can carry a narrow
    land bridge with no dry map cell centre. Only the original water polygons
    remove dry land. A path through a different parent never joins two pieces.
    """
    _render_faces(grid, sources, parent, directory, workers)


def _parent_land_mask(
    archive: ZipFile,
    key: int | None,
    tile: GridWindow,
    spans: np.ndarray | None,
    expansion: np.ndarray | None = None,
) -> np.ndarray:
    """Restrict the physical tile and any additional scope cells to the parent.

    Returns:
        A row by column mask. Clipping can break connections between land
        cells but cannot change which cell centres are on land.
    """
    left, right, top, bottom = tile

    def mask_from_runs(
        rows: np.ndarray, starts: np.ndarray, stops: np.ndarray
    ) -> np.ndarray:
        """Expand nonoverlapping tile-local spans.

        Returns:
            A binary mask where adjacent runs share a cancelling endpoint.
        """
        edges = np.zeros((bottom - top, right - left + 1), dtype=np.int8)
        edges[rows, starts] += 1
        edges[rows, stops] -= 1
        return edges[:, :-1].cumsum(axis=1, dtype=np.int8)

    if key is None:
        mask = np.zeros((bottom - top, right - left), dtype=np.int8)
    else:
        with np.load(BytesIO(archive.read(f'{key}.npz'))) as saved:
            mask = mask_from_runs(*saved["runs"][:3])
    if expansion is not None:
        mask |= expansion
    if spans is not None:
        y, x0, x1 = spans
        mask &= mask_from_runs(y - top, x0 - left, x1 - left)
    return mask


def _render_faces(
    grid: Grid,
    sources: LandSources,
    parent: RowRunGrid | None,
    directory: Path,
    workers: int,
    *,
    cut: LandCut | None = None,
) -> None:
    """Clip the source polygons, process each tile, then stitch open edges."""
    windows = list(grid.bounds.tiles(TILE_SIDE))
    archive_name = DRY_LAND_ARCHIVE if sources.water is not None else LANDMASS_ARCHIVE
    with (
        np.load(sources.source_index) as index,
        ZipFile(sources.source_index.with_name(archive_name)) as archive,
        task_scratch(directory) as scratch,
    ):
        tiles = scratch / 'tiles'
        tiles.mkdir()
        patches: dict[int, Path] = {}
        keys = {int(key) for key in index.files}
        additions: dict[int, np.ndarray] = {}
        if cut is not None:
            patches = {int(path.stem): path for path in cut.clipped.glob('*.npz')}
            if len(cut.areas):
                for i, window in enumerate(windows):
                    ids = cut.areas.query(window.polygon(grid))
                    if len(ids):
                        additions[i] = cut.areas.geometries[ids]
                keys.update(additions)
        selected = []
        pending: list[tuple[int, np.ndarray | None]] = []
        for k, spans in _parent_tiles(parent, keys, windows):
            check_cancelled()
            selected.append(k)
            tile = windows[k]
            if cut is None and spans is None:
                continue
            if (
                cut is not None
                and k not in additions
                and not len(cut.lines.query(tile.polygon(grid)))
            ):
                continue
            pending.append((k, spans))

        def render(job: tuple[int, np.ndarray | None]) -> tuple[int, Path] | None:
            """Rebuild only the tiles touched by the parent edge or this rule.

            Returns:
                Replacement tile and path, or None to reuse the physical tile.
            """
            k, spans = job
            tile = windows[k]
            rows = index.get(str(k), np.empty((3, 0), dtype=np.int64))
            shapes = sources.coastline_polygons(rows)
            expansion = None
            if k in additions:
                areas = additions[k]
                shapes = np.concatenate((shapes, areas))
                rasterizer = PolygonRasterizer(shp.union_all(areas), grid)
                expansion = rasterizer.rasterize(tile)[1]
            if spans is not None:
                area = _parent_area(grid, spans)
                # If only open water lies outside the parent, the physical
                # tile still has exactly the right cells and connections.
                # Test the polygons so even a subcell bridge counts as land.
                if (
                    cut is None
                    and not shp.intersects(
                        shapes, tile.polygon(grid).difference(area)
                    ).any()
                ):
                    return None
                shapes = shp.intersection(shapes, area)
                shapes = shp.get_parts(shapes)
                shapes = shapes[shp.area(shapes) > 0]
            # A scope polygon can extend into a tile with no physical land.
            # Every other tile retains its original centres inside the parent.
            land = _parent_land_mask(
                archive, k if str(k) in index else None, tile, spans, expansion
            )
            holes = sources.water_index(rows) if len(shapes) else None
            result = LandTile(grid, tile, shp.STRtree(shapes)).components(
                holes, mask=land, cut=cut
            )
            path = tiles / f'{k}.npz'
            save_tile(path, *result)
            return k, path

        patches.update(
            patch
            for patch in run_threaded(render, pending, workers)
            if patch is not None
        )
        write_component_grid(grid, archive, patches, selected, directory)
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
            raise ValueError(f'land label {x},{y} is outside the landmass')
        if owners.setdefault(face, entity) != entity:
            raise ValueError(f'conflicting land labels on the same face at {x},{y}')
    return owners
