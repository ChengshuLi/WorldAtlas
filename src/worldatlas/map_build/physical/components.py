"""Save physical dry-land and landmass IDs in the component grid format."""

from collections.abc import Iterator
from functools import partial
from io import BytesIO
from itertools import groupby
from pathlib import Path
from zipfile import ZipFile, ZipInfo

import numpy as np

from worldatlas.map_build.core.grid import Grid, GridWindow
from worldatlas.map_build.core.rle import RowRunIndex, write_row_index
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.execution.processes import run_processes
from worldatlas.map_build.execution.runtime import RunLock, task_scratch
from worldatlas.map_build.execution.timing import Timing
from worldatlas.map_build.inputs.configuration import LandLayer
from worldatlas.map_build.physical.land_tiles import (
    DRY_LAND_ARCHIVE,
    LANDMASS_ARCHIVE,
    SOURCE_INDEX,
    TILE_SIDE,
    LandMasks,
    LandSources,
    index_tile_sources,
    render_tiles,
)
from worldatlas.map_build.physical.land_topology import Borders, TileGraph
from worldatlas.shared.files import FilePin


def pack_tiles(scratch: Path, keys: list[int], destination: Path) -> None:
    """Store both archives in map order, independent of process scheduling."""
    ordered_keys = sorted(keys)
    for name in (DRY_LAND_ARCHIVE, LANDMASS_ARCHIVE):
        with ZipFile(destination / name, 'w') as archive:
            for key in ordered_keys:
                check_cancelled()
                path = scratch / f'{Path(name).stem}-{key}.npz'
                archive.writestr(ZipInfo(f'{key}.npz'), path.read_bytes())
                path.unlink()


def read_tile_runs(source: Path | BytesIO, tile: GridWindow) -> np.ndarray:
    """Read one tile's runs in global map coordinates.

    Args:
        source: Local tile file or its bytes from the shared archive.
        tile: Position of this tile in the map grid.

    Returns:
        Rows of (row, start column, exclusive end column, tile component ID).
    """
    with np.load(source) as saved:
        runs = saved["runs"]
    runs[0] += tile.top
    runs[1:3] += tile.left
    return runs.T


def join_tile_rows(parts: list[np.ndarray]) -> np.ndarray:
    """Put the runs from one band of tiles in map order.

    Args:
        parts: Global runs from tiles ordered west to east.

    Returns:
        Runs sorted by row, preserving column order within each row.
    """
    if not parts:
        return np.empty((0, 4), dtype=np.uint32)
    runs = np.concatenate(parts)
    return runs[runs[:, 0].argsort(kind="stable")]


def _strips(
    grid: Grid, archive: ZipFile, patches: dict[int, Path], keys: list[int]
) -> Iterator[np.ndarray]:
    """Join across tile boundaries before discarding unsampled polygons.

    Yields:
        A strip's runs in row-major order, with no breaks at tile borders.
    """

    def tile_file(key: int) -> Path | BytesIO:
        """Use the same tile for edge connections and cell runs.

        Returns:
            A local file path or an in-memory file that NumPy can read.
        """
        # The caller already saved clipped or newly cut tiles as separate files.
        if key in patches:
            return patches[key]
        # Read unchanged tiles from the shared ZIP without extracting them to disk.
        return BytesIO(archive.read(f'{key}.npz'))

    world = grid.bounds
    tiles = list(world.tiles(TILE_SIDE))
    graph = TileGraph(world, wrap=True)
    for k in keys:
        check_cancelled()
        with np.load(tile_file(k)) as saved:
            edges = Borders(
                *[
                    [(a, b, int(i)) for a, b, i in saved[key].tolist()]
                    for key in Borders._fields
                ]
            )
            graph.add(tiles[k], int(saved['count']), edges)
    groups, _ = graph.resolve()
    # Number components by their first sampled run. This keeps the saved IDs
    # independent of polygon order, tile size and process scheduling.
    first = np.full(len(groups), np.iinfo(np.uint32).max, np.uint32)
    count = 0
    for _, row in groupby(keys, key=lambda k: tiles[k].top):
        check_cancelled()
        arrays = []
        for k in row:
            tile = tiles[k]
            runs = read_tile_runs(tile_file(k), tile)
            runs[:, 3] = groups[graph.offsets[tile] + runs[:, 3]]
            arrays.append(runs)
        runs = join_tile_rows(arrays)
        if not len(runs):
            continue
        left, right = runs[:-1], runs[1:]
        merge = (
            (left[:, 0] == right[:, 0])
            & (left[:, 2] == right[:, 1])
            & (left[:, 3] == right[:, 3])
        )
        ends = runs[np.r_[~merge, True], 2]
        runs = runs[np.r_[True, ~merge]]
        runs[:, 2] = ends
        ids = runs[:, 3]
        np.minimum.at(first, ids, np.arange(count, count + len(ids), dtype=np.uint32))
        runs[:, 3] = first[ids]
        count += len(ids)
        yield runs


