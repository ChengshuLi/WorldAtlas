# Shared project helpers

Source imports, builds, and releases share these helpers for opening connections, reading and writing files, identifying the runtime, and checking text.

## Use

Import the helper from its defining module. Use the project helpers for Neon and R2 connections. The caller owns the database queries and transactions, and closes the connection or client when its work finishes. [Connections and storage](../../../README.md#connections-and-storage)

## How it works

A `FilePin` pairs a local file path with the SHA-256 checksum of its expected contents. See [SourceCache](../source_assets/README.md#how-it-works) for remote source verification and [build checkpoints](../map_build/execution/README.md#checkpoints-and-attempts) for how the builder verifies local files on resume.

`NonEmptyText` requires at least one character outside Unicode’s `White_Space` set. Tabs, nonbreaking spaces and ideographic spaces alone fail this check. Build settings, typed construction arguments and nonblank database columns share the definition.

### Runtime identity

Each operation calls [`runtime_identity()`](runtime.py) in its own process. The record includes Python and library versions, plus file pins for the Python executable and PyProj’s projection database. It records GDAL’s own GEOS and PROJ versions because they can differ from those used by Shapely and PyProj.

The [map build](../map_build/execution/README.md#code-snapshots) saves this record in each attempt’s `producer.json`. The [boundary importer](../source_imports/boundaries/README.md) returns it in the command’s JSON report.

Build resume and the review cache both use [`computational_runtime()`](runtime.py). Python and library versions must match, as must the checksums of the Python executable and PyProj’s projection database. File paths and the versions of the storage clients Boto3 and Psycopg do not affect this comparison. A mismatch stops a resume and makes the review rerun its checks. WorldAtlas code changes also trigger a fresh review but allow a build to resume.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`database.py`](database.py) | Open a connection using `NEON_DATABASE_URL` or a supplied URL. |
| [`r2.py`](r2.py) | Create the client for the project's R2 endpoint and stream or manage objects. |
| [`files.py`](files.py) | Read and write JSON, publish files once fully written, and verify local file pins. |
| [`runtime.py`](runtime.py) | Read library versions and identify the PROJ database in the process running a build, import or review. |
| [`text.py`](text.py) | Define the nonblank text check for Python and SQL. |

Run `python .github/scripts/run_tests.py --suite shared` from the repository root. The source-assets and release suites also exercise the R2 and file helpers. [Project test setup](../../../README.md#python-checks)
