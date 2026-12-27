"""Freeze one coherent dependency selection and validate its executable contracts."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest

import psycopg
from psycopg.types.json import Jsonb

from worldatlas.source_assets.test_support import insert_source
from worldatlas.source_imports.watersheds.build_boundary import section_breaks
from worldatlas.map_build.inputs.selection import (
    prepare_build_selection,
    prepare_geography,
    read_saved_build_selection,
    read_selection,
    validate_map_code_bindings,
)
from worldatlas.map_build.test_support import selection
from worldatlas.shared.files import compact_json_bytes
from worldatlas.source_assets.catalog import catalog_sources


class BindingTests(unittest.TestCase):
    def setUp(self):
        self.frozen = selection()
        self.geography = self.frozen["geography"]
        self.geography["entities"].append(
            dict(
                id=2,
                name="Asia",
                parent_id=0,
                level_id="continent",
                physical_class="mixed",
            )
        )
        self.geography["category_bindings"] = [
            dict(code=18, entity_id=2, physical_class="land"),
            dict(code=2, entity_id=2, physical_class="water"),
        ]

    def test_saved_selection_compiles_only_the_requested_branch_and_ancestors(self):
        self.geography['entities'].extend(
            [
                dict(id=3, parent_id=0, physical_class='land'),
                dict(id=4, parent_id=2, physical_class='land'),
                dict(id=5, parent_id=3, physical_class='land'),
            ]
        )
        self.geography['rules'] = [
            dict(
                id=str(parent), parent_id=parent, operation='assign_area',
                physical_class='land', unit='cell', unassigned_only=False,
            )
            for parent in (0, 2, 3)
        ]
        self.geography['rule_targets'] = [
            dict(rule_id=str(parent), entity_id=child, label_point_id=None)
            for parent, child in ((0, 2), (2, 4))
        ]
        compiled = prepare_geography(self.geography, [2])
        self.assertEqual(list(compiled), [0, 2])
        with self.assertRaisesRegex(ValueError, 'target'):
            prepare_geography(self.geography)

    def test_edited_selection_keeps_polygon_rings_strict(self):
        self.geography["features"] = [dict(
            id="edited", geometry=dict(type="Polygon", coordinates=[[[0, 0], [1, 0], [1, 1], [0, 1]]]),
        )]
        with self.assertRaisesRegex(ValueError, "closed"):
            prepare_geography(self.geography)

    def test_invalid_bindings_identify_the_problem(self):
        for override, message in (
            ({"code": 0}, "map code 0 must be an integer from 1 to 4294967295"),
            ({"code": 2**32}, "map code 4294967296 must be an integer from 1 to 4294967295"),
            ({"code": True}, "map code True must be an integer from 1 to 4294967295"),
            ({"entity_id": True}, "map code 4 refers to invalid entity ID True"),
            ({"entity_id": 0}, "map code 4 refers to invalid entity ID 0"),
            ({"entity_id": 999}, "map code 4 refers to invalid entity ID 999"),
            ({"physical_class": "mixed"}, "map code 4 has invalid physical class 'mixed'"),
            ({"code": 18}, "map code 18 is used twice"),
            ({}, "Asia has two land map codes"),
        ):
            with self.subTest(override=override):
                geography = deepcopy(self.geography)
                binding = dict(code=4, entity_id=2, physical_class="land") | override
                geography["category_bindings"].append(binding)
                with self.assertRaises(ValueError) as error:
                    validate_map_code_bindings(geography)
                self.assertEqual(str(error.exception), message)

    def test_map_code_must_match_the_entity_physical_class(self):
        self.geography["entities"][-1]["physical_class"] = "land"
        with self.assertRaisesRegex(
            ValueError, "map code 2 assigns water to Asia, whose physical class is land"
        ):
            validate_map_code_bindings(self.geography)

    def test_saved_values_are_read_without_querying_neon(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "selection.json"
            path.write_bytes(compact_json_bytes(self.frozen))
            self.assertEqual(read_saved_build_selection(path), self.frozen)
            self.frozen["schema"] = "worldatlas-input-selection-v1"
            path.write_text(json.dumps(self.frozen))
            with self.assertRaisesRegex(ValueError, "captured implementation"):
                read_saved_build_selection(path)

    def test_saved_boundaries_require_verified_breaks_before_build(self):
        geometry = dict(type="MultiLineString", coordinates=[
            [[179, 1], [180, 2]], [[-180, 2], [-179, 3], [-178, 4]],
        ])
        args = dict(sources={"water": "pin"}, sections=[dict(line="a"), dict(line="b")])
        feature = dict(id="ridge", construction_id="route", geometry=geometry)
        self.geography["features"] = [feature]
        self.frozen["construction_records"] = [
            dict(id="route", method="watershed_boundary", arguments=args)
        ]
        self.frozen["raw_sources"] = [dict(source_id="pin", sha256="a" * 64)]

        def measured(ends, lengths):
            data = [args, {"pin": "a" * 64}, geometry, ends, lengths]
            return dict(after_edges=ends, connector_m=lengths,
                        sha256=hashlib.sha256(compact_json_bytes(data)).hexdigest())

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "selection.json"

            def prepare():
                path.write_bytes(compact_json_bytes(self.frozen))
                saved = read_saved_build_selection(path)
                self.assertEqual(saved, self.frozen)
                prepare_build_selection(saved)

            def reject():
                with self.assertRaisesRegex(ValueError, "ridge.*route"):
                    prepare()

            valid = measured([1], {})
            feature["section_breaks"] = valid
            prepare()
            for ends in ([], [True], [0], [3], [4], [1.0]):
                feature["section_breaks"] = measured(ends, {})
                reject()
            feature["section_breaks"] = valid
            geometry["coordinates"][0][0][1] = 2
            reject()
            geometry["coordinates"][0][0][1] = 1
            self.frozen["raw_sources"][0]["sha256"] = "b" * 64
            reject()
            self.frozen["raw_sources"].clear()
            reject()
            self.frozen["raw_sources"] = [dict(source_id="pin", sha256="a" * 64)]
            args["sections"] = [dict(line="a")]
            reject()
            del feature["section_breaks"]
            prepare()
            for section in (dict(flow={}), dict(divide="rim", via=[dict(point=[1, 2])])):
                args["sections"] = [section]
                reject()
                for lengths in ({}, {"0": True}, {"0": -1}, {"1": 0}):
                    feature["section_breaks"] = measured([], lengths)
                    reject()
                feature["section_breaks"] = measured([], {"0": 0.0})
                prepare()
                del feature["section_breaks"]

            feature["geometry"] = dict(type="Point", coordinates=[1, 2])
            feature["section_breaks"] = measured([], {"0": 0.0})
            reject()
            self.frozen["construction_records"][0]["method"] = "selected_vector_features"
            reject()
            self.frozen["construction_records"][0]["method"] = "watershed_boundary"
            del feature["section_breaks"]
            for sections in ([], [None]):
                args["sections"] = sections
                reject()
            del args["sections"]
            reject()
            self.frozen["construction_records"].clear()
            with self.assertRaisesRegex(ValueError, "Missing construction route"):
                prepare()

    def test_preparing_geography_rejects_an_unsupported_schema(self):
        geography = dict(self.geography, schema="obsolete")
        with self.assertRaisesRegex(ValueError, "unsupported geographic selection"):
            prepare_geography(geography)


@unittest.skipUnless(
    os.environ.get("WORLDATLAS_TEST_DATABASE_URL"), "requires disposable PostgreSQL"
)
class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.url = os.environ["WORLDATLAS_TEST_DATABASE_URL"]
        self.writer = psycopg.connect(self.url, autocommit=True)
        self.addCleanup(self.writer.close)
        self.addCleanup(self.remove)
        self.geometry = dict(type="Point", coordinates=[10.0, 20.0])
        self.recipe = dict(
            source_id="__selection_raw",
            id_field="id",
            selections=[
                dict(feature_id="__selection_point", source_feature_id="provider")
            ],
        )
        with self.writer.transaction():
            self.writer.execute(
                "INSERT INTO atlas.geographic_levels VALUES ('world',NULL),('continent','world')"
            )
            self.writer.execute(
                "INSERT INTO atlas.geographic_entities(id,name,level_id,parent_id,physical_class,color_rgb) VALUES (0,'World','world',NULL,'mixed',NULL),(2,'Asia','continent',0,'mixed','#123456')"
            )
            self.key = insert_source(self.writer, '__selection_raw', 'selected', b'x', title='First', digest='a' * 64)
            self.writer.execute(
                "INSERT INTO atlas.construction_records(id,method,arguments,basis) "
                "VALUES ('__selection_recipe','selected_vector_features',%s,'First')",
                (Jsonb(self.recipe),),
            )
            self.writer.execute(
                "INSERT INTO atlas.source_features VALUES ('__selection_point',%s,'__selection_recipe')",
                (Jsonb(self.geometry),),
            )
            self.writer.execute(
                "INSERT INTO atlas.geographic_rules VALUES ('__selection_rule',0,'assign_area','land','component',false,'Geographic decision')"
            )
            self.writer.execute(
                "INSERT INTO atlas.geographic_rule_features VALUES ('__selection_rule','__selection_point','scope_component')"
            )
            self.writer.execute(
                "INSERT INTO atlas.geographic_rule_targets VALUES ('__selection_target','__selection_rule',2,NULL)"
            )
            self.writer.execute(
                "INSERT INTO atlas.geographic_rule_sources VALUES ('__selection_rule','__selection_raw','Section 1','Supporting geographic interpretation')"
            )

    def remove(self):
        with self.writer.transaction():
            self.writer.execute(
                "DELETE FROM atlas.geographic_rules WHERE id='__selection_rule'"
            )
            self.writer.execute(
                "DELETE FROM atlas.source_features "
                "WHERE id IN ('__selection_point','__selection_line')"
            )
            self.writer.execute(
                "DELETE FROM atlas.construction_records WHERE id IN ('__selection_recipe','__line_recipe')"
            )
            self.writer.execute(
                "DELETE FROM atlas.source_assets WHERE id IN ('__selection_raw','__selection_study')"
            )
            self.writer.execute(
                "DELETE FROM atlas.geographic_entities WHERE id IN (0,2)"
            )
            self.writer.execute(
                "DELETE FROM atlas.geographic_levels WHERE id IN ('world','continent')"
            )

    def read(self, **kwargs):
        with psycopg.connect(self.url) as database:
            result = read_selection(database, **kwargs)
            self.assertEqual(
                database.info.transaction_status, psycopg.pq.TransactionStatus.IDLE
            )
            return result

    def test_selection_checks_breaks_against_the_current_recipe_and_geometry(self):
        line = dict(type="LineString", coordinates=[[1, 1], [2, 2], [3, 3]])
        args = dict(
            feature_id="__selection_line", sources={"raw": "__selection_raw"},
            lines={k: dict(source="raw", geojson_feature=i)
                   for i, k in enumerate(("first", "last"))},
            sections=[dict(line="first"), dict(line="last")],
            joins=[dict(near=[2, 2])], start=dict(point=[1, 1]), end=dict(point=[3, 3]),
        )
        breaks = section_breaks(line, dict(joins=[[2, 2]], connections={}),
                                args, {"__selection_raw": "a" * 64})
        with self.writer.transaction():
            self.writer.execute(
                "INSERT INTO atlas.construction_records(id,method,arguments,basis) "
                "VALUES ('__line_recipe','watershed_boundary',%s,'Boundary')", (Jsonb(args),)
            )
            self.writer.execute(
                "INSERT INTO atlas.source_features "
                "VALUES ('__selection_line',%s,'__line_recipe',%s)",
                (Jsonb(line), Jsonb(breaks)),
            )
            self.writer.execute(
                "UPDATE atlas.geographic_rules SET operation='divide_area',unit='cell' "
                "WHERE id='__selection_rule'"
            )
            self.writer.execute(
                "UPDATE atlas.geographic_rule_targets "
                "SET label_point_id='__selection_point' WHERE rule_id='__selection_rule'"
            )
            self.writer.execute(
                "INSERT INTO atlas.geographic_rule_features "
                "VALUES ('__selection_rule','__selection_line','boundary_line')"
            )
        frozen = self.read()
        prepare_build_selection(frozen)
        feature, point = frozen['geography']['features']
        self.assertEqual(feature['section_breaks'], breaks)
        self.assertNotIn('section_breaks', point)

        insert_source(self.writer, "__selection_study", "study", b"study")
        args["evidence_sources"] = ["__selection_study"]
        self.writer.execute(
            "UPDATE atlas.construction_records SET arguments=%s WHERE id='__line_recipe'",
            (Jsonb(args),),
        )
        cited = self.read()
        prepare_build_selection(cited)
        self.assertIn("__selection_study", {s["source_id"] for s in cited["raw_sources"]})
        self.assertEqual(cited["geography"]["features"], frozen["geography"]["features"])

        self.writer.execute(
            "UPDATE atlas.construction_records SET arguments=%s WHERE id='__line_recipe'",
            (Jsonb(dict(args, joins=[dict(near=[2.1, 2])])),),
        )
        frozen = self.read()
        with self.assertRaisesRegex(ValueError, "__selection_line.*__line_recipe"):
            prepare_build_selection(frozen)
        self.writer.execute(
            "UPDATE atlas.source_features SET section_breaks=NULL WHERE id='__selection_line'"
        )
        frozen = self.read()
        with self.assertRaisesRegex(ValueError, "__selection_line.*__line_recipe"):
            prepare_build_selection(frozen)

    def test_geometry_construction_raw_metadata_and_links_are_frozen(self):
        frozen = self.read()
        geography = frozen["geography"]
        self.assertEqual(geography["features"][0]["geometry"], self.geometry)
        self.assertEqual(
            frozen["construction_records"],
            [dict(id="__selection_recipe", method="selected_vector_features", arguments=self.recipe, basis="First")],
        )
        self.assertEqual(frozen["raw_sources"][0]["sha256"], "a" * 64)
        self.assertEqual(geography["rule_sources"][0]["source_id"], "__selection_raw")
        self.assertEqual(
            {(b["entity_id"], b["physical_class"]) for b in geography["category_bindings"]},
            {(2, "land"), (2, "water")},
        )
        first = compact_json_bytes(frozen)
        self.writer.execute(
            'UPDATE atlas.source_features SET geometry=\' {"type":"Point","coordinates":[11,21]}\' WHERE id=\'__selection_point\''
        )
        self.assertEqual(compact_json_bytes(frozen), first)
        self.assertEqual(
            self.read()["geography"]["features"][0]["geometry"]["coordinates"], [11, 21]
        )

    def test_repeatable_read_never_mixes_concurrent_edits(self):
        writer = self.writer

        class Interleave:
            def __init__(self, database):
                self.database = database
                self.changed = False

            def __getattr__(self, name):
                return getattr(self.database, name)

            def execute(self, query, *args):
                cursor = self.database.execute(query, *args)
                if "WITH selected_rules" in query and not self.changed:
                    self.changed = True
                    with writer.transaction():
                        writer.execute(
                            'UPDATE atlas.source_features SET geometry=\'{"type":"Point","coordinates":[11,21]}\' WHERE id=\'__selection_point\''
                        )
                        writer.execute(
                            "UPDATE atlas.source_assets SET title='Second' WHERE id='__selection_raw'"
                        )
                        writer.execute(
                            "UPDATE atlas.construction_records SET basis='Second' WHERE id='__selection_recipe'"
                        )
                return cursor

        with psycopg.connect(self.url) as database:
            frozen = read_selection(Interleave(database))
        self.assertEqual(frozen["geography"]["features"][0]["geometry"], self.geometry)
        self.assertEqual(frozen["raw_sources"][0]["title"], "First")
        self.assertEqual(
            frozen["construction_records"][0]["basis"], "First"
        )
        self.assertEqual(
            self.read()["construction_records"][0]["basis"], "Second"
        )

    def test_requested_missing_raw_source_fails(self):
        with self.assertRaisesRegex(ValueError, "missing"):
            self.read(raw_sources=["absent"])

    def test_requested_parent_includes_rules_for_its_ancestors(self):
        frozen = self.read(parents=[2])
        self.assertEqual([r['id'] for r in frozen['geography']['rules']], ['__selection_rule'])
        self.assertEqual([f['id'] for f in frozen['geography']['features']], ['__selection_point'])
        with self.assertRaisesRegex(ValueError, 'requested parent does not exist'):
            self.read(parents=[999])

    def test_import_catalog_resolves_distinct_ids_and_rejects_missing_assets(self):
        with psycopg.connect(self.url) as database:
            rows = catalog_sources(database, ['__selection_raw', '__selection_raw'])
            self.assertEqual(list(rows), ['__selection_raw'])
            self.assertEqual(rows['__selection_raw']['r2_key'], self.key)
            with self.assertRaisesRegex(ValueError, "raw source 'absent' is missing"):
                catalog_sources(database, ['__selection_raw', 'absent'])

    def test_geometry_edit_that_preserves_type_can_commit_during_rule_edit(self):
        with psycopg.connect(self.url) as rule, psycopg.connect(self.url) as feature:
            rule.execute(
                "UPDATE atlas.geographic_rules SET rationale='Second' WHERE id='__selection_rule'"
            )
            feature.execute("SET LOCAL lock_timeout='150ms'")
            feature.execute(
                "UPDATE atlas.source_features SET geometry=%s WHERE id='__selection_point'",
                (Jsonb(dict(type="Point", coordinates=[11, 21])),),
            )
            feature.commit()


@unittest.skipUnless(
    os.environ.get("WORLDATLAS_TEST_DATABASE_URL"), "requires disposable PostgreSQL"
)
class HierarchyConcurrencyTests(unittest.TestCase):
    def test_compatible_parent_and_child_edits_both_commit(self):
        url = os.environ["WORLDATLAS_TEST_DATABASE_URL"]
        edits_started = threading.Barrier(2, timeout=5)

        def edit(statement):
            with psycopg.connect(url) as database:
                database.execute("SET LOCAL lock_timeout='3s'")
                database.execute(statement)
                edits_started.wait()

        with psycopg.connect(url, autocommit=True) as setup:
            with setup.transaction():
                setup.execute(
                    "INSERT INTO atlas.geographic_levels VALUES "
                    "('world',NULL),('continent','world'),"
                    "('subcontinent','continent'),('region','subcontinent')"
                )
                setup.execute(
                    "INSERT INTO atlas.geographic_entities(id,name,level_id,parent_id,physical_class) VALUES "
                    "(0,'World','world',NULL,'mixed'),(2,'First','continent',0,'mixed'),"
                    "(3,'Second','continent',0,'mixed'),(10,'Parent','subcontinent',2,'mixed'),"
                    "(20,'Child','region',10,'mixed')"
                )
            try:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    edits = (
                        "UPDATE atlas.geographic_entities SET parent_id=3 WHERE id=10",
                        "UPDATE atlas.geographic_entities SET physical_class='land' WHERE id=20",
                    )
                    list(pool.map(edit, edits))
                entities = setup.execute(
                    "SELECT id,parent_id,physical_class FROM atlas.geographic_entities "
                    "WHERE id IN (10,20) ORDER BY id"
                ).fetchall()
                self.assertEqual(entities, [(10, 3, "mixed"), (20, 10, "land")])
            finally:
                with setup.transaction():
                    setup.execute("DELETE FROM atlas.geographic_entities WHERE id IN (0,2,3,10,20)")
                    setup.execute("DELETE FROM atlas.geographic_levels WHERE id IN ('world','continent','subcontinent','region')")

    def test_parent_edit_and_child_insert_cannot_commit_an_incompatible_family(self):
        url = os.environ["WORLDATLAS_TEST_DATABASE_URL"]
        started = threading.Event()
        with psycopg.connect(url, autocommit=True) as setup:
            with setup.transaction():
                setup.execute(
                    "INSERT INTO atlas.geographic_levels VALUES ('world',NULL),('continent','world')"
                )
                setup.execute(
                    "INSERT INTO atlas.geographic_entities(id,name,level_id,physical_class) VALUES (0,'World','world','mixed')"
                )
            try:
                with psycopg.connect(url) as parent:
                    parent.execute(
                        "UPDATE atlas.geographic_entities SET physical_class='land' WHERE id=0"
                    )

                    def insert():
                        try:
                            with psycopg.connect(url) as child:
                                child.execute(
                                    "INSERT INTO atlas.geographic_entities(id,name,level_id,parent_id,physical_class) VALUES (7,'Atlantic','continent',0,'water')"
                                )
                                started.set()
                                # The deferred check can reject the commit. Keep
                                # connection cleanup outside that failing operation.
                                child.commit()
                            return "committed"
                        except psycopg.errors.RaiseException:
                            return "rejected"

                    with ThreadPoolExecutor(max_workers=1) as pool:
                        future = pool.submit(insert)
                        self.assertTrue(started.wait(5))
                        parent.commit()
                        self.assertEqual(future.result(timeout=5), "rejected")
            finally:
                with setup.transaction():
                    setup.execute(
                        "DELETE FROM atlas.geographic_entities WHERE id IN (0,7)"
                    )
                    setup.execute(
                        "DELETE FROM atlas.geographic_levels WHERE id IN ('world','continent')"
                    )
