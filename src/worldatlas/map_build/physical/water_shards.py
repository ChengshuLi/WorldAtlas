"""Fetch and rasterize one checkpointed inland-water shard."""

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.execution.runtime import Checkpoints
from worldatlas.map_build.execution.timing import TaskTiming
from worldatlas.map_build.inputs.configuration import WaterSettings
from worldatlas.map_build.physical import water
from worldatlas.map_build.physical.sources import ShardMask
from worldatlas.shared.files import FilePin
from worldatlas.source_assets.cache import SourceCache
from worldatlas.source_assets.pins import R2ObjectPin


@dataclass(frozen=True, slots=True)
class WaterShardJob:
    """Hold the pinned sources, settings, and destination for one mask."""

    index: int
    source: R2ObjectPin
    directory: Path
    grid: Grid
    request: FilePin
    water_config: FilePin
    settings: WaterSettings
    minimum_free_bytes: int


class WaterShardResult(NamedTuple):
    """Report the verified mask, rasterizer identity, and cache miss."""

    mask: ShardMask
    rasterizer: tuple[str, ...]
    downloaded: bool


def acquire_water_shard(cache: SourceCache, source: R2ObjectPin) -> tuple[Path, bool]:
    """Return the verified shard path and whether this call downloaded it.

    Args:
        cache: Local source cache for this process.
        source: Pinned inland-water file.

    Returns:
        Local path and whether the cache fetched the file from R2.
    """
    before = len(cache.downloads)
    path = cache.acquire(source)
    return path, len(cache.downloads) > before


def rasterize_water_shard(
    job: WaterShardJob,
    *,
    checkpoints: Checkpoints,
    timing: TaskTiming,
    cache: SourceCache,
) -> WaterShardResult:
    """Fetch and rasterize a shard or verify its completed mask on resume.

    Args:
        job: Shard to rasterize and its pinned inputs.
        checkpoints: Store for this run's shard checkpoints.
        timing: Recorder for the shared build journal.
        cache: R2 source cache for the process running the shard.

    Returns:
        Verified shard result, including whether this call downloaded its source.
    """
    check_cancelled()
    name = f'shard-{job.index:05d}'
    downloaded = False

    def rasterize() -> tuple[ShardMask, tuple[str, ...]]:
        """Verify the downloaded source and write its mask.

        Returns:
            File pins for the completed mask and its rasterizer identity.
        """
        nonlocal downloaded
        source_path, downloaded = acquire_water_shard(cache, job.source)
        check_cancelled()
        with timing.measure('physical', f'rasterize-{name}'):
            return water.run(
                source_path,
                job.source['sha256'],
                job.directory,
                job.water_config['sha256'],
                job.grid,
                settings=job.settings,
                minimum_free_bytes=job.minimum_free_bytes,
                files=checkpoints.files,
            )

    mask, rasterizer = checkpoints.run_function(
        f'physical-{name}',
        'physical',
        rasterize,
        timing=timing,
        inputs=[job.request, job.water_config],
        outputs=[job.directory],
        timing_kind='wall',
    )
    return WaterShardResult(mask, tuple(rasterizer), downloaded)


def rasterize_water_shard_in_process(
    job: WaterShardJob,
    cache_directory: Path,
    pending_download_directory: Path,
    checkpoint_root: Path,
    attempt_id: str,
    timing: TaskTiming,
) -> WaterShardResult:
    """Open process-local resources and run one shard job.

    Args:
        job: Shard to rasterize and its pinned inputs.
        cache_directory: Shared directory for verified source files.
        pending_download_directory: Build-owned directory for in-progress downloads.
        checkpoint_root: Active run's checkpoint directory.
        attempt_id: Identifier of the active build attempt.
        timing: Connection to the coordinator's timing journal.

    Returns:
        Verified shard result from this build attempt or a saved checkpoint.
    """
    checkpoints = Checkpoints(checkpoint_root, attempt_id)
    with closing(
        SourceCache(
            cache_directory,
            checksum=checkpoints.files.source_digest,
            check_cancelled=check_cancelled,
            pending_download_directory=pending_download_directory,
            measure_download=lambda key: timing.measure(
                'physical', f'download/{key}', timing_kind='download'
            ),
        )
    ) as cache:
        return rasterize_water_shard(
            job,
            checkpoints=checkpoints,
            timing=timing,
            cache=cache,
        )
