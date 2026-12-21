"""Partition pinned land and water by location for vector overlay.

Each input writes independent Arrow batches. Preserve complete WKB until
overlay so a polygon spanning several tiles is clipped from the same source
in every tile. The partition files live only during the physical build.
"""

from collections.abc import Iterable, Iterator
from itertools import batched, pairwise
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.ipc as ipc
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
_SCHEMA = pa.schema([('geometry', pa.binary())])


def _coastline(layers: list[LandLayer[FilePin]], batch_size: int) -> Iterator[pa.Array]:
    """Read the same filtered layers as the coastline rasterizer.

    Yields:
        Batches of original land polygons in WKB.
    """
    for spec in layers:
        dataset, layer = open_coastline_layer(spec)
        for batch in batched(layer, batch_size):
            yield pa.array(
                [bytes(f.GetGeometryRef().ExportToWkb()) for f in batch],
                type=pa.binary(),
            )


def _water(path: Path, batch_size: int) -> Iterator[pa.Array]:
    """Repeat the subtype selection on a validated physical water shard.

    Yields:
        Selected WKB batches in source order.
    """
    with pq.ParquetFile(path) as source:
        for batch in source.iter_batches(
            batch_size=batch_size, columns=['geometry', 'subtype'], use_threads=False
        ):
            selected, _, _ = classify_water_subtypes(batch.column('subtype'))
            yield batch.column('geometry').filter(pa.array(selected)).cast(pa.binary())


def partition(
    grid: Grid,
    directory: Path,
    source: Path | list[LandLayer[FilePin]],
    batch_size: int,
) -> None:
    """Write polygons to every intersected tile's temporary batch stream.

    Args:
        grid: Sample coordinates for the build.
        directory: New directory for this input.
        source: One inland water file or the coastline layers.
        batch_size: Number of source features per read.
    """
    directory.mkdir()
    tiles = list(Window(*grid.bounds).tiles(TILE_SIDE))
    index = shp.STRtree([tile.polygon(grid) for tile in tiles])
    batches = (
        _water(source, batch_size)
        if isinstance(source, Path)
        else _coastline(source, batch_size)
    )
    for data in batches:
        check_cancelled()
        shapes = shp.from_wkb(data.to_numpy(zero_copy_only=False))
        rows, keys = index.query(shapes)
        # The rasterizer ignores points. They must not puncture land either.
        polygons = shp.get_dimensions(shapes)[rows] == 2
        rows, keys = rows[polygons], keys[polygons]
        order = keys.argsort(kind='stable')
        cuts = np.flatnonzero(np.diff(keys[order])) + 1
        for start, end in pairwise([0, *cuts, len(order)]):
            if start == end:
                continue
            key = keys[order[start]]
            chunk = data.take(pa.array(rows[order[start:end]]))
            batch = pa.record_batch([chunk], schema=_SCHEMA)
            with (directory / str(key)).open('ab') as stream:
                stream.write(batch.serialize())


def read_polygons(files: Iterable[Path]) -> shp.STRtree:
    """Read all original polygons that touch one tile.

    Returns:
        A spatial index for clipping to smaller overlay windows.
    """
    batches = [np.empty(0, dtype=object)]
    for path in files:
        with pa.memory_map(str(path), 'r') as stream:
            while stream.tell() < stream.size():
                batch = ipc.read_record_batch(stream, _SCHEMA)
                batches.append(
                    shp.from_wkb(batch.column(0).to_numpy(zero_copy_only=False))
                )
    return shp.STRtree(np.concatenate(batches))


def render_tiles(grid: Grid, directory: Path, keys: list[int]) -> None:
    """Save the local connectivity and edge intervals of each assigned tile.

    Args:
        grid: Physical sample grid.
        directory: Coastline in partition zero, followed by the water shards.
        keys: Nonempty tiles assigned to this process.
    """
    tiles = list(Window(*grid.bounds).tiles(TILE_SIDE))
    for key in keys:
        check_cancelled()
        coast = read_polygons([directory / '0' / str(key)])
        files = sorted(directory.glob(f'*/{key}'))
        water = read_polygons(files[1:])
        for name, holes in [('land', water), ('coast', shp.STRtree([]))]:
            labels, count, borders = land_tile(grid, tiles[key], coast, holes)
            np.savez_compressed(
                directory / f'{name}-{key}.npz',
                labels=labels,
                count=count,
                allow_pickle=False,
                **{
                    name: np.asarray(edge, dtype=np.float64).reshape(-1, 3)
                    for name, edge in zip(Borders._fields, borders, strict=True)
                },
            )
