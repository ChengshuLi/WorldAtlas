"""Check runtime identification without relying on external commands."""

import os
import shutil
import sys
import unittest
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch

from pyproj import datadir

from worldatlas.shared.files import pin_file
from worldatlas.shared.runtime import (
    RuntimeIdentity,
    computational_runtime,
    runtime_identity,
)


class RuntimeIdentityTests(unittest.TestCase):
    def test_identity_works_without_executable_search_path(self):
        with (
            patch.dict(os.environ, {"PATH": ""}),
            patch.object(
                shutil, "which", side_effect=AssertionError("no external tool lookup")
            ),
        ):
            identity = runtime_identity()
        self.assertEqual(identity.keys(), RuntimeIdentity.__required_keys__)
        self.assertEqual(identity["python"], sys.version)
        self.assertEqual(identity["pydantic"], version("pydantic"))
        self.assertEqual(identity["executable"], pin_file(sys.executable))
        self.assertEqual(
            identity["proj_database"],
            pin_file(Path(datadir.get_data_dir()) / "proj.db"),
        )

    def test_gdal_and_pyproj_report_their_own_proj_versions(self):
        with (
            patch("worldatlas.shared.runtime.osr.GetPROJVersionMajor", return_value=8),
            patch("worldatlas.shared.runtime.pyproj.proj_version_str", "9.6.0"),
        ):
            identity = runtime_identity()
        self.assertTrue(identity["gdal_proj"].startswith("8."))
        self.assertEqual(identity["pyproj_proj"], "9.6.0")

    def test_gdal_and_shapely_report_their_own_geos_versions(self):
        with (
            patch("worldatlas.shared.runtime.ogr.GetGEOSVersionMajor", return_value=4),
            patch("worldatlas.shared.runtime.ogr.GetGEOSVersionMinor", return_value=2),
            patch("worldatlas.shared.runtime.ogr.GetGEOSVersionMicro", return_value=1),
            patch("worldatlas.shared.runtime.shapely.geos_version_string", "3.14.1"),
        ):
            identity = runtime_identity()
        self.assertEqual(identity["gdal_geos"], "4.2.1")
        self.assertEqual(identity["shapely_geos"], "3.14.1")

    def test_computational_runtime_includes_every_version_except_storage_clients(self):
        identity = runtime_identity()
        versions = computational_runtime(identity)
        self.assertEqual(
            versions.keys(), RuntimeIdentity.__required_keys__ - {"boto3", "psycopg"}
        )
        for key, value in identity.items():
            with self.subTest(key=key):
                if key in ("executable", "proj_database"):
                    self.assertEqual(versions[key], value["sha256"])
                elif key not in ("boto3", "psycopg"):
                    self.assertEqual(versions[key], value)
