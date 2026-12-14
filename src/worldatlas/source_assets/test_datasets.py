"""Check Main-only dataset registration with a disposable worker database."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import psycopg
from psycopg.conninfo import conninfo_to_dict

from worldatlas.source_assets import datasets


@unittest.skipUnless(
    os.environ.get("WORLDATLAS_TEST_BRANCH_URL"), "requires disposable PostgreSQL"
)
class DatasetTests(unittest.TestCase):
    def setUp(self):
        self.primary = self.connection("WORLDATLAS_TEST_DATABASE_URL")
        self.worker = self.connection("WORLDATLAS_TEST_BRANCH_URL")
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=home))
        self.config = home / ".config/worldatlas/worker-endpoints.json"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(json.dumps({"north": "ep-north"}))
        self.enterContext(
            patch.dict(
                os.environ,
                NEON_DATABASE_URL="postgresql://owner@ep-main.example/worldatlas",
            )
        )
        self.enterContext(
            patch.object(datasets, "connect_neon", side_effect=self.connect)
        )
        self.entry = ("provider/lakes", "Published lakes", "https://example.org/lakes")
        self.contacts = []

    def connection(self, variable):
        db = psycopg.connect(os.environ[variable])
        self.addCleanup(db.close)
        self.addCleanup(db.rollback)
        return db

    def connect(self, *, url):
        settings = conninfo_to_dict(url)
        self.assertEqual(settings["user"], "owner")
        host = settings["host"]
        self.contacts.append(host)
        if host == "ep-offline.example":
            raise psycopg.OperationalError("unreachable")
        return contextlib.nullcontext(
            {"ep-main.example": self.primary, "ep-north.example": self.worker}[host]
        )

    def register(self):
        with (
            patch("sys.argv", ["worldatlas-register-dataset", *self.entry]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            datasets.main()

    def test_retry_fills_all_missing_rows_and_leaves_assets_alone(self):
        self.primary.execute(
            "INSERT INTO atlas.source_datasets VALUES ('provider/rivers','Rivers','https://example.org/rivers')"
        )
        self.config.write_text(json.dumps({"south": "ep-offline", "north": "ep-north"}))
        with self.assertRaisesRegex(RuntimeError, "south.*unreachable"):
            self.register()
        self.assertEqual(
            self.contacts, ["ep-main.example", "ep-offline.example", "ep-north.example"]
        )
        self.config.write_text(json.dumps({"north": "ep-north"}))
        self.register()
        for db in (self.primary, self.worker):
            self.assertEqual(
                db.execute(
                    "SELECT * FROM atlas.source_datasets ORDER BY id"
                ).fetchall(),
                [
                    self.entry,
                    ("provider/rivers", "Rivers", "https://example.org/rivers"),
                ],
            )
        self.assertEqual(
            self.worker.execute("SELECT count(*) FROM atlas.source_assets").fetchone(),
            (0,),
        )

    def test_no_workers_and_conflicting_retries(self):
        self.config.write_text("{}")
        self.register()
        self.assertEqual(self.contacts, ["ep-main.example"])
        self.entry = (self.entry[0], "Wrong", self.entry[2])
        with self.assertRaisesRegex(ValueError, "different metadata"):
            self.register()

    def test_worker_disagreement_is_reported_without_overwriting(self):
        self.worker.execute(
            "INSERT INTO atlas.source_datasets VALUES ('provider/lakes','Other','https://example.org')"
        )
        with self.assertRaisesRegex(RuntimeError, "north.*differs"):
            self.register()
        self.assertEqual(
            self.worker.execute("SELECT name FROM atlas.source_datasets").fetchone(),
            ("Other",),
        )

    def test_invalid_or_missing_roster_stops_before_writing(self):
        self.config.unlink()
        with self.assertRaises(FileNotFoundError):
            self.register()
        self.config.write_text('{"north":"ep-other.invalid"}')
        with self.assertRaises(ValueError):
            self.register()
        for invalid in [
            {"north": "ep-main"},
            {"north": "ep-north", "south": "ep-north"},
        ]:
            self.config.write_text(json.dumps(invalid))
            with (
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                self.register()
        self.assertEqual(self.contacts, [])
