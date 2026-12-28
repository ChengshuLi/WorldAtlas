"""Record pipeline identities and checkpoint completed build outputs."""

from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import subprocess
import traceback
import uuid
from collections.abc import Callable, Generator, Iterable
from contextlib import closing, contextmanager, suppress
from functools import partial
from multiprocessing.reduction import DupFd
from pathlib import Path
from stat import S_ISREG
from typing import NamedTuple, Protocol, cast

from typing_extensions import TypedDict

from worldatlas.map_build.core.rle import row_index_path
from worldatlas.map_build.execution.code_archive import capture_source, write_source
from worldatlas.map_build.execution.journal import JournalAnchor, verify_anchor
from worldatlas.map_build.execution.timing import (
    TIMING_LOG,
    TaskTiming,
    Timing,
    TimingKind,
)
from worldatlas.shared.files import (
    FilePin,
    FileStamp,
    JSONValue,
    file_stamp,
    json_bytes,
    pin_file,
    pin_file_bytes,
    read_json,
    sha256_file,
    sync_directory,
    write_bytes_atomic,
    write_json,
)
from worldatlas.shared.runtime import (
    RuntimeIdentity,
    computational_runtime,
    runtime_identity,
)

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
TASK_CHECKPOINT_SCHEMA = "worldatlas-task-checkpoint-v2"


@contextmanager
def task_scratch(output_directory: Path) -> Generator[Path]:
    """Keep disposable files beside a task's completed output directory.

    Args:
        output_directory: Directory that the checkpoint will inventory.

    Yields:
        A clean scratch directory. Remove it on exit or before retrying an
        interrupted task.
    """
    directory = output_directory.with_name(f".{output_directory.name}-work")
    if directory.is_dir():
        shutil.rmtree(directory)
    directory.mkdir()
    try:
        yield directory
    finally:
        shutil.rmtree(directory)


def save_or_verify_settings(path: Path, settings: JSONValue) -> FilePin:
    """Save build settings once and return a pin for their exact JSON bytes.

    Args:
        path: Absolute path to the saved settings in the run directory.
        settings: Settings to encode as JSON.

    Returns:
        The settings file's absolute path and SHA-256 checksum.

    Raises:
        ValueError: An existing settings file differs from the current settings.
    """
    data = json_bytes(settings)
    if path.exists():
        if path.read_bytes() != data:
            raise ValueError(f"saved build settings differ: {path}")
    else:
        write_bytes_atomic(path, data)
    return pin_file_bytes(path, data)


