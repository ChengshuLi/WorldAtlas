# Shared project helpers

Source imports, builds, and releases share these helpers for opening connections, reading and writing files, and checking text.

## Use

Import the helper from its defining module. Use the project helpers for Neon and R2 connections. The caller owns the database queries and transactions, and closes the connection or client when its work finishes. [Environment and credentials](../../../README.md#pipeline-code)

## How it works

A map build can read geographic records from Neon and save them as JSON. For raw inputs like coastline files, it uses `SourceCache` to find or download verified local copies from R2. As build tasks finish, the builder records their output paths and checksums so it can verify those files before reusing them on resume. [Map build](../map_build/README.md) · [Source cache](../source_assets/README.md)

## Code and tests

| File | Responsibility |
| --- | --- |
| [`database.py`](database.py) | Open a connection using `NEON_DATABASE_URL` or a supplied URL. Release publication requires a direct connection to hold a lock for the session. |
| [`r2.py`](r2.py) | Create the client for the project's R2 endpoint and stream or manage objects. |
| [`files.py`](files.py) | Read and write JSON, publish files once fully written, and verify local file pins. A `FilePin` records a path and its expected SHA-256. |
| [`text.py`](text.py) | Define `NonEmptyText`, which requires at least one character outside Unicode's whitespace set. Python settings and database checks use the same rule. [Database schema](../../../database/README.md#schema) |

Run `python .github/scripts/run_tests.py --suite shared` from the repository root. The source-assets and release suites also exercise the R2 and file helpers. [Project test setup](../../../README.md#python-checks)
