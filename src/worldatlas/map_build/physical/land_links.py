"""Recover short inland land connections lost by sampling cell centers."""

from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from itertools import batched
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pyarrow.parquet as pq
import shapely as sh
from numba import njit
from osgeo import gdal

from worldatlas.map_build.core.component_builder import build_components
from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.physical_codes import LAND_CELL_CODE
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.physical.water import classify_water_subtypes

LAND_LINKS = "inland-links.u32le"


def read_land_links(physical: Path) -> np.ndarray:
    """Read the sparse connections for a physical grid.

    Args:
        physical: Directory containing the physical streams.

    Returns:
        Cell pairs in (column, row, column, row) order. Standalone row
        streams without source information provide no connections.
    """
    path = physical / LAND_LINKS
    if not path.is_file():
        return np.empty((0, 4), dtype=np.uint32)
    return np.fromfile(path, dtype="<u4").reshape(-1, 4)


@njit(cache=True)
def _nearby_columns(
    first: np.ndarray, second: np.ndarray, dy: int
) -> list[tuple[int, int, int, int]]:
    """Pair different components across a corner or one missed cell center.

    Args:
        first: Sorted horizontal land runs with component IDs.
        second: Same format, zero to two rows farther south.
        dy: Row separation.

    Returns:
        Pairs of columns and their component IDs, in row order.
    """
    pairs = []
    j = 0
    for left, right, component in first:
        lo, hi = np.int64(left), np.int64(right)
        while j < len(second) and second[j, 1] <= lo - 2:
            j += 1
        for k in range(j, len(second)):
            a, b, other = second[k]
            start, stop = np.int64(a), np.int64(b)
            if start >= hi + 2:
                break
            if component == other or (dy == 0 and start < hi):
                continue
            for x in range(max(lo, start - 2), min(hi, stop + 2)):
                for u in range(max(x - 2, start), min(x + 3, stop)):
                    # For a skipped column, only test the facing ends of the runs.
                    if abs(u - x) == 2 and not (
                        x < u
                        and x == hi - 1
                        and u == start
                        or u < x
                        and u == stop - 1
                        and x == lo
                    ):
                        continue
                    pairs.append((x, u, component, other))
    return pairs


@njit(cache=True)
def _mark_coast(runs: np.ndarray, interior: np.ndarray, coastal: np.ndarray) -> None:
    """Mark components that reach the coastline.

    Args:
        runs: Land runs on one row.
        interior: True where this cell and its four neighbors are inside the coast.
        coastal: Component mask updated in place.
    """
    for left, right, root in runs:
        if not coastal[root] and not interior[left:right].all():
            coastal[root] = True


