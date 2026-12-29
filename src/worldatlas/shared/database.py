"""Open connections to the Neon database configured for WorldAtlas."""

import os

import psycopg
from psycopg.conninfo import conninfo_to_dict

from worldatlas.shared.text import is_nonblank


def neon_connection_url(*, direct: bool = False) -> str:
    """Read the database connection string from the environment.

    Args:
        direct: Require a direct Neon connection for session-level locks.

    Returns:
        The connection string from ``NEON_DATABASE_URL``.

    Raises:
        ValueError: The setting is missing or uses a pooler when direct access
            is required.
    """
    connection = os.environ.get("NEON_DATABASE_URL")
    if connection is None or not is_nonblank(connection):
        raise ValueError("set NEON_DATABASE_URL to the WorldAtlas database")
    if (
        direct
        and "-pooler." in str(conninfo_to_dict(connection).get("host", "")).lower()
    ):
        raise ValueError("use a direct Neon connection for session-level locks")
    return connection


def rc_connection_url() -> str:
    """Locate the separate database used for a release candidate.

    Returns:
        The candidate connection string.

    Raises:
        ValueError: The candidate is missing or points back to main.
    """
    url = os.environ.get("NEON_RC_URL", "").strip()
    if not url:
        raise ValueError("set NEON_RC_URL to the candidate branch")
    main = conninfo_to_dict(neon_connection_url(direct=True))
    rc = conninfo_to_dict(url)
    # A pooled address and its direct DNS name can reach the same database.
    host = str(rc.get("host", "")).lower().rstrip(".").replace("-pooler.", ".")
    if not host or (
        host == str(main.get("host")).lower().rstrip(".")
        and rc.get("dbname", rc.get("user")) == main.get("dbname", main.get("user"))
    ):
        raise ValueError("use separate databases for main and the candidate")
    return url


def connect_neon(
    *, url: str | None = None, autocommit: bool = False
) -> psycopg.Connection:
    """Open a Neon connection with a 15-second connection timeout.

    Args:
        url: Previously loaded connection string. Read the environment when omitted.
        autocommit: Commit statements outside an explicit transaction individually.

    Returns:
        A new connection. The caller closes it and manages transactions.
    """
    return psycopg.connect(
        neon_connection_url() if url is None else url,
        autocommit=autocommit,
        connect_timeout=15,
    )
