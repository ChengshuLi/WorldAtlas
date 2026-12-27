"""Exercise process scheduling, failure, and the build-owned timing journal."""

import os
import signal
import tempfile
import threading
import unittest
from contextlib import closing
from functools import partial
from multiprocessing import get_context
from multiprocessing.context import SpawnProcess
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import patch

from worldatlas.map_build.execution.control import cancellation_context, run_threaded
from worldatlas.map_build.execution.journal import verify_anchor
from worldatlas.map_build.execution.processes import run_processes
from worldatlas.map_build.execution.runtime import RunLock
from worldatlas.map_build.execution.timing import Timing


def wait_for_file(path):
    end = monotonic() + 5
    while not path.is_file():
        if monotonic() >= end:
            raise RuntimeError(f"worker did not create {path.name}")
        sleep(0.01)


def finish_in_order(name, directory, timing):
    with timing.measure("division", name):
        timing.event({"event": "test-start", "name": name, "pid": os.getpid()})
        (directory / name).touch()
        if name == "first":
            # The third job can only start once the second has returned.
            wait_for_file(directory / "third")
        elif name == "second":
            wait_for_file(directory / "first")
    return name, os.getpid(), timing.anchor()


def concurrent_rules(timing):
    together = threading.Barrier(2)

    def rule(name):
        with timing.measure("division", name):
            together.wait(timeout=5)
            timing.event({"event": "rule-work", "name": name})
            return timing.anchor()

    return run_threaded(rule, ["west", "east"], 2)


def mark_work_started(path, timing):
    path.touch()


def pause_in_rule(ready, timing):
    with timing.measure("division", "running-sibling"):
        timing.event({"event": "test-running", "pid": os.getpid()})
        ready.touch()
        signal.pause()


def fail_after_sibling_starts(ready, timing):
    with timing.measure("division", "bad-rule"):
        wait_for_file(ready)
        raise ValueError("invalid region boundary")


def exit_without_result(timing):
    os._exit(2)


def unpicklable_failure(timing):
    error = ValueError("native failure")
    error.local_callback = lambda: None
    raise error


def hold_run_until_released(directory, timing):
    (directory / "worker-ready").touch()
    wait_for_file(directory / "release-worker")
    os._exit(0)


def launch_locked_worker(directory):
    with (
        closing(RunLock(directory / "run.lock")) as run_lock,
        closing(Timing(directory / "timing.jsonl")) as timing,
    ):
        run_processes(
            [partial(hold_run_until_released, directory)],
            1,
            timing,
            run_lock=run_lock,
        )


