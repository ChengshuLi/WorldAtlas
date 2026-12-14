"""Exercise registration with a disposable database and an in-memory R2 object."""

import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import psycopg
from botocore.response import StreamingBody

from worldatlas.source_assets.register import main, register_source


@unittest.skipUnless(
    os.environ.get("WORLDATLAS_TEST_DATABASE_URL"), "requires disposable PostgreSQL"
)
class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.db = psycopg.connect(os.environ["WORLDATLAS_TEST_DATABASE_URL"])
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.db.execute(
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

    def test_command_reuses_checksum_and_preserves_filename(self):
        metadata = self.path.with_suffix(".json")
        metadata.write_text(json.dumps(self.source))
        output = io.StringIO()
        with (
            patch("worldatlas.source_assets.register.connect_neon", return_value=contextlib.nullcontext(self.db)),
            patch("sys.argv", ["worldatlas-register-source", str(metadata), str(self.path)]),
            contextlib.redirect_stdout(output),
        ):
            main()
        self.assertEqual(output.getvalue().strip(), self.source["id"])
        key = f"sources/osm/nominatim/{self.digest}/island.geojson"
        self.assertEqual(self.storage.put_object.call_args.kwargs["Key"], key)
        self.assertEqual(self.storage.put_object.call_args.kwargs["IfNoneMatch"], "*")
        self.storage.get_object.assert_called_once_with(Bucket="worldatlas", Key=key)
        self.assertEqual(
            self.db.execute("SELECT dataset_id, r2_key FROM atlas.source_assets WHERE id=%s", (self.source["id"],)).fetchone(),
            ("osm/nominatim", key),
        )
        other = dict(self.source, id="different-id")
        self.assertEqual(register_source(self.db, other, self.path), self.source["id"])
        self.storage.put_object.assert_called_once()

    def test_unknown_dataset_and_working_names_never_upload(self):
        for changes, error in [
            (dict(dataset_id="openstreetmap/nominatim"), psycopg.errors.ForeignKeyViolation),
            (dict(id="osm-pass12-island"), psycopg.errors.CheckViolation),
            (dict(dataset_id="osm/nominatim/extra"), psycopg.errors.CheckViolation),
        ]:
            with self.subTest(changes=changes), self.assertRaises(error):
                register_source(self.db, self.source | changes, self.path)
        self.storage.put_object.assert_not_called()

    def test_bad_readback_rolls_back_registration(self):
        self.storage.get_object.return_value["Body"] = StreamingBody(io.BytesIO(b"x"*len(self.data)), len(self.data))
        with self.assertRaisesRegex(ValueError, "verification failed"):
            register_source(self.db, self.source, self.path)
        self.assertIsNone(self.db.execute("SELECT id FROM atlas.source_assets WHERE sha256=%s", (self.digest,)).fetchone())

    def test_inconsistent_catalog_size_is_an_error(self):
        self.db.execute(
            "INSERT INTO atlas.source_assets(id,title,provider,source_uri,license_name,"
            "license_uri,attribution,r2_bucket,r2_key,sha256,size_bytes) VALUES "
            "('prior','A','B','C','D','E','F','worldatlas',%s,%s,0)",
            (f"sources/osm/nominatim/{self.digest}/other.geojson", self.digest),
        )
        with self.assertRaisesRegex(ValueError, "catalog size"):
            register_source(self.db, self.source, self.path)
        self.storage.put_object.assert_not_called()
