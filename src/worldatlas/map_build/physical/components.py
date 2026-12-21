"""Save physical dry land and coastal landmass IDs in the component grid format."""

from collections.abc import Iterator
from functools import partial
from itertools import groupby
from pathlib import Path

import numpy as np

from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.physical_codes import LAND_CELL_CODE
from worldatlas.map_build.core.rle import open_grid, write_row_index
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.execution.processes import run_processes
from worldatlas.map_build.execution.runtime import RunLock, task_scratch
from worldatlas.map_build.execution.timing import TaskTiming, Timing
from worldatlas.map_build.inputs.configuration import LandLayer
from worldatlas.map_build.physical.land_tiles import TILE_SIDE, partition, render_tiles
from worldatlas.map_build.physical.land_topology import Borders, TileGraph, Window
from worldatlas.shared.files import FilePin


def _tile_runs(
    tile: Window, labels: np.ndarray, groups: np.ndarray, offset: int
) -> np.ndarray:
    """Compress local IDs and map nonzero values to global connected sets.

    Returns:
        Rows of (global row, first column, exclusive end column, group).
    """
    changes = np.empty_like(labels, dtype=bool)
    changes[:, 0] = True
    changes[:, 1:] = labels[:, 1:] != labels[:, :-1]
    y, x = np.nonzero(changes)
    stop = np.where(np.diff(y, append=-1) != 0, labels.shape[1], np.roll(x, -1))
    code = labels[y, x]
    keep = code != 0
    return np.column_stack(
        (
            tile.top + y[keep],
            tile.left + x[keep],
            tile.left + stop[keep],
            groups[offset + code[keep]],
        )
    ).astype(np.uint32)


def _strips(
    grid: Grid, scratch: Path, name: str, keys: list[int]
) -> Iterator[np.ndarray]:
    """Join across tile boundaries before discarding unsampled polygons.

    Yields:
        A strip's runs in row-major order, with no breaks at tile borders.
    """
    world = Window(*grid.bounds)
    tiles = list(world.tiles(TILE_SIDE))
    graph = TileGraph(world, wrap=True)
    for k in keys:
        check_cancelled()
        with np.load(scratch / f'{name}-{k}.npz') as saved:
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
            with np.load(scratch / f'{name}-{k}.npz') as saved:
                arrays.append(
                    _tile_runs(
                        tiles[k], saved['labels'], groups, graph.offsets[tiles[k]]
                    )
                )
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


def write_components(
    grid: Grid, scratch: Path, keys: list[int], destination: Path
) -> None:
    """Write both sets of sorted component streams from completed tile results.

    Args:
        grid: Full grid.
        scratch: Directory of local component arrays.
        keys: Sorted tile indices in row order.
        destination: New directory under the physical run.
    """
    destination.mkdir()
    for name in ('land', 'coast'):
        directory = destination / name
        directory.mkdir()
        offsets = np.zeros(grid.height + 1, dtype='<u4')
        with (directory / 'runs.u32le').open('wb') as stream:
            for runs in _strips(grid, scratch, name, keys):
                np.add.at(offsets, runs[:, 0] + 1, 1)
                runs[:, 1:].astype('<u4', copy=False).tofile(stream)
        write_row_index(directory, grid.height, 0, offsets.cumsum())


def _render(grid: Grid, scratch: Path, keys: list[int], timing: TaskTiming) -> None:
    """Give one worker a disjoint set of tiles and a single journal interval."""
    with timing.measure('physical', f'land-tiles/{keys[0]}'):
        render_tiles(grid, scratch, keys)


def build(
    grid: Grid,
    destination: Path,
    layers: list[LandLayer[FilePin]],
    water: list[Path],
    batch_size: int,
    workers: int,
    timing: Timing,
    lock: RunLock,
) -> None:
    """Build one reusable polygon identity for every land sample.

    Args:
        grid: Native physical grid.
        destination: New directory for component grids.
        layers: Verified coastline selections.
        water: Verified inland water shard paths.
        batch_size: Features to partition together.
        workers: Maximum simultaneous overlay processes.
        timing: Physical build journal.
        lock: Held build lock.
    """
    with task_scratch(destination) as scratch:
        partition(grid, scratch / '0', layers, batch_size)
        for index, path in enumerate(water, 1):
            partition(grid, scratch / str(index), path, batch_size)
        keys = [int(p.name) for p in (scratch / '0').iterdir()]
        # Distribute the most expensive overlays first, using raw size as a
        # work estimate. Assemble only in canonical row order afterwards.
        if workers > 1 and len(keys) > 1:
            keys.sort(
                key=lambda k: -sum(p.stat().st_size for p in scratch.glob(f'*/{k}'))
            )
            run_processes(
                [
                    partial(_render, grid, scratch, keys[i::workers])
                    for i in range(min(workers, len(keys)))
                ],
                workers,
                timing,
                run_lock=lock,
            )
        else:
            render_tiles(grid, scratch, keys)
        write_components(grid, scratch, sorted(keys), destination)


def verify_coverage(grid: Grid, directory: Path, physical: Path) -> None:
    """Reject any disagreement between polygon sampling and the physical mask.

    Args:
        grid: Sampling grid.
        directory: Completed component streams.
        physical: Physical land and water rows.

    Raises:
        ValueError: Some land has no ID or a water cell has a land ID.
    """
    with (
        ComponentGrid(directory / 'land', grid) as land,
        open_grid(physical, grid) as cells,
    ):
        for y in range(grid.height):
            check_cancelled()
            runs = land.row(y)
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
