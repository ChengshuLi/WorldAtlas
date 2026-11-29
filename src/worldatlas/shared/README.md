# Shared project helpers

Source imports, builds, and releases share these helpers for opening connections, reading and writing files, and checking text.

## Use

Import the helper from its defining module. Use the project helpers for Neon and R2 connections. The caller owns the database queries and transactions, and closes the connection or client when its work finishes. [Environment and credentials](../../../README.md#pipeline-code)

## How it works

- `database.py` opens Neon connections using `NEON_DATABASE_URL` or a URL supplied by the caller. Use `neon_connection_url(direct=True)` when an operation requires a direct connection, such as release publication with session-level locks.
- `r2.py` creates the R2 client for the project's endpoint and wraps object operations. Use the shared `SourceCache` when you need a verified local copy of a raw input. It owns local file naming, checksum checks, and cache reuse. [Source cache](../source_assets/README.md)
- `files.py` reads and writes JSON, publishes complete local files, and checks SHA-256 digests. A local `FilePin` records a path and expected SHA-256. Use it to check that a saved file still has the same contents.
- `text.py` defines the shared nonblank rule. A value must include at least one character outside Unicode's whitespace set. Recipe and build settings use the same rule as the database checks. [Database schema guide](../../../database/README.md#schema)

## Code and tests

| File | Responsibility |
| --- | --- |
| [`database.py`](database.py) | Read the Neon URL and open a connection. |
| [`r2.py`](r2.py) | Stream and manage objects in R2. |
| [`files.py`](files.py) | Read, verify, and write local files. |
| [`text.py`](text.py) | Define `NonEmptyText` and the Unicode nonblank check. |

Run `python .github/scripts/run_tests.py --suite shared` from the repository root. The source-assets and release suites also exercise the R2 and file helpers. [Project test setup](../../../README.md#python-checks)
