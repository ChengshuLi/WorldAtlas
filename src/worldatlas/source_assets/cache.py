"""Provide verified local copies of R2 objects and files derived from them."""

import os
import re
import shutil
import time
import zipfile
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from stat import S_ISREG
from tempfile import NamedTemporaryFile
from typing import IO, NamedTuple

from worldatlas.shared import r2
from worldatlas.shared.files import SHA256_PATTERN, FileStamp, file_stamp, sha256_file
from worldatlas.shared.text import is_nonblank
from worldatlas.source_assets.archives import archive_member
from worldatlas.source_assets.pins import ArchiveMember, R2ObjectPin, RemoteFile


class Download(NamedTuple):
    """Monotonic clock readings for one R2 transfer."""

    started: float
    ended: float


def _fingerprint(spec: RemoteFile) -> tuple[str, int]:
    """Read a file's expected byte count and SHA-256.

    Args:
        spec: Pinned file metadata.

    Returns:
        The lowercase SHA-256 and the expected byte count.

    Raises:
        ValueError: The sha256 or size_bytes field is invalid.
    """
    digest, size = spec.get("sha256"), spec.get("size_bytes")
    if (
        not isinstance(digest, str)
        or not re.fullmatch(SHA256_PATTERN, digest)
        or type(size) is not int
        or size < 0
    ):
        raise ValueError("cloud inputs require explicit SHA-256 and byte size")
    return digest, size


def _location(spec: R2ObjectPin) -> tuple[str, str]:
    """Read the bucket and key of a pinned R2 object.

    Args:
        spec: R2 file metadata.

    Returns:
        The R2 bucket and object key.

    Raises:
        ValueError: The location is missing or has an invalid key.
    """
    bucket, key = spec.get("r2_bucket"), spec.get("r2_key")
    if (
        not isinstance(bucket, str)
        or not is_nonblank(bucket)
        or not isinstance(key, str)
        or not is_nonblank(key)
        or "\\" in key
        or any(part in ("", ".", "..") for part in key.split("/"))
    ):
        raise ValueError("invalid pinned R2 location")
    return bucket, key


def _zip_member(spec: ArchiveMember[R2ObjectPin]) -> tuple[R2ObjectPin, str]:
    """Read the direct archive pin and safe relative member name.

    Args:
        spec: ZIP member pin.

    Returns:
        The archive pin and the path of the member inside it.

    Raises:
        ValueError: The archive pin or member name is invalid.
    """
    archive, member = spec["archive"], spec.get("member")
    if not isinstance(archive, dict) or "archive" in archive:
        raise ValueError("ZIP archive must be a pinned R2 object")
    if (
        not isinstance(member, str)
        or not is_nonblank(member)
        or "\\" in member
        or any(part in ("", ".", "..") for part in member.split("/"))
    ):
        raise ValueError("unsafe ZIP member")
    return archive, member


