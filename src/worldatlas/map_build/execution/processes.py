"""Run CPU tasks in child processes with one build-owned timing journal."""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from multiprocessing import get_context
from multiprocessing.connection import Connection, wait
from multiprocessing.process import BaseProcess
from pickle import PickleError
from traceback import format_exc
from typing import Literal, cast

from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.execution.journal import JournalAnchor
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

    def event(self, value: dict[str, JSONValue]) -> None:
        """Send an event for the build to record."""
        self.connection.send(("event", value))

    def anchor(self) -> JournalAnchor:
        """Wait until earlier events have been written and the prefix is sealed.

        Returns:
            The confirmed length and SHA-256 of the shared journal prefix.
        """
        self.connection.send(("anchor",))
        return cast(JournalAnchor, self.connection.recv())

    @contextmanager
    def measure(
        self, stage_name: str, work_name: str, *, timing_kind: TimingKind = "processing"
    ) -> Iterator[None]:
        """Measure work in the shared journal from the worker's process."""
        self.connection.send(("start", stage_name, work_name, timing_kind))
        token: str = self.connection.recv()
        try:
            yield
        except BaseException:
            self.connection.send(("finish", token, "failed"))
            raise
        else:
            self.connection.send(("finish", token, "complete"))


def _execute[Result](
    operation: Callable[[TaskTiming], Result], connection: Connection
) -> None:
    """Execute one task and send its result or original error to the build."""
    with connection:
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


@dataclass
class _Worker:
    """Keep the process and its unfinished timing intervals together."""

    index: int
    process: BaseProcess
    intervals: set[str] = field(default_factory=set)

    def close(self, connection: Connection) -> None:
        """Release the pipe and handle of a child that has already been reaped."""
        self.process.close()
        connection.close()


def run_processes[Result](
    operations: Sequence[Callable[[TaskTiming], Result]], limit: int, timing: Timing
) -> list[Result]:
    """Run independent operations and serve their journal requests in the build.

    Args:
        operations: Picklable tasks with separate outputs.
        limit: Positive number of child processes permitted to run together.
        timing: Recorder owned by the build process.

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
    active: dict[Connection, _Worker] = {}
    results: dict[int, Result] = {}
    try:
        while len(results) < len(operations):
            check_cancelled()
            while len(active) < limit and (job := next(pending, None)) is not None:
                index, operation = job
                controller, child = context.Pipe()
                with child:
                    process = context.Process(target=_execute, args=(operation, child))
                    try:
                        process.start()
                    except BaseException:
                        controller.close()
                        raise
                active[controller] = _Worker(index, process)

            for connection in cast(list[Connection], wait(active, timeout=0.1)):
                worker = active[connection]
                try:
                    message: WorkerMessage[Result] = connection.recv()
                except EOFError:
                    raise RuntimeError(
                        "division worker exited without a result"
                    ) from None
                match message:
                    case ("start", stage, name, kind):
                        token = timing.start_interval(stage, name, kind)
                        worker.intervals.add(token)
                        connection.send(token)
                    case ("finish", token, outcome):
                        timing.finish_interval(token, outcome)
                        worker.intervals.remove(token)
                    case ("event", event):
                        timing.event(event)
                    case ("anchor",):
                        connection.send(timing.anchor())
                    case _:
                        worker.process.join()
                        del active[connection]
                        worker.close(connection)
                        if message[0] == "error":
                            raise message[1]
                        results[worker.index] = message[1]
    finally:
        for worker in active.values():
            worker.process.terminate()
        for connection, worker in active.items():
            timing.interrupt_intervals(worker.intervals)
            worker.process.join()
            worker.close(connection)
    return [results[index] for index in range(len(operations))]
