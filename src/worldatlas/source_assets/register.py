"""Register a publisher file under a dataset already approved in Neon."""

import argparse
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from psycopg import Connection
from pydantic import TypeAdapter, with_config
from typing_extensions import TypedDict

from worldatlas.shared.database import connect_neon
from worldatlas.shared.files import sha256_file
from worldatlas.shared.r2 import make_r2_client
from worldatlas.shared.text import NonEmptyText


@with_config(extra="forbid")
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
        database: Working Neon connection.
        source: Publisher metadata and the registered dataset ID.
        path: Local file with the publisher's original basename.

    Returns:
        The source ID to cite, which can differ from the requested ID when the
        same bytes already exist.
    """
    digest = sha256_file(path)
    key = f"sources/{source['dataset_id']}/{digest}/{path.name}"
    size = path.stat().st_size
    with database.transaction():
        # Validate the dataset, key and metadata before sending bytes to R2.
        # The insert remains invisible until the read-back succeeds.
        inserted = database.execute(
            """INSERT INTO atlas.source_assets
               (id, title, provider, source_uri, license_name, license_uri,
                attribution, r2_bucket, r2_key, sha256, size_bytes)
               VALUES (%(id)s, %(title)s, %(provider)s, %(source_uri)s,
                       %(license_name)s, %(license_uri)s, %(attribution)s,
                       'worldatlas', %(key)s, %(digest)s, %(size)s)
               ON CONFLICT (sha256) DO NOTHING RETURNING id""",
            {**source, "key": key, "digest": digest, "size": size},
        ).fetchone()
        if inserted is None:
            existing = database.execute(
                "SELECT id FROM atlas.source_assets WHERE sha256=%s AND size_bytes=%s",
                (digest, size),
            ).fetchone()
            if existing is None:
                raise ValueError("catalog size disagrees with the file checksum")
            return existing[0]

        with closing(make_r2_client()) as r2:
            with path.open("rb") as stream:
                r2.put_if_missing(
                    "worldatlas", key, stream, content_type="application/octet-stream"
                )
            with r2.open("worldatlas", key) as stored:
                checksum = sha256()
                for chunk in stored.body.iter_chunks(1024 * 1024):
                    checksum.update(chunk)
                if stored.size_bytes != size or checksum.hexdigest() != digest:
                    raise ValueError(f"R2 verification failed for {key}")
    return source["id"]


def main() -> None:
    """Register one raw source and print the ID to use in recipes."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("metadata", type=Path, help="Source registration JSON")
    parser.add_argument("file", type=Path, help="Original publisher file")
    args = parser.parse_args()
    source = TypeAdapter(SourceRegistration).validate_json(
        args.metadata.read_bytes(), strict=True
    )
    with connect_neon() as database:
        source_id = register_source(database, source, args.file)
    print(source_id)