def write_component_grid(
    grid: Grid,
    archive: ZipFile,
    patches: dict[int, Path],
    keys: list[int],
    directory: Path,
) -> None:
    """Join selected tiles into a component grid in global map coordinates.

    Args:
        grid: Physical map grid.
        archive: Shared physical tiles, kept open by the caller.
        patches: Local files that supersede or supplement the archive by tile ID.
        keys: Tile IDs in increasing map order, so west and north neighbors
            precede each tile in both passes.
        directory: New directory for the component runs and row index.
    """
    directory.mkdir()
    offsets = np.zeros(grid.height + 1, dtype='<u4')
    with (directory / 'runs.u32le').open('wb') as stream:
        for runs in _strips(grid, archive, patches, keys):
            np.add.at(offsets, runs[:, 0] + 1, 1)
            runs[:, 1:].astype('<u4', copy=False).tofile(stream)
    index = RowRunIndex(0, offsets.cumsum()).trimmed()
    write_row_index(directory, grid.height, index.first_row, index.offsets)


def build(
    grid: Grid,
    destination: Path,
    layers: list[LandLayer[FilePin]],
    water: list[Path],
    masks: LandMasks,
    batch_size: int,
    workers: int,
    timing: Timing,
    lock: RunLock,
    *,
    landmass_cells: int,
) -> None:
    """Build reusable dry-land and landmass components for the physical grid.

    Args:
        grid: Native physical grid.
        destination: New directory for component grids.
        layers: Verified coastline selections.
        water: Verified inland water shard paths.
        masks: Rasterized map cell classes before and after removing water.
        batch_size: Features to partition together.
        workers: Maximum simultaneous overlay processes.
        timing: Physical build journal.
        lock: Held build lock.
        landmass_cells: Cell count from the coastline raster before subtracting water.

    Raises:
        ValueError: The tile index omitted landmass cells.
    """
    with task_scratch(destination) as scratch:
        destination.mkdir()
        sources = LandSources(destination / SOURCE_INDEX, layers, water.__getitem__)
        keys = index_tile_sources(
            grid,
            scratch,
            sources.source_index,
            layers,
            water,
            batch_size,
            timing,
            workers,
            lock,
        )
        jobs = [
            partial(render_tiles, grid, scratch, sources, keys[i::workers], masks)
            for i in range(min(workers, len(keys)))
        ]
        if len(jobs) > 1:
            totals = run_processes(jobs, workers, timing, run_lock=lock)
        else:
            totals = [job(timing) for job in jobs]
        # Every dry cell belongs to a landmass. Counting before subtracting
        # water also catches omitted tiles that contain no dry cells.
        if sum(totals) != landmass_cells:
            raise ValueError("component tiles do not cover all landmass cells")
        pack_tiles(scratch, keys, destination)


def write_world_grid(grid: Grid, source: Path, directory: Path) -> None:
    """Join unmodified tiles without opening any raw files."""
    with ZipFile(source) as archive:
        keys = [int(Path(name).stem) for name in archive.namelist()]
        write_component_grid(grid, archive, {}, keys, directory)
