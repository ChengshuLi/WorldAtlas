#!/usr/bin/env python3
"""Run the pinned raw-source WorldAtlas pipeline through final composition."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import threading
from contextlib import closing
from functools import partial
from pathlib import Path

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.display.modes import (
    MapModesResult,
    save_generated_colors,
    write_map_modes,
)
from worldatlas.map_build.division.encoding import encode
from worldatlas.map_build.division.hierarchy import DivisionReport, HierarchyDivision
from worldatlas.map_build.execution.control import (
    cancellation_context,
    install_build_stop_handlers,
)
from worldatlas.map_build.execution.journal import verify_anchor
from worldatlas.map_build.execution.runtime import (
    RunLock,
    open_run_attempt,
    prepare_run_directory,
    save_attempt_code_snapshot,
    save_or_verify_settings,
)
from worldatlas.map_build.execution.timing import TIMING_LOG
from worldatlas.map_build.inputs.configuration import (
    BUILD_CONFIGURATION,
    PhysicalConfiguration,
    physical_catalog_source_ids,
    physical_configuration,
)
from worldatlas.map_build.inputs.selection import (
    prepare_geography,
    read_saved_build_selection,
    read_selection,
)
from worldatlas.map_build.inputs.selection_types import BuildSelection, PhysicalClass
from worldatlas.map_build.physical.build import (
    COMPONENT_FILES,
    PhysicalBuild,
    PhysicalReport,
)
from worldatlas.map_build.reports import (
    RUN_IDENTITY_SCHEMA,
    BuildReport,
    FinalMapPins,
    PhysicalReuse,
    RunIdentity,
)
from worldatlas.shared.database import connect_neon, neon_connection_url
from worldatlas.shared.files import (
    FilePin,
    compact_json_bytes,
    pin_file,
    pin_file_bytes,
    read_json,
    sha256_file,
    verify_pins,
    write_bytes_atomic,
    write_json,
)


def physical_reference(
    run: Path | str, configuration: PhysicalConfiguration
) -> PhysicalReuse:
    """Find reusable physical outputs for the same grid and raw inputs.

    Args:
        run: Earlier completed run directory.
        configuration: Current physical build request with pinned sources.

    Returns:
        The original run path and SHA-256 pins for the row files and grid report.

    Raises:
        ValueError: The earlier output is incomplete, its saved settings
            changed, or the new grid or source settings differ.
    """
    run = Path(run).resolve(strict=True)
    saved = run / "run-identity.json"
    if saved.is_file():
        identity: RunIdentity = read_json(saved)
        reuse = identity.get("physical_reuse")
        if reuse is not None:
            run = Path(reuse["source_run"]).resolve(strict=True)
    root = run / "physical"
    report: PhysicalReport = read_json(root / "report.json")
    if report.get("status") != "candidate-only" or "configuration" not in report:
        raise ValueError("physical source run is incomplete or missing settings")
    if Grid(**report["grid"]) != Grid(**configuration["grid"]):
        raise ValueError("physical reuse requires the same grid as the source run")

    config_pin = report["configuration"]
    request = Path(config_pin["path"])
    data = request.read_bytes()
    if hashlib.sha256(data).hexdigest() != config_pin["sha256"]:
        raise ValueError("physical source configuration changed: " + str(request))
    previous = json.loads(data)
    if previous["land_config"] != configuration["land_config"]:
        raise ValueError("physical input differs from the source run: land_config")
    if previous["inland_water"] != configuration["inland_water"]:
        raise ValueError("physical input differs from the source run: inland_water")

    # Check exactly the three files that divisions open under this run.
    # A partial list or a pin pointing into another run cannot verify them.
    components = report.get("component_files", [])
    expected = {root / "components" / name for name in COMPONENT_FILES}
    if (
        len(components) != len(expected)
        or {Path(pin["path"]) for pin in components} != expected
    ):
        raise ValueError("rebuild the physical grid to include vector land components")
    checksums = report["physical_output_sha256"]
    files = {
        "rows.u32le": checksums["rows.u32le"],
        "runs.u32le": checksums["runs.u32le"],
        "report.json": report["stage_reports"]["physical"]["sha256"],
    }
    return {
        "schema": "worldatlas-physical-reuse-v1",
        "status": "reused",
        "source_run": str(run),
        "pins": [
            FilePin(path=str(root / "physical" / name), sha256=digest)
            for name, digest in files.items()
        ]
        + components,
    }


class Pipeline:
    """Build a map from pinned raw files and saved geographic rules.

    ``run()`` owns the run lock and timing log for the full build.
    """

    def __init__(
        self,
        config: Path | str,
        output: Path | str,
        *,
        cache_dir: Path | str,
        resume: bool = False,
        selection: Path | str | None = None,
        divide: list[int] | None = None,
        reuse_from: Path | str | None = None,
        recompute_division: bool = False,
    ) -> None:
        """Store the options for a new build or resume.

        Args:
            config: Path to the JSON build settings.
            output: Directory for this build's results.
            cache_dir: Directory holding downloaded input files.
            resume: Continue a run that already has an identity file.
            selection: Frozen geographic selection JSON file. Otherwise read the
                working selection.
            divide: Parent entity IDs to divide, including their necessary
                ancestors. Defaults to all configured divisions.
            reuse_from: Earlier run whose physical grid and all compatible
                geographic assignments may be reused.
            recompute_division: Reuse only the physical grid from the earlier run.
                By default, compatible geographic assignments are also reused.

        Raises:
            ValueError: Resume was combined with options for a fresh run.
        """
        if resume and (
            selection is not None
            or divide is not None
            or reuse_from is not None
            or recompute_division
        ):
            raise ValueError(
                "--resume uses saved options. Omit --selection, --divide, "
                "--reuse-from, and --recompute-division."
            )
        self.out = Path(output)
        self.cache_dir = Path(cache_dir)
        self._config_path = Path(config)
        self._selection_path = selection
        self._requested_parent_ids = divide
        self._requested_reuse_run = reuse_from
        self._requested_recompute_division = recompute_division
        self.resume = resume
        self.cancelled = threading.Event()

    def _read_build_request(self) -> tuple[bytes, RunIdentity | None]:
        """Read the config and check it against the run identity on resume.

        Returns:
            The original config bytes and the saved identity, if resuming.

        Raises:
            ValueError: The saved identity is missing or incompatible, or the
                config path or bytes differ from the original request.
        """
        config_path = self._config_path.resolve(strict=True)
        config_bytes = config_path.read_bytes()
        self.config_pin = pin_file_bytes(config_path, config_bytes)
        if not self.resume:
            return config_bytes, None

        identity_path = self.out / "run-identity.json"
        if not identity_path.is_file():
            raise ValueError(
                "run has no supported checkpoint identity; preserve it and start a fresh run"
            )
        saved_identity: RunIdentity = read_json(identity_path)
        if saved_identity["schema"] != RUN_IDENTITY_SCHEMA:
            raise ValueError("resume this run with its original checkpoint format")
        if saved_identity["request"] != self.config_pin:
            raise ValueError("resume requires the original build configuration")
        return config_bytes, saved_identity

    def _prepare_build_inputs(
        self, config_bytes: bytes, saved_identity: RunIdentity | None
    ) -> None:
        """Load the settings and geography and save or verify the run inputs.

        Args:
            config_bytes: Config file bytes read under the run lock.
            saved_identity: Verified request and options for a resumed build.
        """
        self.cfg = BUILD_CONFIGURATION.validate_json(config_bytes, strict=True)
        self.grid = Grid(**self.cfg["grid"])

        self._resolve_run_options(saved_identity)
        self.save_colors_to_neon = (
            saved_identity["save_colors_to_neon"]
            if saved_identity is not None
            else self._selection_path is None
        )

        self.selection = self._load_selection(
            physical_catalog_source_ids(self.cfg["sources"]), self._selection_path
        )
        self.compiled_divisions = prepare_geography(
            self.selection["geography"],
            self.requested_parents,
        )
        self.physical_config = physical_configuration(
            self.cfg, self.selection["raw_sources"], self.grid, self.cache_dir
        )
        self.physical_reuse = (
            physical_reference(self.reuse_from, self.physical_config)
            if self.reuse_from is not None
            else None
        )
        self._prepare_run_identity()

        self._save_or_check_run_inputs(saved_identity, config_bytes)

    def _prepare_output(self) -> None:
        """Resolve both paths and prepare the run directory.

        Raises:
            ValueError: The run directory overlaps the cache or is invalid for this mode.
        """
        self.cache_dir = self.cache_dir.resolve()
        self.out = self.out.resolve()
        prepare_run_directory(self.out, input_cache=self.cache_dir, resume=self.resume)

    def _resolve_run_options(self, saved_identity: RunIdentity | None) -> None:
        """Apply the requested options or restore them from an interrupted run.

        Args:
            saved_identity: Saved parent and reuse options, if resuming.

        Raises:
            ValueError: Division recalculation requires an earlier run to reuse.
        """
        if saved_identity is None:
            divide = self._requested_parent_ids
            reuse_from = self._requested_reuse_run
            recompute_division = self._requested_recompute_division
        else:
            divide = saved_identity["divide"]
            reuse_from = saved_identity["reuse_from"]
            recompute_division = saved_identity["recompute_division"]
        reuse = Path(reuse_from) if reuse_from is not None else None
        if reuse is not None and not self.resume:
            reuse = reuse.resolve()
        if recompute_division and reuse is None:
            raise ValueError("--recompute-division requires --reuse-from")
        self.reuse_from = reuse
        self.recompute_division = recompute_division
        self.requested_parents = divide

    def _load_selection(
        self, source_ids: set[str], selection: Path | str | None
    ) -> BuildSelection:
        """Load the geographic records that this run will use.

        Args:
            source_ids: Catalog IDs for physical inputs.
            selection: Saved geographic records for a fresh build.

        Returns:
            Saved records from the run, the supplied file, or the working database.

        Raises:
            ValueError: No database connection is configured for a new selection.
        """
        if self.resume:
            return read_saved_build_selection(self.out / "input-selection.json")
        if selection is not None:
            return read_saved_build_selection(selection)
        try:
            url = neon_connection_url()
        except ValueError as exc:
            raise ValueError(f"{exc}, or supply --selection") from None
        with connect_neon(url=url) as database:
            return read_selection(
                database,
                raw_sources=source_ids,
                parents=self.requested_parents,
            )

    def _prepare_run_identity(self) -> None:
        """Record the inputs and options that must match when resuming."""
        self.identity: RunIdentity = {
            "schema": RUN_IDENTITY_SCHEMA,
            "request": self.config_pin,
            "output": str(self.out),
            "divide": self.requested_parents,
            "reuse_from": str(self.reuse_from) if self.reuse_from is not None else None,
            "recompute_division": self.recompute_division,
            "save_colors_to_neon": self.save_colors_to_neon,
            "input_selection_sha256": hashlib.sha256(
                compact_json_bytes(self.selection)
            ).hexdigest(),
        }
        if self.physical_reuse is not None:
            self.identity["physical_reuse"] = self.physical_reuse

    def _save_or_check_run_inputs(
        self, saved_identity: RunIdentity | None, config_bytes: bytes
    ) -> None:
        """Write the run's inputs or require them to match on resume.

        Args:
            saved_identity: Saved run identity on resume.
            config_bytes: Original request bytes used to load the settings.

        Raises:
            ValueError: Saved settings or run identity changed.
        """
        self.saved_config = self.out / "build-config.json"
        if saved_identity is not None:
            if saved_identity != self.identity:
                raise ValueError(
                    "resume request, input selection or output identity changed"
                )
            if self.saved_config.read_bytes() != config_bytes:
                raise ValueError("saved build configuration changed")
        else:
            write_json(self.out / "input-selection.json", self.selection)
            write_bytes_atomic(self.saved_config, config_bytes)
            write_json(self.out / "run-identity.json", self.identity)

    def cancel(self) -> None:
        """Signal the current workers to stop at their next cancellation check."""
        self.cancelled.set()

    def physical(self) -> Path:
        """Build, resume, or reuse the physical land and water grid.

        Returns:
            Directory containing the physical row-run files and report.
        """
        request_pin = save_or_verify_settings(
            self.out / "physical-build-config.json", self.physical_config
        )
        if self.physical_reuse is not None:
            self.attempt.checkpoints.files.verify(self.physical_reuse["pins"])
            return Path(self.physical_reuse["source_run"]) / "physical" / "physical"
        operation = PhysicalBuild(
            self.physical_config,
            self.grid,
            request_pin,
            self.out / "physical",
            checkpoints=self.attempt.checkpoints,
            timing=self.attempt.timing,
            run_lock=self.attempt.run_lock,
        )
        return Path(operation.run()["directory"])

    def divide(self, physical: Path) -> DivisionReport:
        """Assign cells to geographic entities using the saved rules.

        Args:
            physical: Directory with the physical row-run grid.

        Returns:
            Directory with the ownership grid and a receipt for each division.
        """
        reusable_division = None
        if self.reuse_from is not None and not self.recompute_division:
            division = self.reuse_from / "division"
            if (division / "report.json").is_file():
                reusable_division = division
        # A shoreline can move without crossing a map cell centre. Include the
        # source settings as well as the grid and connectivity files in reuse.
        report: PhysicalReport = read_json(physical.parent / "report.json")
        physical_inputs = {
            Path(pin["path"]).name: pin["sha256"]
            for pin in (
                *self.attempt.checkpoints.files.row_streams(physical),
                *report["component_files"],
            )
        }
        physical_inputs["coastline"] = report["land_config"]["sha256"]
        physical_inputs["inland_water"] = report["inland_water"]["sha256"]
        operation = HierarchyDivision(
            self.selection["geography"],
            self.grid,
            physical,
            self.out / "division",
            physical_inputs=physical_inputs,
            division_workers=self.cfg.get("division_workers") or os.cpu_count() or 1,
            compiled_divisions=self.compiled_divisions,
            reuse=reusable_division,
            checkpoints=self.attempt.checkpoints,
            timing=self.attempt.timing,
            run_lock=self.attempt.run_lock,
        )
        return operation.run()

    def encode_map(self, physical: Path, ownership: Path) -> Path:
        """Encode each cell's owner and land or water class as a map code.

        Args:
            physical: Directory containing the physical grid.
            ownership: Directory containing the ownership grid.

        Returns:
            Directory containing the final row-run files and count report.
        """
        output = self.out / "final"
        checkpoints = self.attempt.checkpoints
        files = checkpoints.files
        inputs = [
            files.pin(self.out / "input-selection.json"),
            *files.row_streams(physical),
            *files.row_streams(ownership),
        ]
        map_codes_by_entity_and_class: dict[tuple[int, PhysicalClass], int] = {
            (binding["entity_id"], binding["physical_class"]): binding["code"]
            for binding in self.selection["geography"]["category_bindings"]
        }
        result = checkpoints.run_function(
            name="encode",
            group="package",
            operation=partial(
                encode,
                self.grid,
                physical,
                ownership,
                map_codes_by_entity_and_class,
                output,
            ),
            timing=self.attempt.timing,
            inputs=inputs,
            outputs=[output],
        )
        return Path(result["directory"])

    def save_map_modes(self, final: Path, division: DivisionReport) -> MapModesResult:
        """Save the legend and colors for each level of the assembled map.

        Save the colors this build displays. The result also records what
        the next build needs to decide if it can reuse those colors.

        Args:
            final: Directory with the final grid and cell counts.
            division: Completed division receipts used to check color reuse.

        Returns:
            Snapshot path, coloring settings, and division checksums by view.
        """
        output = self.out / "map-modes.json"
        checkpoints = self.attempt.checkpoints
        files = checkpoints.files
        return checkpoints.run_function(
            "color-map",
            "package",
            partial(
                write_map_modes,
                final,
                self.grid,
                self.selection["geography"],
                self.cfg["display_colors"],
                output,
                division,
                files,
                reuse_from=None if self.recompute_division else self.reuse_from,
            ),
            timing=self.attempt.timing,
            inputs=[
                *files.row_streams(final),
                files.pin(final / "report.json"),
                files.pin(self.out / "input-selection.json"),
                files.pin(self.out / "division/report.json"),
                files.pin(self.saved_config),
            ],
            outputs=[output],
        )

    def run(self) -> BuildReport:
        """Run the build or verify and return its finished report.

        Returns:
            Build report with pinned inputs and outputs and stage timings.
        """
        self._prepare_output()
        with closing(RunLock(self.out / "run.lock")) as run_lock:
            report_path = self.out / "report.json"
            if report_path.exists():
                return self._read_verified_finished_report(report_path)

            config_bytes, saved_identity = self._read_build_request()
            self.attempt = open_run_attempt(
                self.out, resume=self.resume, run_lock=run_lock
            )
            with closing(self.attempt.timing):
                return self._run_build(config_bytes, saved_identity)

    def _read_verified_finished_report(self, report_path: Path) -> BuildReport:
        """Read a finished build's report and verify the files it describes.

        Args:
            report_path: The run's final report, written after the build succeeds.

        Returns:
            The saved build report after checking the configuration, timing log,
            final map grid, and view metadata against the report's checksums.

        Raises:
            ValueError: The configuration or a finished output has changed.
            OSError: A required file is missing or unreadable.
        """
        report: BuildReport = read_json(report_path)
        if pin_file(self._config_path) != report["request"]:
            raise ValueError("resume requires the original build configuration")
        verify_anchor(report["timing_anchor"], self.out / TIMING_LOG)
        final = report["final"]
        verify_pins(
            [final["rows"], final["runs"], final["report"], report["map_modes"]]
        )
        return report

    def _run_build(
        self, config_bytes: bytes, saved_identity: RunIdentity | None
    ) -> BuildReport:
        """Prepare the inputs and build the physical grid, ownership, and final map.

        Write the finished run report or this attempt's failure report.

        Args:
            config_bytes: Config file bytes read under the run lock.
            saved_identity: Verified request and options for a resumed build.

        Returns:
            Build report with pinned inputs and outputs and stage timings.
        """
        attempt = self.attempt
        timing = attempt.timing
        files = attempt.checkpoints.files
        try:
            with cancellation_context(self.cancelled):
                with timing.stage("setup"):
                    save_attempt_code_snapshot(attempt.directory)
                    self._prepare_build_inputs(config_bytes, saved_identity)
                    for receipt in attempt.completed_checkpoints:
                        attempt.checkpoints.verify_checkpoint_files(receipt)
                with timing.stage("physical"):
                    physical = self.physical()
                    physical_inputs = [
                        *files.row_streams(physical),
                        files.pin(physical / "report.json"),
                    ]
                with timing.stage("division"):
                    division = self.divide(physical)
                with timing.stage("package"):
                    final = self.encode_map(physical, Path(division["directory"]))
                    map_modes = self.save_map_modes(final, division)
                    modes = Path(map_modes["path"])
                with timing.stage("verification"):
                    files.verify(physical_inputs)
                    if sha256_file(self.saved_config) != self.config_pin["sha256"]:
                        raise ValueError(
                            "saved build configuration changed during pipeline"
                        )
                    final_pins: FinalMapPins = {
                        "rows": files.pin(final / "rows.u32le"),
                        "runs": files.pin(final / "runs.u32le"),
                        "report": files.pin(final / "report.json"),
                    }
                    modes_pin = files.pin(modes)
                    if self.save_colors_to_neon:
                        # Write the RGBs in this build's snapshot, whether
                        # they came from an earlier build or were generated here.
                        with (
                            timing.measure("verification", "save-colors"),
                            connect_neon() as database,
                        ):
                            save_generated_colors(database, read_json(modes))
            result: BuildReport = {
                "schema": "worldatlas-end-to-end-report-v3",
                "status": "complete",
                "request": self.config_pin,
                "runner": pin_file(__file__),
                "original_run_identity": pin_file(self.out / "run-identity.json"),
                **timing.report_fields(),
                "physical_directory": str(physical),
                "physical_outputs": physical_inputs,
                "final": final_pins,
                "map_modes": modes_pin,
                "coloring_policy": map_modes["coloring_policy"],
                "color_ownership_sha256": map_modes["color_ownership_sha256"],
            }
            if self.physical_reuse is not None:
                result["physical_reuse"] = self.physical_reuse
            write_json(self.out / "report.json", result)
            return result
        except BaseException:
            write_json(
                attempt.directory / "failure.json",
                {
                    "schema": "worldatlas-end-to-end-failure-v1",
                    "status": "incomplete",
                    "stages": timing.summary(),
                },
            )
            raise


def main() -> None:
    """Read command-line options, run the map build, and print its report."""
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("config", type=Path)
    p.add_argument(
        "output",
        type=Path,
        help="run directory, separate from the cache; must exist only when resuming",
    )
    p.add_argument(
        "--cache-dir",
        type=Path,
        required=True,
        help="directory holding downloaded input files",
    )
    p.add_argument(
        "--resume",
        action="store_true",
        help=(
            "continue the saved run. Omit --selection, --divide, --reuse-from, "
            "and --recompute-division"
        ),
    )
    p.add_argument(
        "--selection",
        type=Path,
        help="start a new build from a saved geographic selection",
    )
    p.add_argument(
        "--divide",
        type=int,
        action="append",
        metavar="PARENT_ID",
        help=(
            "divide this parent and its ancestors; repeat to select several parents "
            "(default: divide every parent with saved rules)"
        ),
    )
    p.add_argument(
        "--reuse-from",
        type=Path,
        help=(
            "reuse the verified physical grid and all compatible geographic "
            "assignments unless --recompute-division is set"
        ),
    )
    p.add_argument(
        "--recompute-division",
        action="store_true",
        help=(
            "with --reuse-from, reuse only the physical grid and recalculate "
            "geographic assignments (off by default)"
        ),
    )
    a = p.parse_args()
    if a.recompute_division and a.reuse_from is None and not a.resume:
        p.error("--recompute-division requires --reuse-from")
    pipeline = Pipeline(
        a.config,
        a.output,
        resume=a.resume,
        cache_dir=a.cache_dir,
        reuse_from=a.reuse_from,
        recompute_division=a.recompute_division,
        divide=a.divide,
        selection=a.selection,
    )

    install_build_stop_handlers(pipeline.cancel)
    print(json.dumps(pipeline.run(), indent=2))


if __name__ == "__main__":
    main()
