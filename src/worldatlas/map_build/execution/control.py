"""Share worker defaults, progress output and cancellation across build stages."""

import os
import signal
import sys
import threading
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from types import FrameType

DEFAULT_WORKERS = os.process_cpu_count() or 1

_stage_cancellation: ContextVar[threading.Event | None] = ContextVar(
    'map_build_stage_cancellation', default=None
)
_progress_lock = threading.Lock()
_in_worker: ContextVar[bool] = ContextVar("map_build_thread_worker", default=False)


def install_build_stop_handlers(request_cancel: Callable[[], None]) -> None:
    """Install the build command's Ctrl+C and SIGTERM handlers.

    Call from the main thread of the command-line process.

    Args:
        request_cancel: Callback that tells the workers to stop at their next check.
    """

    def stop(signum: int, frame: FrameType | None) -> None:
        """Ask workers to stop and interrupt the command's main thread.

        Args:
            signum: Signal number received by the command.
            frame: Python frame supplied by the signal handler.

        Raises:
            KeyboardInterrupt: Exit the command through its cleanup code.
        """
        request_cancel()
        raise KeyboardInterrupt(f'interrupted by signal {signum}')

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)


@contextmanager
def cancellation_context(
    cancelled: threading.Event | None = None,
) -> Generator[threading.Event]:
    """Share a cancellation flag with the workers in this block.

    Args:
        cancelled: Event to use. Inherit the active event or create one when
            omitted.

    Yields:
        Event that workers can check to see whether to stop.
    """
    if cancelled is None:
        cancelled = _stage_cancellation.get() or threading.Event()
    token = _stage_cancellation.set(cancelled)
    try:
        yield cancelled
    finally:
        _stage_cancellation.reset(token)


def emit_progress(message: str) -> None:
    """Print progress to stderr immediately without interleaving messages.

    Args:
        message: Progress message to print.
    """
    with _progress_lock:
        print(message, file=sys.stderr, flush=True)


def check_cancelled() -> None:
    """Stop the current calculation when the stage has been cancelled.

    Raises:
        InterruptedError: A cancellation was requested.
    """
    cancelled = _stage_cancellation.get()
    if cancelled is not None and cancelled.is_set():
        raise InterruptedError('pipeline cancelled')


def run_threaded[Item, Result](
    work: Callable[[Item], Result], items: Sequence[Item], workers: int
) -> list[Result]:
    """Apply work to independent items without nesting thread pools.

    Run in the calling thread when there is only one worker or item, or
    when the caller is already a worker in a run_threaded pool.

    For example, the map builder can process tiles in parallel for a single
    rule. When rules run in parallel, each rule processes its tiles sequentially.

    If a worker fails, signal its peers to stop and propagate the original
    error even if a peer reports cancellation first.

    Args:
        work: Function to call once per item.
        items: Inputs in the desired result order.
        workers: Maximum number of worker threads.

    Returns:
        Results in input order.
    """

    def run(item: Item) -> Result:
        """Run a single job after checking the shared stop flag.

        Returns:
            The result of the supplied operation.
        """
        check_cancelled()
        return work(item)

    if workers == 1 or len(items) <= 1 or _in_worker.get():
        return list(map(run, items))

    with (
        cancellation_context() as cancelled,
        ThreadPoolExecutor(max_workers=workers) as pool,
    ):
        # Each worker receives an independent copy with the same stop flag.
        # Mark only those copies so later groups can use the full budget.
        context = copy_context()
        context.run(_in_worker.set, True)
        failure: BaseException | None = None
        failure_lock = threading.Lock()

        def worker(item: Item) -> Result:
            """Signal peers before a failed thread can take another job.

            Returns:
                The job result in its own copy of the caller's context.
            """
            nonlocal failure
            try:
                return context.copy().run(run, item)
            except BaseException as error:
                with failure_lock:
                    if failure is None:
                        failure = error
                        cancelled.set()
                raise

        try:
            # Workers handle cancellation, so results can stay in input order.
            return list(pool.map(worker, items))
        except BaseException as error:
            cancelled.set()
            # An earlier input may have stopped because a later one failed.
            if (
                isinstance(error, Exception)
                and failure is not None
                and failure is not error
            ):
                raise failure from None
            raise