class RunFilePins:
    """Remember file checksums while their filesystem identity is unchanged."""

    def __init__(self, source_checks: Path | None = None) -> None:
        """Start a checksum cache for one build attempt.

        Args:
            source_checks: Existing directory shared by workers checking large
                input files. Omit it to cache checksums in this process only.
        """
        self._source_checks = source_checks
        self._checksums: dict[Path, tuple[FileStamp, str]] = {}

    def record_published_source(
        self, path: Path, stamp: FileStamp, digest: str
    ) -> None:
        """Share a verified download or ZIP member under its final file stamp.

        Args:
            path: Final cache path.
            stamp: File identity confirmed by the publisher.
            digest: SHA-256 computed before publication.

        Raises:
            ValueError: The file changed before the digest could be shared.
        """
        self._checksums[path] = (stamp, digest)
        # Use the same stamp check and worker lock as an ordinary source read.
        if self.source_digest(path) != digest:
            raise ValueError(f"source changed during publication: {path}")

    def source_digest(self, path: Path) -> str:
        """Read each unchanged source once across workers in this attempt.

        Args:
            path: Local source file.

        Returns:
            SHA-256 of the file, shared only while its identity stays the same.

        Raises:
            ValueError: The file changed during verification.
        """
        if self._source_checks is None:
            return self.pin(path)["sha256"]
        stamp = file_stamp(path.stat())
        record = self._source_checks / "-".join(map(str, stamp))
        # Lock only this source. A worker interrupted mid-write can leave a
        # partial digest, so only reuse complete records.
        with record.open("a+b") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            stream.seek(0)
            digest = stream.read()
            missing = len(digest) != hashlib.sha256().digest_size
            if missing:
                digest = bytes.fromhex(self.pin(path)["sha256"])
            if file_stamp(path.stat()) != stamp:
                raise ValueError(f"source changed during verification: {path}")
            if missing:
                stream.truncate(0)
                stream.write(digest)
            return digest.hex()

    def pin(self, path: Path | str) -> FilePin:
        """Record a file's checksum, rehashing it whenever it changes.

        Args:
            path: Local path to a completed output or its pinned input.

        Returns:
            Absolute path and SHA-256, in the standard file pin format.

        Raises:
            ValueError: The path is not a regular file or changes during hashing.
        """
        path = Path(path).resolve(strict=True)
        before = path.stat()
        if not S_ISREG(before.st_mode):
            raise ValueError(f"not a file: {path}")
        stamp = file_stamp(before)
        previous = self._checksums.get(path)
        if previous is not None and previous[0] == stamp:
            return {"path": str(path), "sha256": previous[1]}
        checksum = sha256_file(path)
        if file_stamp(path.stat()) != stamp:
            raise ValueError(f"file changed while hashing: {path}")
        self._checksums[path] = (stamp, checksum)
        return {"path": str(path), "sha256": checksum}

    def verify(self, pins: Iterable[FilePin]) -> None:
        """Check the file identity and checksum of every supplied pin.

        Args:
            pins: Records with a path and expected SHA-256.

        Raises:
            ValueError: One of the files no longer matches its pin.
        """
        for expected in pins:
            if self.pin(expected["path"])["sha256"] != expected["sha256"]:
                raise ValueError("checkpoint/input hash mismatch: " + expected["path"])

    def row_streams(self, directory: Path | str) -> list[FilePin]:
        """Record checksums for both files in a row-run layer.

        Args:
            directory: Physical, membership, or ownership layer directory.

        Returns:
            Pins for the row index followed by runs.u32le.
        """
        return [
            self.pin(row_index_path(directory)),
            self.pin(Path(directory) / "runs.u32le"),
        ]

    def layer(self, directory: Path | str) -> list[FilePin]:
        """Pin a completed row-run layer and its report.

        Args:
            directory: Directory containing the layer files.

        Returns:
            Pins for the row index, run data and report, in that order.
        """
        return [*self.row_streams(directory), self.pin(Path(directory) / "report.json")]

    def inventory(self, paths: Iterable[Path | str]) -> list[FilePin]:
        """List and hash the regular files in the supplied outputs.

        Args:
            paths: Files or directories to scan in order.

        Returns:
            File pins in traversal order, with each directory sorted by filename.

        Raises:
            ValueError: A path is missing, a symlink, or not a regular file or directory.
        """
        result = []

        def visit(path: Path) -> None:
            """Collect file pins beneath one path.

            Args:
                path: File or directory to visit.
            """
            if path.is_symlink():
                raise ValueError("symlink checkpoint output: " + str(path))
            elif path.is_file():
                result.append(self.pin(path))
            elif path.is_dir():
                for child in sorted(path.iterdir()):
                    visit(child)
            else:
                raise ValueError(
                    "missing or non-regular checkpoint output: " + str(path)
                )

        for value in paths:
            visit(Path(value))
        return result


class RepositoryIdentity(TypedDict):
    """Record the Git commit and local changes for a build."""

    commit: str
    working_changes: str | None


def repository_identity(package: Path | str) -> RepositoryIdentity | None:
    """Record the Git checkout used for this build.

    Args:
        package: Package directory in a possible Git checkout.

    Returns:
        Dictionary with the commit ID and local diff, or None when the
        package is outside a Git checkout.
    """
    root = next(
        (p for p in Path(package).resolve().parents if (p / ".git").exists()), None
    )
    if root is None:
        return None

    def git(*args: str) -> str | None:
        """Run Git in the source checkout without printing.

        Args:
            args: Git subcommand and its arguments.

        Returns:
            Command output text, or None if Git returns an error status.
        """
        result = subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True
        )
        return result.stdout if result.returncode == 0 else None

    return {
        "commit": (git("rev-parse", "HEAD") or "").strip(),
        "working_changes": git("diff", "--binary", "HEAD"),
    }


class BuildProducer(TypedDict):
    """Identify the source code and runtime for one build attempt."""

    repository: RepositoryIdentity | None
    runtime: RuntimeIdentity
    scripts_root: str
    source_archive: FilePin


class TaskCode(TypedDict):
    """Name the module and function that executed a checkpointed task."""

    module: str
    function: str


class TaskInvocation(TypedDict):
    """Identify a task, its pinned inputs, and where it is expected to write."""

    stage: str
    inputs: list[FilePin]
    outputs: list[str]
    code: TaskCode


class TaskAdmission(TypedDict):
    """Record the inputs and timing prefix saved before a task starts."""

    timing_anchor: JournalAnchor
    invocation: TaskInvocation


