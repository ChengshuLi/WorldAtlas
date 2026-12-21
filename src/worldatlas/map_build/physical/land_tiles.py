"""Index original coastline and water records once for every division."""

import gzip
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from itertools import batched, pairwise
from pathlib import Path
from typing import NamedTuple
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import shapely as shp

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.inputs.configuration import LandLayer
from worldatlas.map_build.physical.land_topology import Borders, Window, land_tile
from worldatlas.map_build.physical.sources import open_coastline_layer
from worldatlas.map_build.physical.water import classify_water_subtypes
from worldatlas.shared.files import FilePin

TILE_SIDE = 1024
INDEX = 'tiles.npz'


class LandSources(NamedTuple):
    """Pinned layers and shards in the order used by the shared tile index."""

    index_path: Path
    coast: list[LandLayer[FilePin]]
    water: Callable[[int], Path] | None

    def polygons(self, rows: np.ndarray) -> tuple[np.ndarray, shp.STRtree]:
        """Load a tile from the original sources, skipping water for landmasses.

        Args:
            rows: Changes in (file, layer or row group, feature ID or row)
                between successive records. File zero denotes coastline.

        Returns:
            Coastal polygons and a spatial index of water polygons.
        """
        coast = [np.empty(0, dtype=object)]
        water = [np.empty(0, dtype=object)]
        addresses = rows.T.cumsum(axis=0)
        boundaries = np.flatnonzero(np.diff(addresses[:, :2], axis=0).any(axis=1)) + 1
        # Multiple row groups can come from one shard. Read its metadata
        # once, then release all file handles at the end of this tile.
        shards: dict[int, pq.ParquetFile] = {}
        with ExitStack() as opened:
            for start, end in pairwise([0, *boundaries, len(addresses)]):
                if start == end:
                    break
                file, group = map(int, addresses[start, :2])
                ids = addresses[start:end, 2]
                if file == 0:
                    dataset, layer = open_coastline_layer(self.coast[group])
                    coast.append(
                        shp.from_wkb(
                            [
                                bytes(f.GetGeometryRef().ExportToWkb())
                                for f in map(layer.GetFeature, ids.tolist())
                            ]
                        )
                    )
                elif self.water is not None:
                    if file not in shards:
                        shards[file] = opened.enter_context(
                            pq.ParquetFile(self.water(file - 1))
                        )
                    geometry = (
                        shards[file]
                        .read_row_group(group, columns=['geometry'], use_threads=False)
                        .column(0)
                    )
                    water.append(
                        shp.from_wkb(
                            geometry.take(pa.array(ids)).to_numpy(zero_copy_only=False)
                        )
                    )
        return np.concatenate(coast), shp.STRtree(np.concatenate(water))


def _records(
    layers: list[LandLayer[FilePin]], water: list[Path], batch_size: int
) -> Iterator[tuple[int, int, np.ndarray, np.ndarray]]:
    """Read the same selections as the physical rasterizers.

    Yields:
        File, layer or row group, original row identifiers and geometry.
    """
    for group, spec in enumerate(layers):
        dataset, layer = open_coastline_layer(spec)
        for batch in batched(layer, batch_size):
            ids = np.array([f.GetFID() for f in batch])
            yield (
                0,
                group,
                ids,
                shp.from_wkb([bytes(f.GetGeometryRef().ExportToWkb()) for f in batch]),
            )
    for file, path in enumerate(water, 1):
        with pq.ParquetFile(path) as source:
            for group in range(source.num_row_groups):
                offset = 0
                for batch in source.iter_batches(
                    row_groups=[group],
                    batch_size=batch_size,
                    columns=['geometry', 'subtype'],
                    use_threads=False,
                ):
                    selected, _, _ = classify_water_subtypes(batch.column('subtype'))
                    geometry = batch.column('geometry').filter(pa.array(selected))
                    yield (
                        file,
                        group,
                        offset + np.flatnonzero(selected),
                        shp.from_wkb(geometry.to_numpy(zero_copy_only=False)),
                    )
                    offset += batch.num_rows


