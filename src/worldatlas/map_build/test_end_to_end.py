"""Small raw-source → imported records → physical grid → final map fixture."""

import gzip
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest.mock import Mock, patch

import numpy as np
import psycopg
from psycopg.types.json import Jsonb
import pyarrow as pa
import pyarrow.parquet as pq
from osgeo import ogr

from worldatlas.source_assets.test_support import insert_source
from worldatlas.source_imports.run_import import run_import
from worldatlas.map_build import compare as comparison_command
from worldatlas.map_build.division.hierarchy import read_parent_receipts
from worldatlas.map_build.build import Pipeline, physical_reference
from worldatlas.map_build.display import modes as display_modes
from worldatlas.map_build.division import engine
from worldatlas.map_build.inputs import selection as selection_inputs
from worldatlas.map_build.inputs.selection import read_run_selection, read_selection
from worldatlas.map_build.physical import water as physical_water
from worldatlas.map_build.physical.build import run as build_physical
from worldatlas.map_build.test_support import cache_fixture_file, open_prepared_pipeline, r2_file_pin
from worldatlas.shared.files import compact_json_bytes, pin_file, read_json, sha256_file, write_json


@unittest.skipUnless(
    os.environ.get("WORLDATLAS_TEST_DATABASE_URL"), "requires disposable PostgreSQL"
)
class EndToEndTests(unittest.TestCase):
    def test_raw_inputs_import_division_package_and_trusted_resume(self):
        url = os.environ["WORLDATLAS_TEST_DATABASE_URL"]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            raw = root / "raw"
            raw.mkdir()
            grid = dict(width=16, height=8, step=22.5)
            features = []
            for ident, (west, south, east, north), point in (
                ("first", (-112.5, 0, -67.5, 22.5), [-90, 11.25]),
                ("second", (45, 0, 90, 22.5), [60, 11.25]),
                ("island", (-90, -45, -67.5, -22.5), [-78.75, -33.75]),
            ):
                features.extend(
                    [
                        dict(
                            type="Feature",
                            properties=dict(id=ident, kind="land"),
                            geometry=dict(
                                type="Polygon",
                                coordinates=[
                                    [
                                        [west, south],
                                        [east, south],
                                        [east, north],
                                        [west, north],
                                        [west, south],
                                    ]
                                ],
                            ),
                        ),
                        dict(
                            type="Feature",
                            properties=dict(id=ident + "-point", kind="point"),
                            geometry=dict(type="Point", coordinates=point),
                        ),
                    ]
                )
            coast = write_json(
                raw / "coast.geojson", dict(type="FeatureCollection", features=features)
            )
            lake = bytes(
                ogr.CreateGeometryFromWkt(
                    "POLYGON ((0 80,5 80,5 85,0 85,0 80))"
                ).ExportToWkb()
            )
            table = pa.Table.from_pylist(
                [
                    dict(
                        id="lake",
                        subtype="lake",
                        **{"class": "lake"},
                        sources=[dict(property="", dataset="OpenStreetMap")],
                        geometry=lake,
                    )
                ]
            )
            table = table.replace_schema_metadata(
                {
                    b"geo": json.dumps(
                        dict(
                            primary_column="geometry",
                            columns=dict(geometry=dict(encoding="WKB")),
                        )
                    ).encode()
                }
            )
            inputs = root / "inputs"
            inputs.mkdir()
            shard = raw / "water.parquet"
            pq.write_table(table, shard)
            water_source = r2_file_pin(shard)
            cache_fixture_file(inputs, shard, water_source)
            with psycopg.connect(url) as db:
                db.execute(
                    "INSERT INTO atlas.geographic_levels VALUES ('world',NULL),('continent','world')"
                )
                db.execute(
                    "INSERT INTO atlas.geographic_entities(id,name,level_id,parent_id,physical_class,color_rgb) VALUES (0,'World','world',NULL,'mixed',NULL),(81,'First','continent',0,'mixed','#FF8000'),(42,'Second','continent',0,'mixed','#0080FF')"
                )
                db.execute(
                    "UPDATE atlas.map_category_bindings b SET id=fixture.code "
                    "FROM (VALUES (301,81,'land'),(999,42,'land'),(4321,81,'water'),(70000,42,'water')) "
                    "AS fixture(code,entity_id,physical_class) "
                    "WHERE (b.entity_id,b.physical_class)=(fixture.entity_id,fixture.physical_class)"
                )
                insert_source(db, '__e2e_raw', 'coast.geojson', coast.read_bytes())
                recipe = dict(
                    source_id="__e2e_raw",
                    id_field="id",
                    selections=[
                        dict(
                            feature_id="__e2e_" + ident,
                            source_feature_id=ident + "-point",
                        )
                        for ident in ("first", "second")
                    ],
                )
                db.execute(
                    "INSERT INTO atlas.construction_records(id,method,arguments,basis) "
                    "VALUES ('__e2e_import','selected_vector_features',%s,'Selected point records')",
                    (Jsonb(recipe),),
                )
            try:
                storage = Mock()
                storage.get_object.side_effect = lambda **kw: dict(
                    Body=io.BytesIO(coast.read_bytes())
                )
                with patch("boto3.client", return_value=storage):
                    run_import(
                        lambda: psycopg.connect(url),
                        "__e2e_import",
                        cache_dir=inputs,
                    )
                with psycopg.connect(url) as db:
                    for ident, entity in (("first", 81), ("second", 42)):
                        db.execute(
                            "INSERT INTO atlas.geographic_rules VALUES (%s,0,'assign_area','land','component',false,'Selected component')",
                            ("__e2e_" + ident,),
                        )
                        db.execute(
                            "INSERT INTO atlas.geographic_rule_features VALUES (%s,%s,'scope_component')",
                            ("__e2e_" + ident, "__e2e_" + ident),
                        )
                        db.execute(
                            "INSERT INTO atlas.geographic_rule_targets VALUES (%s,%s,%s,NULL)",
                            ("__e2e_target_" + ident, "__e2e_" + ident, entity),
                        )
                    db.execute(
                        "INSERT INTO atlas.geographic_rules VALUES "
                        "('__e2e_coast',0,'nearest_coastal_water','water','cell',false,'Shared coast',22224),"
                        "('__e2e_water',0,'nearest_water','water','cell',true,'Complete water',NULL),"
                        "('__e2e_island',0,'nearest_land','land','component',true,'Nearest mainland shore',NULL)"
                    )
                    db.execute(
                        "INSERT INTO atlas.geographic_rule_features VALUES "
                        "('__e2e_island','__e2e_first','reference_component'),"
                        "('__e2e_island','__e2e_second','reference_component')"
                    )
                with psycopg.connect(url) as db:
                    frozen = read_selection(db)
                selected = raw / "selection.json"
                selected.write_bytes(compact_json_bytes(frozen))
                land_config = dict(
                    schema="land-raster-candidate-v1",
                    selection_notes="Fixture coast",
                    strip_rows=4,
                    land=[
                        dict(
                            dataset="__e2e_raw",
                            layer=None,
                            where="kind = 'land'",
                            files=[{"r2_source": "__e2e_raw"}],
                        )
                    ],
                )
                water_config = dict(
                    schema="water-shard-candidate-v2",
                    selection_notes="Fixture water",
                    tile_size=4,
                )
                cfg = write_json(
                    raw / "build.json",
                    dict(
                        schema="worldatlas-end-to-end-pipeline-v4",
                        display_colors=dict(water_rgb=[60, 98, 120], unbuilt_land_rgb=[227, 222, 210]),
                        selection_notes="Input-contract fixture",
                        grid=grid,
                        division_workers=1,
                        physical_controls=dict(
                            minimum_free_bytes=0, max_parallel_shards=1
                        ),
                        sources=dict(
                            land_config=land_config,
                            inland_water=dict(
                                **water_config,
                                file_count=1,
                                files=[water_source],
                            ),
                        ),
                    ),
                )
                without_band = read_json(selected)
                coastal_rule = next(
                    rule for rule in without_band["geography"]["rules"]
                    if rule["id"] == "__e2e_coast"
                )
                self.assertEqual(coastal_rule.pop("coastal_band_metres"), 22224)
                incomplete_selection = write_json(raw / "without-band.json", without_band)
                with self.assertRaisesRegex(ValueError, "coastal_band_metres is required"):
                    Pipeline(cfg, root / "invalid", cache_dir=inputs, selection=incomplete_selection).run()
                runner = Pipeline(cfg, root / "run", cache_dir=inputs, selection=selected)
                rasterize_water = physical_water.run

                def interrupt_rasterization(*args, **kwargs):
                    runner.cancel()
                    return rasterize_water(*args, **kwargs)

                with (
                    redirect_stderr(io.StringIO()) as interrupted_progress,
                    patch.object(physical_water, "run", new=interrupt_rasterization),
                ):
                    with self.assertRaisesRegex(InterruptedError, "pipeline cancelled"):
                        runner.run()
                self.assertIn("Starting physical", interrupted_progress.getvalue())
                self.assertNotIn("Finished physical", interrupted_progress.getvalue())
                checkpoint_dir = root / "run/checkpoints"
                self.assertFalse(
                    (checkpoint_dir / "physical-shard-00000/complete.json").exists()
                )

                runner = Pipeline(cfg, root / "run", cache_dir=inputs, resume=True)
                execute_rule = engine.execute_rule
                started_rules = []

                def interrupt(context, rule, snapshot, directory):
                    started_rules.append(rule["id"])
                    runner.cancel()
                    return execute_rule(context, rule, snapshot, directory)

                with patch.object(engine, "execute_rule", new=interrupt):
                    with self.assertRaisesRegex(InterruptedError, "pipeline cancelled"):
                        runner.run()
                self.assertEqual(len(started_rules), 1)
                physical_receipts = {
                    path: path.read_bytes()
                    for path in checkpoint_dir.glob("physical-*/complete.json")
                }
                self.assertEqual(
                    {path.parent.name for path in physical_receipts},
                    {"physical-land", "physical-shard-00000", "physical-union",
                     "physical-compose", "physical-components", "physical-report"},
                )
                errors = list((root / "run/checkpoints").glob("*/attempt-*/error.log"))
                self.assertTrue(
                    any("InterruptedError" in path.read_text() for path in errors)
                )
                self.assertFalse((root / "run/logs").exists())
                compile_rule = selection_inputs.RuleIndex.compile
                with (
                    redirect_stderr(io.StringIO()) as progress,
                    patch.object(
                        selection_inputs.RuleIndex, "compile", autospec=True, side_effect=compile_rule
                    ) as compile_parent,
                ):
                    runner = Pipeline(cfg, root / "run", cache_dir=inputs, resume=True)
                    report = runner.run()
                self.assertEqual(
                    [
                        line for line in progress.getvalue().splitlines()
                        if line.startswith(("Starting ", "Finished "))
                    ],
                    [
                        f"{event} {stage}"
                        for stage in ("setup", "physical", "division", "package", "verification")
                        for event in ("Starting", "Finished")
                    ],
                )
                self.assertEqual(
                    {path: path.read_bytes() for path in physical_receipts},
                    physical_receipts,
                )
                self.assertEqual(
                    list((root / "run").rglob("timing-events.jsonl")),
                    [root / "run/timing-events.jsonl"],
                )
                compile_parent.assert_called_once()
                self.assertEqual(compile_parent.call_args.args[1], 0)
                self.assertEqual(report["status"], "complete")
                physical = read_json(root / "run/physical/report.json")
                definition = read_json(root / "run/division/parent-0/definition.json")
                self.assertEqual(definition["physical"], {
                    "rows.u32le": physical["physical_output_sha256"]["rows.u32le"],
                    "runs.u32le": physical["physical_output_sha256"]["runs.u32le"],
                    "coastline": physical["land_config"]["sha256"],
                    "inland_water": physical["inland_water"]["sha256"],
                    **{Path(pin["path"]).name: pin["sha256"] for pin in physical["component_files"]},
                })
                self.assertEqual(
                    read_json(root / "run/build-config.json")["selection_notes"],
                    "Input-contract fixture",
                )
                for filename in (
                    "physical-build-config.json",
                    "physical/configs/union.json",
                    "physical/configs/compose.json",
                ):
                    self.assertNotIn("selection_notes", read_json(root / "run" / filename))
                self.assertTrue(
                    all(r["outputs_complete"] for r in report["stages"].values())
                )
                counts = json.loads(
                    Path(report["final"]["report"]["path"]).read_text()
                )["counts"]
                self.assertEqual(sum(counts.values()), 128)
                self.assertEqual(set(counts), {"301", "999", "4321", "70000"})
                self.assertEqual(counts["301"], 3)
                self.assertEqual(counts["999"], 2)
                journal = root / "run/timing-events.jsonl"
                original_journal = journal.read_bytes()
                attempts = set((root / "run/attempts").iterdir())
                resumed = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "worldatlas.map_build.build",
                        str(cfg),
                        str(root / "run"),
                        "--cache-dir",
                        str(inputs),
                        "--resume",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(json.loads(resumed.stdout), report)
                self.assertEqual(journal.read_bytes(), original_journal)
                self.assertEqual(set((root / "run/attempts").iterdir()), attempts)
                other_config = write_json(raw / "other-config.json", read_json(cfg))
                with self.assertRaisesRegex(ValueError, "original build configuration"):
                    Pipeline(other_config, root / "run", cache_dir=inputs, resume=True).run()
                final_runs = Path(report["final"]["runs"]["path"])
                saved_runs = final_runs.read_bytes()
                final_runs.write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "hash mismatch"):
                    Pipeline(cfg, root / "run", cache_dir=inputs, resume=True).run()
                final_runs.write_bytes(saved_runs)
                finished_prefix = original_journal[:report["timing_anchor"]["bytes"]]
                truncated_prefix = finished_prefix.rsplit(b"\n", 2)[0] + b"\n"
                journal.write_bytes(truncated_prefix)
                with self.assertRaisesRegex(ValueError, "timing journal lost"):
                    Pipeline(cfg, root / "run", cache_dir=inputs, resume=True).run()
                self.assertEqual(journal.read_bytes(), truncated_prefix)
                journal.write_bytes(original_journal)
                saved_modes = read_json(root / "run/map-modes.json")
                self.assertEqual(len(saved_modes), 1)
                expected_colors = {
                    entry["id"]: "#" + bytes(entry["color"]).hex().upper()
                    for entry in saved_modes[0]["legend"]
                }
                with psycopg.connect(url) as db:
                    colors_query = "SELECT id,color_rgb FROM atlas.geographic_entities WHERE id<>0"
                    self.assertEqual(dict(db.execute(colors_query).fetchall()), {
                        81: "#FF8000", 42: "#0080FF"
                    })
                self.assertNotIn("color_rgb", frozen["geography"]["entities"][0])
                with patch.dict(os.environ, {"NEON_DATABASE_URL": url}):
                    live = Pipeline(cfg, root / "live", cache_dir=inputs, reuse_from=root / "run")
                    with patch("worldatlas.map_build.build.save_generated_colors",
                               side_effect=OSError("fixture database unavailable")):
                        with self.assertRaisesRegex(OSError, "fixture database unavailable"):
                            live.run()
                    receipt = live.out / "checkpoints/color-map/complete.json"
                    original_receipt = receipt.read_bytes()
                    self.assertFalse((live.out / "report.json").exists())
                    completed = Pipeline(cfg, live.out, cache_dir=inputs, resume=True).run()
                    self.assertEqual(receipt.read_bytes(), original_receipt)
                self.assertEqual(completed["map_modes"]["sha256"], report["map_modes"]["sha256"])
                with psycopg.connect(url) as db:
                    self.assertEqual(dict(db.execute(colors_query).fetchall()), expected_colors)
                reused = Pipeline(
                    cfg,
                    root / "reused",
                    cache_dir=inputs,
                    selection=selected,
                    reuse_from=root / "run",
                )
                with patch.object(
                    display_modes,
                    "scan_color_neighbors",
                    side_effect=AssertionError("reused colors should skip the grid scan"),
                ):
                    new = reused.run()
                self.assertEqual(
                    new["final"]["runs"]["sha256"], report["final"]["runs"]["sha256"]
                )
                self.assertEqual(new["map_modes"]["sha256"], report["map_modes"]["sha256"])
                division = read_parent_receipts(root / "reused/division")
                self.assertTrue(division["0"]["reused"])

                water_edit = read_json(selected)
                water_rule = next(
                    rule for rule in water_edit["geography"]["rules"]
                    if rule["id"] == "__e2e_water"
                )
                water_rule["unassigned_only"] = False
                edited_selection = write_json(raw / "water-edit.json", water_edit)
                water_edit_run = root / "water-edit"
                edited = Pipeline(
                    cfg, water_edit_run, cache_dir=inputs, selection=edited_selection,
                    reuse_from=root / "run",
                ).run()
                edited_groups = read_parent_receipts(water_edit_run / "division")["0"]["groups"]
                self.assertTrue(edited_groups["shore-water"]["reused"])
                self.assertFalse(edited_groups["nearest-water"]["reused"])
                for stream in ("rows", "runs"):
                    self.assertEqual(
                        edited["final"][stream]["sha256"], report["final"][stream]["sha256"]
                    )

                finer = read_json(selected)
                geography = finer["geography"]
                geography["levels"].append(dict(id="subcontinent", parent_id="continent"))
                geography["entities"].append(
                    dict(id=101, name="Subcontinent", level_id="subcontinent",
                         parent_id=81, physical_class="mixed")
                )
                geography["category_bindings"] += [
                    dict(code=70001, entity_id=101, physical_class="land"),
                    dict(code=70002, entity_id=101, physical_class="water"),
                ]
                geography["rules"].append(
                    dict(id="child", parent_id=81, operation="assign_area",
                         physical_class="mixed", unit="cell", unassigned_only=False,
                         rationale="Assign all of First to its child")
                )
                geography["rule_targets"].append(
                    dict(id="child-target", rule_id="child", entity_id=101, label_point_id=None)
                )
                finer_selection = write_json(raw / "finer.json", finer)
                with (
                    patch.object(display_modes, "scan_color_neighbors",
                                 wraps=display_modes.scan_color_neighbors) as scan,
                    patch.object(display_modes, "assign_land_colors",
                                 wraps=display_modes.assign_land_colors) as color,
                ):
                    finer_run = root / "finer"
                    Pipeline(cfg, finer_run, cache_dir=inputs, selection=finer_selection,
                             reuse_from=root / "run").run()
                scan.assert_called_once()
                color.assert_called_once()
                self.assertEqual(set(color.call_args.args[0]), {101})
                continent, subcontinent = read_json(finer_run / "map-modes.json")
                self.assertEqual(continent["legend"], saved_modes[0]["legend"])
                self.assertEqual(continent["entity_ids_in_map_code_order"][-2:], [81, 81])
                self.assertEqual([row["id"] for row in subcontinent["legend"]], [101])

                # Continue through a third level using the two saved parents.
                region_selection = read_json(finer_selection)
                region_geography = region_selection["geography"]
                region_geography["levels"].append(
                    dict(id="region", parent_id="subcontinent")
                )
                region_geography["entities"].append(
                    dict(id=102, name="Region", level_id="region",
                         parent_id=101, physical_class="mixed")
                )
                region_geography["category_bindings"] += [
                    dict(code=70003, entity_id=102, physical_class="land"),
                    dict(code=70004, entity_id=102, physical_class="water"),
                ]
                region_geography["rules"].append(
                    dict(id="region", parent_id=101, operation="assign_area",
                         physical_class="mixed", unit="cell", unassigned_only=False,
                         rationale="Assign the subcontinent to its region")
                )
                region_geography["rule_targets"].append(
                    dict(id="region-target", rule_id="region", entity_id=102, label_point_id=None)
                )
                region_file = write_json(raw / "region.json", region_selection)
                region_run = root / "regions"
                Pipeline(cfg, region_run, cache_dir=inputs, selection=region_file,
                         reuse_from=finer_run).run()
                region_parents = read_parent_receipts(region_run / "division")
                for parent_id, earlier_run in (("0", root / "run"), ("81", finer_run)):
                    earlier = read_parent_receipts(earlier_run / "division")[parent_id]
                    self.assertTrue(region_parents[parent_id]["reused"])
                    self.assertEqual(region_parents[parent_id]["directory"], earlier["directory"])
                self.assertFalse(region_parents["101"]["reused"])
                self.assertEqual(
                    [row["id"] for row in read_json(region_run / "map-modes.json")[2]["legend"]],
                    [102],
                )

                # A worker needs the ancestor divisions for membership, but
                # only its own cells should appear in the packaged map.
                local = root / "local"
                report_local = Pipeline(
                    cfg, local, cache_dir=inputs, selection=region_file,
                    divide=[101], reuse_from=region_run,
                ).run()
                snapshot = local / "input-selection.json.gz"
                self.assertEqual(
                    gzip.decompress(snapshot.read_bytes()), compact_json_bytes(region_selection)
                )
                identity = read_json(local / "run-identity.json")
                self.assertEqual(
                    read_run_selection(local, identity["input_selection_sha256"]), region_selection
                )
                self.assertEqual(report_local["color_ownership_sha256"], {})
                self.assertFalse((local / "division/ownership").exists())
                self.assertEqual(
                    read_json(local / "division/report.json")["directory"],
                    region_parents["101"]["directory"],
                )
                expected = read_json(region_run / "final/report.json")["counts"]
                self.assertEqual(
                    read_json(local / "final/report.json")["counts"],
                    {code: expected[code] for code in ("70003", "70004") if code in expected},
                )
                self.assertEqual(
                    Pipeline(cfg, local, cache_dir=inputs, resume=True).run(), report_local
                )

                # Change a World rule without changing which cells First owns.
                # Its own division can be reused, but its view must recolor.
                first_rule = next(rule for rule in geography["rules"]
                                  if rule["id"] == "__e2e_first")
                first_rule["unassigned_only"] = True
                changed_rule_selection = write_json(raw / "changed-rule.json", finer)
                with patch.object(display_modes, "assign_land_colors",
                                  wraps=display_modes.assign_land_colors) as color:
                    changed_rule_run = root / "changed-rule"
                    Pipeline(cfg, changed_rule_run, cache_dir=inputs,
                             selection=changed_rule_selection, reuse_from=finer_run).run()
                changed_divisions = read_parent_receipts(changed_rule_run / "division")
                self.assertFalse(changed_divisions["0"]["reused"])
                self.assertTrue(changed_divisions["81"]["reused"])
                explicit = changed_divisions["0"]["groups"]["explicit"]
                self.assertFalse(explicit["reused"])
                self.assertTrue(explicit["claims"]["__e2e_second"]["reused"])
                self.assertEqual(color.call_count, 2)

                moved = read_json(finer_selection)
                for target in moved["geography"]["rule_targets"]:
                    if target["rule_id"] in ("__e2e_first", "__e2e_second"):
                        target["entity_id"] = {81: 42, 42: 81}[target["entity_id"]]
                moved_selection = write_json(raw / "moved-ancestor.json", moved)
                moved_run = root / "moved-ancestor"
                Pipeline(cfg, moved_run, cache_dir=inputs, selection=moved_selection,
                         reuse_from=changed_rule_run).run()
                moved_report = read_parent_receipts(moved_run / "division")
                self.assertFalse(moved_report["81"]["reused"])

                with (
                    patch.object(display_modes, "COLORING_POLICY_VERSION",
                                 display_modes.COLORING_POLICY_VERSION + 1),
                    patch.object(display_modes, "scan_color_neighbors",
                                 wraps=display_modes.scan_color_neighbors) as scan,
                ):
                    Pipeline(cfg, root / "new-coloring-policy", cache_dir=inputs,
                             selection=selected, reuse_from=root / "run").run()
                scan.assert_called_once()

                standalone = root / "standalone-physical"
                standalone.mkdir()
                physical = build_physical(
                    root / "run/physical-build-config.json", standalone / "physical"
                )
                self.assertEqual(
                    physical["physical_output_sha256"],
                    read_json(root / "run/physical/report.json")["physical_output_sha256"],
                )
                result = Pipeline(
                    cfg,
                    root / "reuse-standalone",
                    cache_dir=inputs,
                    selection=selected,
                    reuse_from=standalone,
                ).run()
                self.assertEqual(
                    result["final"]["runs"]["sha256"], report["final"]["runs"]["sha256"]
                )

                interrupted = Pipeline(
                    cfg,
                    root / "continued",
                    cache_dir=inputs,
                    selection=selected,
                    divide=[0],
                    reuse_from=root / "reused",
                )
                with open_prepared_pipeline(interrupted):
                    pass
                resumed = Pipeline(cfg, root / "continued", cache_dir=inputs, resume=True)
                resumed_report = resumed.run()
                self.assertEqual(resumed.requested_parents, [0])
                self.assertEqual(resumed.reuse_from, (root / "reused").resolve())
                self.assertEqual(
                    resumed.physical_reuse["source_run"], str((root / "run").resolve())
                )
                self.assertEqual(
                    resumed_report["final"]["runs"]["sha256"],
                    report["final"]["runs"]["sha256"],
                )
                for flags in (
                    {"selection": selected},
                    {"divide": [0]},
                    {"reuse_from": root / "reused"},
                    {"recompute_division": True},
                ):
                    with (
                        self.subTest(flags=flags),
                        self.assertRaisesRegex(
                            ValueError, "--resume uses saved options"
                        ),
                    ):
                        Pipeline(
                            cfg, root / "continued", cache_dir=inputs, resume=True, **flags
                        ).run()

                reference = Path(report["final"]["rows"]["path"]).parent
                release_folder = raw / "comparison-release"
                release_folder.mkdir()
                release_rows = release_folder / "rows.u32le"
                release_runs = release_folder / "runs.u32le"
                release_rows.write_bytes((reference / "rows.u32le").read_bytes())
                runs = np.fromfile(reference / "runs.u32le", dtype="<u4").reshape(-1, 2)
                runs[:, 1] += 100
                runs.tofile(release_runs)
                release_config = write_json(
                    release_folder / "config.json",
                    {
                        **grid,
                        "categories": [
                            dict(
                                id=binding["code"] + 100,
                                entity_id=binding["entity_id"],
                                physical_class=binding["physical_class"],
                            )
                            for binding in frozen["geography"]["category_bindings"]
                        ],
                    },
                )
                comparison_pins = {
                    "reference_rows": pin_file(release_rows),
                    "reference_runs": pin_file(release_runs),
                    "reference_config": release_config,
                }
                physical_only = Pipeline(
                    cfg,
                    root / "physical-only",
                    cache_dir=inputs,
                    selection=selected,
                    reuse_from=root / "reused",
                    recompute_division=True,
                )
                with open_prepared_pipeline(physical_only):
                    pass
                resumed = Pipeline(
                    cfg, root / "physical-only", cache_dir=inputs, resume=True
                )
                result = resumed.run()
                self.assertTrue(resumed.recompute_division)
                self.assertEqual(result["physical_outputs"], report["physical_outputs"])
                division = read_parent_receipts(root / "physical-only/division")
                self.assertFalse(division["0"]["reused"])
                self.assertTrue(division["0"]["groups"])
                self.assertFalse(any(
                    group["reused"] for group in division["0"]["groups"].values()
                ))
                run_path = root / "physical-only"
                report_pin = pin_file(run_path / "report.json")
                comparison_path = root / "comparison"
                with patch.object(
                    comparison_command,
                    "cache_release_reference",
                    return_value=comparison_pins,
                ):
                    compared = comparison_command.compare_release(
                        run_path, "v9.0", comparison_path, cache_dir=inputs
                    )
                self.assertEqual(compared["compared_by"], "entity_and_physical_class")
                self.assertEqual(compared["changed_cells"], 0)
                self.assertEqual(read_json(comparison_path / "report.json"), compared)
                self.assertFalse((run_path / "comparison").exists())
                self.assertEqual(pin_file(run_path / "report.json"), report_pin)

                changed = Pipeline(
                    cfg,
                    root / "changed-config",
                    cache_dir=inputs,
                    selection=selected,
                    reuse_from=root / "run",
                )
                original_config = cfg.read_bytes()
                build_changed_physical = changed.physical

                def edit_original_config():
                    cfg.write_bytes(original_config + b"\n")
                    return build_changed_physical()

                with patch.object(changed, "physical", side_effect=edit_original_config):
                    changed_report = changed.run()
                self.assertEqual(
                    changed_report["request"]["sha256"],
                    sha256_file(changed.out / "build-config.json"),
                )
                self.assertEqual(
                    (changed.out / "build-config.json").read_bytes(), original_config
                )
                cfg.write_bytes(original_config)

                changed_snapshot = Pipeline(
                    cfg,
                    root / "changed-snapshot",
                    cache_dir=inputs,
                    selection=selected,
                    reuse_from=root / "run",
                )
                build_snapshot_physical = changed_snapshot.physical

                def edit_snapshot():
                    snapshot = changed_snapshot.out / "build-config.json"
                    snapshot.write_bytes(snapshot.read_bytes() + b"\n")
                    return build_snapshot_physical()

                with (
                    patch.object(changed_snapshot, "physical", side_effect=edit_snapshot),
                    self.assertRaisesRegex(
                        ValueError, "saved build configuration changed during pipeline"
                    ),
                ):
                    changed_snapshot.run()
                self.assertFalse((changed_snapshot.out / "report.json").exists())

                unknown_stage = Pipeline(
                    cfg,
                    root / "unknown-stage",
                    cache_dir=inputs,
                    selection=selected,
                    reuse_from=root / "run",
                )
                build_unknown_stage_physical = unknown_stage.physical

                def record_unknown_stage():
                    with unknown_stage.attempt.timing.measure("unexpected", "unfinished stage"):
                        pass
                    return build_unknown_stage_physical()

                with (
                    patch.object(unknown_stage, "physical", side_effect=record_unknown_stage),
                    self.assertRaisesRegex(
                        ValueError, "all stage outputs must be complete"
                    ),
                ):
                    unknown_stage.run()
                self.assertFalse((unknown_stage.out / "report.json").exists())

                physical_report = root / "run/physical/report.json"
                original = physical_report.read_bytes()
                physical_report.write_text(
                    json.dumps(dict(json.loads(original), status="incomplete"))
                )
                with self.assertRaisesRegex(
                    ValueError, "physical source run is incomplete"
                ):
                    physical_reference(root / "run", runner.physical_config)
                physical_report.write_bytes(original)
                (root / "run/physical/configs/land.json").unlink()
                self.assertEqual(
                    physical_reference(root / "run", runner.physical_config)["status"],
                    "reused",
                )
                settings = root / "run/physical-build-config.json"
                settings.write_bytes(settings.read_bytes() + b"\n")
                with self.assertRaisesRegex(
                    ValueError, "physical source configuration changed"
                ):
                    physical_reference(root / "run", runner.physical_config)
            finally:
                with psycopg.connect(url) as db:
                    db.execute(
                        "DELETE FROM atlas.geographic_rules WHERE id LIKE '__e2e_%'"
                    )
                    db.execute(
                        "DELETE FROM atlas.source_features WHERE construction_id='__e2e_import'"
                    )
                    db.execute(
                        "DELETE FROM atlas.construction_records WHERE id='__e2e_import'"
                    )
                    db.execute("DELETE FROM atlas.source_assets WHERE id='__e2e_raw'")
                    db.execute(
                        "DELETE FROM atlas.geographic_entities WHERE id IN (0,81,42)"
                    )
                    db.execute(
                        "DELETE FROM atlas.geographic_levels WHERE id IN ('world','continent')"
                    )
