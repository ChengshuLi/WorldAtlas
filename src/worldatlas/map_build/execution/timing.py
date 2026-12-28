"""Record build-stage timing and report active work across resume attempts."""

from __future__ import annotations

import math
import threading
import time
import uuid
from collections.abc import Generator, Iterable
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Protocol, Self

from typing_extensions import TypedDict

from worldatlas.map_build.execution.control import emit_progress
from worldatlas.map_build.execution.journal import (
    JournalAnchor,
    append_records,
    journal_anchor,
    read_journal_for_resume,
)
from worldatlas.shared.files import JSONValue, write_bytes_atomic

TIMING_LOG = "timing-events.jsonl"

type TimingKind = Literal["processing", "download", "wall"]


type TimingOutcome = Literal["complete", "failed"]


class TaskTiming(Protocol):
    """Timing operations used by checkpointed work.

    The main process records them directly. A child process sends the same
    requests to the main process, which owns the journal.
    """

    def event(self, value: dict[str, JSONValue]) -> None:
        """Write an event to the run journal."""
        ...

    def anchor(self) -> JournalAnchor:
        """Return the current verified journal prefix."""
        ...

    def measure(
        self, stage_name: str, work_name: str, *, timing_kind: TimingKind = "processing"
    ) -> AbstractContextManager[None]:
        """Measure an operation until it finishes or raises."""
        ...


class InterruptedInterval(TypedDict):
    """Record the portion of interrupted work visible in the journal."""

    attempt: str  # Build attempt that recorded the task's start.
    id: str  # Stage and task label, such as "package/encode".
    # Seconds on this attempt's clock when the task started.
    start_monotonic_seconds: float
    # Seconds on the same clock at the last heartbeat, or at the start.
    last_recorded_monotonic_seconds: float
    # "heartbeat" if one was recorded for the task, otherwise "start".
    last_recorded_event: Literal["start", "heartbeat"]


class StageTiming(TypedDict):
    """Record elapsed seconds and completion for one stage across attempts."""

    # Processing seconds across attempts. A lower bound if timing_complete is false.
    recorded_processing_elapsed_seconds: float
    # Seconds spent only downloading. Overlap with processing counts as processing.
    source_download_elapsed_seconds: float
    outputs_complete: bool  # The log records a successful finish for the stage.
    timing_complete: bool  # Every timed operation has a recorded end.
    # One entry for each timed operation whose end is missing.
    interrupted_interval_details: list[InterruptedInterval]


class TimingReport(TypedDict):
    """Store stage timings and the journal prefix used to calculate them."""

    stages: dict[str, StageTiming]  # Stage names, such as "package", and their totals.
    timing_anchor: JournalAnchor  # Byte count and checksum of the saved log prefix.


def elapsed_union(intervals: Iterable[tuple[float, float]]) -> float:
    """Count seconds covered by one or more time intervals.

    Args:
        intervals: (start, end) pairs from the same clock.

    Returns:
        Elapsed seconds, counting overlaps once. For example, (0, 5) and
        (3, 8) cover eight seconds.

    Raises:
        ValueError: An interval is reversed or contains nonfinite times.
    """
    merged = []
    for start, end in sorted(intervals):
        if not (math.isfinite(start) and math.isfinite(end) and end >= start):
            raise ValueError("invalid processing interval")
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(end, merged[-1][1])
        else:
            merged.append([start, end])
    return sum(end - start for start, end in merged)


def _elapsed_outside(
    intervals: Iterable[tuple[float, float]], excluded: Iterable[tuple[float, float]]
) -> float:
    """Count seconds in the first set of intervals outside the second.

    Args:
        intervals: Time intervals to count.
        excluded: Time intervals to subtract from the first set.

    Returns:
        Elapsed seconds. For example, (0, 10) excluding (2, 8) gives 4.
    """
    events = []
    for start, end in intervals:
        events.extend([(start, 1, 0), (end, -1, 0)])
    for start, end in excluded:
        events.extend([(start, 0, 1), (end, 0, -1)])
    active = removed = 0
    previous_time = None
    total = 0.0
    for point, active_delta, excluded_delta in sorted(events):
        if previous_time is not None and active and not removed:
            total += point - previous_time
        active += active_delta
        removed += excluded_delta
        previous_time = point
    return total