class TaskReceipt(TaskAdmission):
    """Store verified task outputs, the returned value, and its timing anchor."""

    schema: str
    attempt: str
    outputs: list[FilePin]
    result: JSONValue


class _WorkerLockDescriptor(Protocol):
    """Carry a duplicate of the existing lock into a spawned worker."""

    def detach(self) -> int:
        """Return the inherited file descriptor and transfer ownership."""
        ...


class RunLock:
    """Keep write access to a run with its coordinator and workers."""

    def __init__(self, path: Path | str) -> None:
        """Take an exclusive lock on the run's local lock file.

        Args:
            path: Lock file to open or create.

        Raises:
            ValueError: Another runner holds the lock.
        """
        self.stream = Path(path).open("a+b")
        try:
            fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.stream.close()
            raise ValueError("another pipeline runner still owns this run") from None

    def __getstate__(self) -> _WorkerLockDescriptor:
        """Pass the existing lock to a spawned worker.

        Returns:
            A duplicate descriptor for the same locked file description.
        """
        return DupFd(self.stream.fileno())

    def __setstate__(self, descriptor: _WorkerLockDescriptor) -> None:
        """Take ownership of the descriptor received by the worker.

        Args:
            descriptor: Duplicate sent by the build coordinator.
        """
        fd = descriptor.detach()
        os.set_inheritable(fd, False)
        self.stream = os.fdopen(fd, "a+b")

    def close(self) -> None:
        """Close this reference to the lock."""
        self.stream.close()