def index_tiles(
    grid: Grid,
    scratch: Path,
    index_path: Path,
    layers: list[LandLayer[FilePin]],
    water: list[Path],
    batch_size: int,
) -> list[int]:
    """Save per-tile addresses without duplicating source geometry.

    Returns:
        Tiles intersecting coastal land, largest feature counts first.
    """
    tiles = list(Window(*grid.bounds).tiles(TILE_SIDE))
    index = shp.STRtree([tile.polygon(grid) for tile in tiles])
    counts: dict[int, int] = {}
    for file, group, ids, shapes in _records(layers, water, batch_size):
        check_cancelled()
        rows, keys = index.query(shapes)
        # Point features must not puncture land.
        polygons = shp.get_dimensions(shapes)[rows] == 2
        rows, keys = rows[polygons], keys[polygons]
        order = keys.argsort(kind='stable')
        cuts = np.flatnonzero(np.diff(keys[order])) + 1
        for start, end in pairwise([0, *cuts, len(order)]):
            if start == end:
                continue
            key = int(keys[order[start]])
            if not file:
                counts.setdefault(key, 0)
            if key not in counts:
                continue
            counts[key] += int(end - start)
            values = np.empty((end - start, 3), dtype='<i8')
            values[:, :2] = (file, group)
            values[:, 2] = ids[rows[order[start:end]]]
            with gzip.open(scratch / str(key), 'ab', compresslevel=1) as stream:
                stream.write(values)

    # Stream one array at a time. Consecutive source rows usually differ by
    # one, so storing the differences compresses well even on dense tiles.
    with ZipFile(index_path, 'w') as archive:
        for key in sorted(counts):
            check_cancelled()
            path = scratch / str(key)
            records = np.empty((counts[key], 3), dtype='<i8')
            with gzip.open(path, 'rb') as data:
                data.readinto(records)
            path.unlink()
            records[1:] = np.diff(records, axis=0)
            member = ZipInfo(f'{key}.npy')
            member.compress_type = ZIP_DEFLATED
            with archive.open(member, 'w') as stream:
                np.save(stream, records.T.copy(), allow_pickle=False)
    return sorted(counts, key=lambda k: -counts[k])


def render_tiles(
    grid: Grid, directory: Path, sources: LandSources, keys: list[int]
) -> None:
    """Save the connectivity and edge intervals of each assigned tile."""
    tiles = list(Window(*grid.bounds).tiles(TILE_SIDE))
    with np.load(sources.index_path) as index:
        for key in keys:
            check_cancelled()
            polygons, water = sources.polygons(index[str(key)])
            coast = shp.STRtree(polygons)
            for name, holes in [('land', water), ('coast', shp.STRtree([]))]:
                labels, count, borders = land_tile(grid, tiles[key], coast, holes)
                save_tile(directory / f'{name}-{key}.npz', labels, count, borders)


def _tile_runs(labels: np.ndarray) -> np.ndarray:
    """Compress local labels before storage so reuse never expands a dense tile.

    Returns:
        Four arrays of row, start, exclusive end and nonzero local ID.
    """
    changes = np.empty_like(labels, dtype=bool)
    changes[:, 0] = True
    changes[:, 1:] = labels[:, 1:] != labels[:, :-1]
    y, x = np.nonzero(changes)
    stop = np.where(np.diff(y, append=-1) != 0, labels.shape[1], np.roll(x, -1))
    code = labels[y, x]
    keep = code != 0
    return np.stack((y[keep], x[keep], stop[keep], code[keep])).astype('<u4')


def save_tile(path: Path, labels: np.ndarray, count: int, borders: Borders) -> None:
    """Save the centres and all edge intervals, including unsampled pieces."""
    np.savez_compressed(
        path,
        runs=_tile_runs(labels),
        count=count,
        allow_pickle=False,
        **{
            name: np.asarray(edge, dtype=np.float64).reshape(-1, 3)
            for name, edge in zip(Borders._fields, borders, strict=True)
        },
    )
