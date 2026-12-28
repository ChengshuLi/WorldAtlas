#!/usr/bin/env python3
"""Wire pinned raw land and water sources into a candidate physical grid."""

import argparse
import json
import shutil
from collections.abc import Callable, Sequence
from contextlib import closing, suppress
from functools import partial
from pathlib import Path
from typing import TypedDict, cast

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.execution import control
from worldatlas.map_build.execution.processes import run_processes
from worldatlas.map_build.execution.runtime import (
    Checkpoints,
    RunLock,
    open_run_attempt,
    prepare_run_directory,
    save_attempt_code_snapshot,
    save_or_verify_settings,
)
from worldatlas.map_build.execution.timing import StageTiming, Timing
from worldatlas.map_build.inputs.configuration import (
    PHYSICAL_CONFIGURATION,
    GridSettings,
    LandLayer,
    LandSettings,
    PhysicalConfiguration,
    land_dataset_index,
)
from worldatlas.map_build.physical import components, composition, land
from worldatlas.map_build.physical import union as water_union
from worldatlas.map_build.physical.land_tiles import (
    DRY_LAND_ARCHIVE,
    LANDMASS_ARCHIVE,
    SOURCE_INDEX,
    LandMasks,
)
from worldatlas.map_build.physical.sources import ShardMask
from worldatlas.map_build.physical.water_shards import (
    WaterShardJob,
    acquire_water_shard,
    rasterize_water_shard,
    rasterize_water_shard_in_process,
)
from worldatlas.shared.files import (
    FilePin,
    JSONValue,
    pin_file_bytes,
    read_json,
    write_json,
)
from worldatlas.source_assets.cache import SourceCache
from worldatlas.source_assets.pins import R2ObjectPin, RemoteFile

COMPONENT_FILES = (DRY_LAND_ARCHIVE, LANDMASS_ARCHIVE, SOURCE_INDEX)


class PhysicalReport(TypedDict):
    """Describe the inputs, substage reports, and finished physical grid files."""

    status: str
    directory: str
    configuration: FilePin
    grid: GridSettings
    land_config: FilePin
    inland_water: FilePin
    water_batch_size: int
    union_rows_per_block: int
    physical_rows_per_block: int
    shard_count: int
    max_parallel_shards: int
    stage_reports: dict[str, FilePin]
    physical_output_sha256: dict[str, str]
    component_files: list[FilePin]
    downloaded_shard_count: int


class TimedPhysicalReport(PhysicalReport, StageTiming):
    """Include the physical stage's elapsed time in its standalone CLI result."""


def plan_land_inputs(
    settings: LandSettings[RemoteFile], cache: SourceCache
) -> tuple[LandSettings[FilePin], list[RemoteFile]]:
    """Prepare local coastline paths without acquiring any R2 files.

    Args:
        settings: Land rasterization settings with R2 file pins.
        cache: Shared cache used to derive each R2 destination.

    Returns:
        Land settings with absolute cache paths and the corresponding R2 requests.
    """
    requests: list[RemoteFile] = []
    layers: list[LandLayer[FilePin]] = []
    for layer in settings["land"]:
        dataset_index = land_dataset_index(layer)
        requests.extend(layer['files'])
        files = [
            FilePin(path=str(cache.path(source)), sha256=source['sha256'])
            for source in layer['files']
        ]
        layers.append(
            {**layer, "dataset": files[dataset_index]["path"], "files": files}
        )
    return {**settings, "land": layers}, requests


