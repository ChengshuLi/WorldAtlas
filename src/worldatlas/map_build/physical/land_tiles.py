"""Index original coastline and water records once for every division."""

import gzip
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from functools import partial
from io import BufferedReader
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from threading import Lock, local
from typing import NamedTuple
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import shapely as shp
from osgeo import ogr

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.rle import dense_run_ends
from worldatlas.map_build.core.tiles import group_tile_indices
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.execution.processes import run_processes
from worldatlas.map_build.execution.runtime import RunFilePins, RunLock
from worldatlas.map_build.execution.timing import TaskTiming, Timing
from worldatlas.map_build.inputs.configuration import (
    LandLayer,
    LandSettings,
    PhysicalConfiguration,
)
from worldatlas.map_build.physical.land_topology import Borders, LandTile, WindowIndex
from worldatlas.map_build.physical.sources import (
    coastline_batches,
    open_coastline_layer,
    open_mask,
    open_physical_cache,
    verify_coastline_files,
)
from worldatlas.map_build.physical.water import classify_water_subtypes
from worldatlas.shared.files import FilePin, read_json

TILE_SIDE = 1024
DRY_LAND_ARCHIVE = 'dry-land.zip'
LANDMASS_ARCHIVE = 'landmass.zip'
SOURCE_INDEX = 'source-index.npz'


def _source_groups(changes: np.ndarray) -> Iterator[tuple[int, int, np.ndarray]]:
    """Decode the tile index in file and row-group order.

    Yields:
        File, layer or row group, and the original feature or row IDs.
    """
    if not changes.shape[1]:
        return
    # A nonzero delta in either of the first two fields starts a new group.
    cuts = np.flatnonzero(changes[:2, 1:].any(axis=0)) + 1
    for files, groups, ids in np.split(changes.cumsum(axis=1), cuts, axis=1):
        yield int(files[0]), int(groups[0]), ids


class LandSources(NamedTuple):
    """Pinned layers and shards in the order used by the shared tile index."""

    source_index: Path
    coastline: list[LandLayer[FilePin]]
    water: Callable[[int], Path] | None

    @classmethod
    def from_build(
        cls, physical: Path, pins: RunFilePins, resources: ExitStack
    ) -> "LandSources":
        """Resolve the shared polygon index and the raw files it addresses.

        Returns:
            Verified coastline layers and a lazy reader for inland water shards.
        """
        report = read_json(physical / "report.json")
        pins.verify([report["land_config"], report["configuration"]])
        settings: LandSettings[FilePin] = read_json(report["land_config"]["path"])
        request: PhysicalConfiguration = read_json(report["configuration"]["path"])
        cache = resources.enter_context(
            open_physical_cache(Path(request["source_directory"]), pins, timing=None)
        )
        for i, layer in enumerate(settings["land"]):
            # Restore missing files from the original ordered pins before
            # verifying the complete layer, including its companion files.
            for j, file in enumerate(layer["files"]):
                if not Path(file["path"]).exists():
                    cache.acquire(request["land_config"]["land"][i]["files"][j])
            verify_coastline_files(layer, pins)
        source_index = physical / 'components' / SOURCE_INDEX
        # Several tiles may need the same shard. Acquire and verify it once,
        # then let each reader open its own Parquet handle outside the lock.
        cache_lock = Lock()

        def water_file(shard: int) -> Path:
            """Resolve only shards used by a clipped tile.

            Returns:
                The local file after the cache verifies it on first use.
            """
            with cache_lock:
                return cache.acquire(request['inland_water']['files'][shard])

        return cls(source_index, settings['land'], water_file)

    @contextmanager
    def open_tiles(self) -> Iterator["_TileReader"]:
        """Keep input files open until all tile jobs in this group have finished.

        Yields:
            A reader with independent file handles for each calling thread.
        """
        with ExitStack() as resources:
            yield _TileReader(self, resources, Lock())


