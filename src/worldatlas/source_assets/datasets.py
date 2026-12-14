"""Register an approved dataset on Main and sync the registry to active branches."""

import argparse
from pathlib import Path
from typing import Annotated, NamedTuple

from psycopg import Connection, Error
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import StringConstraints, TypeAdapter

from worldatlas.shared.database import connect_neon, neon_connection_url
from worldatlas.shared.text import NonEmptyText

# Keep the database, region and owner login from Main's connection. Only the
# direct Neon endpoint label may differ between branches of the same project.
Endpoint = Annotated[str, StringConstraints(pattern=r"^ep-[a-z0-9-]+$")]
_ENDPOINTS = TypeAdapter(dict[NonEmptyText, Endpoint])
_READ = "SELECT id, name, publisher_url FROM atlas.source_datasets ORDER BY id"
_INSERT = """
    INSERT INTO atlas.source_datasets (id, name, publisher_url)
    VALUES (%s, %s, %s) ON CONFLICT (id) DO NOTHING
"""


class Dataset(NamedTuple):
    """Identify a publisher product shared by one or more raw files."""

    id: str
    name: str
    publisher_url: str


def worker_endpoints() -> dict[str, str]:
    """Read the active branches shared with the local worker launcher.

    Returns:
        Worker scope to direct Neon endpoint ID. An empty object means no workers.
    """
    path = Path.home() / ".config/worldatlas/worker-endpoints.json"
    return _ENDPOINTS.validate_json(path.read_bytes(), strict=True)


def _register(database: Connection, dataset: Dataset) -> list[Dataset]:
    """Register a dataset or accept an exact retry on Main.

    Args:
        database: Main's owner connection.
        dataset: Approved registry entry.

    Returns:
        The full registry in ID order, including the approved entry.
    """
    database.execute(_INSERT, dataset)
    registry = [Dataset(*row) for row in database.execute(_READ)]
    if dataset not in registry:
        raise ValueError(f"dataset {dataset.id} already has different metadata on main")
    return registry


def _sync(database: Connection, registry: list[Dataset]) -> None:
    """Fill missing entries and reject conflicting or extra rows on one branch.

    Args:
        database: Main's connection to the isolated branch.
        registry: Committed registry from Main in ID order.
    """
    with database.cursor() as cursor:
        cursor.executemany(_INSERT, registry)
        if cursor.execute(_READ).fetchall() != registry:
            raise ValueError("branch dataset registry differs from main")


def main() -> None:
    """Approve one dataset and synchronize all active geography branches."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset_id", help="Approved provider/dataset ID")
    parser.add_argument("name", help="Descriptive product name")
    parser.add_argument("publisher_url", help="Publisher's page for the dataset")
    args = parser.parse_args()
    endpoints = worker_endpoints()
    url = neon_connection_url(direct=True)
    host = str(conninfo_to_dict(url).get("host", ""))
    primary, _, domain = host.partition(".")
    if endpoints and (
        not domain
        or primary in endpoints.values()
        or len(set(endpoints.values())) != len(endpoints)
    ):
        parser.error("use distinct direct Neon endpoints for main and each worker")
    with connect_neon(url=url) as database:
        registry = _register(
            database, Dataset(args.dataset_id, args.name, args.publisher_url)
        )

    # A branch may be offline. Commit each independently and let the same
    # command catch up any missed registrations on the next run.
    failures = []
    for scope, endpoint in endpoints.items():
        branch = make_conninfo(url, host=f"{endpoint}.{domain}")
        try:
            with connect_neon(url=branch) as database:
                _sync(database, registry)
        except (Error, ValueError) as error:
            failures.append(f"{scope}: {error}")
    if failures:
        raise RuntimeError(
            "Dataset saved on main. Sync failed for " + "\n".join(failures)
        )
    print(f"{args.dataset_id} verified on main and {len(endpoints)} worker branches")
