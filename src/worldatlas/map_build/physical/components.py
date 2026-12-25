"""Save physical dry-land and landmass IDs in the component grid format."""

from collections.abc import Iterator
from functools import partial
from io import BytesIO
from itertools import groupby
from pathlib import Path
from zipfile import ZipFile, ZipInfo

import numpy as np

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.physical_codes import LAND_CELL_CODE
from worldatlas.map_build.core.rle import RowRunIndex, open_grid, write_row_index
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.execution.processes import run_processes
from worldatlas.map_build.execution.runtime import RunLock, task_scratch
from worldatlas.map_build.execution.timing import TaskTiming, Timing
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
from worldatlas.map_build.physical.land_topology import Borders, TileGraph, Window
from worldatlas.shared.files import FilePin


def pack_tiles(scratch: Path, keys: list[int], destination: Path) -> None:
    """Store each tile once in stable order, independent of process scheduling."""
    for name in (DRY_LAND_ARCHIVE, LANDMASS_ARCHIVE):
        with ZipFile(destination / name, 'w') as archive:
            for key in sorted(keys):
                check_cancelled()
                path = scratch / f'{Path(name).stem}-{key}.npz'
                archive.writestr(ZipInfo(f'{key}.npz'), path.read_bytes())
                path.unlink()


def _strips(
    grid: Grid, archive: ZipFile, scratch: Path | None, keys: list[int]
) -> Iterator[np.ndarray]:
    """Join across tile boundaries before discarding unsampled polygons.

    Yields:
        A strip's runs in row-major order, with no breaks at tile borders.
    """

    def tile_file(key: int) -> Path | BytesIO:
        """Locate a tile after clipping.

        Returns:
            A local replacement if present, otherwise the shared physical tile.
        """
        name = f'{key}.npz'
        if scratch is not None and (scratch / name).exists():
            return scratch / name
        return BytesIO(archive.read(name))

    world = Window(*grid.bounds)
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
            with np.load(tile_file(k)) as saved:
                tile = tiles[k]
                runs = saved['runs']
                runs[0] += tile.top
                runs[1:3] += tile.left
                runs[3] = groups[graph.offsets[tile] + runs[3]]
                arrays.append(runs.T)
        runs = np.concatenate(arrays)
        if not len(runs):
            continue
        runs = runs[runs[:, 0].argsort(kind='stable')]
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
    grid: Grid, archive: ZipFile, scratch: Path | None, keys: list[int], directory: Path
) -> None:
    """Join a set of tiles into one global component grid in row order."""
    directory.mkdir()
    offsets = np.zeros(grid.height + 1, dtype='<u4')
    with (directory / 'runs.u32le').open('wb') as stream:
        for runs in _strips(grid, archive, scratch, keys):
            np.add.at(offsets, runs[:, 0] + 1, 1)
            runs[:, 1:].astype('<u4', copy=False).tofile(stream)
    index = RowRunIndex(0, offsets.cumsum()).trimmed()
    write_row_index(directory, grid.height, index.first_row, index.offsets)


def _render(
    grid: Grid,
    scratch: Path,
    sources: LandSources,
    masks: LandMasks,
    keys: list[int],
    timing: TaskTiming,
) -> None:
    """Give one worker a disjoint set of tiles and a single journal interval."""
    with timing.measure('physical', f'land-tiles/{keys[0]}'):
        render_tiles(grid, scratch, sources, keys, masks)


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
        if workers > 1 and len(keys) > 1:
            run_processes(
                [
                    partial(_render, grid, scratch, sources, masks, keys[i::workers])
                    for i in range(min(workers, len(keys)))
                ],
                workers,
                timing,
                run_lock=lock,
            )
        else:
            render_tiles(grid, scratch, sources, keys, masks)
        pack_tiles(scratch, keys, destination)


def write_world_grid(grid: Grid, source: Path, directory: Path) -> None:
    """Join unmodified tiles without opening any raw files."""
    with ZipFile(source) as archive:
        keys = [int(Path(name).stem) for name in archive.namelist()]
        write_component_grid(grid, archive, None, keys, directory)


def verify_coverage(grid: Grid, directory: Path, physical: Path) -> None:
    """Reject any disagreement between polygon sampling and the physical mask.

    Args:
        grid: Sampling grid.
        directory: Completed component streams.
        physical: Physical land and water rows.

    Raises:
        ValueError: Some land has no ID or a water cell has a land ID.
    """
    # Check the joined rows directly. The physical build need not write a
    # second, worldwide component grid just to compare the two land masks.
    with (
        ZipFile(directory / DRY_LAND_ARCHIVE) as archive,
        open_grid(physical, grid) as cells,
    ):
        keys = [int(Path(name).stem) for name in archive.namelist()]
        strips = _strips(grid, archive, None, keys)
        empty = np.empty((0, 4), dtype=np.uint32)
        strip = next(strips, empty)
        start = 0
        for y in range(grid.height):
            check_cancelled()
            if len(strip) and start == len(strip):
                strip = next(strips, empty)
                start = 0
            end = int(np.searchsorted(strip[:, 0], np.uint32(y), side='right'))
            runs = strip[start:end, 1:3]
            start = end
            ends, codes = cells.row(y)
            # Remove component breaks within a continuous row of sampled land.
            gaps = runs[:-1, 1] != runs[1:, 0]
            starts = np.r_[np.uint32(0), ends[:-1]]
            dry = codes == LAND_CELL_CODE
            if len(runs):
                covered = runs[np.r_[True, gaps], 0]
                stops = runs[np.r_[gaps, True], 1]
            else:
                covered = stops = runs[:, 0]
            if not np.array_equal(covered, starts[dry]) or not np.array_equal(
                stops, ends[dry]
            ):
                raise ValueError(
                    f'land components differ from physical grid at row {y}'
                )
