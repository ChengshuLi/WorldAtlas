"""Runner contracts, measured parallelism, and actual raw-to-component chaining."""

import gzip
import json
import os
import signal
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr
import hashlib
import io
from pathlib import Path
import zipfile
import tempfile
import time
import threading
import unittest
from unittest.mock import Mock, patch

import numpy as np
from osgeo import ogr
import pyarrow as pa
import pyarrow.parquet as pq

from worldatlas.map_build import build as pipeline
from worldatlas.map_build.core.component_builder import build_components
from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.physical_codes import LAND_CELL_CODE
from worldatlas.map_build.core.rle import row_index_path
from worldatlas.map_build.physical.land_tiles import LandSources
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.execution.runtime import RunFilePins
from worldatlas.map_build.execution.timing import Timing, elapsed_union
from worldatlas.shared import r2
from worldatlas.shared.r2 import R2Client
from worldatlas.source_assets.cache import SourceCache
from worldatlas.map_build.physical import build as physical_build
from worldatlas.map_build.physical import water as water_rasterizer
from worldatlas.map_build.test_support import cache_fixture_file, open_prepared_pipeline, r2_file_pin, selection
from worldatlas.shared.files import (
    json_bytes,
    pin_file,
    read_json,
    sha256_file,
    write_json,
)


class TimingTests(unittest.TestCase):
    def test_selected_configuration_has_portable_sources(self):
        path = Path(pipeline.__file__).parent / "config.json"
        cfg = read_json(path)
        self.assertNotIn("/workspace/", path.read_text())
        self.assertNotIn("/tmp/", path.read_text())
        self.assertEqual(len(cfg["sources"]["inland_water"]["files"]), 32)
        self.assertNotIn("decision_revisions", cfg)
        self.assertEqual(set(cfg["sources"]), {"land_config", "inland_water"})

    def test_interval_union_excludes_idle_gaps_and_parallel_double_count(self):
        self.assertEqual(elapsed_union([(1, 5), (2, 4), (8, 9), (4, 7)]), 7)
        self.assertEqual(elapsed_union([]), 0)
        with self.assertRaises(ValueError):
            elapsed_union([(2, 1)])

    def test_parallel_jobs_are_measured_as_union_not_sum(self):
        with tempfile.TemporaryDirectory() as td:
            timer = Timing(Path(td) / "events.jsonl")
            entered = threading.Barrier(3)

            def job(name):
                with timer.measure("water", name):
                    entered.wait()

            threads = [
                threading.Thread(target=job, args=(name,)) for name in ("sea", "coast")
            ]
            with patch.object(time, "monotonic", side_effect=[1, 2, 4, 6]):
                for thread in threads:
                    thread.start()
                entered.wait()
                for thread in threads:
                    thread.join()
            timer.mark_complete("water")
            summary = timer.summary()["water"]
            self.assertTrue(summary["outputs_complete"])
            self.assertTrue(summary["timing_complete"])
            completed = [r for r in timer.records if r["event"] == "complete"]
            intervals = [
                (r["start_monotonic_seconds"], r["monotonic_seconds"])
                for r in completed
            ]
            self.assertEqual(
                summary["recorded_processing_elapsed_seconds"], elapsed_union(intervals)
            )
            self.assertLess(
                summary["recorded_processing_elapsed_seconds"],
                sum(end - start for start, end in intervals),
            )


