"""Supply connections and the recipe snapshot to source constructors."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from psycopg import Connection

from worldatlas.shared.files import JSONValue


@dataclass(frozen=True)
class Runtime:
    """Give a constructor the resources and record snapshot for one import.

    ``connect`` opens a PostgreSQL connection and ``cache_dir`` holds downloaded input
    files. The importer passes this object separately from the JSON arguments.
    ``recipe_id``, ``method``, and ``arguments`` identify the record and settings it
    used, so shared storage can confirm the settings still match on write.
    """

    connect: Callable[[], Connection]
    recipe_id: str
    method: str
    arguments: dict[str, JSONValue]
    cache_dir: Path | None = None