class Checkpoints:
    """Save and verify a build stage's completed outputs."""

    def __init__(
        self,
        root: Path | str,
        build_attempt_id: str,
        *,
        parent: Checkpoints | None = None,
    ) -> None:
        """Prepare the run's checkpoint directory.

        Args:
            root: Directory for stage checkpoint files.
            build_attempt_id: Identifier for this invocation of the build.
            parent: Run checkpoint store when creating a disposable work store.
        """
        self.root = Path(root).resolve()
        self.build_attempt_id = build_attempt_id
        self.run_directory = (
            self.root.parent if parent is None else parent.run_directory
        )
        self.source_checks = (
            self.run_directory / "attempts" / build_attempt_id / "source-checks"
        )
        self.files = RunFilePins(self.source_checks) if parent is None else parent.files
        self.root.mkdir(exist_ok=True)

    def _task_checkpoint_directory(self, name: str) -> Path:
        """Create or open the checkpoint directory for one task.

        Args:
            name: Task ID using lowercase letters, digits, hyphens or underscores.

        Returns:
            Path to the task's checkpoint directory.

        Raises:
            ValueError: The stage name is invalid.
        """
        if not name or any(
            c not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for c in name
        ):
            raise ValueError("unsafe checkpoint name")
        path = self.root / name
        path.mkdir(exist_ok=True)
        return path

    def _verify_completion(self, path: Path, invocation: TaskInvocation) -> TaskReceipt:
        """Read a completion record and verify its files and timing log.

        Args:
            path: Path to the task's completion record.
            invocation: Current task request to compare with the saved request.

        Returns:
            The verified checkpoint, including the producing attempt and task result.

        Raises:
            ValueError: The record uses an unsupported format or its data changed.
        """
        receipt = self._read_completed_checkpoint(path)
        name = path.parent.name
        saved = receipt["invocation"]
        # The function name is provenance. Resume compares the task's data.
        if any(saved[key] != invocation[key] for key in ("stage", "inputs", "outputs")):
            raise ValueError("completed command identity changed: " + name)
        verify_anchor(receipt["timing_anchor"], self.run_directory / TIMING_LOG)
        self.verify_checkpoint_files(receipt)
        return receipt

    def _read_completed_checkpoint(self, path: Path) -> TaskReceipt:
        """Read a completion record in the current checkpoint format.

        Args:
            path: Path to the task's complete.json file.

        Returns:
            The saved checkpoint record.

        Raises:
            ValueError: The record uses an unsupported format.
        """
        receipt: TaskReceipt = read_json(path)
        if receipt.get("schema") != TASK_CHECKPOINT_SCHEMA:
            raise ValueError(
                "resume this task with its original checkpoint format: "
                + path.parent.name
            )
        return receipt

    def verify_resume_journal(self) -> list[TaskReceipt]:
        """Verify the saved portions of the timing log before opening it to append.

        Returns:
            Completed checkpoints for verifying their files during setup.

        Raises:
            ValueError: A checkpoint format or log prefix fails verification.
        """
        journal_path = self.run_directory / TIMING_LOG
        for path in self.root.glob("*/attempt-*/admitted.json"):
            admission: TaskAdmission = read_json(path)
            verify_anchor(admission["timing_anchor"], journal_path)
        completed = []
        for path in self.root.glob("*/complete.json"):
            receipt = self._read_completed_checkpoint(path)
            verify_anchor(receipt["timing_anchor"], journal_path)
            completed.append(receipt)
        return completed

    def verify_checkpoint_files(self, receipt: TaskReceipt) -> None:
        """Verify the input checksums and exact output inventory of a checkpoint.

        Args:
            receipt: Completed task record with its saved file pins.

        Raises:
            ValueError: The saved inputs or outputs changed.
        """
        invocation = receipt["invocation"]
        self.files.verify(invocation["inputs"])
        if self.files.inventory(invocation["outputs"]) != receipt["outputs"]:
            raise ValueError("completed stage output changed: " + invocation["stage"])

    def _write_completion(
        self,
        path: Path,
        invocation: TaskInvocation,
        result: JSONValue,
        timing_anchor: JournalAnchor,
    ) -> None:
        """Save the task's return value and verified files in one record.

        Args:
            path: Destination for the completion record.
            invocation: Task request with input pins and expected output paths.
            result: JSON-compatible value returned by the task.
            timing_anchor: Timing log prefix length and digest.

        """
        self.files.verify(invocation["inputs"])
        receipt: TaskReceipt = {
            "schema": TASK_CHECKPOINT_SCHEMA,
            "attempt": self.build_attempt_id,
            "timing_anchor": timing_anchor,
            "invocation": invocation,
            "outputs": self.files.inventory(invocation["outputs"]),
            "result": result,
        }
        write_json(path, receipt)

    def run_function[Result: JSONValue](
        self,
        name: str,
        group: str,
        operation: Callable[[], Result],
        *,
        timing: TaskTiming,
        inputs: Iterable[FilePin],
        outputs: Iterable[Path | str],
        timing_kind: TimingKind = "processing",
    ) -> Result:
        """Run a task or load its verified result from an earlier task attempt.

        Keep ``admitted.json`` until ``complete.json`` is safely written. The
        completion record includes the same task request and verifies a later
        point in the timing log. Failed attempts keep their admission record,
        any traceback in ``error.log``, and partial outputs in place. A retry
        clears the partial outputs after verifying its inputs.

        Args:
            name: Task ID for the checkpoint.
            group: Stage that receives the task's elapsed time.
            operation: Task function with its arguments already supplied.
            timing: Timing journal for the run.
            inputs: Input file pins.
            outputs: Output files and directories to verify.
            timing_kind: How the operation counts toward stage timing.

        Returns:
            The task result decoded from ``complete.json``.

        Raises:
            ValueError: An output path escapes the run or saved data no longer matches.
        """
        input_pins = [FilePin(path=pin["path"], sha256=pin["sha256"]) for pin in inputs]
        output_paths = [Path(path).absolute() for path in outputs]
        for path in output_paths:
            resolved = path.resolve()
            if resolved == self.run_directory or not resolved.is_relative_to(
                self.run_directory
            ):
                raise ValueError("stage output outside run or replaces run root")
        checkpoint_directory = self._task_checkpoint_directory(name)
        completion_path = checkpoint_directory / "complete.json"
        function = operation.func if isinstance(operation, partial) else operation
        invocation: TaskInvocation = {
            "stage": name,
            "inputs": input_pins,
            "outputs": list(map(str, output_paths)),
            "code": {"module": function.__module__, "function": function.__qualname__},
        }
        if completion_path.exists():
            completion = self._verify_completion(completion_path, invocation)
            timing.event(
                {
                    "event": "checkpoint-reused",
                    "id": f"{group}/{name}",
                    "group": group,
                    "completed_in_attempt": completion["attempt"],
                }
            )
            return cast(Result, completion["result"])

        self.files.verify(input_pins)
        # Leave partial outputs in place until a retry has verified its inputs.
        for path in output_paths:
            if not path.is_symlink() and path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        task_attempt_directory = checkpoint_directory / ("attempt-" + uuid.uuid4().hex)
        task_attempt_directory.mkdir()
        sync_directory(checkpoint_directory)
        admission_path = task_attempt_directory / "admitted.json"
        admission: TaskAdmission = {
            "invocation": invocation,
            "timing_anchor": timing.anchor(),
        }
        write_json(admission_path, admission)
        try:
            with timing.measure(group, name, timing_kind=timing_kind):
                result = operation()
            self._write_completion(completion_path, invocation, result, timing.anchor())
        except BaseException:
            (task_attempt_directory / "error.log").write_text(
                traceback.format_exc(), encoding="utf-8"
            )
            raise
        admission_path.unlink()
        task_attempt_directory.rmdir()
        return cast(Result, read_json(completion_path)["result"])


