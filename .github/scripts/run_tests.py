"""Run the installed WorldAtlas test suites concurrently.

Run ``python .github/scripts/run_tests.py`` from the repository root.
Use ``--suite`` to select one suite. Suites that need PostgreSQL each
get their own database on a temporary local server.
"""

import argparse
import os
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

import worldatlas

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = Path(worldatlas.__file__).resolve().parent
SUITES = {
    'database': True,
    'geodesy': False,
    'source_assets': True,
    'source_imports': True,
    'map_build': True,
    'map_releases': True,
    'shared': False,
}


def run_suite(
    name: str, directory: Path, databases: dict[str, str]
) -> tuple[str, int, float, Path]:
    """Run one suite and capture its output in a log file.

    Args:
        name: Suite name from ``SUITES``.
        directory: Temporary directory for the log and test working files.
        databases: Connection strings keyed by suites that need PostgreSQL.

    Returns:
        The suite name, exit code, elapsed seconds, and log path.
    """
    started = time.monotonic()
    log = directory / (name + '.log')
    with log.open('w') as output:
        try:
            if name == 'database':
                with psycopg.connect(databases[name], autocommit=True) as database:
                    for script in ('catalog.sql', 'worker.sql'):
                        database.execute(
                            (ROOT / 'database/schema' / script).read_text()
                        )
                    for check in sorted((ROOT / 'database/tests').glob('*.sql')):
                        database.execute(check.read_text())
                        print('PASS', check.name, file=output)
                code = 0
            else:
                # The tests use local files and mock R2 requests.
                env = dict(
                    os.environ,
                    WORLDATLAS_TEST_DATABASE_URL=databases.get(name, ''),
                    AWS_EC2_METADATA_DISABLED='true',
                )
                if name + '_branch' in databases:
                    env['WORLDATLAS_TEST_BRANCH_URL'] = databases[name + '_branch']
                code = subprocess.run(
                    [
                        sys.executable,
                        '-m',
                        'unittest',
                        'discover',
                        '-s',
                        str(PACKAGE / name),
                        '-t',
                        str(PACKAGE.parent),
                    ],
                    env=env,
                    cwd=directory,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                ).returncode
        except Exception:
            traceback.print_exc(file=output)
            code = 1
    return name, code, time.monotonic() - started, log


def main() -> int:
    """Run the requested suites and return their combined exit status.

    For suites that use PostgreSQL, verify the generated SQL and prepare
    isolated fixtures. Stop the temporary server on exit.

    Returns:
        Zero when all selected suites pass or one if any suite fails.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--suite', choices=SUITES, help='run one suite; defaults to all suites'
    )
    args = parser.parse_args()
    selected = (args.suite,) if args.suite else tuple(SUITES)
    needs_database = any(SUITES[name] for name in selected)
    if needs_database:
        for module, filename in (
            (
                'worldatlas.source_imports.shared.contracts',
                'construction_contracts.sql',
            ),
            (
                'worldatlas.map_build.division.database_contracts',
                'geographic_rule_contracts.sql',
            ),
        ):
            if subprocess.run(
                [
                    sys.executable,
                    '-m',
                    module,
                    str(ROOT / 'database/schema' / filename),
                    '--check',
                ]
            ).returncode:
                return 1
    # Keep the socket path short enough for macOS. Python fixtures use
    # their ordinary temporary directories independently of the server.
    with tempfile.TemporaryDirectory(prefix='worldatlas-tests-', dir='/tmp') as temp:
        directory = Path(temp)
        data = directory / 'data'
        if needs_database:
            subprocess.run(
                [
                    'initdb',
                    '-D',
                    str(data),
                    '-U',
                    'postgres',
                    '-A',
                    'trust',
                    '--no-locale',
                    '--encoding=UTF8',
                ],
                check=True,
            )
            subprocess.run(
                [
                    'pg_ctl',
                    '-D',
                    str(data),
                    '-l',
                    str(directory / 'postgres.log'),
                    '-o',
                    f"-k {directory} -p 5432 -c listen_addresses=''",
                    '-w',
                    'start',
                ],
                check=True,
            )
        try:
            databases = {}
            if needs_database:
                base = make_conninfo(
                    user='postgres', dbname='postgres', host=str(directory)
                )
                with psycopg.connect(base, autocommit=True) as server:
                    for name in selected:
                        if not SUITES[name]:
                            continue
                        server.execute(
                            sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name))
                        )
                        url = make_conninfo(base, dbname=name)
                        subprocess.run(
                            [
                                'psql',
                                '-Xq',
                                '--dbname',
                                url,
                                '-f',
                                str(ROOT / 'database/schema.sql'),
                            ],
                            check=True,
                        )
                        databases[name] = url
                        if name in ('source_assets', 'map_releases'):
                            branch = name + '_branch'
                            server.execute(
                                sql.SQL('CREATE DATABASE {} TEMPLATE {}').format(
                                    sql.Identifier(branch), sql.Identifier(name)
                                )
                            )
                            databases[branch] = make_conninfo(base, dbname=branch)
            started = time.monotonic()
            failed = False
            with ThreadPoolExecutor(max_workers=len(selected)) as executor:
                futures = [
                    executor.submit(run_suite, name, directory, databases)
                    for name in selected
                ]
                for future in as_completed(futures):
                    name, code, elapsed, log = future.result()
                    failed |= code != 0
                    print(
                        f'\n{name}: {"FAILED" if code else "passed"} ({elapsed:.2f}s)',
                        flush=True,
                    )
                    print(log.read_text(), end='', flush=True)
            print(
                f'\nAll suites finished in {time.monotonic() - started:.2f}s wall time.',
                flush=True,
            )
            return int(failed)
        finally:
            if needs_database:
                subprocess.run(
                    ['pg_ctl', '-D', str(data), '-m', 'fast', '-w', 'stop'], check=True
                )


if __name__ == '__main__':
    sys.exit(main())