class SourceCache:
    """Reuse verified files across runs and skip repeat verification within one run.

    The cache path is based on the checksum. Extracted ZIP members also keep
    their original relative paths so readers can find companion files.
    """

    def __init__(
        self,
        directory: Path,
        *,
        checksum: Callable[[Path], str] = sha256_file,
        on_publish: Callable[[Path, FileStamp, str], None] = (
            lambda _path, _stamp, _digest: None
        ),
        check_cancelled: Callable[[], None] = lambda: None,
        pending_download_directory: Path | None = None,
        measure_download: Callable[[str], AbstractContextManager[None]] = (
            lambda _key: nullcontext()
        ),
    ) -> None:
        """Set up a local cache without opening a network client.

        Args:
            directory: Root directory for cached files.
            checksum: Compute or reuse the SHA-256 of an existing cache file.
            on_publish: Receive the final path, stamp and verified SHA-256 when
                this cache publishes a new file.
            check_cancelled: Callback that raises if a download should stop.
            pending_download_directory: Optional directory on the cache filesystem
                for incomplete files. It is created only on a cache miss.
            measure_download: Context to record a transfer while it is active.
        """
        self.directory = directory.resolve()
        self._client: r2.R2Client | None = None
        self._pending_download_directory = pending_download_directory
        self._check_cancelled = check_cancelled
        self._measure_download = measure_download
        self.downloads: list[Download] = []
        self._checksum = checksum
        self._on_publish = on_publish
        self._verified: dict[tuple[Path, str, int], FileStamp] = {}

    @property
    def client(self) -> r2.R2Client:
        """Connect on first remote access so local replays stay offline.

        Returns:
            The R2 client shared by this cache's downloads.
        """
        if self._client is None:
            self._client = r2.make_r2_client()
        return self._client

    def close(self) -> None:
        """Close the client if this cache needed remote access."""
        if self._client is not None:
            self._client.close()
            self._client = None

    def path(self, spec: RemoteFile) -> Path:
        """Find where a pinned R2 object or ZIP member belongs locally.

        A whole R2 object uses its own SHA-256 as the directory name and the
        filename from its R2 key. ZIP members go under ``zip-members``, using
        the ZIP's SHA-256 and their paths inside it. A member can have the
        same name as its archive. This keeps ``land_polygons.shp`` beside its
        ``.dbf`` and ``.shx`` files so GDAL can open the Shapefile.

        Args:
            spec: A whole object's R2 pin, or a member pin with an ``archive``
                pin and the exact ``member`` name inside that ZIP.

        Returns:
            The absolute cache path, whether or not the file exists yet.

        Raises:
            ValueError: A pin or member path is invalid.
        """
        path, _, _ = self._entry(spec)
        return path

    def _entry(self, spec: RemoteFile) -> tuple[Path, str, int]:
        """Locate a pinned object or member without preparing a download.

        Args:
            spec: A direct R2 pin or a ZIP member with its archive pin.

        Returns:
            The cache path, expected SHA-256, and expected byte count.
        """
        digest, size = _fingerprint(spec)
        if "archive" in spec:
            archive, member = _zip_member(spec)
            archive_digest, _ = _fingerprint(archive)
            _location(archive)
            path = self.directory / "zip-members" / archive_digest / member
        else:
            _, key = _location(spec)
            path = self.directory / digest / Path(key).name
        return path, digest, size

    def _write(self, spec: RemoteFile, size: int, output: IO[bytes]) -> bool:
        """Write a whole R2 object or extract one member of a verified ZIP.

        Args:
            spec: The requested object's or member's pin.
            size: Expected byte count.
            output: Open temporary file to receive the bytes.

        Returns:
            Whether this call downloaded the object or its containing archive.
        """
        if "archive" not in spec:
            bucket, key = _location(spec)
            self._download(bucket, key, size, output)
            return True

        archive, member = _zip_member(spec)
        path, downloaded = self.acquire_with_status(archive)
        with zipfile.ZipFile(path) as packed:
            with packed.open(archive_member(packed, member)) as source:
                shutil.copyfileobj(source, output, 1 << 20)
        return downloaded

    def acquire(self, spec: RemoteFile) -> Path:
        """Reuse or fetch one complete R2 object or requested ZIP member.

        Args:
            spec: Expected file bytes and their R2 or ZIP location.

        Returns:
            The verified local file path.
        """
        path, _ = self.acquire_with_status(spec)
        return path

    def acquire_with_status(self, spec: RemoteFile) -> tuple[Path, bool]:
        """Acquire a verified file and report whether this call downloaded it.

        Args:
            spec: Expected file bytes and their R2 or ZIP location.

        Returns:
            The verified path and whether this call fetched bytes from R2.
            Extracting a member from a cached ZIP counts as local reuse.
        """
        identity = self._entry(spec)
        path, digest, size = identity
        downloaded = False
        try:
            info = path.stat()
        except FileNotFoundError:
            downloaded, published = self._publish(spec, path, digest, size)
            info = path.stat()
            # Adding and removing a hard link changes only the last stamp field
            # (ctime). Reuse the checksum only for the file we just published.
            stamp = file_stamp(info)
            if published is not None and published[:-1] == stamp[:-1]:
                self._on_publish(path, stamp, digest)
                self._verified[identity] = stamp
                return path, downloaded

        if self._verified.get(identity) != file_stamp(info):
            try:
                stamp = self._check_file(path, digest, size, info, self._checksum)
            except ValueError:
                # A concurrent publisher may have removed its temporary link
                # during hashing. Verify the final file once more in that case.
                current = path.stat()
                if current.st_nlink >= info.st_nlink:
                    raise
                stamp = self._check_file(path, digest, size, current, self._checksum)
            self._verified[identity] = stamp
        return path, downloaded

    @staticmethod
    def _check_file(
        path: Path,
        digest: str,
        size: int,
        info: os.stat_result,
        checksum: Callable[[Path], str],
    ) -> FileStamp:
        """Verify a file against its pin and check that it stayed unchanged.

        Args:
            path: File to verify.
            digest: Expected lowercase SHA-256.
            size: Expected number of bytes.
            info: File metadata from before verification.
            checksum: Compute or reuse the file's SHA-256.

        Returns:
            The verified file's stamp.

        Raises:
            ValueError: The file differs from the pin or changed during verification.
        """
        if (
            not S_ISREG(info.st_mode)
            or info.st_size != size
            or checksum(path) != digest
        ):
            raise ValueError(f"source file size or hash mismatch: {path}")
        stamp = file_stamp(info)
        if file_stamp(path.stat()) != stamp:
            raise ValueError(f"source changed during verification: {path}")
        return stamp

    def _publish(
        self, spec: RemoteFile, path: Path, digest: str, size: int
    ) -> tuple[bool, FileStamp | None]:
        """Publish a verified download or ZIP member without replacing another writer.

        Args:
            spec: Expected file bytes and their R2 or ZIP location.
            path: Final cache path.
            digest: Expected lowercase SHA-256.
            size: Expected number of bytes.

        Returns:
            Whether we downloaded bytes and the temporary file's verified stamp.
            A competing writer's file needs its own verification, so its stamp is None.
        """
        pending_directory = self._pending_download_directory or path.parent
        for directory in {path.parent, pending_directory}:
            directory.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=pending_directory, prefix="download-") as output:
            pending = Path(output.name)
            downloaded = self._write(spec, size, output.file)
            output.flush()
            # Only the final path and stamp are useful to other workers.
            stamp = self._check_file(pending, digest, size, pending.stat(), sha256_file)
            try:
                os.link(pending, path)
            except FileExistsError:
                return downloaded, None
            return downloaded, stamp

    def _download(self, bucket: str, key: str, size: int, output: IO[bytes]) -> None:
        """Stream one R2 object, check its byte count, and record the transfer time.

        Args:
            bucket: R2 bucket.
            key: R2 object key.
            size: Expected object byte count.
            output: Open temporary output file.

        Raises:
            ValueError: The object's length differs from the expected byte count.
            InterruptedError: The cancellation callback requested a stop.
        """
        self._check_cancelled()
        started = time.monotonic()
        try:
            with self._measure_download(key), self.client.open(bucket, key) as remote:
                if remote.size_bytes is not None and remote.size_bytes != size:
                    raise ValueError("R2 source file size or hash mismatch")
                remaining = size
                while remaining:
                    self._check_cancelled()
                    chunk = remote.body.read(min(4 << 20, remaining))
                    if not chunk:
                        break
                    output.write(chunk)
                    remaining -= len(chunk)
                if remaining or remote.body.read(1):
                    raise ValueError("R2 source file size or hash mismatch")
        finally:
            self.downloads.append(Download(started, time.monotonic()))