class ProcessTests(unittest.TestCase):
    def test_rule_threads_overlap_and_share_one_worker_pipe(self):
        with (
            tempfile.TemporaryDirectory() as work,
            closing(Timing(Path(work) / "timing.jsonl")) as timing,
            closing(RunLock(Path(work) / "run.lock")) as run_lock,
        ):
            (anchors,) = run_processes([concurrent_rules], 1, timing, run_lock=run_lock)
            for anchor in anchors:
                verify_anchor(anchor, timing.path)
            self.assertCountEqual(
                [e["name"] for e in timing.records if e["event"] == "rule-work"],
                ["west", "east"],
            )
            self.assertCountEqual(
                [e["id"] for e in timing.records if e["event"] == "complete"],
                ["division/east", "division/west"],
            )

    def test_worker_holds_run_lock_after_coordinator_is_killed(self):
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            lock_path = directory / "run.lock"
            coordinator = get_context("spawn").Process(
                target=launch_locked_worker, args=(directory,)
            )
            coordinator.start()
            ready = directory / "worker-ready"
            release = directory / "release-worker"
            try:
                wait_for_file(ready)
                coordinator.kill()
                coordinator.join(timeout=5)
                self.assertEqual(coordinator.exitcode, -signal.SIGKILL)
                with self.assertRaisesRegex(ValueError, "another pipeline runner"):
                    with closing(RunLock(lock_path)):
                        self.fail("the next build acquired a lock while a worker could write")

                release.touch()
                deadline = monotonic() + 5
                while True:
                    try:
                        with closing(RunLock(lock_path)):
                            break
                    except ValueError:
                        if monotonic() >= deadline:
                            raise
                        sleep(0.01)
            finally:
                release.touch()
                if coordinator.is_alive():
                    coordinator.kill()
                    coordinator.join(timeout=5)
                coordinator.close()

    def test_jobs_overlap_restore_order_and_share_the_journal(self):
        with (
            tempfile.TemporaryDirectory() as work,
            closing(Timing(Path(work) / "timing.jsonl")) as timing,
            closing(RunLock(Path(work) / "run.lock")) as run_lock,
        ):
            folder = Path(work)
            completed = run_processes(
                [
                    partial(finish_in_order, name, folder)
                    for name in ("first", "second", "third")
                ],
                2,
                timing,
                run_lock=run_lock,
            )
            self.assertEqual(
                [result[0] for result in completed], ["first", "second", "third"]
            )
            self.assertEqual(len({result[1] for result in completed}), 3)
            for _, pid, anchor in completed:
                self.assertNotEqual(pid, os.getpid())
                verify_anchor(anchor, timing.path)
            sequence = [
                record["id"]
                for record in timing.records
                if record["event"] in ("start", "complete")
            ]
            third_start = sequence.index("division/third")
            # A slot can only open after one of the first two workers finishes.
            self.assertGreaterEqual(third_start, 3)
            self.assertTrue((folder / "third").is_file())

    def test_failure_stops_running_worker_and_skips_queued_work(self):
        with (
            tempfile.TemporaryDirectory() as work,
            closing(Timing(Path(work) / "timing.jsonl")) as timing,
            closing(RunLock(Path(work) / "run.lock")) as run_lock,
        ):
            folder = Path(work)
            ready = folder / "running"
            with (
                timing.measure("division", "coordinator"),
                self.assertRaisesRegex(ValueError, "invalid region boundary"),
            ):
                run_processes(
                    [
                        partial(pause_in_rule, ready),
                        partial(fail_after_sibling_starts, ready),
                        partial(finish_in_order, "third", folder),
                    ],
                    2,
                    timing,
                    run_lock=run_lock,
                )
            self.assertFalse((folder / "third").exists())
            events = {r.get("id"): r["event"] for r in timing.records}
            self.assertEqual(events["division/bad-rule"], "failed")
            self.assertEqual(events["division/coordinator"], "complete")
            self.assertEqual(events["division/running-sibling"], "start")
            _, interrupted = timing.interval_details("division")
            self.assertEqual(
                [item["id"] for item in interrupted], ["division/running-sibling"]
            )
            pid = next(r["pid"] for r in timing.records if r["event"] == "test-running")
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_unreported_exit_and_unpicklable_error_are_explained(self):
        with (
            tempfile.TemporaryDirectory() as work,
            closing(Timing(Path(work) / "timing.jsonl")) as timing,
            closing(RunLock(Path(work) / "run.lock")) as run_lock,
        ):
            with self.assertRaisesRegex(RuntimeError, "exited without a result"):
                run_processes([exit_without_result], 1, timing, run_lock=run_lock)
            with self.assertRaisesRegex(
                RuntimeError, "ValueError: native failure"
            ) as error:
                run_processes([unpicklable_failure], 1, timing, run_lock=run_lock)
            self.assertIn("unpicklable_failure", error.exception.__notes__[0])

    def test_invalid_process_limit_and_unpicklable_input_fail_without_hanging(self):
        with (
            tempfile.TemporaryDirectory() as work,
            closing(Timing(Path(work) / "timing.jsonl")) as timing,
            closing(RunLock(Path(work) / "run.lock")) as run_lock,
        ):
            with self.assertRaisesRegex(ValueError, "positive"):
                run_processes([exit_without_result], 0, timing, run_lock=run_lock)
            with self.assertRaisesRegex(
                (AttributeError, TypeError), "pickle|local object"
            ):
                run_processes([lambda _: None], 1, timing, run_lock=run_lock)

    def test_interrupt_during_worker_start_prevents_work_and_reaps_child(self):
        with (
            tempfile.TemporaryDirectory() as work,
            closing(Timing(Path(work) / "timing.jsonl")) as timing,
            closing(RunLock(Path(work) / "run.lock")) as run_lock,
        ):
            start = SpawnProcess.start
            started_pids = []

            def interrupt_after_start(process):
                start(process)
                started_pids.append(process.pid)
                raise KeyboardInterrupt

            work_started = Path(work) / "work-started"
            with (
                patch.object(SpawnProcess, "start", interrupt_after_start),
                # Exercise pipe closure on its own, without killing the child first.
                patch.object(SpawnProcess, "terminate"),
                self.assertRaises(KeyboardInterrupt),
            ):
                run_processes([partial(mark_work_started, work_started)], 1, timing, run_lock=run_lock)

            self.assertFalse(work_started.exists())
            self.assertEqual(len(started_pids), 1)
            with self.assertRaises(ProcessLookupError):
                os.kill(started_pids[0], 0)

    def test_idle_wait_reports_cancellation(self):
        with (
            tempfile.TemporaryDirectory() as work,
            closing(Timing(Path(work) / "timing.jsonl")) as timing,
            closing(RunLock(Path(work) / "run.lock")) as run_lock,
        ):
            ready = Path(work) / "running"

            with cancellation_context() as cancelled:
                record = timing.event

                def stop(event):
                    record(event)
                    if event["event"] == "test-running":
                        cancelled.set()

                with (
                    patch.object(timing, "event", side_effect=stop),
                    self.assertRaises(InterruptedError),
                ):
                    run_processes([partial(pause_in_rule, ready)], 1, timing, run_lock=run_lock)
            self.assertEqual(
                timing.summary()["division"]["interrupted_interval_details"][0]["id"],
                "division/running-sibling",
            )
