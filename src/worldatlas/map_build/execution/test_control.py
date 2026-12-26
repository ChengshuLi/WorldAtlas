from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from contextlib import redirect_stderr
import io
import threading
import unittest

from worldatlas.map_build.execution.control import (
    cancellation_context,
    check_cancelled,
    emit_progress,
    run_threaded,
)


class StageControlTests(unittest.TestCase):
    def test_worker_observes_cancellation_and_the_context_is_released(self):
        cancelled = threading.Event()
        log = io.StringIO()
        with (
            redirect_stderr(log),
            cancellation_context(cancelled),
            ThreadPoolExecutor(1) as workers,
        ):
            workers.submit(copy_context().run, emit_progress, 'started').result()
            cancelled.set()
            with self.assertRaises(InterruptedError):
                workers.submit(copy_context().run, check_cancelled).result()
        self.assertEqual(log.getvalue(), 'started\n')
        check_cancelled()

    def test_only_one_level_uses_the_thread_budget(self):
        caller = threading.get_ident()
        barrier = threading.Barrier(2)

        def rule(name):
            thread = threading.get_ident()
            barrier.wait(timeout=5)
            tiles = run_threaded(lambda _: threading.get_ident(), [1, 2], 2)
            self.assertEqual(tiles, [thread, thread])
            return name, thread

        for _ in range(2):
            results = run_threaded(rule, ["west", "east"], 2)
            self.assertEqual([name for name, _ in results], ["west", "east"])
            self.assertEqual(len({thread for _, thread in results} | {caller}), 3)

    def test_worker_stops_queue_and_preserves_first_failure_during_submission(self):
        busy = threading.Event()
        started = []
        failure = ValueError("invalid cut")
        with cancellation_context() as cancelled:
            def work(item):
                started.append(item)
                if item == 0:
                    busy.set()
                    self.assertTrue(cancelled.wait(timeout=5))
                    raise RuntimeError("secondary failure")
                self.assertTrue(busy.wait(timeout=5))
                raise failure

            class Jobs(list):
                def __iter__(self):
                    yield 0
                    yield 1
                    # The coordinator is still submitting. Only the failed
                    # worker can wake its peer and stop the remaining job.
                    if not cancelled.wait(timeout=5):
                        raise AssertionError("worker did not cancel its peers")
                    yield 2

            with self.assertRaises(ValueError) as raised:
                run_threaded(work, Jobs([0, 1, 2]), 2)
            self.assertIs(raised.exception, failure)
            self.assertCountEqual(started, [0, 1])

    def test_cancelled_serial_job_never_starts(self):
        with cancellation_context() as cancelled:
            cancelled.set()
            with self.assertRaises(InterruptedError):
                run_threaded(self.fail, ["cancelled job started"], 1)

    def test_progress_can_be_printed_outside_a_worker_context(self):
        log = io.StringIO()
        with redirect_stderr(log):
            emit_progress('started')
        self.assertEqual(log.getvalue(), 'started\n')