def _inland_pairs(
    components: ComponentGrid, land: gdal.Dataset, coastal: np.ndarray
) -> Iterator[np.ndarray]:
    """Keep candidate cell pairs whose entire window is inside the coastline.

    Args:
        components: Full physical land grid.
        land: Coastline mask before subtracting inland water.
        coastal: Component mask updated as each row is read.

    Raises:
        ValueError: The coastline raster cannot be read.

    Yields:
        Arrays of (column, row, column, row) pairs followed by both component IDs.
    """
    grid = components.grid
    for top in range(0, grid.height, 512):
        check_cancelled()
        first = max(0, top - 1)
        mask = land.ReadAsArray(
            0, first, grid.width, min(top + 514, grid.height) - first
        )
        if mask is None:
            raise ValueError("GDAL could not read the coastline mask")
        for y in range(top, min(top + 512, grid.height)):
            offset = y - first
            row = mask[offset]
            inside = mask[max(0, offset - 1) : offset + 2].all(axis=0)
            _mark_coast(
                components.row(y), inside & np.roll(row, 1) & np.roll(row, -1), coastal
            )
            for dy in range(min(3, grid.height - y)):
                pairs = _nearby_columns(components.row(y), components.row(y + dy), dy)
                if pairs:
                    x, u, a, b = np.asarray(pairs, dtype=np.int64).T
                    cols = np.stack([x, (x + u) // 2, u])
                    keep = mask[offset : offset + dy + 1, cols].all(axis=(0, 1))
                    rows = np.full(keep.sum(), y)
                    yield np.column_stack(
                        (x[keep], rows, u[keep], rows + dy, a[keep], b[keep])
                    )


def _water_polygons(paths: Iterable[Path], windows: sh.STRtree) -> Iterator[np.ndarray]:
    """Read the pinned water polygons relevant to candidate windows.

    Args:
        paths: Verified GeoParquet shards used for the water mask.
        windows: Candidate rectangles in geographic coordinates.

    Yields:
        Batches of valid surface water geometry.
    """
    for path in paths:
        with pq.ParquetFile(path) as source:
            for batch in source.iter_batches(columns=["subtype", "geometry", "bbox"]):
                check_cancelled()
                keep, _, _ = classify_water_subtypes(batch.column("subtype"))
                if "bbox" in batch.schema.names:
                    bounds = sh.box(
                        *(
                            batch.column("bbox").field(key).to_numpy()
                            for key in ("xmin", "ymin", "xmax", "ymax")
                        )
                    )
                    selected = np.zeros(len(batch), bool)
                    selected[windows.query(bounds)[0]] = True
                    keep = keep & selected
                data = batch.column("geometry").filter(keep)
                shapes = sh.from_wkb(data.to_numpy(zero_copy_only=False))
                yield shapes[sh.is_valid(shapes)]


def _dry_parts(windows: np.ndarray, water: sh.STRtree) -> tuple[np.ndarray, np.ndarray]:
    """Subtract mapped water from nearby rectangles without merging dry patches.

    Args:
        windows: Geographic rectangles.
        water: Index of the relevant inland water polygons.

    Returns:
        Individual dry polygons and their window indices.
    """
    bounds = sh.total_bounds(windows)
    tile = sh.box(*bounds)
    original = water.geometries[water.query(tile)]
    clipped = sh.clip_by_rect(original, *bounds)
    # Rectangle clipping is fast but may create invalid rings at tile edges.
    if not sh.is_valid(clipped).all():
        clipped = sh.intersection(original, tile)
    # Most small windows intersect only one or two features. For a large
    # extent with many lakes, union once instead of recutting the same polygon.
    dry = windows.copy()
    i, j = sh.STRtree(clipped).query(windows)
    counts = np.bincount(i, minlength=len(windows))
    for k in np.flatnonzero(counts > 1):
        dry[k] = windows[k].difference(sh.union_all(clipped[j[i == k]]))
    single = counts[i] == 1
    dry[i[single]] = sh.difference(windows[i[single]], clipped[j[single]])
    return sh.get_parts(dry, return_index=True)


def _tiles(windows: np.ndarray, grid: Grid) -> Iterator[np.ndarray]:
    """Batch nearby windows to clip large water polygons once per tile.

    Args:
        windows: Boxes for individual components or contact windows.
        grid: Global map dimensions.

    Yields:
        Indices in each occupied tile.
    """
    x, y, right, top = sh.bounds(windows).T
    side = 32 * grid.step
    tiles = ((y - grid.north) // side) * grid.width + (x - grid.west) // side
    # Large extents get their own batch so their detailed geometry is
    # never applied to unrelated, much smaller neighbors.
    large = (right - x > side) | (top - y > side)
    tiles[large] = np.arange(large.sum()) + grid.width
    order = tiles.argsort()
    for indices in np.split(order, np.flatnonzero(np.diff(tiles[order])) + 1):
        check_cancelled()
        yield indices


def _inland_centers(
    components: ComponentGrid, selected: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Gather cell centers of inland components that might have a connection.

    Args:
        components: Land component grid.
        selected: Mask of candidate inland component IDs.

    Returns:
        Component IDs and corresponding sets of cell centers.
    """
    indices = np.flatnonzero(selected[components.runs[:, 2]])
    left, right, roots = components.runs[indices].T
    rows = components.row_index.rows_for_runs(indices)
    counts = right - left
    # Subtract the offset of each run in the flattened list of centers.
    starts = counts.cumsum(dtype=np.int64) - counts
    x = np.arange(counts.sum()) + np.repeat(left - starts, counts)
    y = np.repeat(rows, counts)
    ids, groups = np.unique(np.repeat(roots, counts), return_inverse=True)
    order = groups.argsort()
    points = sh.points(
        components.grid.longitude(x[order]), components.grid.latitude(y[order])
    )
    return ids, np.asarray(sh.multipoints(np.asarray(points), indices=groups[order]))


def land_links(
    grid: Grid, physical: Path, land: gdal.Dataset, paths: Iterable[Path], workers: int
) -> np.ndarray:
    """Build sparse inland connections for nearest land without modifying the grid.

    Args:
        grid: Map dimensions.
        physical: Complete physical row streams.
        land: Coastline mask.
        paths: Inland water shards in the physical selection.
        workers: Concurrent geometry batches sharing the read-only water index.

    Returns:
        Directed pairs of dry cells as (column, row, column, row).
        Only the first component is certified to lie on one dry patch.
    """
    with TemporaryDirectory(dir=physical) as temp:
        directory = Path(temp) / "components"
        build_components(grid, physical, directory, included_cell_code=LAND_CELL_CODE)
        with ComponentGrid(directory, grid) as components:
            coastal = np.zeros(len(components.runs), bool)
            pairs = np.concatenate(
                [
                    np.empty((0, 6), dtype=np.int64),
                    *_inland_pairs(components, land, coastal),
                ]
            )
            # Only inland fragments can borrow continuity from these water files.
            pairs = pairs[~coastal[pairs[:, 4:]].all(axis=1)]
            if not len(pairs):
                return pairs[:, :4]
            candidates = np.zeros_like(coastal)
            candidates[pairs[:, 4:]] = True
            ids, centers = _inland_centers(components, candidates & ~coastal)
    x, y, u, v, a, b = pairs.T
    windows = sh.box(
        grid.west + np.minimum(x, u) * grid.step,
        grid.north - (v + 1) * grid.step,
        grid.west + (np.maximum(x, u) + 1) * grid.step,
        grid.north - y * grid.step,
    )
    # The grid can also join two islands across a narrow channel. Require
    # every center in an inland fragment to share one patch of dry land.
    left, bottom, right, top = sh.bounds(centers).T
    pad = grid.step / 2
    extents = sh.box(left - pad, bottom - pad, right + pad, top + pad)
    index = sh.STRtree(np.concatenate([windows, extents]))
    water = sh.STRtree(
        np.concatenate([np.empty(0, dtype=object), *_water_polygons(paths, index)])
    )
    allowed = np.zeros_like(coastal)

    def verify_fragment(batch: np.ndarray) -> None:
        """Mark whole fragments when every center occupies one dry patch.

        Args:
            batch: Distinct component positions for this tile.
        """
        check_cancelled()
        parts, local = _dry_parts(extents[batch], water)
        k = batch[local]
        allowed[ids[k[sh.contains_properly(parts, centers[k])]]] = True

    valid = np.zeros(len(pairs), bool)

    def verify_path(batch: np.ndarray) -> None:
        """Mark pairs sharing a local dry path.

        Args:
            batch: Distinct contact positions for this tile.
        """
        check_cancelled()
        parts, local = _dry_parts(windows[batch], water)
        k = batch[local]
        same = sh.contains_xy(
            parts, grid.longitude(x[k]), grid.latitude(y[k])
        ) & sh.contains_xy(parts, grid.longitude(u[k]), grid.latitude(v[k]))
        # A window with no mapped water is missing evidence for the gap.
        wet = sh.area(parts) < sh.area(windows[k])
        valid[k[same & wet]] = True

    # GEOS releases the GIL. Each batch writes to distinct array positions.
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for items, verify in ((extents, verify_fragment), (windows, verify_path)):
            for batch in batched(_tiles(items, grid), 256):
                tasks = [pool.submit(copy_context().run, verify, i) for i in batch]
                for task in tasks:
                    task.result()
    # Store the direction. A fragment spanning several source islands can
    # guide an attached tip but must never be moved with that tip.
    forward = pairs[valid & allowed[a], :4]
    reverse = pairs[valid & allowed[b], :4][:, [2, 3, 0, 1]]
    return np.vstack((forward, reverse))
