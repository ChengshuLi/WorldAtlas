"""Cut continuous landmasses before assigning dry map cells."""

from collections import defaultdict
from collections.abc import Iterator, Sequence
from io import BytesIO
from itertools import groupby
from pathlib import Path
from typing import cast
from zipfile import ZipFile

import numpy as np
import shapely as shp
from shapely.geometry.base import BaseGeometry

from worldatlas.geodesy.topology import polygon_parts
from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.geometry import PolygonRasterizer
from worldatlas.map_build.core.grid import Grid, GridWindow
from worldatlas.map_build.core.partition import (
    face_at_centre,
    insert_segment_centres,
    split_grid_line,
)
from worldatlas.map_build.core.rle import (
    RowRunGrid,
    complete_row,
    nonzero_row_spans,
    overlay,
    row_intervals,
)
from worldatlas.map_build.core.tiles import (
    group_tile_indices,
    split_runs_into_tile_columns,
)
from worldatlas.map_build.division.contracts import CompiledFeature
from worldatlas.map_build.execution.control import check_cancelled, run_threaded
from worldatlas.map_build.execution.runtime import task_scratch
from worldatlas.map_build.physical.components import write_component_grid
from worldatlas.map_build.physical.land_tiles import (
    DRY_LAND_ARCHIVE,
    LANDMASS_ARCHIVE,
    TILE_SIDE,
    LandSources,
    save_tile,
)
from worldatlas.map_build.physical.land_topology import (
    CutFaces,
    LandTile,
    WindowComponents,
    polygon_contacts,
    restore_whole_windows,
)


