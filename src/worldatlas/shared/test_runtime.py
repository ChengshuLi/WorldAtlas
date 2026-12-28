"""Check runtime identification without relying on external commands."""

import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from pyproj import datadir

from worldatlas.shared.files import pin_file
from worldatlas.shared.runtime import RuntimeIdentity, runtime_identity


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