def prepare_run_directory(output: Path, *, input_cache: Path, resume: bool) -> None:
    """Check the output location, then create it or verify it for resume.

    Args:
        output: Resolved output directory for this run.
        input_cache: Directory holding downloaded input files.
        resume: Whether the output directory must already exist.

    Raises:
        ValueError: The directory is unsuitable for the requested mode.
    """
    cache = input_cache.resolve()
    if output.is_relative_to(cache) or cache.is_relative_to(output):
        raise ValueError("output and the input cache must use separate directories")
    if not output.parent.is_dir():
        raise ValueError("output parent directory must exist")
    if resume:
        if not output.is_dir():
            raise ValueError("resume requires an existing output directory")
    else:
        try:
            output.mkdir(mode=0o700)
        except FileExistsError:
            raise ValueError("a fresh build requires a new output directory") from None


class RunAttempt(NamedTuple):
    """Hold one attempt's directory and access to the shared run files.

    Each attempt opens its own timer for the same timing log. On resume,
    ``completed_checkpoints`` holds the earlier receipts read from the run's
    checkpoint directory so setup can verify their files.
    """

    directory: Path
    timing: Timing
    checkpoints: Checkpoints
    run_lock: RunLock
    completed_checkpoints: list[TaskReceipt]

    def prepare(self) -> None:
        """Record this attempt and verify completed work before resuming.

        Raises:
            ValueError: The computational runtime or a checkpoint file changed.
        """
        source_archive = self.directory / "source-code.json.gz"
        write_source(source_archive, capture_source(PACKAGE_ROOT))
        producer: BuildProducer = {
            "repository": repository_identity(PACKAGE_ROOT),
            "runtime": runtime_identity(),
            "scripts_root": str(PACKAGE_ROOT),
            "source_archive": pin_file(source_archive),
        }
        write_json(self.directory / "producer.json", producer)

        # Only attempts that contributed completed tasks constrain a resume.
        current = computational_runtime(producer["runtime"])
        for attempt in sorted({r["attempt"] for r in self.completed_checkpoints}):
            path = self.directory.parent / attempt / "producer.json"
            previous: BuildProducer = read_json(path)
            required = computational_runtime(previous["runtime"])
            if required != current:
                changes = ", ".join(
                    f"{key} ({required.get(key)} → {current.get(key)})"
                    for key in sorted(required.keys() | current.keys())
                    if required.get(key) != current.get(key)
                )
                raise ValueError(
                    f"runtime changed since attempt {attempt}: {changes}. "
                    "Restore the original environment or start a new run."
                )
        for receipt in self.completed_checkpoints:
            self.checkpoints.verify_checkpoint_files(receipt)


@contextmanager
def open_run_attempt(
    root: Path, *, resume: bool, run_lock: RunLock
) -> Generator[RunAttempt]:
    """Verify the old journal and open it for a new attempt.

    Args:
        root: Run directory whose lock the caller holds.
        resume: Whether to verify and continue the earlier run.
        run_lock: Held lock that the coordinator shares with its workers.

    Yields:
        The attempt directory, timer, checkpoint store and earlier completion records.
    """
    attempt_id = uuid.uuid4().hex
    checkpoints = Checkpoints(root / "checkpoints", attempt_id)
    # Verify the old log before opening it for append. Check the files named
    # in these records during the timed setup stage.
    completed_checkpoints = checkpoints.verify_resume_journal() if resume else []
    attempts = root / "attempts"
    attempts.mkdir(mode=0o700, exist_ok=resume)
    attempt_directory = attempts / attempt_id
    attempt_directory.mkdir()
    checkpoints.source_checks.mkdir(mode=0o700)
    try:
        with closing(Timing.open_run(attempt_directory, resume=resume)) as timing:
            yield RunAttempt(
                attempt_directory, timing, checkpoints, run_lock, completed_checkpoints
            )
    finally:
        with suppress(FileNotFoundError):
            shutil.rmtree(checkpoints.source_checks)
