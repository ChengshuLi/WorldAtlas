# Shared project helpers

Source imports, builds, and releases share these helpers for opening connections, reading and writing files, identifying the runtime, and checking text.

## Use

Import the helper from its defining module. Use the project helpers for Neon and R2 connections. The caller owns the database queries and transactions, and closes the connection or client when its work finishes. [Connections and storage](../../../README.md#connections-and-storage)

## How it works

A `FilePin` pairs a local file path with the SHA-256 checksum of its expected contents. See [SourceCache](../source_assets/README.md#how-it-works) for remote source verification and [build checkpoints](../map_build/execution/README.md#checkpoints-and-attempts) for how the builder verifies local files on resume.

`NonEmptyText` requires at least one character outside Unicode’s `White_Space` set. Tabs, nonbreaking spaces and ideographic spaces alone fail this check. Build settings, typed construction arguments and nonblank database columns share the definition.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`database.py`](database.py) | Open a connection using `NEON_DATABASE_URL` or a supplied URL. |
| [`r2.py`](r2.py) | Create the client for the project's R2 endpoint and stream or manage objects. |
| [`files.py`](files.py) | Read and write JSON, publish files once fully written, and verify local file pins. |
| [`runtime.py`](runtime.py) | Read library versions and identify the PROJ database in the process running a build, import or review. |
| [`text.py`](text.py) | Define the nonblank text check for Python and SQL. |

Run `python .github/scripts/run_tests.py --suite shared` from the repository root. The source-assets and release suites also exercise the R2 and file helpers. [Project test setup](../../../README.md#python-checks)