def run(
    config_path: Path | str, output: Path | str, *, resume: bool = False
) -> TimedPhysicalReport:
    """Read the standalone physical configuration and build its grid.

    Args:
        config_path: JSON configuration with the grid, settings and file pins.
        output: Physical build directory.
        resume: Whether to continue a run already started.

    Returns:
        Physical build report with completed outputs and timings.
    """
    output = Path(output).resolve()
    path = Path(config_path).resolve()
    if path.is_relative_to(output):
        raise ValueError('physical output must not contain its configuration')
    # The config supplies the cache location needed to check the output path.
    data = path.read_bytes()
    settings = PHYSICAL_CONFIGURATION.validate_json(data, strict=True)
    prepare_run_directory(
        output, input_cache=Path(settings['source_directory']), resume=resume
    )
    with closing(RunLock(output / 'run.lock')) as run_lock:
        request = pin_file_bytes(path, data)
        saved_request_path = output / 'run-request.json'
        # A rejected request should leave the existing attempt history intact.
        if resume and (
            not saved_request_path.is_file() or read_json(saved_request_path) != request
        ):
            raise ValueError('saved stage request changed or is missing')
        with open_run_attempt(output, resume=resume, run_lock=run_lock) as attempt:
            timing = attempt.timing
            with timing.stage('setup'):
                grid = Grid(**settings['grid'])
                if not resume:
                    write_json(saved_request_path, request)
                save_attempt_code_snapshot(attempt.directory)
                for receipt in attempt.completed_checkpoints:
                    attempt.checkpoints.verify_checkpoint_files(receipt)
            with control.cancellation_context(), timing.stage('physical'):
                report = PhysicalBuild(
                    settings,
                    grid,
                    request,
                    output,
                    checkpoints=attempt.checkpoints,
                    timing=timing,
                    run_lock=run_lock,
                ).run()
            return {**report, **timing.summary()['physical']}