class _TileReader(local):
    """Reuse source files across tiles without sharing a GDAL cursor across threads."""

    def __init__(self, sources: LandSources, resources: ExitStack, lock: Lock) -> None:
        """Register one set of handles for each thread that uses this reader."""
        self.sources = sources
        self.layers: dict[int, ogr.Layer] = {}
        self.shards: dict[int, BufferedReader] = {}
        # The caller closes all sets after joining the workers. Only registration
        # touches the shared stack. Each thread opens its own files independently.
        with lock:
            self.files = resources.enter_context(ExitStack())

    def coastline_polygons(self, rows: np.ndarray) -> np.ndarray:
        """Read coastal land before deciding whether inland water is needed.

        Args:
            rows: Tile index deltas for file, layer or row group, and feature ID.
                File zero denotes coastline and precedes all water records.

        Returns:
            Coastal polygons in source order.
        """
        water_files = np.flatnonzero(rows[0])
        if water_files.size:
            rows = rows[:, : water_files[0]]
        polygons: list[bytes] = []
        for _, group, ids in _source_groups(rows):
            if group not in self.layers:
                dataset, layer = open_coastline_layer(self.sources.coastline[group])
                self.files.enter_context(dataset)
                self.layers[group] = layer
            features = map(self.layers[group].GetFeature, ids.tolist())
            polygons.extend(bytes(f.GetGeometryRef().ExportToWkb()) for f in features)
        return shp.from_wkb(polygons)

    def water_index(self, rows: np.ndarray) -> shp.STRtree | None:
        """Read only the inland-water polygons addressed by a tile index.

        Returns:
            Water index, or None for a landmass request or a tile without water.
        """
        if self.sources.water is None:
            return None
        water: list[np.ndarray] = []
        for file, records in groupby(_source_groups(rows), key=itemgetter(0)):
            if file == 0:
                continue
            if file not in self.shards:
                path = self.sources.water(file - 1)
                self.shards[file] = self.files.enter_context(path.open('rb'))
            # Retain the open file, but release the decoded Parquet metadata
            # after reading this tile. Each worker may visit many shards.
            with pq.ParquetFile(self.shards[file]) as shard:
                for _, group, ids in records:
                    selected = (
                        shard.read_row_group(
                            group, columns=['geometry'], use_threads=False
                        )
                        .column(0)
                        .take(pa.array(ids))
                    )
                    water.append(shp.from_wkb(selected.to_numpy(zero_copy_only=False)))
        return shp.STRtree(np.concatenate(water)) if water else None


def _records(
    source: list[LandLayer[FilePin]] | Path, batch_size: int
) -> Iterator[tuple[int, np.ndarray, np.ndarray]]:
    """Read the same selections as the physical rasterizers.

    Yields:
        Layer or row group, original row identifiers and geometry.
    """
    if not isinstance(source, Path):
        for group, spec in enumerate(source):
            dataset, layer = open_coastline_layer(spec)
            with dataset:
                for ids, _, shapes in coastline_batches(layer, batch_size):
                    yield group, ids, shapes
        return
    with pq.ParquetFile(source) as parquet:
        for group in range(parquet.num_row_groups):
            offset = 0
            for batch in parquet.iter_batches(
                row_groups=[group],
                batch_size=batch_size,
                columns=['geometry', 'subtype'],
                use_threads=False,
            ):
                selected, _, _ = classify_water_subtypes(batch.column('subtype'))
                geometry = batch.column('geometry').filter(pa.array(selected))
                yield (
                    group,
                    offset + np.flatnonzero(selected),
                    shp.from_wkb(geometry.to_numpy(zero_copy_only=False)),
                )
                offset += batch.num_rows


def _index_source(
    grid: Grid,
    scratch: Path,
    file: int,
    source: list[LandLayer[FilePin]] | Path,
    batch_size: int,
    timing: TaskTiming,
) -> dict[int, int]:
    """Record the rows touching each tile in one independent source.

    Returns:
        Address count per tile.
    """
    directory = scratch / str(file)
    directory.mkdir()
    with timing.measure('physical', f'index-source/{file}'):
        tiles = list(grid.bounds.tiles(TILE_SIDE))
        index = shp.STRtree([tile.polygon(grid) for tile in tiles])
        counts: dict[int, int] = {}
        for group, ids, shapes in _records(source, batch_size):
            check_cancelled()
            rows, keys = index.query(shapes)
            # Point features must not puncture land.
            polygons = shp.get_dimensions(shapes)[rows] == 2
            rows, keys = rows[polygons], keys[polygons]
            for key, indices in group_tile_indices(keys):
                counts[key] = counts.get(key, 0) + len(indices)
                values = np.empty((len(indices), 3), dtype='<i8')
                values[:, :2] = (file, group)
                values[:, 2] = ids[rows[indices]]
                with gzip.open(directory / str(key), 'ab', compresslevel=1) as stream:
                    stream.write(values)

    return counts


