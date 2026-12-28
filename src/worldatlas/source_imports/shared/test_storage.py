"""Working feature imports preserve relationships and save each calculation atomically."""

from contextlib import nullcontext
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import psycopg
from psycopg.types.json import Jsonb
from worldatlas.source_assets.test_support import insert_source
from worldatlas.source_imports.shared.runtime import Runtime
from worldatlas.source_imports.shared.storage import save_features
from worldatlas.source_imports.run_import import run_import
from worldatlas.source_imports.vector.features import read_features


@unittest.skipUnless(
    os.environ.get("WORLDATLAS_TEST_DATABASE_URL"), "requires disposable PostgreSQL"
)
class StorageTests(unittest.TestCase):
    def setUp(self):
        self.database = psycopg.connect(os.environ["WORLDATLAS_TEST_DATABASE_URL"])
        self.addCleanup(self.database.close)
        self.addCleanup(self.database.rollback)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.storage = Mock()
        self.enterContext(patch("boto3.client", return_value=self.storage))
        self.raw = json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"id": "a"},
                        "geometry": {"type": "Point", "coordinates": [10, 20]},
                    }
                ],
            }
        ).encode()
        self.add_source("raw", self.raw, "source.geojson")
        self.storage.get_object.side_effect = lambda **_: {"Body": io.BytesIO(self.raw)}
        self.recipe = dict(
            source_id="raw",
            id_field="id",
            selections=[dict(feature_id="point-a", source_feature_id="a")],
        )
        self.store()

    def add_source(self, ident, raw, key):
        insert_source(self.database, ident, key, raw)

    def store(self):
        self.database.execute(
            "INSERT INTO atlas.construction_records(id,method,arguments,basis) "
            "VALUES (%s,'selected_vector_features',%s,'Selected source point') "
            "ON CONFLICT(id) DO UPDATE SET arguments=EXCLUDED.arguments",
            ("__features", Jsonb(self.recipe)),
        )

    def build(self):
        return run_import(
            lambda: nullcontext(self.database),
            "__features",
            cache_dir=self.work,
        )

    def rows(self):
        return self.database.execute(
            "SELECT id,geometry,construction_id FROM atlas.source_features ORDER BY id"
        ).fetchall()

    def test_import_tagged_and_untagged_nodes_in_recipe_order(self):
        self.raw = (b'<osm version="0.6"><node id="7" lon="20" lat="10">'
                    b'<tag k="place" v="town"/><tag k="name" v="Test"/></node>'
                    b'<node id="8" lon="21" lat="11"/></osm>')
        self.add_source("nodes", self.raw, "nodes.osm")
        self.recipe = dict(source_id="nodes", id_field="osm_id", selections=[
            dict(feature_id="shore", source_feature_id="8"),
            dict(feature_id="town", source_feature_id=7, expected_tags={"place": "town"}),
        ])
        self.store()
        self.assertEqual(self.build()["feature_ids"], ["shore", "town"])
        self.assertEqual(self.rows(), [
            ("shore", {"type": "Point", "coordinates": [21, 11]}, "__features"),
            ("town", {"type": "Point", "coordinates": [20, 10]}, "__features"),
        ])

    def test_invalid_unmodified_polygon_fails_preview_and_import(self):
        self.build()
        before = self.rows()
        document = json.loads(self.raw)
        document["features"][0]["geometry"] = {
            "type": "Polygon",
            "coordinates": [[[0, 0], [2, 2], [2, 0], [0, 2], [0, 0]]],
        }
        self.raw = json.dumps(document).encode()
        path = self.work / "crossing.geojson"
        path.write_bytes(self.raw)
        with self.assertRaisesRegex(ValueError, "expected valid geometry"):
            read_features(path, id_field="id", selections=self.recipe["selections"])
        self.add_source("crossing", self.raw, path.name)
        self.recipe["source_id"] = "crossing"
        self.store()
        with self.assertRaisesRegex(ValueError, "expected valid geometry"):
            self.build()
        self.assertEqual(self.rows(), before)

    def test_repeat_and_recipe_edit_preserve_links_and_other_records(self):
        self.assertEqual(self.build()["feature_ids"], ["point-a"])
        before = self.rows()
        self.database.execute(
            "INSERT INTO atlas.geographic_levels VALUES ('world',NULL)"
        )
        self.database.execute(
            "INSERT INTO atlas.geographic_entities(id,name,level_id,physical_class) VALUES (0,'World','world','mixed')"
        )
        self.database.execute(
            "INSERT INTO atlas.geographic_rules VALUES ('related',0,'nearest_land','land','component',true,'Reference')"
        )
        self.database.execute(
            "INSERT INTO atlas.geographic_rule_features VALUES ('related','point-a','reference_component')"
        )
        self.recipe.update(member=None, layer=None)
        self.store()
        self.build()
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.storage.get_object.call_count, 1)
        self.assertEqual(
            self.database.execute(
                "SELECT count(*) FROM atlas.geographic_rule_features"
            ).fetchone()[0],
            1,
        )

    def test_saved_vector_recipe_replays_a_polygon_label_point(self):
        document = json.loads(self.raw)
        document["features"][0]["geometry"] = {
            "type": "Polygon",
            "coordinates": [[[0, 0], [4, 0], [4, 2], [0, 2], [0, 0]]],
        }
        self.raw = json.dumps(document).encode()
        self.add_source("region", self.raw, "region.geojson")
        self.recipe["source_id"] = "region"
        self.recipe["selections"][0]["interior_point"] = {}
        self.store()

        for _ in range(2):
            self.assertEqual(self.build()["feature_ids"], ["point-a"])
            self.assertEqual(
                self.rows(),
                [("point-a", {"type": "Point", "coordinates": [2, 1]}, "__features")],
            )

    def save(self, features):
        runtime = Runtime(
            connect=lambda: nullcontext(self.database),
            recipe_id="__features",
            method="selected_vector_features",
            arguments=self.recipe,
        )
        return save_features(runtime, features)

    def test_only_recipe_changes_block_a_pending_save(self):
        feature = dict(feature_id="point-a", geometry={"type": "Point", "coordinates": [1, 2]})
        self.database.execute(
            "UPDATE atlas.construction_records SET basis='Revised explanation' "
            "WHERE id='__features'"
        )
        self.assertEqual(self.save([feature]), ["point-a"])
        before = self.rows()
        self.database.execute(
            "UPDATE atlas.construction_records SET arguments=jsonb_set("
            "arguments, '{selections,0,source_feature_id}', to_jsonb('b'::text)) "
            "WHERE id='__features'"
        )
        with self.assertRaisesRegex(ValueError, "construction changed during calculation"):
            self.save([dict(feature_id="point-a", geometry={"type": "Point", "coordinates": [3, 4]})])
        self.assertEqual(self.rows(), before)

    def test_reimport_without_section_breaks_clears_saved_joins(self):
        geometry = {"type": "LineString", "coordinates": [[0, 0], [1, 1], [2, 0]]}
        line = dict(feature_id="line", geometry=geometry)
        breaks = dict(after_edges=[1], sha256="a" * 64)
        query = "SELECT geometry, section_breaks FROM atlas.source_features WHERE id='line'"

        self.save([dict(line, section_breaks=breaks)])
        self.assertEqual(self.database.execute(query).fetchone(), (geometry, breaks))

        self.save([line])
        self.assertEqual(self.database.execute(query).fetchone(), (geometry, None))

    def test_save_preserves_small_coordinates_and_unselected_features(self):
        self.build()
        geometry = {"type": "Point", "coordinates": [-0.0, 1e-24]}
        self.assertEqual(
            self.save([dict(feature_id="zero", geometry=geometry)]), ["zero"]
        )
        self.assertEqual(
            self.rows(),
            [
                ("point-a", {"type": "Point", "coordinates": [10, 20]}, "__features"),
                ("zero", geometry, "__features"),
            ],
        )

    def test_duplicate_and_blank_ids_leave_existing_geometry_intact(self):
        self.build()
        before = self.rows()
        feature = dict(
            feature_id="point-a", geometry={"type": "Point", "coordinates": [11, 21]}
        )
        for batch in ([], [feature, feature], [dict(feature, feature_id="  ")]):
            with self.assertRaisesRegex(
                ValueError, "feature IDs must be nonempty and unique"
            ):
                self.save(batch)
        self.assertEqual(self.rows(), before)

    def test_conflicting_feature_owner_rolls_back_an_earlier_insert(self):
        self.build()
        before = self.rows()
        recipe = dict(self.recipe, selections=[
            dict(feature_id="point-b", source_feature_id="a"),
            dict(feature_id="point-a", source_feature_id="a"),
        ])
        self.database.execute(
            "INSERT INTO atlas.construction_records(id,method,arguments,basis) "
            "VALUES ('__other','selected_vector_features',%s,'Select the fixture point')",
            (Jsonb(recipe),),
        )
        with self.assertRaisesRegex(ValueError, "feature ID already belongs to another construction"):
            run_import(lambda: nullcontext(self.database), "__other",
                       cache_dir=self.work)
        self.assertEqual(self.rows(), before)
