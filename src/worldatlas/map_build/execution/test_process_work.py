"""Verify failure handling and single-journal timing across processes."""

import os
import signal
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from worldatlas.map_build.execution.control import cancellation_context
from worldatlas.map_build.execution.journal import verify_anchor
from worldatlas.map_build.execution.process_work import run_in_process
from worldatlas.map_build.execution.timing import Timing


def fail_in_checkpoint(timing):
    with timing.measure("division", "failing-parent"):
        raise ValueError("invalid parent")


def exit_without_result(timing):
    os._exit(2)


def wait_for_cancellation(timing):
    with timing.measure("division", "cancelled-parent"):
        timing.event({"event": "test-ready"})
        signal.pause()


def record_from_child(timing):
    with timing.measure("division", "completed-parent"):
        timing.event({"event": "test-worker", "pid": os.getpid()})
    return os.getpid(), timing.anchor()


class ProcessWorkTest(unittest.TestCase):
    def test_child_uses_a_separate_interpreter_and_the_same_journal(self):
        with (
            tempfile.TemporaryDirectory() as work,
            closing(Timing(Path(work) / "timing.jsonl")) as timing,
        ):
            pid, anchor = run_in_process(record_from_child, timing)
            self.assertNotEqual(pid, os.getpid())
            self.assertEqual(timing.records[-2]["pid"], pid)
            self.assertEqual(timing.records[-1]["event"], "complete")
            verify_anchor(anchor, timing.path)


    def test_child_errors_remain_visible_in_the_journal(self):
        with (
            tempfile.TemporaryDirectory() as work,
            closing(Timing(Path(work) / "timing.jsonl")) as timing,
        ):
            with self.assertRaisesRegex(ValueError, "invalid parent"):
                run_in_process(fail_in_checkpoint, timing)
            self.assertEqual(timing.records[-1]["event"], "failed")
            self.assertEqual(timing.records[-1]["id"], "division/failing-parent")
            with self.assertRaisesRegex(RuntimeError, "exited without returning"):
                run_in_process(exit_without_result, timing)

    def test_cancellation_stops_child_and_ends_its_interval(self):
        with (
            tempfile.TemporaryDirectory() as work,
            closing(Timing(Path(work) / "timing.jsonl")) as timing,
        ):
            cancelled = threading.Event()
            record = timing.event

            def record_and_cancel(event):
                record(event)
                if event["event"] == "test-ready":
                    cancelled.set()

            with (
                patch.object(timing, "event", side_effect=record_and_cancel),
                cancellation_context(cancelled),
                self.assertRaises(InterruptedError),
            ):
                run_in_process(wait_for_cancellation, timing)
            self.assertEqual(timing.records[-1]["event"], "failed")
            self.assertEqual(timing.records[-1]["id"], "division/cancelled-parent")