def index_tile_sources(
    grid: Grid,
    scratch: Path,
    source_index: Path,
    layers: list[LandLayer[FilePin]],
    water: list[Path],
    batch_size: int,
    timing: Timing,
    workers: int,
    lock: RunLock,
) -> list[int]:
    """Combine source addresses in stable order without copying geometry.

    Returns:
        Tiles intersecting landmasses, largest feature counts first.
    """
    jobs = [
        partial(_index_source, grid, scratch, i, source, batch_size)
        for i, source in enumerate([layers, *water])
    ]
    if workers > 1 and len(jobs) > 1:
        per_file = run_processes(jobs, workers, timing, run_lock=lock)
    else:
        per_file = [job(timing) for job in jobs]
    counts = {key: sum(part.get(key, 0) for part in per_file) for key in per_file[0]}
    # Stream one array at a time. Consecutive source rows usually differ by
    # one, so storing the differences compresses well even on dense tiles.
    with ZipFile(source_index, 'w') as archive:
        for key in sorted(counts):
            check_cancelled()
            records = np.empty((counts[key], 3), dtype='<i8')
            offset = 0
            for file, part in enumerate(per_file):
                if key in part:
                    end = offset + part[key]
                    path = scratch / str(file) / str(key)
                    with gzip.open(path, 'rb') as data:
                        data.readinto(records[offset:end])
                    path.unlink()
                    offset = end
            records[1:] = np.diff(records, axis=0)
            member = ZipInfo(f'{key}.npy')
            member.compress_type = ZIP_DEFLATED
            with archive.open(member, 'w') as stream:
                np.save(stream, records.T.copy(), allow_pickle=False)
    return sorted(counts, key=lambda k: -counts[k])


class LandMasks(NamedTuple):
    """Verified dry-land and landmass masks for assigning local IDs."""

    dry_land: FilePin
    landmass: FilePin


def render_tiles(
    grid: Grid,
    directory: Path,
    sources: LandSources,
    keys: list[int],
    masks: LandMasks,
    timing: TaskTiming,
) -> int:
    """Save the connectivity and edge intervals of each assigned tile.

    Returns:
        Number of landmass cells covered before removing inland water.

    Raises:
        ValueError: A tile differs from the corresponding physical mask.
    """
    landmass_cells = 0
    tiles = list(grid.bounds.tiles(TILE_SIDE))
    files = RunFilePins()
    with (
        timing.measure('physical', f'land-tiles/{keys[0]}'),
        sources.open_tiles() as reader,
        np.load(sources.source_index) as index,
        open_mask(masks.dry_land, grid, files) as dry_land,
        open_mask(masks.landmass, grid, files) as landmass,
    ):
        for key in keys:
            check_cancelled()
            rows = index[str(key)]
            polygons = reader.coastline_polygons(rows)
            water = reader.water_index(rows)
            tile = LandTile(grid, tiles[key], shp.STRtree(polygons))
            x, r, y, b = tiles[key]
            for archive, holes, raster in [
                (DRY_LAND_ARCHIVE, water, dry_land),
                (LANDMASS_ARCHIVE, None, landmass),
            ]:
                mask = raster.ReadAsArray(x, y, r - x, b - y)
                # Each GDAL block belongs to just one tile.
                raster.FlushCache()
                record = WindowIndex(tiles[key]) if raster is dry_land else None
                labels, count, borders = tile.components(
                    holes, mask=mask, record=record
                )
                if not np.array_equal(labels != 0, mask):
                    raise ValueError(
                        f"{archive} differs from the physical mask in tile {key}"
                    )
                if raster is landmass:
                    landmass_cells += int(np.count_nonzero(mask))
                save_tile(
                    directory / f'{Path(archive).stem}-{key}.npz',
                    labels,
                    count,
                    borders,
                    record,
                )
    return landmass_cells


def _tile_run_spans(labels: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Find horizontal runs of equal, nonzero polygon IDs.

    Returns:
        Row, start column and exclusive end column for each run.
    """
    y, stop = dense_run_ends(labels)
    x = np.roll(stop, 1)
    x[x == labels.shape[1]] = 0
    keep = labels[y, stop - 1] != 0
    return y[keep], x[keep], stop[keep]


def save_tile(
    path: Path,
    labels: np.ndarray,
    count: int,
    borders: Borders,
    record: WindowIndex | None = None,
) -> None:
    """Save tile components and optional dry window components on the same runs.

    Args:
        path: Destination for the compressed tile.
        labels: Component IDs after joining windows, with zero outside land.
        count: Number of tile components, including those with no map cell centre.
        borders: Land intervals on the four sides of the tile.
        record: Dry components before joining windows, if saved for division.
    """
    # A parent can remove a connection between windows. Keep runs separate
    # across window boundaries even when they share a tile component ID.
    rows, starts, ends = _tile_run_spans(labels if record is None else record.labels)
    runs = np.array((rows, starts, ends, labels[rows, starts]), dtype='<u4')
    extra = {}
    if record is not None:
        extra = dict(
            window_ids=record.labels[rows, starts].astype('<u4'),
            window_counts=record.counts,
            window_edges=np.asarray(record.edges, dtype=np.float64).reshape(-1, 5),
        )
    np.savez_compressed(
        path,
        runs=runs,
        **extra,
        count=count,
        allow_pickle=False,
        **{
            name: np.asarray(edge, dtype=np.float64).reshape(-1, 3)
            for name, edge in zip(Borders._fields, borders, strict=True)
        },
    )
