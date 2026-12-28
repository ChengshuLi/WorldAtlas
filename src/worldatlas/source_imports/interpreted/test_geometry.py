"""Test saving directly selected coordinates without downloading evidence."""

from contextlib import nullcontext, redirect_stdout
import io
import json
import os
import sys
import unittest
from unittest.mock import patch

import psycopg
from psycopg.types.json import Jsonb

from worldatlas.source_assets.test_support import insert_source
from worldatlas.source_imports.run_import import main, run_import


@unittest.skipUnless(
    os.environ.get("WORLDATLAS_TEST_DATABASE_URL"), "requires disposable PostgreSQL"
)
class InterpretedGeometryTests(unittest.TestCase):
    """Exercise the interpreted construction through its registry entry."""

    def setUp(self):
        self.database_url = os.environ["WORLDATLAS_TEST_DATABASE_URL"]
        self.database = psycopg.connect(self.database_url)
        self.addCleanup(self.database.close)
        self.addCleanup(self.database.rollback)
        self.point = dict(type="Point", coordinates=[10, 20])
        self.polygon = dict(
            type="Polygon",
            coordinates=[[[9, 18], [11, 18], [11, 21], [9, 21], [9, 18]]],
        )
        self.line = dict(type="LineString", coordinates=[[0, 50], [30, 50]])
        self.arguments = dict(
            source_ids=["evidence"],
            selections=[
                dict(feature_id="label", geometry=self.point),
                dict(feature_id="area", geometry=self.polygon),
                dict(feature_id="line", geometry=self.line),
            ],
        )
        insert_source(self.database, 'evidence', 'figure.pdf', b'x')
        self.store_arguments(self.arguments)

    def store_arguments(self, arguments):
        """Save the arguments for the test recipe.

        Args:
            arguments: JSON-compatible constructor arguments.
        """
        self.database.execute(
            "INSERT INTO atlas.construction_records(id,method,arguments,basis) "
            "VALUES ('recipe','interpreted_geometry',%s,'Reviewed coordinates') "
            "ON CONFLICT (id) DO UPDATE SET arguments=EXCLUDED.arguments",
            (Jsonb(arguments),),
        )

    def saved_features(self):
        """Return saved feature IDs, geometry, and construction IDs in ID order."""
        return self.database.execute(
            "SELECT id, geometry, construction_id FROM atlas.source_features "
            "WHERE construction_id='recipe' ORDER BY id"
        ).fetchall()

    def test_saves_exact_vertices_and_links_evidence_without_r2(self):
        output = io.StringIO()
        with (
            patch.object(sys, "argv", ["worldatlas-import", "--recipe", "recipe"]),
            patch.dict(os.environ, NEON_DATABASE_URL=self.database_url),
            patch("psycopg.connect", return_value=nullcontext(self.database)),
            patch("boto3.client") as r2_client,
            redirect_stdout(output),
        ):
            main()

        r2_client.assert_not_called()
        result = json.loads(output.getvalue())
        self.assertEqual(result["feature_ids"], ["label", "area", "line"])
        self.assertEqual(result["timing"]["download_seconds"], 0)
        self.assertEqual(
            self.saved_features(),
            [("area", self.polygon, "recipe"), ("label", self.point, "recipe"), ("line", self.line, "recipe")],
        )
        self.assertEqual(
            self.database.execute(
                "SELECT source_id FROM atlas.construction_sources WHERE construction_id='recipe'"
            ).fetchall(),
            [("evidence",)],
        )

    def test_edit_preserves_line_identity_and_rule_link(self):
        def connect():
            return nullcontext(self.database)

        run_import(connect, "recipe")
        self.database.execute(
            "INSERT INTO atlas.geographic_levels VALUES ('world',NULL);"
            "INSERT INTO atlas.geographic_entities(id,name,level_id,parent_id,physical_class) "
            "VALUES (0,'World','world',NULL,'mixed');"
            "INSERT INTO atlas.geographic_rules VALUES ('rule',0,'divide_area','land','cell',false,'Selected divide');"
            "INSERT INTO atlas.geographic_rule_features VALUES ('rule','line','boundary_line')"
        )
        self.line["coordinates"] = [[179, 0], [-179, 1], [-178, 1]]
        self.store_arguments(self.arguments)
        run_import(connect, "recipe")
        self.assertIn(("line", self.line, "recipe"), self.saved_features())
        self.assertEqual(
            self.database.execute("SELECT feature_id FROM atlas.geographic_rule_features").fetchall(),
            [("line",)],
        )

    def test_invalid_arguments_preserve_saved_features(self):
        def connect():
            return nullcontext(self.database)

        run_import(connect, "recipe")
        before = self.saved_features()
        cases = (
            (dict(source_ids=["evidence", "evidence"]), "distinct source IDs"),
            (dict(selections=[]), "feature IDs"),
        )
        for changes, message in cases:
            with self.subTest(changes=changes):
                self.store_arguments(dict(self.arguments, **changes))
                with self.assertRaisesRegex(ValueError, message):
                    run_import(connect, "recipe")
                self.assertEqual(self.saved_features(), before)

    def test_invalid_trace_preserves_all_saved_features(self):
        def connect():
            return nullcontext(self.database)

        run_import(connect, "recipe")
        before = self.saved_features()
        for points, error in (
            ([[0, 0], [0, 0], [1, 0]], "distinct"),
            ([[0, 0], [1, 1], [0, 0]], "retrace"),
            ([[0, 0], [2, 2], [0, 2], [2, 0]], "cross"),
            ([[179, 0], [-179, 2], [179, 2], [-179, 0]], "cross"),
        ):
            with self.subTest(points=points):
                self.line["coordinates"] = points
                self.store_arguments(self.arguments)
                with self.assertRaisesRegex(ValueError, error):
                    run_import(connect, "recipe")
                self.assertEqual(self.saved_features(), before)

    def test_recipe_rejects_invalid_geojson(self):
        geometries = (
            dict(type="Point", coordinates=[181, 20]),
            dict(type="Point", coordinates=[10, 91]),
            dict(type="Polygon", coordinates=[]),
            dict(type="Polygon", coordinates=[[[9, 18], [11, 18], [9, 18]]]),
            dict(type="LineString", coordinates=[[9, 18]]),
            dict(type="LineString", coordinates=[[1, True], [0, 0]]),
            dict(type="LineString", coordinates=[[1, 1, 1], [0, 0]]),
        )
        for geometry in geometries:
            with (
                self.subTest(geometry=geometry),
                self.assertRaises(psycopg.errors.CheckViolation) as rejected,
                self.database.transaction(),
            ):
                selection = dict(feature_id="invalid", geometry=geometry)
                self.store_arguments(dict(self.arguments, selections=[selection]))
            self.assertEqual(
                rejected.exception.diag.constraint_name, "construction_arguments_valid"
            )
