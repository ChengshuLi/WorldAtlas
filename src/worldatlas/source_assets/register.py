"""Register a publisher file under a dataset already approved in Neon."""

import argparse
import os
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from typing import cast

from psycopg import Connection
from psycopg.rows import dict_row
from typing_extensions import TypedDict

from worldatlas.shared.database import connect_neon
from worldatlas.shared.files import sha256_file
from worldatlas.shared.r2 import make_r2_client
from worldatlas.shared.text import NonEmptyText, is_nonblank


class SourceRegistration(TypedDict):
    """Describe one capture without specifying a storage location or checksum."""

    dataset_id: NonEmptyText
    id: NonEmptyText
    title: NonEmptyText
    provider: NonEmptyText
    source_uri: NonEmptyText
    license_name: NonEmptyText
    license_uri: NonEmptyText
    attribution: NonEmptyText


def register_source(
    database: Connection, source: SourceRegistration, path: Path
) -> str:
    """Reuse a cataloged file or upload and verify it in one catalog transaction.

    Args:
        database: Shared catalog connection to Neon main.
        source: Publisher metadata and the registered dataset ID.
        path: Local file with the publisher's original basename.

    Returns:
        The source ID to cite, which can differ from the requested ID when the
        same bytes already exist.
    """
    digest = sha256_file(path)
    size = path.stat().st_size
    with database.transaction():
        # Let Neon validate the dataset and generate the destination before upload.
        # The insert remains invisible until the read-back succeeds.
        inserted = database.execute(
            """INSERT INTO atlas.source_assets
               (id, title, provider, source_uri, license_name, license_uri,
                attribution, dataset_id, filename, sha256, size_bytes)
               VALUES (%(id)s, %(title)s, %(provider)s, %(source_uri)s,
                       %(license_name)s, %(license_uri)s, %(attribution)s,
                       %(dataset_id)s, %(filename)s, %(digest)s, %(size)s)
               ON CONFLICT DO NOTHING RETURNING r2_bucket, r2_key""",
            {**source, "filename": path.name, "digest": digest, "size": size},
        ).fetchone()
        if inserted is None:
            # A concurrent insert can conflict on the ID, the digest, or both.
            # Only the digest identifies the bytes we can reuse.
            existing = database.execute(
                "SELECT id, size_bytes FROM atlas.source_assets WHERE sha256=%s",
                (digest,),
            ).fetchone()
            if existing is None:
                raise ValueError(f"source ID already in use: {source['id']}")
            if existing[1] != size:
                raise ValueError("catalog size disagrees with the file checksum")
            return existing[0]

        bucket, key = inserted
        with closing(make_r2_client()) as r2:
            with path.open("rb") as stream:
                r2.put_if_missing(
                    bucket, key, stream, content_type="application/octet-stream"
                )
            with r2.open(bucket, key) as stored:
                checksum = sha256()
                for chunk in stored.body.iter_chunks(1024 * 1024):
                    checksum.update(chunk)
                if stored.size_bytes != size or checksum.hexdigest() != digest:
                    raise ValueError(f"R2 verification failed for {key}")
    return source["id"]


def copy_source(catalog: Connection, branch: Connection, source_id: str) -> None:
    """Copy the shared record for a branch-local construction foreign key.

    Args:
        catalog: Shared catalog on Neon main.
        branch: Working database with the approved dataset registry entry.
        source_id: Canonical ID returned by registration or found in the catalog.

    Raises:
        ValueError: The shared record is missing or the branch has a conflicting
            record. Never overwrite a file already cited by a construction.
    """
    lookup = "SELECT * FROM atlas.source_assets WHERE id = %s"
    with catalog.cursor(row_factory=dict_row) as cursor:
        record = cursor.execute(lookup, (source_id,)).fetchone()
    if record is None:
        raise ValueError(f"unknown shared source: {source_id}")

    # PostgreSQL generates the key again. Compare the entire row, including
    # the key and capture time, even if another process inserted it first.
    with branch.transaction(), branch.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            """INSERT INTO atlas.source_assets
               (id, title, provider, source_uri, license_name, license_uri,
                attribution, dataset_id, filename, sha256, size_bytes, created_at)
               VALUES (%(id)s, %(title)s, %(provider)s, %(source_uri)s,
                       %(license_name)s, %(license_uri)s, %(attribution)s,
                       %(dataset_id)s, %(filename)s, %(sha256)s, %(size_bytes)s,
                       %(created_at)s)
               ON CONFLICT DO NOTHING""",
            record,
        )
        if cursor.execute(lookup, (source_id,)).fetchone() != record:
            raise ValueError(f"branch differs from shared catalog for {source_id}")


def main() -> None:
    """Register or reuse a shared source and print the ID available on this branch."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--reuse", metavar="SOURCE_ID", help="Copy an existing source")
    mode.add_argument("file", nargs="?", type=Path, help="Original publisher file")
    fields = parser.add_argument_group("Required with a new file")
    fields.add_argument("--dataset-id", help="Registered provider/dataset ID")
    fields.add_argument("--id", help="Proposed source ID for the file")
    fields.add_argument("--title", help="Description including edition and coverage")
    fields.add_argument("--provider", help="Publisher name")
    fields.add_argument("--source-uri", help="Original download URL")
    fields.add_argument("--license-name", help="Name of the applicable license")
    fields.add_argument("--license-uri", help="Published license URL")
    fields.add_argument("--attribution", help="Credit required by the publisher")

    metadata = vars(parser.parse_args())
    path = metadata.pop("file")
    source_id = metadata.pop("reuse")
    if path is None:
        if any(value is not None for value in metadata.values()):
            parser.error("--reuse takes only a source ID")
    else:
        missing = [
            "--" + field.replace("_", "-")
            for field, value in metadata.items()
            if value is None or not is_nonblank(value)
        ]
        if missing:
            parser.error("supply nonblank values for " + ", ".join(missing))

    url = os.environ.get("NEON_CATALOG_URL")
    if url is None or not is_nonblank(url):
        parser.error("set NEON_CATALOG_URL to the shared catalog on main")

    # Commit the shared registration first so a retry after a failed branch
    # copy finds the file by checksum and skips the upload.
    with connect_neon(url=url, autocommit=True) as catalog, connect_neon() as branch:
        if path is not None:
            source_id = register_source(
                catalog, cast(SourceRegistration, metadata), path
            )
        copy_source(catalog, branch, source_id)
    print(source_id)
