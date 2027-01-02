"""Resume validates selected data and outputs while trusting code changes."""

from base64 import b64encode
import gzip
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from worldatlas.map_build import build as pipeline
from worldatlas.map_build.execution import runtime
from worldatlas.map_build.inputs.selection import read_saved_build_selection
from worldatlas.map_build.test_support import open_prepared_pipeline, r2_file_pin, selection
from worldatlas.shared.files import json_bytes, pin_file, read_json, write_json
from worldatlas.shared.runtime import runtime_identity


class ExecutorResumeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        inputs = self.root / "inputs"
        inputs.mkdir()
        self.source = inputs / "source.bin"
        self.source.write_bytes(b"final-output\x00\x01\x02")
        source = r2_file_pin(self.source)
        cfg = {
            "schema": "worldatlas-end-to-end-pipeline-v4",
            "display_colors": {"water_rgb": [60, 98, 120], "unbuilt_land_rgb": [227, 222, 210]},
            "grid": dict(width=36, height=18, step=10),
            "sources": {
                "land_config": {
                    "land": [
                        {
                            "dataset": source["r2_key"],
                            "files": [source],
                            "where": None,
                        }
                    ]
                },
                "inland_water": {
                    "file_count": 1,
                    "files": [dict(source, r2_key="water.parquet")],
                },
            },
        }
        self.config = write_json(inputs / "request.json", cfg)
        self.saved_selection = write_json(inputs / "selection.json", selection())
        self.out = self.root / "run"

    def runner(self, resume=False):
        return pipeline.Pipeline(
            self.config, self.out, cache_dir=self.root / "inputs",
            resume=resume, selection=None if resume else self.saved_selection,
        )

    def finish_setup(self, resume=False):
        runner = self.runner(resume)
        with open_prepared_pipeline(runner):
            pass
        return runner

    def test_changed_completed_output_fails_before_reuse(self):
        first = self.runner()
        with open_prepared_pipeline(first):
            self.execute(first)
        (self.out / "result/result.bin").write_bytes(b"changed")
        attempts = self.out / "attempts"
        with self.assertRaisesRegex(ValueError, "output changed"):
            self.runner(resume=True).run()
        failed_attempt, = set(attempts.iterdir()) - {first.attempt.directory}
        self.assert_setup_failed(failed_attempt)

    def assert_setup_failed(self, attempt):
        lines = (self.out / "timing-events.jsonl").read_text().splitlines()
        event = json.loads(lines[-1])
        self.assertEqual(event["id"], "setup/stage-total")
        self.assertEqual(event["event"], "failed")
        self.assertEqual(event["attempt"], attempt.name)

    def test_changed_computational_runtime_stops_resume_during_setup(self):
        first = self.runner()
        with open_prepared_pipeline(first):
            self.execute(first)
        changed = runtime_identity()
        changed["numpy"] = "other-release"
        changed["proj_database"]["sha256"] = "0" * 64
        resumed = self.runner(resume=True)
        with (
            patch.object(runtime, "runtime_identity", return_value=changed),
            patch.object(resumed, "physical") as physical,
            self.assertRaisesRegex(ValueError, "numpy .*other-release.*proj_database"),
        ):
            resumed.run()
        physical.assert_not_called()
        self.assert_setup_failed(resumed.attempt.directory)

    def test_relocated_runtime_and_storage_updates_reuse_completed_work(self):
        first = self.runner()
        with open_prepared_pipeline(first):
            result = self.execute(first)
        moved = runtime_identity()
        moved["executable"]["path"] = "/moved/python"
        moved["proj_database"]["path"] = "/moved/proj.db"
        moved["boto3"] = moved["psycopg"] = "other-release"
        resumed = self.runner(resume=True)
        with (
            patch.object(runtime, "runtime_identity", return_value=moved),
            open_prepared_pipeline(resumed),
        ):
            self.assertEqual(self.execute(resumed), result)
        self.assertEqual(read_json(resumed.attempt.directory / "producer.json")["runtime"], moved)

    def test_changed_input_pin_fails_before_reuse(self):
        first = self.runner()
        with open_prepared_pipeline(first):
            self.execute(first)
        self.source.write_bytes(b"changed input")
        with self.assertRaisesRegex(ValueError, "checkpoint/input hash mismatch"):
            self.runner(resume=True).run()

    def test_lost_timing_prefix_is_rejected_before_checkpoint_reuse(self):
        first = self.runner()
        with open_prepared_pipeline(first):
            self.execute(first)
        journal = self.out / "timing-events.jsonl"
        journal.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "timing journal lost"):
            self.runner(resume=True).run()
        self.assertEqual(list((self.out / "attempts").iterdir()), [first.attempt.directory])
        self.assertEqual(journal.read_bytes(), b"")

    def test_changed_code_is_recorded_and_resume_keeps_the_original_identity(self):
        first = self.finish_setup()
        self.assertEqual(
            (self.out / "build-config.json").read_bytes(), self.config.read_bytes()
        )
        identity_path = self.out / "run-identity.json"
        identity = read_json(identity_path)
        for key in ("code", "repository", "runtime", "runtime_paths", "scripts_root"):
            self.assertNotIn(key, identity)
        original = pin_file(identity_path)
        capture_source = runtime.capture_source

        def capture_with_new_file(package):
            snapshot = capture_source(package)
            snapshot["files"]["src/worldatlas/changed.py"] = b64encode(
                b"# A source file added between attempts.\n"
            ).decode("ascii")
            return snapshot

        with patch.object(runtime, "capture_source", side_effect=capture_with_new_file):
            resumed = self.finish_setup(resume=True)
        self.assertEqual(pin_file(identity_path), original)
        first_producer = read_json(first.attempt.directory / "producer.json")
        resumed_producer = read_json(resumed.attempt.directory / "producer.json")
        self.assertEqual(resumed_producer["runtime"], runtime_identity())
        self.assertNotIn("code", resumed_producer)
        self.assertEqual(
            resumed_producer["source_archive"],
            pin_file(resumed.attempt.directory / "source-code.json.gz"),
        )
        self.assertNotEqual(
            first_producer["source_archive"]["sha256"],
            resumed_producer["source_archive"]["sha256"],
        )

    def test_resume_rejects_an_earlier_run_identity_before_opening_an_attempt(self):
        first = self.finish_setup()
        identity = self.out / "run-identity.json"
        journal = self.out / "timing-events.jsonl"
        original_journal = journal.read_bytes()
        identity.write_bytes(json_bytes(read_json(identity) | {"schema": "worldatlas-end-to-end-run-identity-v1"}))
        with self.assertRaisesRegex(ValueError, "original checkpoint format"):
            self.runner(resume=True).run()
        self.assertEqual(list((self.out / "attempts").iterdir()), [first.attempt.directory])
        self.assertEqual(journal.read_bytes(), original_journal)

    def test_two_live_runners_cannot_resume_same_run(self):
        with open_prepared_pipeline(self.runner()):
            with self.assertRaisesRegex(ValueError, "another pipeline runner"):
                self.runner(resume=True).run()

    def test_saved_build_configuration_must_match_on_resume(self):
        first = self.finish_setup()
        (self.out / "build-config.json").write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "saved build configuration changed"):
            self.runner(resume=True).run()
        failed_attempt, = set((self.out / "attempts").iterdir()) - {first.attempt.directory}
        self.assert_setup_failed(failed_attempt)

    def test_saved_geographic_selection_must_match_on_resume(self):
        first = self.finish_setup()
        selection_path = self.out / "input-selection.json.gz"
        saved_selection = read_saved_build_selection(selection_path)
        saved_selection["geography"]["entities"][0]["name"] = "Renamed World"
        selection_path.write_bytes(gzip.compress(json_bytes(saved_selection)))

        with self.assertRaisesRegex(ValueError, "input selection or output identity changed"):
            self.runner(resume=True).run()
        failed_attempt, = set((self.out / "attempts").iterdir()) - {first.attempt.directory}
        self.assert_setup_failed(failed_attempt)

    def test_resume_requires_timing_log_even_before_first_checkpoint(self):
        self.finish_setup()
        journal = self.out / "timing-events.jsonl"
        journal.unlink()

        with self.assertRaisesRegex(FileNotFoundError, r"timing-events\.jsonl"):
            self.runner(resume=True).run()
        self.assertFalse(journal.exists())

    def test_corrupt_unsealed_timing_releases_the_run_lock(self):
        self.finish_setup()
        journal = self.out / "timing-events.jsonl"
        prior = journal.read_bytes()
        journal.write_bytes(prior + b'bad JSON\n{"event": "attempt"}\n')
        with self.assertRaisesRegex(ValueError, "invalid timing journal before final"):
            self.runner(resume=True).run()
        journal.write_bytes(prior)
        self.finish_setup(resume=True)

    def test_each_failed_attempt_keeps_its_own_failure_report(self):
        first = self.runner()
        with (
            patch.object(first, "physical", side_effect=ValueError("first failure")),
            self.assertRaisesRegex(ValueError, "first failure"),
        ):
            first.run()
        first_failure = first.attempt.directory / "failure.json"
        first_report = first_failure.read_bytes()

        snapshot_failure = self.runner(resume=True)
        with (
            patch.object(runtime, "capture_source", side_effect=OSError("snapshot failed")),
            patch.object(snapshot_failure, "_prepare_build_inputs") as prepare_inputs,
            self.assertRaisesRegex(OSError, "snapshot failed"),
        ):
            snapshot_failure.run()
        prepare_inputs.assert_not_called()
        failed_setup = snapshot_failure.attempt.directory
        self.assert_setup_failed(failed_setup)
        self.assertEqual(read_json(failed_setup / "failure.json")["status"], "incomplete")

        resumed = self.runner(resume=True)
        with (
            patch.object(resumed, "physical", side_effect=ValueError("second failure")),
            self.assertRaisesRegex(ValueError, "second failure"),
        ):
            resumed.run()
        resumed_failure = resumed.attempt.directory / "failure.json"
        summary = resumed.attempt.timing.summary()["setup"]
        self.assertTrue(summary["timing_complete"])
        self.assertEqual(summary["interrupted_interval_details"], [])
        self.assertEqual(read_json(resumed_failure)["status"], "incomplete")
        self.assertEqual(first_failure.read_bytes(), first_report)
        self.assertFalse((self.out / "failure.json").exists())

    def execute(self, runner):
        output = self.out / "result"

        def calculate():
            output.mkdir()
            (output / "result.bin").write_bytes(self.source.read_bytes())
            return {"directory": str(output)}

        return runner.attempt.checkpoints.run_function(
            "fixture-stage",
            "water",
            calculate,
            timing=runner.attempt.timing,
            inputs=[pin_file(self.source)],
            outputs=[output],
        )