class Timing:
    """Record wall-clock durations within each build attempt.

    Durations are added across attempts. Gaps between attempts do not count.
    """

    def __init__(
        self,
        path: Path | str,
        *,
        resume: bool = False,
        attempt: str | None = None,
        heartbeat_seconds: float = 0,
    ) -> None:
        """Open a timing log and optionally start recording ongoing work.

        Args:
            path: Timing log in JSON Lines format.
            resume: Continue an existing log. Back up an incomplete last line.
            attempt: Attempt ID. Generate one if omitted.
            heartbeat_seconds: Seconds between progress entries for active work.
                Zero disables them.

        Raises:
            ValueError: A line before the last one is incomplete or invalid.
        """
        self.path = Path(path)
        self.attempt = attempt or uuid.uuid4().hex
        self.lock = threading.RLock()
        self.records: list[dict[str, Any]] = []
        self.active = {}
        self.stopped = threading.Event()
        self.thread = None
        if resume:
            self.records = read_journal_for_resume(self.path)
        else:
            write_bytes_atomic(self.path, b"")
        self.event(
            {
                "event": "attempt",
                "id": self.attempt,
                "utc": datetime.now(timezone.utc).isoformat(),
            }
        )
        if heartbeat_seconds:
            self._start_heartbeat(heartbeat_seconds)

    @classmethod
    def open_run(
        cls,
        attempt_dir: Path,
        *,
        resume: bool,
    ) -> Self:
        """Open the run's timing log and begin heartbeats.

        Args:
            attempt_dir: Directory for this attempt inside the run's attempts folder.
            resume: Continue the existing log. It must be present on resume.

        Returns:
            The open timing recorder. Call close when the run ends.
        """
        log_path = attempt_dir.parent.parent / TIMING_LOG
        return cls(
            log_path,
            resume=resume,
            attempt=attempt_dir.name,
            heartbeat_seconds=1.0,
        )

    def _start_heartbeat(self, seconds: float) -> None:
        """Start a thread that periodically saves progress for active intervals.

        Args:
            seconds: Interval between progress entries.
        """
        self.thread = threading.Thread(
            target=self._heartbeat, args=(seconds,), daemon=True
        )
        self.thread.start()

    @contextmanager
    def stage(self, stage_name: str) -> Generator[None]:
        """Announce and time a stage, then mark and announce success.

        Args:
            stage_name: Stage name used in the run report, such as "physical".

        Yields:
            Control to the stage's work.
        """
        emit_progress(f"Starting {stage_name}")
        with self.measure(stage_name, "stage-total", timing_kind="wall"):
            yield
        self.mark_complete(stage_name)
        emit_progress(f"Finished {stage_name}")

    def report_fields(self) -> TimingReport:
        """Assemble the timing fields in a successful run's report.

        Returns:
            Stage totals and the checksum of the timing log used for them.

        Raises:
            ValueError: A stage lacks a record of completed outputs.
        """
        stages = self.summary()
        if not all(stage["outputs_complete"] for stage in stages.values()):
            raise ValueError("all stage outputs must be complete")
        return {
            "stages": stages,
            "timing_anchor": self.anchor(),
        }

    def event(self, value: dict[str, Any]) -> None:
        """Append one event to the timing log.

        Args:
            value: JSON-compatible event fields.
        """
        self.events([value])

    def events(self, values: Iterable[dict[str, Any]]) -> None:
        """Append a batch of events and flush them to disk.

        Args:
            values: Events to label with the current attempt ID.
        """
        values = [{"attempt": self.attempt, **value} for value in values]
        if not values:
            return
        with self.lock:
            append_records(self.path, values)
            self.records.extend(values)

    def _heartbeat(self, seconds: float) -> None:
        """Periodically record how far each active interval has progressed.

        Args:
            seconds: Time between progress entries.
        """
        while not self.stopped.wait(seconds):
            with self.lock:
                now = time.monotonic()
                self.events(
                    [
                        {
                            "event": "heartbeat",
                            "token": token,
                            "id": record["id"],
                            "group": record["group"],
                            "monotonic_seconds": now,
                        }
                        for token, record in self.active.items()
                    ]
                )

    def close(self) -> None:
        """Stop and join the timing thread."""
        self.stopped.set()
        if self.thread is not None:
            self.thread.join()
            self.thread = None

    @contextmanager
    def measure(
        self, stage_name: str, work_name: str, *, timing_kind: TimingKind = "processing"
    ) -> Generator[None]:
        """Record when a piece of work starts and stops.

        Args:
            stage_name: Build stage that receives the timing, such as "verification".
            work_name: Name within the stage, such as "save-colors".
            timing_kind: "processing" for work such as rasterizing or saving
                colors, "download" for a file transfer, or "wall" for a span
                that may include both.

        Yields:
            Control to the code being timed.
        """
        token = self.start_interval(stage_name, work_name, timing_kind)
        try:
            yield
        except BaseException:
            self.finish_interval(token, "failed")
            raise
        else:
            self.finish_interval(token, "complete")

    def start_interval(
        self, stage_name: str, work_name: str, timing_kind: TimingKind
    ) -> str:
        """Start measuring work and include it in future heartbeats.

        Args:
            stage_name: Stage that receives the elapsed time.
            work_name: Unique work label within the stage.
            timing_kind: How the interval counts toward elapsed processing time.

        Returns:
            Journal token that identifies this interval.
        """
        token = uuid.uuid4().hex
        record = {
            "event": "start",
            "token": token,
            "id": f"{stage_name}/{work_name}",
            "group": stage_name,
            "kind": timing_kind,
            "monotonic_seconds": time.monotonic(),
        }
        with self.lock:
            self.event(record)
            self.active[token] = record
        return token

    def finish_interval(self, token: str, outcome: TimingOutcome) -> None:
        """Record a known outcome and stop sending heartbeats.

        Args:
            token: Identifier returned when the interval started.
            outcome: Whether the work completed or raised an error.
        """
        with self.lock:
            record = self.active[token]
            self.event(
                {
                    "event": outcome,
                    "token": token,
                    "id": record["id"],
                    "group": record["group"],
                    "start_monotonic_seconds": record["monotonic_seconds"],
                    "monotonic_seconds": time.monotonic(),
                }
            )
            del self.active[token]

    def interrupt_intervals(self, tokens: Iterable[str]) -> None:
        """Stop heartbeats for work whose exact end time is unknown.

        Args:
            tokens: Active intervals belonging to a stopped worker.
        """
        with self.lock:
            for token in tokens:
                self.active.pop(token, None)

    def anchor(self) -> JournalAnchor:
        """Hash the current timing log while writes are locked.

        Returns:
            Dictionary with the saved prefix length and SHA-256.
        """
        with self.lock:
            return journal_anchor(self.path)

    def mark_complete(self, group: str) -> None:
        # Publish the cumulative stage result with completion, rather than
        # making a reader mistake the last resumed interval for the full total.
        """Record that a stage's output files are complete.

        Args:
            group: Stage whose results are ready.
        """
        with self.lock:
            summary = self._stage_summary(group, completing=True)
            self.event(
                {
                    "event": "group-complete",
                    "id": group,
                    "group": group,
                    "timing_summary": summary,
                }
            )

    def interval_details(
        self, group: str, *, kind: TimingKind | None = None
    ) -> tuple[
        dict[str, list[tuple[float, float]]],
        list[InterruptedInterval],
    ]:
        """Read active times and explain which intervals lack a known end.

        Args:
            group: Stage to summarize.
            kind: Optional timing category filter.

        Returns:
            (intervals_by_attempt, interrupted_details).
            A heartbeat gives an interrupted interval's last recorded time.
            Its actual end remains unknown.

        Raises:
            ValueError: An interval ends before it starts.
        """
        starts, ends, beats = {}, {}, {}
        for record in self.records:
            token = (record.get("attempt"), record.get("token"))
            if record.get("group") != group or not token[1]:
                continue
            if record["event"] == "start":
                starts[token] = record
            elif record["event"] in ("complete", "failed"):
                ends[token] = record["monotonic_seconds"]
            elif record["event"] == "heartbeat":
                beats[token] = max(
                    beats.get(token, float("-inf")), record["monotonic_seconds"]
                )
        by_attempt = {}
        details: list[InterruptedInterval] = []
        for token, start in starts.items():
            if kind is not None and start.get("kind", "processing") != kind:
                continue
            start_seconds = start["monotonic_seconds"]
            last_recorded_seconds = ends.get(token, beats.get(token, start_seconds))
            if token not in ends:
                details.append(
                    {
                        "attempt": token[0],
                        "id": start["id"],
                        "start_monotonic_seconds": start_seconds,
                        "last_recorded_monotonic_seconds": last_recorded_seconds,
                        "last_recorded_event": "heartbeat"
                        if token in beats
                        else "start",
                    }
                )
            if last_recorded_seconds < start_seconds:
                raise ValueError("non-monotonic processing interval")
            by_attempt.setdefault(token[0], []).append(
                (start_seconds, last_recorded_seconds)
            )
        return by_attempt, details

    def summary(self) -> dict[str, StageTiming]:
        """Summarize wall-clock time for each stage without counting overlap twice.

        Returns:
            Stage names mapped to report dictionaries with processing and
            download seconds, output readiness, and any interrupted intervals.
        """
        names = dict.fromkeys(
            record["group"] for record in self.records if "group" in record
        )
        return {name: self._stage_summary(name) for name in names}

    def _stage_summary(self, group: str, *, completing: bool = False) -> StageTiming:
        """Summarize measured work and output status for one stage.

        Args:
            group: Stage name.
            completing: The stage is about to record its completed outputs.

        Returns:
            Timing and completion fields for this stage.
        """
        intervals, interrupted = self.interval_details(group)
        downloads, _ = self.interval_details(group, kind="download")
        processing = {}
        if downloads:
            processing, _ = self.interval_details(group, kind="processing")
        # Count overlapping downloads only once, and count time shared with
        # actual processing as processing. Wall-clock spans include both.
        download_only = sum(
            _elapsed_outside(items, processing.get(attempt, []))
            for attempt, items in downloads.items()
        )
        measured = (
            sum(elapsed_union(items) for items in intervals.values()) - download_only
        )
        outputs_complete = completing or any(
            record["event"] == "group-complete" and record["group"] == group
            for record in reversed(self.records)
        )
        return {
            "recorded_processing_elapsed_seconds": measured,
            "source_download_elapsed_seconds": download_only,
            "outputs_complete": outputs_complete,
            "timing_complete": not interrupted,
            "interrupted_interval_details": interrupted,
        }
