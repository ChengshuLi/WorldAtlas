"""Run CPU tasks in child processes with one build-owned timing journal."""

from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from multiprocessing import get_context
from multiprocessing.connection import Connection, wait
from multiprocessing.process import BaseProcess
from pickle import PickleError
from threading import Lock
from traceback import format_exc
from typing import Literal, cast

from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.execution.journal import JournalAnchor
from worldatlas.map_build.execution.runtime import RunLock
from worldatlas.map_build.execution.timing import (
    TaskTiming,
    Timing,
    TimingKind,
    TimingOutcome,
)
from worldatlas.shared.files import JSONValue

type WorkerMessage[Result] = (
    tuple[Literal["start"], str, str, TimingKind]
    | tuple[Literal["finish"], str, TimingOutcome]
    | tuple[Literal["event"], dict[str, JSONValue]]
    | tuple[Literal["anchor"]]
    | tuple[Literal["result"], Result]
    | tuple[Literal["error"], BaseException]
)


class ProcessTiming:
    """Forward a single worker's timing requests in checkpoint order."""

    def __init__(self, connection: Connection) -> None:
        """Keep the worker's connection to the journal owner."""
        self.connection = connection
        # A process shares one pipe across rule threads. Keep each request
        # and its reply together, but release the lock during the timed work.
        self._lock = Lock()

    def event(self, value: dict[str, JSONValue]) -> None:
        """Send an event for the build to record."""
        with self._lock:
            self.connection.send(("event", value))

    def anchor(self) -> JournalAnchor:
        """Wait until earlier events have been written and the prefix is sealed.

        Returns:
            The confirmed length and SHA-256 of the shared journal prefix.
        """
        with self._lock:
            self.connection.send(("anchor",))
            return cast(JournalAnchor, self.connection.recv())

    @contextmanager
    def measure(
        self, stage_name: str, work_name: str, *, timing_kind: TimingKind = "processing"
    ) -> Iterator[None]:
        """Measure work in the shared journal from the worker's process."""
        with self._lock:
            self.connection.send(("start", stage_name, work_name, timing_kind))
            token: str = self.connection.recv()
        outcome: TimingOutcome = "failed"
        try:
            yield
            outcome = "complete"
        finally:
            with self._lock:
                self.connection.send(("finish", token, outcome))


def _execute[Result](
    operation: Callable[[TaskTiming], Result], connection: Connection, run_lock: RunLock
) -> None:
    """Execute one task while retaining the build lock for the worker."""
    with closing(run_lock), connection:
        # The OS can launch the child before Process.start() returns to the parent.
        # Wait for the coordinator to confirm startup before touching build files.
        try:
            connection.recv()
        except EOFError:
            return
        try:
            result = operation(ProcessTiming(connection))
        except BaseException as error:
            traceback = format_exc()
            error.add_note(traceback)
            try:
                connection.send(("error", error))
            except (PickleError, TypeError, AttributeError):
                # The pipe serializes the whole message before writing it.
                fallback = RuntimeError(f"{type(error).__name__}: {error}")
                fallback.add_note(traceback)
                connection.send(("error", fallback))
        else:
            connection.send(("result", result))


def run_processes[Result](
    operations: Sequence[Callable[[TaskTiming], Result]],
    limit: int,
    timing: Timing,
    *,
    run_lock: RunLock,
) -> list[Result]:
    """Run independent operations and serve their journal requests in the build.

    Args:
        operations: Picklable tasks with separate outputs.
        limit: Positive number of child processes permitted to run together.
        timing: Recorder owned by the build process.
        run_lock: Held run lock to keep until every writer has exited.

    Returns:
        Completed results in the order in which operations were supplied.

    Raises:
        BaseException: A task failed, a worker exited, or the build was stopped.
        ValueError: The process limit is less than one.
    """
    if limit < 1:
        raise ValueError("process limit must be positive")
    context = get_context("spawn")
    pending = iter(enumerate(operations))
    active: dict[Connection, tuple[int, BaseProcess]] = {}
    results: dict[int, Result] = {}
    # All workers stop together, so one set covers their unfinished intervals.
    open_worker_intervals: set[str] = set()
    failed_worker: BaseProcess | None = None
    try:
        while len(results) < len(operations):
            check_cancelled()
            while len(active) < limit and (job := next(pending, None)) is not None:
                index, operation = job
                controller, child = context.Pipe()
                with child:
                    process = context.Process(
                        target=_execute, args=(operation, child, run_lock)
                    )
                    # Cleanup must know about the child before start can be interrupted.
                    active[controller] = (index, process)
                    process.start()
                    # Confirm startup so the child can begin work.
                    controller.send(None)

            for connection in cast(list[Connection], wait(active, timeout=0.1)):
                index, process = active[connection]
                try:
                    message: WorkerMessage[Result] = connection.recv()
                except EOFError:
                    raise RuntimeError(
                        "worker process exited without a result"
                    ) from None
                match message:
                    case ("start", stage, name, kind):
                        token = timing.start_interval(stage, name, kind)
                        open_worker_intervals.add(token)
                        connection.send(token)
                    case ("finish", token, outcome):
                        timing.finish_interval(token, outcome)
                        open_worker_intervals.remove(token)
                    case ("event", event):
                        timing.event(event)
                    case ("anchor",):
                        connection.send(timing.anchor())
                    case ("error", error):
                        failed_worker = process
                        raise error
                    case _:
                        process.join()
                        del active[connection]
                        process.close()
                        connection.close()
                        results[index] = message[1]
    finally:
        # A failed or interrupted start can leave a process without a PID.
        started = [process for _, process in active.values() if process.pid is not None]
        for process in started:
            # The worker that reported the error has finished its task and can exit.
            if process is not failed_worker:
                process.terminate()
        timing.interrupt_intervals(open_worker_intervals)
        for connection in active:
            connection.close()
        for process in started:
            process.join()
        for _, process in active.values():
            process.close()
    return [results[index] for index in range(len(operations))]
