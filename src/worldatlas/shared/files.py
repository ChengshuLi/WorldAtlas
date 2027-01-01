"""Read, verify, and publish local files."""

import errno
import hashlib
import json
import os
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field, StringConstraints, with_config
from typing_extensions import TypedDict

from worldatlas.shared.text import NonEmptyText

# JSON arrays are accepted as lists or tuples when writing.
type JSONValue = (
    Mapping[str, Any] | list[Any] | tuple[Any, ...] | str | int | float | bool | None
)


SHA256_PATTERN = r"^[0-9a-f]{64}$"
type Sha256Digest = Annotated[str, StringConstraints(pattern=SHA256_PATTERN)]
type FileStamp = tuple[int, int, int, int, int]
type ByteCount = Annotated[int, Field(ge=0)]


@with_config(extra="forbid")
class FilePin(TypedDict):
    """Identify a local file by its path and expected SHA-256."""

    path: NonEmptyText
    sha256: Sha256Digest


def read_json(path: Path | str) -> Any:
    """Read a JSON value from a local file.

    Args:
        path: File to read.

    Returns:
        The decoded value. Objects become dicts, arrays become lists, and
        scalar values become str, int, float, bool or None.

    Raises:
        OSError: The file cannot be read.
        ValueError: The file does not contain valid JSON.
    """
    return json.loads(Path(path).read_bytes())


def file_stamp(stat: os.stat_result) -> FileStamp:
    """Identify the file and the last changes to its bytes or metadata.

    Args:
        stat: File metadata returned by the operating system.

    Returns:
        Device, inode, size, modification time and change time. Both times
        use the full nanosecond values reported by the operating system.
    """
    return (
        stat.st_dev,
        stat.st_ino,
        stat.st_size,
        stat.st_mtime_ns,
        stat.st_ctime_ns,
    )


def sha256_file(path: Path | str) -> str:
    """Hash a file without loading it all into memory.

    Args:
        path: File to hash.

    Returns:
        A 64-character lowercase hexadecimal SHA-256 digest.

    Raises:
        OSError: The file cannot be read.
    """
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def pin_file(path: Path | str) -> FilePin:
    """Record a file's current location and contents.

    Args:
        path: File to resolve and hash.

    Returns:
        A dictionary with the absolute "path" and its "sha256" digest.

    Raises:
        OSError: The path cannot be resolved or read.
        ValueError: The resolved path is not a regular file.
    """
    path = Path(path).resolve(strict=True)
    if not path.is_file():
        raise ValueError(f"not a file: {path}")
    return {"path": str(path), "sha256": sha256_file(path)}


def pin_file_bytes(path: Path, data: bytes) -> FilePin:
    """Record the path and checksum for file bytes already in memory.

    Args:
        path: Absolute path of the file that contains these bytes.
        data: Exact bytes read from or written to the file.

    Returns:
        A dictionary with the absolute "path" and the "sha256" digest of data.
    """
    return {"path": str(path), "sha256": hashlib.sha256(data).hexdigest()}


def verify_pins(pins: Iterable[FilePin]) -> None:
    """Check that every file still matches its recorded digest.

    Args:
        pins: Records with "path" and expected "sha256" values.

    Raises:
        OSError: A pinned file cannot be read.
        ValueError: A file is not regular or its digest differs.
    """
    for expected in pins:
        if pin_file(expected["path"])["sha256"] != expected["sha256"]:
            raise ValueError("checkpoint/input hash mismatch: " + expected["path"])


def json_bytes(value: JSONValue) -> bytes:
    """Encode JSON with sorted keys, two-space indentation and a final newline.

    Args:
        value: JSON-compatible value to encode.

    Returns:
        The UTF-8 encoded JSON.

    Raises:
        TypeError: A value cannot be represented as JSON.
        ValueError: A number is nonfinite or a container refers to itself.
    """
    text = json.dumps(value, sort_keys=True, indent=2, allow_nan=False)
    return (text + "\n").encode("utf-8")


def compact_json_bytes(value: JSONValue) -> bytes:
    """Encode a JSON value as compact, sorted UTF-8 for hashing.

    Args:
        value: JSON-compatible value to encode.

    Returns:
        Compact JSON with sorted keys, literal Unicode, and a trailing newline.

    Raises:
        TypeError: A value cannot be represented as JSON.
        ValueError: A number is nonfinite or a container refers to itself.
    """
    text = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return (text + "\n").encode("utf-8")


def sync_directory(path: Path | str) -> None:
    """Flush directory entry changes to disk.

    Args:
        path: Directory containing the changed entries.

    Raises:
        OSError: The directory cannot be opened or flushed.
    """
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def link_verified_file(source: Path, path: Path, digest: str) -> None:
    """Keep an independent name for an immutable file, copying across volumes.

    Args:
        source: Existing immutable file.
        path: New path inside this run.
        digest: Expected SHA-256 of the contents.

    Raises:
        ValueError: The file does not contain the expected bytes.
        OSError: The destination exists or cannot be written.
    """
    # Other runs may link the same file concurrently, changing the inode
    # timestamp without changing the data.
    if sha256_file(source) != digest:
        raise ValueError(f"file hash mismatch: {source}")
    try:
        path.hardlink_to(source)
    except OSError as error:
        if error.errno not in (errno.EXDEV, errno.EMLINK):
            raise
        write_bytes_atomic(path, source.read_bytes())


def write_bytes_atomic(path: Path | str, data: bytes) -> Path:
    """Write bytes to a new file and publish it after the write completes.

    Args:
        path: Destination file path. Its directory must already exist.
        data: Contents to write.

    Returns:
        The destination path.

    Raises:
        OSError: The write fails or the destination already exists.
    """
    path = Path(path)
    pending = path.with_name(f".{path.name}.{uuid.uuid4().hex}.pending")
    with pending.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.link(pending, path)
    except FileExistsError:
        # The result already exists. Keep it and discard this competing copy.
        pending.unlink()
        raise
    sync_directory(path.parent)
    pending.unlink()
    sync_directory(path.parent)
    return path


def write_json(path: Path | str, value: JSONValue) -> Path:
    """Write sorted JSON to a new file atomically.

    Args:
        path: Destination file path.
        value: JSON-compatible value to write.

    Returns:
        The destination path.

    Raises:
        OSError: The write fails or the destination already exists.
        TypeError: A value cannot be represented as JSON.
        ValueError: A number is nonfinite or a container refers to itself.
    """
    return write_bytes_atomic(path, json_bytes(value))
