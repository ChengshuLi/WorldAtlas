"""Persist and verify the append-only files used to resume a map build."""

import hashlib
import json
import os
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path

from typing_extensions import TypedDict

from worldatlas.shared.files import JSONValue, compact_json_bytes, write_bytes_atomic


class JournalAnchor(TypedDict):
    """Pin a journal prefix by its length in bytes and SHA-256."""

    bytes: int
    sha256: str


def _prefix_digest(path: Path, size: int, shortened_message: str) -> str:
    """Hash exactly the first size bytes, even if the journal has grown.

    Args:
        path: Journal to read.
        size: Length of the recorded prefix in bytes.
        shortened_message: Error to raise if those bytes are missing.

    Returns:
        Lowercase hexadecimal SHA-256 of the prefix.
    """
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while size:
            block = stream.read(min(1 << 20, size))
            if not block:
                raise ValueError(shortened_message)
            digest.update(block)
            size -= len(block)
    return digest.hexdigest()


def append_records(path: Path, records: Iterable[Mapping[str, JSONValue]]) -> None:
    """Append complete JSON lines and flush them before reporting success.

    Args:
        path: Existing journal.
        records: JSON objects in the order to append.
    """
    with path.open("ab") as stream:
        for record in records:
            stream.write(compact_json_bytes(record))
        stream.flush()
        os.fsync(stream.fileno())


def read_journal_for_resume(path: Path) -> list[dict[str, JSONValue]]:
    """Read the saved events, backing up and trimming an interrupted final line.

    Args:
        path: Existing JSON Lines journal.

    Returns:
        Decoded event dictionaries in file order.

    Raises:
        ValueError: An invalid line appears before the final line.
    """
    raw = path.read_bytes()
    lines = raw.splitlines(keepends=True)
    records = []
    complete_bytes = 0
    for line in lines:
        if not line.endswith(b"\n"):
            break
        try:
            records.append(json.loads(line))
        except ValueError:
            break
        complete_bytes += len(line)
    if len(records) == len(lines):
        return records
    if len(records) != len(lines) - 1:
        raise ValueError("invalid timing journal before final line")

    backup = path.with_name(path.name + ".torn-" + uuid.uuid4().hex)
    write_bytes_atomic(backup, raw)
    with path.open("r+b") as stream:
        stream.truncate(complete_bytes)
        stream.flush()
        os.fsync(stream.fileno())
    return records


def journal_anchor(path: Path | str) -> JournalAnchor:
    """Record the current bytes of an append-only timing log.

    Args:
        path: Timing log file.

    Returns:
        Dictionary with the prefix length in "bytes" and its "sha256" digest.
        Future writes can append bytes without invalidating this record.

    Raises:
        ValueError: The file shrank while it was being read.
    """
    path = Path(path)
    size = path.stat().st_size
    digest = _prefix_digest(path, size, "timing journal shortened while sealing prefix")
    return {"bytes": size, "sha256": digest}


def verify_anchor(anchor: JournalAnchor, journal_path: Path | str) -> None:
    """Check that the recorded start of a timing log is unchanged.

    Args:
        anchor: Byte count and SHA-256 from journal_anchor.
        journal_path: Timing log path for this run.

    Raises:
        ValueError: The recorded prefix changed or the record is invalid.
    """
    size = anchor.get("bytes")
    if type(size) is not int or size < 0:
        raise ValueError("invalid timing journal anchor")
    digest = _prefix_digest(
        Path(journal_path),
        size,
        "timing journal lost a checkpointed prefix",
    )
    if digest != anchor.get("sha256"):
        raise ValueError("timing journal checkpoint prefix changed")