class CommandTests(unittest.TestCase):
    def test_build_requires_an_explicit_cache_and_output(self):
        for options, missing in (
            (["--cache-dir", "downloads"], "output"),
            (["--cache-dir", "downloads", "--resume"], "output"),
            (["run"], "--cache-dir"),
        ):
            args = ["worldatlas-build", "config.json", *options]
            with (
                self.subTest(options=options),
                patch("sys.argv", args),
                patch.object(pipeline, "Pipeline") as builder,
                redirect_stderr(io.StringIO()) as error,
            ):
                with self.assertRaises(SystemExit) as stop:
                    pipeline.main()
                self.assertEqual(stop.exception.code, 2)
                self.assertIn(
                    f"the following arguments are required: {missing}", error.getvalue()
                )
                builder.assert_not_called()

    def test_recompute_requires_a_prior_run(self):
        args = [
            "worldatlas-build",
            "config.json",
            "run",
            "--cache-dir",
            "downloads",
            "--recompute-division",
        ]
        with patch("sys.argv", args), redirect_stderr(io.StringIO()) as error:
            with self.assertRaises(SystemExit) as stop:
                pipeline.main()
        self.assertEqual(stop.exception.code, 2)
        self.assertIn("--recompute-division requires --reuse-from", error.getvalue())

    def test_stop_signals_cancel_the_active_builder(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum=signum):
                handlers = {}
                runner = Mock()

                def interrupt_running_build():
                    handlers[signum](signum, None)

                runner.run.side_effect = interrupt_running_build
                with (
                    patch(
                        "sys.argv",
                        [
                            "worldatlas-build",
                            "config.json",
                            "run",
                            "--cache-dir",
                            "downloads",
                        ],
                    ),
                    patch.object(pipeline, "Pipeline", return_value=runner),
                    patch.object(signal, "signal", side_effect=handlers.__setitem__),
                ):
                    with self.assertRaisesRegex(KeyboardInterrupt, str(signum)):
                        pipeline.main()
                runner.cancel.assert_called_once_with()

    def test_stop_signals_cancel_the_standalone_physical_build(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum=signum):
                handlers = {}

                def interrupt_running_build(*args, **kwargs):
                    try:
                        handlers[signum](signum, None)
                    finally:
                        with self.assertRaises(InterruptedError):
                            check_cancelled()

                with (
                    patch.object(
                        physical_build, "run", side_effect=interrupt_running_build
                    ),
                    patch.object(signal, "signal", side_effect=handlers.__setitem__),
                ):
                    with self.assertRaisesRegex(KeyboardInterrupt, str(signum)):
                        physical_build.main(["physical-config.json", "output"])


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.frozen = selection()
        self.r2_storage = Mock()
        self.r2_storage.get_object.side_effect = AssertionError("unexpected R2 request")
        self.enterContext(
            patch.object(
                r2, "make_r2_client", side_effect=lambda: R2Client(self.r2_storage)
            )
        )
        for mocking in (
            patch.dict("os.environ", {"NEON_DATABASE_URL": "fixture"}),
            patch(
                "psycopg.connect", side_effect=lambda *a, **kw: nullcontext(object())
            ),
            patch.object(
                pipeline,
                "read_selection",
                side_effect=lambda *a, **kw: json.loads(json.dumps(self.frozen)),
            ),
        ):
            mocking.start()
            self.addCleanup(mocking.stop)
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        self.cfg = {
            "schema": "worldatlas-end-to-end-pipeline-v4",
            "display_colors": {
                "water_rgb": [60, 98, 120],
                "unbuilt_land_rgb": [227, 222, 210],
            },
            "selection_notes": "Synthetic processor integration fixture",
            "sources": {
                "land_config": {"land": []},
                "inland_water": {
                    "file_count": 1,
                    "files": [self.cloud(b"water fixture", "water.parquet")],
                },
            },
            "grid": dict(width=36, height=18, step=10),
        }

    def new_runner(self):
        config = write_json(self.inputs / "request.json", self.cfg)
        return pipeline.Pipeline(config, self.root / "run", cache_dir=self.inputs)

    def make(self):
        runner = self.new_runner()
        self.enterContext(open_prepared_pipeline(runner))
        return runner

    def make_cache(self, directory=None):
        cache = SourceCache(self.inputs if directory is None else directory)
        self.addCleanup(cache.close)
        return cache

    def test_build_configuration_rejects_invalid_division_workers(self):
        self.cfg["division_workers"] = 0
        with self.assertRaisesRegex(ValueError, "division_workers"):
            self.new_runner().run()
        journal = self.root / "run" / "timing-events.jsonl"
        failure = json.loads(journal.read_text().splitlines()[-1])
        self.assertEqual((failure["event"], failure["id"]), ("failed", "setup/stage-total"))

    def test_build_configuration_rejects_direct_local_inputs(self):
        local_file = pin_file(write_json(self.inputs / "local.geojson", {}))
        for section, settings in (
            (
                "land_config",
                {
                    "land": [
                        {
                            "dataset": local_file["path"],
                            "files": [local_file],
                            "where": None,
                        }
                    ]
                },
            ),
            ("inland_water", {"file_count": 1, "files": [local_file]}),
        ):
            with self.subTest(section=section):
                sources = {**self.cfg["sources"], section: settings}
                configuration = write_json(
                    self.inputs / f"{section}.json", {**self.cfg, "sources": sources}
                )
                output = self.root / f"invalid-{section}"
                with self.assertRaisesRegex(ValueError, rf"sources\.{section}\."):
                    pipeline.Pipeline(
                        configuration, output, cache_dir=self.inputs
                    ).run()
                self.assertFalse((output / "run-identity.json").exists())

    def test_physical_settings_require_inline_values(self):
        path = write_json(self.inputs / "settings.json", {})
        for name in ("land_config", "inland_water"):
            with self.subTest(name=name):
                sources = dict(self.cfg["sources"], **{name: pin_file(path)})
                config = write_json(
                    self.inputs / f"{name}-request.json",
                    dict(self.cfg, sources=sources),
                )
                with self.assertRaisesRegex(ValueError, rf"sources\.{name}\."):
                    pipeline.Pipeline(config, self.root / f"invalid-{name}", cache_dir=self.inputs).run()

    def test_rejects_invalid_run_options_before_build_tasks(self):
        config = self.inputs / "build.json"
        output = self.root / "run"
        existing = self.root / "existing"
        existing.mkdir()
        cases = [
            (dict(self.cfg, schema="unknown"), {}, "literal_error"),
            (dict(self.cfg, sources=[]), {}, "dict_type"),
            (dict(self.cfg, sources={}), {}, r"sources\.land_config"),
            (
                dict(
                    self.cfg,
                    sources=dict(
                        self.cfg["sources"],
                        land_config={"land": [], "strip_rows": "512"},
                    ),
                ),
                {},
                r"sources\.land_config\.strip_rows",
            ),
            (
                dict(self.cfg, sources=dict(self.cfg["sources"], inland_watre={})),
                {},
                r"sources\.inland_watre",
            ),
            (
                self.cfg,
                {"output": self.root / "missing" / "run"},
                "parent directory must exist",
            ),
            (self.cfg, {"output": existing}, "fresh build requires a new output"),
            (
                self.cfg,
                {"resume": True},
                "resume requires an existing output directory",
            ),
            (
                self.cfg,
                {"output": self.inputs / "run"},
                "input cache must use separate directories",
            ),
            (
                self.cfg,
                {"output": self.root},
                "input cache must use separate directories",
            ),
            (self.cfg, {"recompute_division": True}, "requires --reuse-from"),
        ]
        for index, (definition, options, error) in enumerate(cases):
            with self.subTest(error=error):
                config.write_text(json.dumps(definition))
                attempted_output = self.root / f"invalid-{index}"
                with self.assertRaisesRegex(ValueError, error):
                    pipeline.Pipeline(
                        config, cache_dir=self.inputs, **({"output": attempted_output} | options)
                    ).run()
                self.assertFalse((attempted_output / "run-identity.json").exists())

        config.write_text(json.dumps(self.cfg))
        output.mkdir()
        Timing(output / "timing-events.jsonl").close()
        with self.assertRaisesRegex(ValueError, "no supported checkpoint identity"):
            pipeline.Pipeline(config, output, cache_dir=self.inputs, resume=True).run()

    def test_fresh_run_requires_a_working_database_or_selection(self):
        config = write_json(self.inputs / "build.json", self.cfg)
        with patch.dict(os.environ, {"NEON_DATABASE_URL": ""}):
            with self.assertRaisesRegex(ValueError, "supply --selection"):
                pipeline.Pipeline(config, self.root / "run", cache_dir=self.inputs).run()
        self.assertFalse((self.root / "run" / "run-identity.json").exists())

    def test_setup_timer_is_running_when_geography_is_fetched(self):
        journal = self.root / "run" / "timing-events.jsonl"

        def read_geography(*args, **kwargs):
            events = [json.loads(line) for line in journal.read_text().splitlines()]
            setup_events = [
                event["event"] for event in events
                if event.get("id") == "setup/stage-total" and event["event"] != "heartbeat"
            ]
            self.assertEqual(setup_events, ["start"])
            return self.frozen

        runner = self.new_runner()
        self.assertFalse(runner.out.exists())
        with (
            patch.object(pipeline, "read_selection", side_effect=read_geography) as selection_reader,
            patch.object(runner, "physical", side_effect=InterruptedError("stop after setup")) as physical,
            self.assertRaisesRegex(InterruptedError, "stop after setup"),
        ):
            runner.run()
        selection_reader.assert_called_once()
        physical.assert_called_once()
        setup = runner.attempt.timing.summary()["setup"]
        self.assertTrue(setup["outputs_complete"])
        self.assertTrue(setup["timing_complete"])
        self.assertIsNone(runner.attempt.timing.thread)

    def test_build_config_rejects_comparison_stream_settings(self):
        for name in ("reference_rows", "reference_runs"):
            with self.subTest(name=name):
                sources = dict(
                    self.cfg["sources"], **{name: {"path": "reference.u32le"}}
                )
                config = write_json(
                    self.inputs / f"{name}.json", dict(self.cfg, sources=sources)
                )
                with self.assertRaisesRegex(ValueError, rf"sources\.{name}"):
                    pipeline.Pipeline(config, self.root / f"invalid-{name}", cache_dir=self.inputs).run()

    def test_source_pin_requires_a_file(self):
        with self.assertRaisesRegex(ValueError, "not a file"):
            pin_file(self.inputs)

    def test_invalid_catalog_selector_fails_before_file_acquisition(self):
        for index, (spec, message) in enumerate((
            (dict(r2_source="absent"), "missing selected sources"),
            (dict(r2_source=" "), "r2_source"),
            (dict(r2_source={"source_id": "fixture"}), "r2_source"),
            (
                dict(r2_source="fixture", r2_bucket="test"),
                "Extra inputs",
            ),
        )):
            with self.subTest(spec=spec):
                self.select_coastline("fixture", [spec])
                config = self.inputs / "catalog.json"
                config.write_text(json.dumps(self.cfg))
                with self.fake_r2({}, []) as download:
                    with self.assertRaisesRegex(ValueError, message):
                        pipeline.Pipeline(config, self.root / f"invalid-{index}", cache_dir=self.inputs).run()
                download.assert_not_called()

    def test_saved_complete_selection_is_used_for_initialization_and_resume(self):
        selected = selection()
        config = write_json(self.inputs / "request.json", self.cfg)
        selection_path = write_json(self.inputs / "selection.json", selected)
        with patch.object(
            pipeline,
            "read_selection",
            side_effect=AssertionError("unexpected live database read"),
        ):
            runner = pipeline.Pipeline(
                config,
                self.root / "run",
                cache_dir=self.inputs,
                selection=selection_path,
            )
            with open_prepared_pipeline(runner):
                original = runner.identity["input_selection_sha256"]
                snapshot = runner.out / "input-selection.json.gz"
                data = gzip.decompress(snapshot.read_bytes())
                self.assertEqual(json.loads(data), selected)
                self.assertEqual(hashlib.sha256(data).hexdigest(), original)
                self.assertFalse((runner.out / "input-selection.json").exists())
            resumed = pipeline.Pipeline(
                config,
                runner.out,
                cache_dir=self.inputs,
                resume=True,
            )
            with open_prepared_pipeline(resumed):
                self.assertEqual(resumed.identity["input_selection_sha256"], original)

    def test_resume_uses_only_the_run_selection(self):
        runner = self.new_runner()
        with open_prepared_pipeline(runner):
            pass
        saved = runner.out / "input-selection.json.gz"
        with patch.object(
            pipeline,
            "read_selection",
            side_effect=AssertionError("unexpected live read"),
        ):
            with self.assertRaisesRegex(ValueError, "Omit --selection"):
                pipeline.Pipeline(
                    Path(runner.config_pin["path"]),
                    runner.out,
                    cache_dir=self.inputs,
                    resume=True,
                    selection=saved,
                ).run()
            saved.unlink()
            with self.assertRaises(FileNotFoundError) as error:
                pipeline.Pipeline(
                    Path(runner.config_pin["path"]),
                    runner.out,
                    cache_dir=self.inputs,
                    resume=True,
                ).run()
            self.assertEqual(Path(error.exception.filename), saved)

    def cloud(self, payload, key="sources/input.json"):
        return {
            "r2_bucket": "worldatlas",
            "r2_key": key,
            "sha256": hashlib.sha256(payload).hexdigest(),
            "size_bytes": len(payload),
        }

    def select_coastline(self, dataset, files):
        self.cfg["sources"]["land_config"]["land"] = [
            {"dataset": dataset, "files": files, "where": None}
        ]

    @contextmanager
    def fake_r2(self, payloads, calls):
        def retrieve(*, Bucket, Key):
            calls.append(Key)
            data = payloads[Key]
            return {"Body": io.BytesIO(data), "ContentLength": len(data)}

        with patch.object(
            self.r2_storage, "get_object", side_effect=retrieve
        ) as get_object:
            yield get_object

    def test_catalog_resolves_source_ids_before_r2_acquisition(self):
        payload = b"{}"
        raw = self.cloud(payload)
        source_id = "fixture"
        reference = {"r2_source": source_id}
        self.frozen["raw_sources"] = [
            dict(source_id="fixture", **raw),
            dict(source_id="unrelated", **self.cloud(b"other")),
        ]
        self.select_coastline(source_id, [reference])
        self.cfg["sources"]["inland_water"]["files"] = [reference]
        with (
            self.fake_r2({}, []) as download,
            patch.object(
                pipeline,
                "physical_catalog_source_ids",
                wraps=pipeline.physical_catalog_source_ids,
            ) as scan,
        ):
            runner = self.make()
        scan.assert_called_once()
        self.assertEqual(
            pipeline.read_selection.call_args.kwargs["raw_sources"], {source_id}
        )
        self.assertEqual(runner.cfg["sources"], self.cfg["sources"])
        download.assert_not_called()
        resolved = {"source_id": source_id, **raw}
        land = runner.physical_config["land_config"]["land"][0]
        self.assertEqual(land["dataset"], source_id)
        self.assertEqual(land["files"], [resolved])
        source_cache = self.make_cache()
        planned, requests = physical_build.plan_land_inputs(
            runner.physical_config["land_config"], source_cache
        )
        self.assertEqual(requests, [resolved])
        self.assertEqual(
            planned["land"][0]["dataset"], str(source_cache.path(resolved))
        )
        self.assertEqual(
            runner.physical_config["inland_water"]["files"],
            [resolved],
        )

    def test_coastline_download_uses_each_builds_explicit_cache_directory(self):
        payload = b"{}"
        source = self.cloud(payload)
        self.select_coastline(source["r2_key"], [source])
        config = write_json(self.inputs / "cloud-config.json", self.cfg)
        run_parent = self.root / "runs"
        run_parent.mkdir()
        calls, results = [], []
        with self.fake_r2({"sources/input.json": payload}, calls):
            for name in ("computer-one", "computer-two"):
                cache_dir = self.root / name
                run_dir = run_parent / name
                runner = pipeline.Pipeline(config, run_dir, cache_dir=cache_dir)
                with open_prepared_pipeline(runner):
                    self.assertEqual(runner.out, run_dir)
                    self.assertEqual(
                        runner.physical_config["source_directory"], str(cache_dir)
                    )
                    source_cache = self.make_cache(cache_dir)
                    planned, (pin,) = physical_build.plan_land_inputs(
                        runner.physical_config["land_config"], source_cache
                    )
                    source = source_cache.acquire(pin)
                    self.assertEqual(planned["land"][0]["dataset"], str(source))
                    self.assertTrue(source.is_relative_to(cache_dir))
                    self.assertEqual(source.read_bytes(), payload)
                    self.assertEqual(len(source_cache.downloads), 1)
                    results.append(sha256_file(source))
        self.assertEqual(calls, ["sources/input.json", "sources/input.json"])
        self.assertEqual(results[0], results[1])

    def test_cloud_zip_members_are_individually_pinned_and_keep_sidecars_together(self):
        buffer = io.BytesIO()
        members = {"land/land.shp": b"geometry", "land/land.dbf": b"attributes"}
        with zipfile.ZipFile(buffer, "w") as packed:
            for name, value in members.items():
                packed.writestr(name, value)
        archive = self.cloud(buffer.getvalue(), "sources/land.zip")
        files = [
            {
                "archive": archive,
                "member": name,
                "sha256": hashlib.sha256(value).hexdigest(),
                "size_bytes": len(value),
            }
            for name, value in members.items()
        ]
        self.select_coastline("land/land.shp", list(reversed(files)))
        calls = []
        with self.fake_r2({"sources/land.zip": buffer.getvalue()}, calls):
            runner = self.make()
            source_cache = self.make_cache()
            planned, requests = physical_build.plan_land_inputs(
                runner.physical_config["land_config"], source_cache
            )
            self.assertEqual(calls, [])
            for request in requests:
                source_cache.acquire(request)
        land = planned["land"][0]
        self.assertEqual(calls, ["sources/land.zip"])
        self.assertEqual(len(requests), 2)
        self.assertEqual(land["dataset"], land["files"][1]["path"])
        self.assertEqual(Path(land["dataset"]).read_bytes(), b"geometry")
        self.assertEqual(
            Path(land["files"][0]["path"]).parent, Path(land["files"][1]["path"]).parent
        )

    def test_raw_manifest_keeps_shards_deferred_to_existing_physical_stage(self):
        raw = {
            "file_count": 1,
            "files": [
                {
                    "sha256": "a" * 64,
                    "r2_bucket": "worldatlas",
                    "r2_key": "raw/part.parquet",
                    "size_bytes": 123,
                }
            ],
        }
        self.cfg["sources"]["inland_water"].update(raw)
        with patch.object(r2, "make_r2_client") as make_client:
            runner = self.make()
        make_client.assert_not_called()
        self.assertEqual(runner.physical_config["inland_water"], raw)

    def test_resume_rejects_changed_build_configuration(self):
        first = self.new_runner()
        with open_prepared_pipeline(first):
            config_path = Path(first.config_pin["path"])
        journal = first.out / "timing-events.jsonl"
        original_journal = journal.read_bytes()
        config_path.write_bytes(config_path.read_bytes() + b"\n")
        with self.assertRaisesRegex(
            ValueError, "resume requires the original build configuration"
        ):
            pipeline.Pipeline(
                config_path,
                first.out,
                cache_dir=self.inputs,
                resume=True,
            ).run()
        self.assertEqual(list((first.out / "attempts").iterdir()), [first.attempt.directory])
        self.assertEqual(journal.read_bytes(), original_journal)

    def test_relative_cache_directory_is_relative_to_the_current_directory(self):
        config = write_json(self.inputs / "build.json", self.cfg)
        runner = pipeline.Pipeline(
            config, self.root / "run", cache_dir=os.path.relpath(self.inputs)
        )
        self.enterContext(open_prepared_pipeline(runner))
        self.assertEqual(runner.cache_dir, self.inputs)

    def test_failure_report_is_not_a_completed_stage(self):
        runner = self.new_runner()

        def interrupted():
            with runner.attempt.timing.measure("division", "prepare"):
                pass
            raise RuntimeError("fixture failure")

        with patch.object(runner, "physical", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "fixture failure"):
                runner.run()
        self.assertFalse((runner.out / "report.json").exists())
        failure = read_json(runner.attempt.directory / "failure.json")
        self.assertFalse(failure["stages"]["division"]["outputs_complete"])
        self.assertTrue(failure["stages"]["division"]["timing_complete"])
        self.assertNotIn("package", failure["stages"])

    def test_corrupt_physical_report_cannot_hide_the_original_failure(self):
        runner = self.new_runner()

        def fail_physical():
            report = runner.out / "physical" / "report.json"
            report.parent.mkdir()
            report.write_text('{"malformed":')
            raise RuntimeError("fixture stage failed")

        with patch.object(
            runner, "physical", side_effect=fail_physical
        ):
            with self.assertRaisesRegex(RuntimeError, "fixture stage failed"):
                runner.run()
        self.assertFalse((runner.out / "report.json").exists())
        self.assertEqual(
            read_json(runner.attempt.directory / "failure.json")["status"], "incomplete"
        )

    def prepare_raw_sources(self):
        grid = {"width": 8, "height": 4, "west": -180, "north": 90, "step": 45}
        raw = self.inputs / "raw"
        raw.mkdir()
        land_file = write_json(
            raw / "land.geojson",
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {},
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [
                                [[-180, 90], [-45, 90], [-45, 0], [-180, 0], [-180, 90]]
                            ],
                        },
                    }
                ],
            },
        )
        coastline_source = r2_file_pin(land_file)
        cache_fixture_file(self.inputs, land_file, coastline_source)
        land = {
            "schema": "land-raster-candidate-v1",
            "selection_notes": "synthetic",
            "strip_rows": 2,
            "land": [
                {
                    "dataset": coastline_source["r2_key"],
                    "where": None,
                    "files": [coastline_source],
                }
            ],
        }
        water = {
            "schema": "water-shard-candidate-v2",
            "tile_size": 4,
            "selection_notes": "synthetic",
        }
        geometry = bytes(
            ogr.CreateGeometryFromWkt(
                "POLYGON ((-180 90,-135 90,-135 45,-180 45,-180 90))"
            ).ExportToWkb()
        )
        table = pa.Table.from_pylist(
            [
                {
                    "id": "lake",
                    "subtype": "lake",
                    "class": "lake",
                    "sources": [{"property": "", "dataset": "OpenStreetMap"}],
                    "geometry": geometry,
                }
            ]
        )
        table = table.replace_schema_metadata(
            {
                b"geo": json.dumps(
                    {
                        "primary_column": "geometry",
                        "columns": {"geometry": {"encoding": "WKB"}},
                    }
                ).encode()
            }
        )
        shard = raw / "water.parquet"
        pq.write_table(table, shard)
        water_source = r2_file_pin(shard)
        cache_fixture_file(self.inputs, shard, water_source)
        self.cfg["grid"] = grid
        self.cfg["sources"] = dict(
            land_config=land,
            inland_water=dict(
                **water,
                file_count=1,
                files=[water_source],
            ),
        )
        self.cfg["physical_controls"] = {
            "minimum_free_bytes": 0,
            "max_parallel_shards": 1,
        }

    def test_actual_raw_sources_to_fresh_components_in_process(self):
        self.prepare_raw_sources()
        grid = self.cfg["grid"]
        runner = self.make()
        with (
            patch.object(
                physical_build.land, "run", wraps=physical_build.land.run
            ) as land_run,
            patch.object(
                water_rasterizer, "run", wraps=water_rasterizer.run
            ) as water_run,
        ):
            physical = runner.physical()
        self.assertIs(land_run.call_args.args[-1], runner.grid)
        self.assertIs(water_run.call_args.args[-1], runner.grid)
        config_path = runner.out / "physical-build-config.json"
        original_config = config_path.read_bytes()
        self.assertEqual(
            read_json(config_path)["land_config"],
            runner.physical_config["land_config"],
        )
        config_path.write_bytes(b"{}")
        with self.assertRaisesRegex(
            ValueError, r"saved build settings differ: .*physical-build-config\.json"
        ):
            runner.physical()
        config_path.write_bytes(original_config)
        reused = pipeline.Pipeline(
            Path(runner.config_pin["path"]),
            self.root / "reused",
            cache_dir=self.inputs,
            reuse_from=runner.out,
        )
        self.enterContext(open_prepared_pipeline(reused))
        producer_report = (physical / "report.json").read_bytes()
        with patch.object(
            pipeline,
            "PhysicalBuild",
            side_effect=AssertionError("physical outputs must be reused"),
        ):
            self.assertEqual(reused.physical(), physical)
        self.assertEqual(
            reused.identity["physical_reuse"]["source_run"], str(runner.out)
        )
        self.assertEqual(
            pipeline.physical_reference(reused.out, runner.physical_config)[
                "source_run"
            ],
            str(runner.out),
        )
        self.assertEqual((physical / "report.json").read_bytes(), producer_report)
        current = runner.physical_config
        for section, changes in (
            ("land_config", {"selection_notes": "Same coastline"}),
            ("inland_water", {"batch_size": 7}),
        ):
            with self.subTest(section=section):
                changed = dict(current, **{section: dict(current[section], **changes)})
                with self.assertRaisesRegex(
                    ValueError, f"physical input differs.*{section}"
                ):
                    pipeline.physical_reference(runner.out, changed)
        shorter_sources = dict(
            runner.physical_config, grid={**grid, "height": grid["height"] - 1}
        )
        with self.assertRaisesRegex(
            ValueError, "physical reuse requires the same grid"
        ):
            pipeline.physical_reference(runner.out, shorter_sources)
        runs_path = physical / "runs.u32le"
        original = runs_path.read_bytes()
        runs_path.write_bytes(original + b"changed")
        with self.assertRaisesRegex(ValueError, "checkpoint/input hash mismatch"):
            reused.physical()
        runs_path.write_bytes(original)
        source_report = physical.parent / "report.json"
        saved = read_json(source_report)
        legacy = dict(saved)
        pins = legacy.pop("component_files")
        self.assertEqual(
            {Path(pin["path"]).name for pin in pins},
            {"dry-land.zip", "landmass.zip", "source-index.npz"},
        )
        other = dict(pins[0], path=str(self.root / "elsewhere" / "dry-land.zip"))
        for report in (
            legacy,
            dict(saved, component_files=pins[1:]),
            dict(saved, component_files=[other, *pins[1:]]),
        ):
            source_report.write_bytes(json_bytes(report))
            with self.assertRaisesRegex(ValueError, "rebuild the physical grid"):
                pipeline.physical_reference(runner.out, runner.physical_config)
        source_report.write_bytes(json_bytes(saved))
        dry_land_archive = physical.parent / "components/dry-land.zip"
        original = dry_land_archive.read_bytes()
        dry_land_archive.write_bytes(original + b"changed")
        with self.assertRaisesRegex(ValueError, "checkpoint/input hash mismatch"):
            reused.physical()
        dry_land_archive.write_bytes(original)
        (physical / "physical-dry.tif").unlink()
        self.assertEqual(reused.physical(), physical)
        components = runner.out / "components"
        component_grid_dimensions = Grid(**grid)
        build_components(
            component_grid_dimensions,
            physical,
            components,
            included_cell_code=LAND_CELL_CODE,
        )
        with ComponentGrid(components, component_grid_dimensions) as component_grid:
            self.assertEqual(sum(component_grid.cell_counts_by_component.values()), 5)
        np.testing.assert_array_equal(
            np.fromfile(physical / "rows.u32le", dtype="<u4"), [0, 3, 5, 6, 7]
        )
        self.assertEqual(
            runner.attempt.timing.summary()["physical"]["source_download_elapsed_seconds"],
            0,
        )
        config_path.unlink()
        with self.assertRaisesRegex(FileNotFoundError, r"physical-build-config\.json"):
            pipeline.physical_reference(runner.out, runner.physical_config)

    def test_cold_zip_cache_matches_warm_direct_objects_in_another_root(
        self,
    ):
        self.prepare_raw_sources()
        self.cfg.pop("selection_notes", None)
        self.cfg["sources"]["land_config"].pop("selection_notes")
        self.cfg["sources"]["inland_water"].pop("selection_notes")
        local = self.make()
        local_physical = local.physical()
        local_components = local.out / "components"
        build_components(
            local.grid,
            local_physical,
            local_components,
            included_cell_code=LAND_CELL_CODE,
        )
        coastline = (self.inputs / "raw/land.geojson").read_bytes()
        zipped = io.BytesIO()
        with zipfile.ZipFile(zipped, "w") as archive:
            archive.writestr("land/land.geojson", coastline)
        payloads = {
            "sources/land.zip": zipped.getvalue(),
            "sources/water.parquet": (self.inputs / "raw/water.parquet").read_bytes(),
        }
        land_source = dict(
            archive=self.cloud(payloads["sources/land.zip"], "sources/land.zip"),
            member="land/land.geojson",
            sha256=hashlib.sha256(coastline).hexdigest(),
            size_bytes=len(coastline),
        )
        land = dict(self.cfg["sources"]["land_config"])
        land["land"] = [
            {"dataset": land_source["member"], "where": None, "files": [land_source]}
        ]
        water_source = self.cloud(
            payloads["sources/water.parquet"], "sources/water.parquet"
        )
        manifest = {
            "file_count": 1,
            "files": [
                {
                    "sha256": water_source["sha256"],
                    "size_bytes": water_source["size_bytes"],
                    "r2_bucket": water_source["r2_bucket"],
                    "r2_key": water_source["r2_key"],
                }
            ],
        }
        cfg = {
            **self.cfg,
            "sources": dict(
                land_config=land,
                inland_water=self.cfg["sources"]["inland_water"] | manifest,
            ),
        }
        config = write_json(self.inputs / "single-cloud-config.json", cfg)
        calls = []
        with self.fake_r2(payloads, calls):
            other = self.root / "another-computer"
            other.mkdir()
            runner = pipeline.Pipeline(config, other / "run", cache_dir=other / "inputs")
            self.enterContext(open_prepared_pipeline(runner))
            self.assertEqual(calls, [])
            self.assertFalse((other / "inputs").exists())
            physical = runner.physical()
        land_settings = read_json(runner.out / "physical/configs/land.json")
        self.assertEqual(set(land_settings["land"][0]["files"][0]), {"path", "sha256"})
        report = read_json(runner.out / "physical/report.json")
        self.assertEqual(report["downloaded_shard_count"], 1)
        self.assertGreater(
            runner.attempt.timing.summary()["physical"]["source_download_elapsed_seconds"], 0
        )
        source_cache = self.make_cache(other / "inputs")
        source_cache.path(land_source).unlink()
        source_cache.path(land_source["archive"]).unlink()
        with patch.object(
            r2,
            "make_r2_client",
            side_effect=AssertionError("reuse must not open an R2 client"),
        ):
            reused = pipeline.Pipeline(
                config, other / "reused", cache_dir=other / "inputs", reuse_from=runner.out
            )
            self.enterContext(open_prepared_pipeline(reused))
            self.assertEqual(reused.physical(), physical)
        components = runner.out / "components"
        build_components(
            Grid(**cfg["grid"]), physical, components, included_cell_code=LAND_CELL_CODE
        )
        for local, cloud in [
            (local_physical, physical),
            (local_components, components),
        ]:
            self.assertEqual(
                sha256_file(row_index_path(local)), sha256_file(row_index_path(cloud))
            )
            self.assertEqual(
                sha256_file(local / "runs.u32le"), sha256_file(cloud / "runs.u32le")
            )
        self.assertEqual(calls, ["sources/land.zip", "sources/water.parquet"])
        # Reusing intact tiles stays offline. A later polygon cut restores
        # only the missing coastline, then verifies its original pin.
        calls.clear()
        with self.fake_r2(payloads, calls), ExitStack() as stack:
            sources = LandSources.from_build(physical.parent, RunFilePins(), stack)
            self.assertEqual(Path(sources.coastline[0]["dataset"]).read_bytes(), coastline)
        self.assertEqual(calls, ["sources/land.zip"])
        source_cache.path(land_source).write_bytes(b"wrong file")
        with ExitStack() as stack, self.assertRaisesRegex(ValueError, "digest mismatch"):
            LandSources.from_build(physical.parent, RunFilePins(), stack)


if __name__ == "__main__":
    unittest.main()
