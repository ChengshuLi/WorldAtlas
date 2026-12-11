"""Run CPU work in a child process while the build retains its timing journal."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from multiprocessing import get_context
from multiprocessing.connection import Connection
from traceback import format_exc
from typing import Literal, cast

from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.execution.journal import JournalAnchor
from worldatlas.map_build.execution.timing import CheckpointTiming, TimingKind
from worldatlas.shared.files import JSONValue

type TimingRequest = (
    tuple[Literal["event"], dict[str, JSONValue]]
    | tuple[Literal["anchor"]]
    | tuple[Literal["start"], str, str, TimingKind]
    | tuple[Literal["finish"], BaseException | None]
)
type WorkerMessage[Result] = (
    TimingRequest
    | tuple[Literal["result"], Result]
    | tuple[Literal["error"], BaseException]
)


class WorkerTiming:
    """Send timing events to the process that owns the journal."""

    def __init__(self, connection: Connection) -> None:
        """Use the child's end of the connection to the build."""
        self.connection = connection

    def _request(self, request: TimingRequest) -> JournalAnchor | None:
        """Wait for the build to persist the timing request before proceeding.

        Args:
            request: Timing action to perform in the build process.

        Returns:
            The journal prefix for an anchor request or None for other actions.
        """
        self.connection.send(request)
        return self.connection.recv()

    def event(self, value: dict[str, JSONValue]) -> None:
        """Append an event to the shared timing journal."""
        self._request(("event", value))

    def anchor(self) -> JournalAnchor:
        """Seal the shared journal for a checkpoint record.

        Returns:
            Byte length and SHA-256 of the current journal prefix.
        """
        return cast(JournalAnchor, self._request(("anchor",)))

    @contextmanager
    def measure(
        self, stage_name: str, work_name: str, *, timing_kind: TimingKind = "processing"
    ) -> Iterator[None]:
        """Record work in the shared journal, including failures."""
        self._request(("start", stage_name, work_name, timing_kind))
        try:
            yield
        except BaseException:
            # Keep the real exception and traceback in the worker's checkpoint.
            self._request(("finish", RuntimeError("worker task failed")))
            raise
        else:
            self._request(("finish", None))


def _run_child[Result](
    operation: Callable[[CheckpointTiming], Result], connection: Connection
) -> None:
    """Send the result or error of a CPU task back to the build."""
    with connection:
        try:
            result = operation(WorkerTiming(connection))
        except BaseException as error:
            error.add_note(format_exc())
            connection.send(("error", error))
        else:
            connection.send(("result", result))


def run_in_process[Result](
    operation: Callable[[CheckpointTiming], Result], timing: CheckpointTiming
) -> Result:
    """Run a picklable operation in its own Python interpreter.

    Args:
        operation: Work whose outputs are separate from other active tasks.
        timing: Build-owned recorder for the worker's checkpoint events.

    Returns:
        The value returned by the child process.

    Raises:
        BaseException: The child operation failed or the build was interrupted.
    """
    context = get_context("spawn")
    parent_connection, child_connection = context.Pipe()
    with parent_connection, child_connection:
        process = context.Process(target=_run_child, args=(operation, child_connection))
        process.start()
        child_connection.close()
        measurements: list[AbstractContextManager[None]] = []
        try:
            while True:
                check_cancelled()
                if not parent_connection.poll(0.1):
                    continue
                try:
                    message: WorkerMessage[Result] = parent_connection.recv()
                except EOFError as error:
                    raise RuntimeError(
                        "worker exited without returning a result"
                    ) from error
                match message:
                    case ("event", value):
                        timing.event(value)
                        parent_connection.send(None)
                    case ("anchor",):
                        parent_connection.send(timing.anchor())
                    case ("start", stage, name, kind):
                        measurement = timing.measure(stage, name, timing_kind=kind)
                        measurement.__enter__()
                        measurements.append(measurement)
                        parent_connection.send(None)
                    case ("finish", error):
                        measurement = measurements.pop()
                        measurement.__exit__(
                            None if error is None else type(error), error, None
                        )
                        parent_connection.send(None)
                    case outcome:  # The child returned a result or error.
                        break
        except BaseException as error:
            # A killed worker leaves its admitted checkpoint for resume. Only
            # the build process writes journal entries, even during cancellation.
            process.terminate()
            for measurement in reversed(measurements):
                measurement.__exit__(type(error), error, error.__traceback__)
            raise
        finally:
            process.join()
            process.close()
        if outcome[0] == "error":
            raise outcome[1]
        return outcome[1]