def marine_cell_rows(
    parent: RowRunGrid, source: Path
) -> Iterator[tuple[int, np.ndarray, np.ndarray]]:
    """Subtract original landmass cells without recomputing polygon connectivity.

    Args:
        parent: Parent membership, including its inland and marine water.
        source: Physical landmass tile archive.

    Yields:
        Row number, run ends and marine membership inside the parent.
    """
    grid = parent.grid
    windows = list(grid.bounds.tiles(TILE_SIDE))
    with ZipFile(source) as archive:
        keys = {int(Path(name).stem) for name in archive.namelist()}
        bands: dict[int, list[int]] = defaultdict(list)
        for key, _ in _parent_tiles(parent, keys, windows):
            bands[windows[key].top // TILE_SIDE].append(key)
        for band, rows in groupby(parent.stored_rows, key=lambda y: y // TILE_SIDE):
            check_cancelled()
            land = defaultdict(list)
            for key in bands[band]:
                tile = windows[key]
                with np.load(BytesIO(archive.read(f"{key}.npz"))) as saved:
                    runs = saved["runs"].T
                runs[:, 1:3] += tile.left
                runs[:, 3] = 1
                for local_y, indices in group_tile_indices(runs[:, 0]):
                    land[tile.top + local_y].append(runs[indices, 1:])
            for y in rows:
                ends, inside = parent.row(y)
                if y in land:
                    _, ends, (inside, on_land) = overlay(
                        (ends, inside),
                        complete_row(grid.width, np.concatenate(land[y])),
                    )
                    inside = (inside != 0) & (on_land == 0)
                yield (
                    y,
                    ends.astype(np.uint32, copy=False),
                    inside.astype(np.uint32, copy=False),
                )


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


def _parent_tiles(
    parent: RowRunGrid, keys: set[int], windows: list[GridWindow]
) -> Iterator[tuple[int, np.ndarray | None]]:
    """Split inherited rows once for both polygon clipping and cell masking.

    Yields:
        Tile number and global (row, start, stop) arrays in map order.
        A complete tile needs no clipping and yields None for its spans.
    """
    # With no parent edge to clip, skip splitting full rows into tile spans.
    if parent.is_full_mask:
        for key in sorted(keys):
            yield key, None
        return
    tiles_per_row = (parent.grid.width + TILE_SIDE - 1) // TILE_SIDE
    for band, rows in groupby(parent.stored_rows, key=lambda y: y // TILE_SIDE):
        spans = row_intervals((y, nonzero_row_spans(*parent.row(y))) for y in rows)
        if not len(spans):
            continue
        y, left, right = spans.T
        source, columns, starts, stops = split_runs_into_tile_columns(
            left, right, TILE_SIDE
        )
        for column, ids in group_tile_indices(columns):
            key = band * tiles_per_row + column
            if key not in keys:
                continue
            tile = windows[key]
            size = (tile.right - tile.left) * (tile.bottom - tile.top)
            if (stops[ids] - starts[ids]).sum() == size:
                yield key, None
            else:
                yield key, np.stack((y[source[ids]], starts[ids], stops[ids]))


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
    ) -> CutFaces | None:
        """Cut the footprint and resolve exact hits with the grid's tie rule.

        Returns:
            Face polygons, open edge intervals and exact ties, or None if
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
        # For a very narrow face the interior point can round onto the coast.
        # Test the whole polygon in that case to distinguish land from a hole.
        points = shp.point_on_surface(polygons)
        inside = shp.contains(land, points)
        on_coast = ~inside & shp.intersects(land, points)
        inside[on_coast] = shp.covers(land, polygons[on_coast])
        parts = polygons[inside]
        ties = {}
        # Both faces cover a shared edge. Break ties independently of
        # polygon order, even when no float fits between adjacent cuts.
        for x, y in self.hits:
            if not (tile.left <= x < tile.right and tile.top <= y < tile.bottom):
                continue
            if shp.contains_xy(land, grid.longitude(x), grid.latitude(y)):
                ties[y - tile.top, x - tile.left] = (
                    face_at_centre(parts, grid, x, y) + 1
                )
        return CutFaces(parts, polygon_contacts(parts, box, cuts=cuts), ties)


def cut_landmasses(
    grid: Grid,
    sources: LandSources,
    parent: RowRunGrid,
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
    cut = LandCut(grid, np.asarray(lines), areas, components)
    scoped_components(grid, sources, parent, directory, workers=workers, cut=cut)


def _expand_runs(
    tile: GridWindow,
    rows: np.ndarray,
    starts: np.ndarray,
    stops: np.ndarray,
    *,
    values: np.ndarray | int = 1,
) -> np.ndarray:
    """Expand nonoverlapping tile-local runs with cancelling adjacent endpoints.

    Returns:
        A binary mask or polygon IDs, indexed by row and column.
    """
    dtype = np.int8 if isinstance(values, int) else np.int32
    edges = np.zeros((tile.bottom - tile.top, tile.right - tile.left + 1), dtype=dtype)
    edges[rows, starts] += values
    edges[rows, stops] -= values
    np.cumsum(edges, axis=1, dtype=dtype, out=edges)
    return edges[:, :-1]


def _parent_land(
    archive: ZipFile,
    key: int | None,
    tile: GridWindow,
    spans: np.ndarray | None,
    expansion: np.ndarray | None = None,
) -> tuple[np.ndarray, dict[GridWindow, WindowComponents]]:
    """Restrict physical land and any additional scope cells to the parent.

    Returns:
        The masked land cells and the intact dry windows within the parent.
    """
    parent = None
    if spans is not None:
        y, x0, x1 = spans
        parent = _expand_runs(tile, y - tile.top, x0 - tile.left, x1 - tile.left)
    reuse = {}
    if key is None:
        mask = np.zeros((tile.bottom - tile.top, tile.right - tile.left), dtype=np.int8)
    else:
        with np.load(BytesIO(archive.read(f'{key}.npz'))) as saved:
            locations = saved["runs"][:3]
            if parent is not None and 'window_ids' in saved:
                labels = _expand_runs(tile, *locations, values=saved['window_ids'])
                mask = (labels != 0).astype(np.int8)
                reuse = restore_whole_windows(
                    tile, parent, labels, saved['window_counts'], saved['window_edges']
                )
            else:
                mask = _expand_runs(tile, *locations)
    if expansion is not None:
        mask |= expansion
    if parent is not None:
        mask &= parent
    return mask, reuse


def scoped_components(
    grid: Grid,
    sources: LandSources,
    parent: RowRunGrid,
    directory: Path,
    *,
    workers: int = 1,
    cut: LandCut | None = None,
) -> None:
    """Write connected components within the parent, optionally split by a cut.

    Clip to the parent's entire footprint. A water cell can contain a narrow
    land bridge with no dry map cell centre. Only the source water polygons
    remove dry land. A path outside the parent never connects two pieces.
    """
    windows = list(grid.bounds.tiles(TILE_SIDE))
    archive_name = DRY_LAND_ARCHIVE if sources.water is not None else LANDMASS_ARCHIVE
    with (
        sources.open_tiles() as reader,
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
            if cut is None:
                # Only partial tiles can be changed by the parent outline.
                rebuild = spans is not None
            else:
                rebuild = k in additions or bool(
                    cut.lines.query(windows[k].polygon(grid)).size
                )
            if rebuild:
                pending.append((k, spans))

        def render(job: tuple[int, np.ndarray | None]) -> tuple[int, Path] | None:
            """Rebuild only the tiles touched by the parent edge or this rule.

            Returns:
                Replacement tile and path, or None to reuse the physical tile.
            """
            k, spans = job
            tile = windows[k]
            rows = index.get(str(k), np.empty((3, 0), dtype=np.int64))
            shapes = reader.coastline_polygons(rows)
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
                shapes = polygon_parts(shp.intersection(shapes, area))
            # A scope polygon can extend into a tile with no physical land.
            # Every other tile retains its original centres inside the parent.
            land, reuse = _parent_land(
                archive, k if str(k) in index else None, tile, spans, expansion
            )
            holes = reader.water_index(rows) if len(shapes) else None
            result = LandTile(grid, tile, shp.STRtree(shapes), reuse=reuse).components(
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
