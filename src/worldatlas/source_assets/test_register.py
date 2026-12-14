"""Exercise registration with a disposable database and an in-memory R2 object."""

import contextlib
import hashlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

import psycopg
from botocore.response import StreamingBody

from worldatlas.source_assets.register import copy_source, main, register_source


@unittest.skipUnless(
    os.environ.get("WORLDATLAS_TEST_DATABASE_URL"), "requires disposable PostgreSQL"
)
class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.db = psycopg.connect(os.environ["WORLDATLAS_TEST_DATABASE_URL"])
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.branch = psycopg.connect(os.environ["WORLDATLAS_TEST_BRANCH_URL"])
        self.addCleanup(self.branch.close)
        self.addCleanup(self.branch.rollback)
        for database in (self.db, self.branch):
            database.execute(
                "INSERT INTO atlas.source_datasets VALUES "
                "('osm/nominatim','OpenStreetMap Nominatim','https://nominatim.openstreetmap.org')"
            )
        self.source = dict(
            id="osm-nominatim-island",
            dataset_id="osm/nominatim",
            title="Island",
            provider="OpenStreetMap contributors",
            source_uri="https://example.org/query",
            attribution="OpenStreetMap contributors",
            license_name="ODbL",
            license_uri="https://example.org/license",
        )
        self.data = b"publisher bytes"
        self.digest = hashlib.sha256(self.data).hexdigest()
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(root) / "island.geojson"
        self.path.write_bytes(self.data)
        self.storage = self.enterContext(patch("boto3.client")).return_value
        self.storage.get_object.return_value = {
            "ContentLength": len(self.data),
            "Body": StreamingBody(io.BytesIO(self.data), len(self.data)),
        }

    def command(self, *args):
        output = io.StringIO()
        with (
            patch.dict(os.environ, NEON_CATALOG_URL="shared"),
            patch(
                "worldatlas.source_assets.register.connect_neon",
                side_effect=[
                    contextlib.nullcontext(self.db),
                    contextlib.nullcontext(self.branch),
                ],
            ) as connect,
            patch("sys.argv", ["worldatlas-register-source", *args]),
            contextlib.redirect_stdout(output),
        ):
            main()
        self.assertEqual(
            connect.call_args_list,
            [call(url="shared", autocommit=True), call()],
        )
        return output.getvalue().strip()

    def test_command_reuses_checksum_and_preserves_filename(self):
        args = [
            str(self.path),
            "--dataset-id",
            self.source["dataset_id"],
            "--id",
            self.source["id"],
            "--title",
            self.source["title"],
            "--provider",
            self.source["provider"],
            "--source-uri",
            self.source["source_uri"],
            "--license-name",
            self.source["license_name"],
            "--license-uri",
            self.source["license_uri"],
            "--attribution",
            self.source["attribution"],
        ]
        self.assertEqual(self.command(*args), self.source["id"])
        self.assertEqual(self.command("--reuse", self.source["id"]), self.source["id"])
        for database in (self.db, self.branch):
            self.assertEqual(
                database.execute("SELECT count(*) FROM atlas.source_assets").fetchone(),
                (1,),
            )
        query = "SELECT to_jsonb(s) FROM atlas.source_assets s"
        record = self.db.execute(query).fetchone()[0]
        self.assertEqual(record, self.branch.execute(query).fetchone()[0])
        self.assertEqual({k: record[k] for k in self.source}, self.source)
        key = f"sources/osm/nominatim/{self.digest}/island.geojson"
        self.assertEqual(self.storage.put_object.call_args.kwargs["Key"], key)
        self.assertEqual(self.storage.put_object.call_args.kwargs["IfNoneMatch"], "*")
        self.storage.get_object.assert_called_once_with(Bucket="worldatlas", Key=key)
        self.assertEqual(
            self.db.execute(
                "SELECT dataset_id, filename, r2_key FROM atlas.source_assets WHERE id=%s",
                (self.source["id"],),
            ).fetchone(),
            ("osm/nominatim", self.path.name, key),
        )
        other = dict(self.source, id="different-id")
        self.assertEqual(register_source(self.db, other, self.path), self.source["id"])
        self.storage.put_object.assert_called_once()

    def test_unknown_dataset_and_working_names_never_upload(self):
        for changes, error in [
            (
                dict(dataset_id="openstreetmap/nominatim"),
                psycopg.errors.ForeignKeyViolation,
            ),
            (dict(id="osm-pass12-island"), psycopg.errors.CheckViolation),
            (
                dict(dataset_id="osm/nominatim/extra"),
                psycopg.errors.ForeignKeyViolation,
            ),
        ]:
            with self.subTest(changes=changes), self.assertRaises(error):
                register_source(self.db, self.source | changes, self.path)
        self.storage.put_object.assert_not_called()

    def test_bad_readback_rolls_back_registration(self):
        self.storage.get_object.return_value["Body"] = StreamingBody(
            io.BytesIO(b"x" * len(self.data)), len(self.data)
        )
        with self.assertRaisesRegex(ValueError, "verification failed"):
            register_source(self.db, self.source, self.path)
        self.assertIsNone(
            self.db.execute(
                "SELECT id FROM atlas.source_assets WHERE sha256=%s", (self.digest,)
            ).fetchone()
        )

    def test_inconsistent_catalog_size_is_an_error(self):
        self.db.execute(
            "INSERT INTO atlas.source_assets(id,title,provider,source_uri,license_name,"
            "license_uri,attribution,dataset_id,filename,sha256,size_bytes) VALUES "
            "('prior','A','B','C','D','E','F','osm/nominatim','other.geojson',%s,0)",
            (self.digest,),
        )
        with self.assertRaisesRegex(ValueError, "catalog size"):
            register_source(self.db, self.source, self.path)
        self.storage.put_object.assert_not_called()

    def test_reuse_copies_without_upload_and_rejects_conflicting_records(self):
        ident = register_source(self.db, self.source, self.path)
        self.storage.reset_mock()
        self.assertEqual(self.command("--reuse", ident), ident)
        self.storage.put_object.assert_not_called()
        self.storage.get_object.assert_not_called()
        self.branch.execute("UPDATE atlas.source_assets SET title='Different'")
        with self.assertRaisesRegex(ValueError, "branch differs"):
            copy_source(self.db, self.branch, ident)
        with self.assertRaisesRegex(ValueError, "unknown shared source"):
            copy_source(self.db, self.branch, "unknown")

    def test_invalid_arguments_fail_before_connecting(self):
        file = str(self.path)
        for args, message in [
            ([file], "--dataset-id"),
            ([file, "--id", "  "], "--id"),
            (["metadata.json", file], "unrecognized arguments"),
            (["--reuse", "x", file], "not allowed"),
            (["--reuse", "x", "--title", "Mixed"], "--reuse takes only"),
            (["--reuse", "x"], "NEON_CATALOG_URL"),
        ]:
            with (
                self.subTest(args=args),
                patch.dict(os.environ, NEON_CATALOG_URL=" "),
                patch("sys.argv", ["worldatlas-register-source", *args]),
                patch("worldatlas.source_assets.register.connect_neon") as connect,
                contextlib.redirect_stderr(io.StringIO()) as stderr,
                self.assertRaises(SystemExit) as error,
            ):
                main()
            self.assertEqual(error.exception.code, 2)
            self.assertIn(message, stderr.getvalue())
            connect.assert_not_called()
        self.storage.put_object.assert_not_called()

    def test_same_id_is_reusable_only_for_identical_bytes(self):
        ident = register_source(self.db, self.source, self.path)
        self.assertEqual(register_source(self.db, self.source, self.path), ident)
        self.path.write_bytes(b"different bytes")
        with self.assertRaisesRegex(ValueError, "source ID already in use"):
            register_source(self.db, self.source, self.path)
        self.storage.put_object.assert_called_once()

    def test_retry_after_main_supplies_missing_dataset_on_branch(self):
        ident = register_source(self.db, self.source, self.path)
        self.branch.execute(
            "DELETE FROM atlas.source_datasets WHERE id='osm/nominatim'"
        )
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            self.command("--reuse", ident)
        dataset = self.db.execute(
            "SELECT * FROM atlas.source_datasets WHERE id='osm/nominatim'"
        ).fetchone()
        self.branch.execute(
            "INSERT INTO atlas.source_datasets VALUES (%s,%s,%s)", dataset
        )
        self.assertEqual(self.command("--reuse", ident), ident)
        self.storage.put_object.assert_called_once()
