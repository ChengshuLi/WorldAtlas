"""Describe source metadata, R2 objects and ZIP members."""

from typing import NotRequired

from typing_extensions import TypedDict

from worldatlas.shared.files import ByteCount, Sha256Digest
from worldatlas.shared.text import NonEmptyText


class SourceMetadata(TypedDict):
    """Describe the publisher, origin and licensing of a raw source."""

    title: NonEmptyText
    provider: NonEmptyText
    source_uri: NonEmptyText
    license_name: NonEmptyText
    license_uri: NonEmptyText
    attribution: NonEmptyText


class R2ObjectIdentity(TypedDict):
    """Identify a complete R2 object by location, size, and checksum."""

    r2_bucket: NonEmptyText
    r2_key: NonEmptyText
    sha256: Sha256Digest
    size_bytes: ByteCount


class R2ObjectPin(R2ObjectIdentity, closed=True):
    """Pin an R2 object with an optional source catalog ID."""

    source_id: NotRequired[NonEmptyText]


class ArchiveMember[Archive](TypedDict, closed=True):
    """Identify one ZIP member and pin the archive that contains it."""

    archive: Archive
    member: NonEmptyText
    sha256: Sha256Digest
    size_bytes: ByteCount


type RemoteFile = R2ObjectPin | ArchiveMember[R2ObjectPin]
