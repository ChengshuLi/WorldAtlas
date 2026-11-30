"""Share progress output and cancellation with a stage's worker threads."""

import signal
import sys
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from types import FrameType

_stage_cancellation: ContextVar[threading.Event | None] = ContextVar(
    'map_build_stage_cancellation', default=None
)
_progress_lock = threading.Lock()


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