class PhysicalBuild:
    """Coordinate the checkpointed tasks that produce one physical grid."""

    def __init__(
        self,
        configuration: PhysicalConfiguration,
        grid: Grid,
        request: FilePin,
        output: Path,
        *,
        checkpoints: Checkpoints,
        timing: Timing,
        run_lock: RunLock,
    ) -> None:
        """Keep the inputs and services shared by the physical tasks.

        Args:
            configuration: Resolved raster settings and R2 source pins.
            grid: Grid shared with later map stages.
            request: Path and SHA-256 of the saved physical configuration.
            output: Directory for physical task outputs and reports.
            checkpoints: Shared task runner and checkpoint store.
            timing: Shared timer for rasterization and downloads.
            run_lock: Held run lock that shard workers retain.
        """
        self.configuration = configuration
        self.grid = grid
        self.request = request
        self.output = output.resolve()
        self.config_directory = self.output / 'configs'
        self.checkpoints = checkpoints
        self.files = checkpoints.files
        self.timing = timing
        self.run_lock = run_lock
        self.minimum_free_bytes = configuration.get('minimum_free_bytes', 2 * (1 << 30))
        self.water_workers = configuration.get('max_parallel_shards', 2)
        self.water_batch_size = configuration['inland_water'].get('batch_size', 8192)
        self.union_rows_per_block = configuration.get('union_rows_per_block', 128)
        self.physical_rows_per_block = configuration.get('physical_rows_per_block', 128)

    def run(self) -> PhysicalReport:
        """Build land, draw and merge inland water, then save the physical grid.

        Returns:
            Physical build report with output paths and checksums.
        """
        water_sources = self.configuration['inland_water']['files']
        if len({source['sha256'] for source in water_sources}) != len(water_sources):
            raise ValueError('inland-water source hashes must be unique')
        if shutil.disk_usage(self.output.parent).free < self.minimum_free_bytes:
            raise ValueError('free disk below pipeline reserve')

        with closing(
            SourceCache(
                Path(self.configuration['source_directory']),
                checksum=self.files.source_digest,
                check_cancelled=control.check_cancelled,
                measure_download=lambda key: self.timing.measure(
                    'physical', f'download/{key}', timing_kind='download'
                ),
            )
        ) as cache:
            land_settings, coastline_sources = plan_land_inputs(
                self.configuration['land_config'], cache
            )
            self.config_directory.mkdir(parents=True, exist_ok=True)
            (self.output / 'shards').mkdir(exist_ok=True)
            land_config = save_or_verify_settings(
                self.config_directory / 'land.json',
                dict(
                    land_settings,
                    schema='land-raster-candidate-v1',
                    minimum_free_bytes=self.minimum_free_bytes,
                ),
            )
            water_config = save_or_verify_settings(
                self.config_directory / 'inland-water.json',
                dict(
                    self.configuration['inland_water'],
                    schema='water-shard-candidate-v2',
                    minimum_free_bytes=self.minimum_free_bytes,
                ),
            )

            land_mask, landmass_cells = self._rasterize_land(
                land_settings, coastline_sources, land_config, cache=cache
            )
            shards, downloaded_shards = self._rasterize_water_shards(
                water_config, water_sources, cache=cache
            )

            union_config, water_mask = self._merge_water(water_config, shards)
            compose_config, composed = self._compose_grid(land_mask, water_mask)
            output_checksums = composed['output_sha256']
            component_directory = self.output / 'components'
            masks = LandMasks(
                FilePin(
                    path=str(self.output / 'physical' / 'physical-dry.tif'),
                    sha256=output_checksums['physical-dry.tif'],
                ),
                land_mask,
            )

            def build_components() -> None:
                """Resolve the raw files even when raster checkpoints were reused."""
                for source in coastline_sources:
                    cache.acquire(source)
                paths: list[Path] = []
                for index, source in enumerate(water_sources):
                    path, downloaded = acquire_water_shard(cache, source)
                    paths.append(path)
                    if downloaded:
                        downloaded_shards.add(index)
                components.build(
                    self.grid,
                    component_directory,
                    land_settings['land'],
                    paths,
                    masks,
                    self.water_batch_size,
                    self.water_workers,
                    self.timing,
                    self.run_lock,
                    landmass_cells=landmass_cells,
                )

            self._run_task(
                'components',
                build_components,
                component_directory,
                inputs=[
                    land_config,
                    water_config,
                    *masks,
                ],
                includes_downloads=True,
            )
        self.files.verify(
            [self.request, land_config, water_config, union_config, compose_config]
        )
        return self._write_report(
            land_config,
            water_config,
            output_checksums,
            downloaded_shard_count=len(downloaded_shards),
        )

    def _run_task[Result: JSONValue](
        self,
        name: str,
        operation: Callable[[], Result],
        destination: Path,
        *,
        inputs: Sequence[FilePin],
        includes_downloads: bool = False,
    ) -> Result:
        """Run a physical task through the shared checkpoint and timing tools.

        Args:
            name: Task name, prefixed with 'physical-' in the checkpoint store.
            operation: Function that produces the task's output and result.
            destination: File or directory written by the operation.
            inputs: Task-specific settings and input file pins.
            includes_downloads: Whether this span includes separately timed downloads.

        Returns:
            The new result, or the verified saved result on resume.
        """
        return self.checkpoints.run_function(
            f'physical-{name}',
            'physical',
            operation,
            timing=self.timing,
            inputs=[self.request, *inputs],
            outputs=[destination],
            timing_kind='wall' if includes_downloads else 'processing',
        )

    def _rasterize_land(
        self,
        land_settings: LandSettings[FilePin],
        coastline_sources: Sequence[RemoteFile],
        land_config: FilePin,
        *,
        cache: SourceCache,
    ) -> tuple[FilePin, int]:
        """Acquire the coastline inputs and build the land mask.

        Args:
            land_settings: Rasterization settings with cache paths.
            coastline_sources: R2 objects and ZIP members needed by the rasterizer.
            land_config: Path and checksum of the saved coastline settings.
            cache: Shared cache for coastline and inland-water inputs.

        Returns:
            Pinned land mask and its cell count before removing inland water.
        """
        land_directory = self.output / 'land'

        def rasterize_land() -> land.LandRasterReport:
            """Acquire the coastline files and rasterize them.

            Returns:
                The land raster report, including the checksum of its output.
            """
            for source in coastline_sources:
                control.check_cancelled()
                cache.acquire(source)
            return land.run(
                land_config['sha256'],
                land_directory,
                self.grid,
                settings=land_settings,
                minimum_free_bytes=self.minimum_free_bytes,
                files=self.files,
            )

        report = self._run_task(
            'land',
            rasterize_land,
            land_directory,
            inputs=[land_config],
            includes_downloads=True,
        )
        mask = FilePin(
            path=str(land_directory / 'land.tif'), sha256=report['land_sha256']
        )
        return mask, report['land_cells']

    def _rasterize_water_shards(
        self,
        water_config: FilePin,
        water_sources: Sequence[R2ObjectPin],
        *,
        cache: SourceCache,
    ) -> tuple[list[ShardMask], set[int]]:
        """Rasterize the water files and return verified masks in source order.

        Args:
            water_config: Path and checksum of the saved water settings.
            water_sources: R2 pins for all inland-water files.
            cache: Shared cache, already open for coastline inputs.

        Returns:
            Verified masks in source order and the indices downloaded this attempt.
        """
        jobs = [
            WaterShardJob(
                index=index,
                source=source,
                directory=self.output / 'shards' / f'{index:05d}',
                grid=self.grid,
                request=self.request,
                water_config=water_config,
                settings=self.configuration['inland_water'],
                minimum_free_bytes=self.minimum_free_bytes,
            )
            for index, source in enumerate(water_sources)
        ]
        if min(self.water_workers, len(jobs)) == 1:
            results = [
                rasterize_water_shard(
                    job, checkpoints=self.checkpoints, timing=self.timing, cache=cache
                )
                for job in jobs
            ]
        else:
            # Keep incomplete transfers together so cleanup can remove them after
            # stopping children. Only verified files reach the shared cache.
            pending_downloads = (
                cache.directory
                / f'.physical-downloads-{self.checkpoints.build_attempt_id}'
            )
            try:
                results = run_processes(
                    [
                        partial(
                            rasterize_water_shard_in_process,
                            job,
                            cache.directory,
                            pending_downloads,
                            self.checkpoints.root,
                            self.checkpoints.build_attempt_id,
                        )
                        for job in jobs
                    ],
                    self.water_workers,
                    self.timing,
                    run_lock=self.run_lock,
                )
            finally:
                with suppress(FileNotFoundError):
                    shutil.rmtree(pending_downloads)
        if len({result.rasterizer for result in results}) != 1:
            raise ValueError('inconsistent water shard rasterizers or kernels')
        downloaded = {i for i, result in enumerate(results) if result.downloaded}
        return [result.mask for result in results], downloaded

    def _merge_water(
        self, water_config: FilePin, shards: Sequence[ShardMask]
    ) -> tuple[FilePin, FilePin]:
        """Combine all inland-water masks into one mask.

        Args:
            water_config: Pin of the saved water source list and settings.
            shards: Verified water shard masks in source order.

        Returns:
            File pins for the union settings and the combined water mask, in that order.
        """
        union_config = save_or_verify_settings(
            self.config_directory / 'union.json',
            {
                'schema': 'water-union-v1',
                'grid': vars(self.grid),
                'minimum_free_bytes': self.minimum_free_bytes,
                'source_manifest': water_config,
                'shard_count': len(shards),
                'rows_per_block': self.union_rows_per_block,
                'shards': list(shards),
            },
        )
        union_directory = self.output / 'union'

        shard_inputs: list[FilePin] = []
        for shard in shards:
            shard_inputs.extend(
                (FilePin(path=shard['path'], sha256=shard['sha256']), shard['report'])
            )
        report = self._run_task(
            'union',
            partial(
                water_union.run,
                union_config['sha256'],
                union_directory,
                self.grid,
                source_manifest=water_config,
                shards=shards,
                minimum_free_bytes=self.minimum_free_bytes,
                rows_per_block=self.union_rows_per_block,
                files=self.files,
            ),
            union_directory,
            inputs=[union_config, water_config, *shard_inputs],
        )
        mask = FilePin(
            path=str(union_directory / 'water-union.tif'), sha256=report['union_sha256']
        )
        return union_config, mask

    def _compose_grid(
        self, land_mask: FilePin, water_mask: FilePin
    ) -> tuple[FilePin, composition.CompositionReport]:
        """Subtract the inland-water mask from the land mask.

        Args:
            land_mask: Path and SHA-256 of the coastline raster.
            water_mask: Path and SHA-256 of the combined inland-water raster.

        Returns:
            The settings pin and the report with grid checksums and dry cell count.
        """
        compose_config = save_or_verify_settings(
            self.config_directory / 'compose.json',
            {
                'schema': 'candidate-physical-composition-v1',
                'grid': vars(self.grid),
                'minimum_free_bytes': self.minimum_free_bytes,
                'rows_per_block': self.physical_rows_per_block,
                'land': land_mask,
                'water': water_mask,
            },
        )
        physical_directory = self.output / 'physical'

        report = self._run_task(
            'compose',
            partial(
                composition.run,
                compose_config['sha256'],
                physical_directory,
                self.grid,
                land=land_mask,
                water=water_mask,
                minimum_free_bytes=self.minimum_free_bytes,
                rows_per_block=self.physical_rows_per_block,
                files=self.files,
            ),
            physical_directory,
            inputs=[compose_config, land_mask, water_mask],
        )
        return compose_config, report

    def _write_report(
        self,
        land_config: FilePin,
        water_config: FilePin,
        output_checksums: dict[str, str],
        *,
        downloaded_shard_count: int,
    ) -> PhysicalReport:
        """Write the physical stage report with the verified grid files.

        Args:
            land_config: Path and SHA-256 of the saved coastline settings.
            water_config: Path and SHA-256 of the saved inland-water settings.
            output_checksums: SHA-256 by output filename for the finished grid.
            downloaded_shard_count: Number of water files downloaded in this attempt.

        Returns:
            The saved physical build report.
        """
        physical_directory = self.output / 'physical'
        stage_reports = {
            stage: self.files.pin(self.output / stage / 'report.json')
            for stage in ('land', 'union', 'physical')
        }
        component_files = [
            self.files.pin(self.output / 'components' / name)
            for name in COMPONENT_FILES
        ]
        report_path = self.output / 'report.json'

        def save_report() -> PhysicalReport:
            """Save the report after the checkpoint runner verifies its inputs.

            Returns:
                The saved physical build report.
            """
            report: PhysicalReport = {
                'status': 'candidate-only',
                'directory': str(physical_directory),
                'configuration': self.request,
                'grid': cast(GridSettings, vars(self.grid)),
                'land_config': land_config,
                'inland_water': water_config,
                'water_batch_size': self.water_batch_size,
                'union_rows_per_block': self.union_rows_per_block,
                'physical_rows_per_block': self.physical_rows_per_block,
                'shard_count': len(self.configuration['inland_water']['files']),
                'max_parallel_shards': self.water_workers,
                'stage_reports': stage_reports,
                'physical_output_sha256': output_checksums,
                'component_files': component_files,
                'downloaded_shard_count': downloaded_shard_count,
            }
            write_json(report_path, report)
            return report

        return self._run_task(
            'report',
            save_report,
            report_path,
            inputs=[
                land_config,
                water_config,
                *stage_reports.values(),
                *self.files.row_streams(physical_directory),
                *component_files,
            ],
        )


def main(
    argv: Sequence[str] | None = None, *, emit: Callable[..., None] = print
) -> None:
    """Run the physical build command and print its report.

    Args:
        argv: Command arguments, or None to read them from the process.
        emit: Function that prints the resulting report.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('physical_config')
    parser.add_argument('output')
    parser.add_argument('--resume', action='store_true')
    args = parser.parse_args(argv)
    with control.cancellation_context() as cancelled:
        control.install_build_stop_handlers(cancelled.set)
        report = run(args.physical_config, args.output, resume=args.resume)
    emit(json.dumps(report, indent=2), flush=True)


if __name__ == '__main__':
    main()
