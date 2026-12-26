# Shared project helpers

Source imports, builds, and releases share these helpers for opening connections, reading and writing files, and checking text.

## Use

Import the helper from its defining module. Use the project helpers for Neon and R2 connections. The caller owns the database queries and transactions, and closes the connection or client when its work finishes. [Connections and storage](../../../README.md#connections-and-storage)

## How it works

A [cataloged source](../source_assets/README.md#how-it-works) identifies remote bytes by bucket, key, size and SHA-256. `SourceCache` verifies those bytes and returns a local path. A build checkpoint records a local `FilePin` with the path and SHA-256. [Resume](../map_build/execution/README.md#checkpoints-and-attempts) verifies the saved files before reusing completed work.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`database.py`](database.py) | Open a connection using `NEON_DATABASE_URL` or a supplied URL. Release publication requires a direct connection to hold a lock for the session. |
| [`r2.py`](r2.py) | Create the client for the project's R2 endpoint and stream or manage objects. |
| [`files.py`](files.py) | Read and write JSON, publish files once fully written, and verify local file pins. A `FilePin` records a path and its expected SHA-256. |
| [`text.py`](text.py) | Define `NonEmptyText`, which requires at least one character outside Unicode's whitespace set. Python settings and database checks use the same rule. [Database schema](../../../database/README.md#schema) |

Run `python .github/scripts/run_tests.py --suite shared` from the repository root. The source-assets and release suites also exercise the R2 and file helpers. [Project test setup](../../../README.md#python-checks)
