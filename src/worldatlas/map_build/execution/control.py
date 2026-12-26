"""Share progress output and cancellation with a stage's worker threads."""

import signal
import sys
import threading
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from types import FrameType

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
    """Share the worker budget between independent rules and their tiles.

    A single rule can use the threads for tiles. Inside a concurrent rule
    each tile runs inline so the two levels never multiply the worker count.

    Returns:
        Results in input order. A failure cancels peers and propagates the
        original error even if a peer reports cancellation first.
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
        futures = [pool.submit(context.copy().run, run, item) for item in items]
        try:
            # Observe failures immediately, even if the first job is still
            # running. Merge results in input order regardless of scheduling.
            for future in as_completed(futures):
                future.result()
        except BaseException:
            cancelled.set()
            for future in futures:
                future.cancel()
            raise
        return [future.result() for future in futures]
