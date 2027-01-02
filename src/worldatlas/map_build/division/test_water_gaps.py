"""End-to-end coverage for marine claim scope, ownership and replay."""

import tempfile
import unittest
from pathlib import Path

import numpy as np

from worldatlas.map_build.core.component_builder import build_components_from_runs
from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import patch_rows, write_layer
from worldatlas.map_build.core.rle import open_grid
from worldatlas.map_build.division import test_hierarchy
from worldatlas.map_build.division.contracts import RuleIndex
from worldatlas.map_build.division.hierarchy import HierarchyDivision
from worldatlas.map_build.division.water_gaps import (
    WaterGaps,
    build_land_shore_overrides,
    gap_archive_pin,
)
from worldatlas.map_build.execution.runtime import RunFilePins
from worldatlas.map_build.test_support import selection
from worldatlas.map_build.water.test_helpers import rle
from worldatlas.shared.files import read_json


class MarineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.grid = Grid(24, 12, 15)
        self.geo = geo = selection()["geography"]
        geo["entities"] += [
            dict(id=n, parent_id=0, physical_class="water" if n != 11 else "mixed")
            for n in (11, 12, 13)
        ]
        geo["category_bindings"] = [
            dict(code=n, entity_id=n, physical_class="water") for n in (11, 12, 13)
        ] + [dict(code=14, entity_id=11, physical_class="land")]
        for n in (11, 12, 13):
            geo["rules"].append(
                dict(
                    id=str(n),
                    parent_id=0,
                    operation="assign_area",
                    physical_class="land" if n == 11 else "water",
                    unit="cell",
                    unassigned_only=False,
                )
            )
            geo["rule_targets"].append(
                dict(rule_id=str(n), entity_id=n, label_point_id=None)
            )
            if n != 11:
                geo["rules"][-1]["marine_only"] = True
                west = -150 if n == 12 else 120
                east = west + 15
                geo["features"].append(
                    dict(
                        id=str(n),
                        geometry=dict(
                            type="Polygon",
                            coordinates=[
                                [
                                    [west, -30],
                                    [east, -30],
                                    [east, 30],
                                    [west, 30],
                                    [west, -30],
                                ]
                            ],
                        ),
                    )
                )
                geo["rule_features"].append(
                    dict(rule_id=str(n), feature_id=str(n), role="scope_area")
                )
        geo["rules"].append(
            dict(
                id="remaining",
                operation="nearest_water",
                parent_id=0,
                unit="cell",
                physical_class="water",
                unassigned_only=True,
            )
        )
        surface = np.full((12, 24), 17, np.uint32)
        surface[5, :] = 1
        surface[4, 1] = 1
        surface[6, 21] = 1
        surface[8, 9] = 1
        test_hierarchy.write_test_land(self.root, surface)
        surface[7, 2] = 1
        write_layer(
            self.root / "physical",
            self.grid,
            patch_rows(surface, self.grid.bounds, self.grid),
        )
        self.fixture = test_hierarchy.HierarchyTests()
        self.addCleanup(self.fixture.doCleanups)

    def build(self, name="base", reuse=None):
        directory = self.root / name
        result = HierarchyDivision(
            self.geo,
            self.grid,
            self.root / "physical",
            directory,
            division_workers=2,
            compiled_divisions=RuleIndex(self.geo).compile_divisions(),
            reuse=reuse,
            **self.fixture.hierarchy_arguments(directory),
        ).run()
        with open_grid(result["directory"], self.grid) as layer:
            return np.stack([layer.crop(y, 0, 24) for y in range(12)])

    def test_only_world_reserves_basin_water_before_polygon_fills(self):
        geo = self.geo
        geo["rules"][0]["unassigned_only"] = True
        geo["rules"][1]["unassigned_only"] = True
        geo["rules"].append(
            dict(geo["rules"][-1], id="basin", operation="nearest_basin_water")
        )
        geo["rule_features"].append(
            dict(rule_id="basin", feature_id="12", role="scope_area")
        )
        # At World, the shore owner gets the basin before the ocean fill.
        self.assertEqual(self.build()[5, 2], 11)

        # Run the same rules inside a parent that contains the whole fixture.
        for record in geo["rules"] + geo["entities"][1:]:
            record["parent_id"] = 1
        geo["entities"].append(dict(id=1, parent_id=0, physical_class="mixed"))
        geo["rules"].append(
            dict(
                id="parent",
                parent_id=0,
                operation="assign_area",
                physical_class="mixed",
                unit="cell",
                unassigned_only=False,
            )
        )
        geo["rule_targets"].append(
            dict(rule_id="parent", entity_id=1, label_point_id=None)
        )
        result = self.build("local")
        self.assertEqual(result[5, 2], 12)
        self.assertEqual(result[7, 2], 11)
        local = self.root / "local/parent-1"
        groups = read_json(local / "result.json")["groups"]
        self.assertEqual(set(groups["geographic-fill"]["claims"]), {"11", "12"})
        again = self.build("again", reuse=self.root / "local")
        np.testing.assert_array_equal(result, again)
        self.assertTrue(read_json(self.root / "again/parent-1/result.json")["reused"])

        # A mixed fill cannot silently take precedence over a competing water fill.
        geo["rules"][0]["physical_class"] = "mixed"
        with self.assertRaisesRegex(ValueError, "ownership conflict"):
            self.build("conflict")

    def test_gap_numbers_follow_first_cells_even_when_later_rows_join_runs(self):
        # The bottom row joins the first and third runs around an isolated gap.
        water = rle(
            np.array(
                [
                    [1, 0, 1, 0, 0, 1, 0, 0],
                    [1, 0, 0, 0, 1, 1, 1, 0],
                    [1, 0, 0, 0, 1, 0, 1, 0],
                    [1, 1, 1, 1, 1, 1, 1, 0],
                ]
            )
        )
        directory = self.root / "gap-components"
        build_components_from_runs(
            water.grid,
            map(water.row, water.stored_rows),
            directory,
            first_row=0,
            included_cell_code=1,
        )
        claims = np.zeros((4, 8), dtype=np.uint32)
        claims[0, 7] = 12  # Across the date line from the first gap.
        claims[1, 3] = 13  # Only diagonally adjacent to the second gap.
        with ComponentGrid(directory, water.grid) as components:
            gaps = WaterGaps(components, [rle(claims)])
            self.assertEqual(gaps.spans[:, 3].tolist(), [1, 2, 1, 1, 1, 1, 1, 1, 1])
            self.assertEqual(
                gaps.contacts.tolist(), [[1, 12, 0, 7, 8], [1, 13, 1, 3, 4]]
            )

    def test_default_and_override(self):
        actual = self.build()
        self.assertEqual(actual[5].tolist(), [12] * 12 + [13] * 11 + [12])
        self.assertEqual(actual[7, 2], 11)
        self.assertEqual(actual[8, 9], 11)
        self.assertEqual(actual[4, 1], 12)
        self.assertEqual(actual[6, 21], 13)
        choices = build_land_shore_overrides(
            self.root / "base/parent-0", "remaining", [1]
        )
        self.geo["rules"][-1]["land_shore_overrides"] = choices
        after = self.build("override", reuse=self.root / "base")
        self.assertEqual(after[5, :3].tolist(), [11, 11, 12])
        self.assertEqual(after[5, -1:].tolist(), [11])
        self.assertEqual(after[5, 2:21].tolist(), actual[5, 2:21].tolist())
        self.assertEqual(after[4, 1], 11)
        self.assertEqual(after[6, 21], 11)
        self.geo["features"][1]["geometry"]["coordinates"][0][1:3] = [
            [150, -30],
            [150, 30],
        ]
        with self.assertRaisesRegex(ValueError, "stale"):
            self.build("changed", reuse=self.root / "override")

    def test_build_land_shore_overrides_and_reject_stale_choices(self):
        self.build()
        parent = self.root / "base" / "parent-0"

        with self.assertRaisesRegex(ValueError, "cannot override"):
            build_land_shore_overrides(parent, "remaining", [3])
        choices = build_land_shore_overrides(parent, "remaining", [1, 1, 2])
        self.assertEqual(len(choices), 2)
        self.assertEqual(set(choices[0]), {"longitude", "latitude", "footprint_sha256"})
        self.assertEqual(choices[0]["longitude"], self.grid.longitude(1))
        self.assertEqual(choices[0]["latitude"], self.grid.latitude(4))
        self.geo["rules"][-1]["land_shore_overrides"] = [dict(choices[0], gap_number=1)]
        with self.assertRaisesRegex(
            ValueError, "invalid operation settings for remaining"
        ):
            RuleIndex(self.geo).compile(0)
        self.geo["rules"][-1]["land_shore_overrides"] = choices
        after = self.build("both", reuse=self.root / "base")
        self.assertEqual(np.count_nonzero(after != 11), 2)
        parent = self.root / "both" / "parent-0"
        self.assertEqual(build_land_shore_overrides(parent, "remaining", [1]), choices)
        self.geo["rules"][-1]["land_shore_overrides"] = [choices[0], choices[0]]
        with self.assertRaisesRegex(ValueError, "remaining.*duplicate.*2"):
            self.build("duplicate", reuse=self.root / "base")
        self.geo["rules"][-1]["land_shore_overrides"] = [dict(choices[0], latitude=75)]
        with self.assertRaisesRegex(ValueError, "stale"):
            self.build("stale", reuse=self.root / "base")
        for r in self.geo["rules"]:
            r.pop("marine_only", None)
        with self.assertRaisesRegex(ValueError, "earlier marine claim"):
            self.build("ordinary", reuse=self.root / "base")

    def test_override_follows_the_gap_when_an_earlier_gap_disappears(self):
        self.build()
        choice = build_land_shore_overrides(
            self.root / "base/parent-0", "remaining", [2]
        )
        # Extend the two claims to the date line, filling only gap 1.
        for feature, west, east in zip(
            self.geo["features"], [-180, 120], [-135, 180], strict=True
        ):
            feature["geometry"]["coordinates"] = [
                [[west, -30], [east, -30], [east, 30], [west, 30], [west, -30]]
            ]
        self.geo["rules"][-1]["land_shore_overrides"] = choice
        result = self.build("changed", reuse=self.root / "base")
        self.assertTrue((result[5, 3:20] == 11).all())
        self.assertEqual(
            build_land_shore_overrides(
                self.root / "changed/parent-0", "remaining", [1]
            ),
            choice,
        )

    def test_no_shore_or_marine_claim_to_override(self):
        for rule in self.geo["rules"]:
            rule.pop("marine_only", None)
        self.build()
        parent = self.root / "base/parent-0"
        with self.assertRaisesRegex(ValueError, "not a nearest_water"):
            build_land_shore_overrides(parent, "unknown", [1])
        with self.assertRaisesRegex(ValueError, "no marine gaps"):
            build_land_shore_overrides(parent, "remaining", [1])

    def test_marine_search_without_eligible_shores(self):
        land = next(e for e in self.geo["entities"] if e["id"] == 11)
        land["physical_class"] = "land"
        self.geo["category_bindings"].pop(0)
        # Claim the isolated pool and the inland cell without making either
        # one a marine reference. Both gaps still border marine claims.
        for n, (x, y) in enumerate(((2, 7), (9, 8))):
            name = f"lake-{n}"
            self.geo["rules"].insert(-1, dict(self.geo["rules"][1], id=name))
            self.geo["rules"][-2].pop("marine_only")
            self.geo["rule_targets"].append(
                dict(rule_id=name, entity_id=12, label_point_id=None)
            )
            self.geo["features"].append(
                dict(
                    id=name,
                    geometry=dict(
                        type="Point",
                        coordinates=[self.grid.longitude(x), self.grid.latitude(y)],
                    ),
                )
            )
            self.geo["rule_features"].append(
                dict(rule_id=name, feature_id=name, role="scope_component")
            )
        self.build()
        with self.assertRaisesRegex(ValueError, "no eligible reference shores"):
            build_land_shore_overrides(self.root / "base/parent-0", "remaining", [1])

    def test_water_evidence_preserves_checkpoint_input_order(self):
        self.build()
        groups = read_json(self.root / "base/parent-0/result.json")["groups"]
        for group, rule in (("explicit", "12"), ("nearest-water", "remaining")):
            claim = groups[group]["claims"][rule]
            files = RunFilePins()
            expected = files.layer(claim["directory"])
            if group == "nearest-water":
                expected.append(files.pin(Path(claim["directory"]) / "water-gaps.npz"))
            self.assertEqual(claim["outputs"], expected)

    def test_gap_archive_must_belong_to_the_claim_directory(self):
        self.build()
        groups = read_json(self.root / "base/parent-0/result.json")["groups"]
        claim = groups["nearest-water"]["claims"]["remaining"]
        other = dict(claim, directory=groups["explicit"]["claims"]["12"]["directory"])
        self.assertIsNone(gap_archive_pin(other))

    def test_reuse_checks_water_evidence(self):
        self.build()
        evidence = next(self.root.rglob("water-gaps.npz"))
        evidence.write_bytes(b"damaged")
        with self.assertRaisesRegex(ValueError, "water-gaps.npz"):
            self.build("reused", reuse=self.root / "base")

    def test_contracts(self):
        self.geo["rules"][0]["marine_only"] = True
        with self.assertRaisesRegex(ValueError, "requires a water rule"):
            RuleIndex(self.geo).compile(0)
        self.geo["rules"][0].pop("marine_only")
        self.geo["rules"][1]["land_shore_overrides"] = []
        with self.assertRaisesRegex(ValueError, "only nearest_water"):
            RuleIndex(self.geo).compile(0)

    def test_marine_component_and_empty_eligible_domain(self):
        rule = self.geo["rules"][1]
        self.geo["features"].append(
            dict(id="point", geometry=dict(type="Point", coordinates=[-142.5, 7.5]))
        )
        self.geo["rule_features"] = [
            dict(rule_id=rule["id"], feature_id="point", role="scope_component")
        ]
        self.geo["rules"].pop(2)
        self.geo["rule_targets"].pop()
        self.geo["category_bindings"] = [
            b for b in self.geo["category_bindings"] if b["entity_id"] != 13
        ]
        self.geo["entities"].pop()
        expected = self.build()
        self.assertEqual(expected[7, 2], 11)
        self.assertEqual(expected[8, 9], 11)
        self.assertTrue((expected[5] == 12).all())
        self.geo["rule_features"][0]["role"] = "connected_to"
        np.testing.assert_array_equal(self.build("filtered"), expected)

    def test_scope_does_not_change_references(self):
        original = self.build()
        choices = build_land_shore_overrides(
            self.root / "base/parent-0", "remaining", [1]
        )
        self.geo["features"].append(
            dict(
                id="east",
                geometry=dict(
                    type="Polygon",
                    coordinates=[[[0, 0], [60, 0], [60, 15], [0, 15], [0, 0]]],
                ),
            )
        )
        self.geo["rules"].append(dict(self.geo["rules"][-1], id="east"))
        self.geo["rule_features"].append(
            dict(rule_id="east", feature_id="east", role="scope_area")
        )
        after = self.build("overlap")
        np.testing.assert_array_equal(after, original)
        self.geo["rules"][-1]["land_shore_overrides"] = choices
        with self.assertRaisesRegex(ValueError, "outside nearest_water scope"):
            self.build("outside", reuse=self.root / "base")

    def test_one_scope_cannot_override_part_of_a_gap(self):
        self.build()
        choice = build_land_shore_overrides(
            self.root / "base/parent-0", "remaining", [2]
        )
        # Two rules cover opposite halves of one gap. Neither may choose
        # shores for just its half, even when the seed is on that side.
        for name, edge in (("east", 180), ("west", -180)):
            self.geo["features"].append(
                dict(
                    id=name,
                    geometry=dict(
                        type="Polygon",
                        coordinates=[
                            [[0, -60], [edge, -60], [edge, 60], [0, 60], [0, -60]]
                        ],
                    ),
                )
            )
            self.geo["rule_features"].append(
                dict(rule_id=name, feature_id=name, role="scope_area")
            )
        rule = self.geo["rules"].pop()
        self.geo["rules"].extend([dict(rule, id="west"), dict(rule, id="east")])
        self.build("split")
        for scoped in self.geo["rules"][-2:]:
            name = scoped["id"]
            with self.assertRaisesRegex(ValueError, "cannot override"):
                build_land_shore_overrides(self.root / "split/parent-0", name, [2])
            scoped["land_shore_overrides"] = choice
            with self.assertRaisesRegex(ValueError, "outside nearest_water scope"):
                self.build(name)
            del scoped["land_shore_overrides"]

    def test_identical_marine_cells_reuse_final_water(self):
        before = self.build()
        # Move an edge without crossing a cell centre. The new claim report
        # records a different directory, but the actual row streams match.
        self.geo["features"][1]["geometry"]["coordinates"][0][1:3] = [
            [136, -30],
            [136, 30],
        ]
        after = self.build("moved", reuse=self.root / "base")
        np.testing.assert_array_equal(after, before)
        groups = read_json(self.root / "moved/parent-0/result.json")["groups"]
        self.assertFalse(groups["explicit"]["claims"]["13"]["reused"])
        self.assertTrue(groups["nearest-water"]["reused"])

    def test_claim_intent_invalidates_reuse_with_identical_snapshot(self):
        before = self.build()
        # The eastern rectangle covers marine water only. Dropping its marine
        # role changes the references but leaves the earlier winner untouched.
        self.geo["rules"][2].pop("marine_only")
        changed = self.build("one", reuse=self.root / "base")
        self.assertEqual(changed[5, 20], 13)
        self.assertEqual(changed[5, 19], 12)
        self.assertEqual(before[5, 19], 13)
        self.assertEqual(changed[5, 21], 12)
        self.assertEqual(changed[8, 9], 11)
        np.testing.assert_array_equal(changed, self.build("one-fresh"))

    def test_mixed_marine_recipient(self):
        self.geo["rule_targets"][1]["entity_id"] = 11
        self.geo["entities"] = [e for e in self.geo["entities"] if e["id"] != 12]
        self.geo["category_bindings"] = [
            b for b in self.geo["category_bindings"] if b["entity_id"] != 12
        ]
        result = self.build()
        self.assertEqual(result[5, 11], 11)
        self.assertEqual(result[5, 12], 13)

    def test_overlapping_water_searches_must_agree(self):
        self.build()
        choices = build_land_shore_overrides(
            self.root / "base/parent-0", "remaining", [1]
        )
        self.geo["rules"].append(
            dict(self.geo["rules"][-1], id="other", land_shore_overrides=choices)
        )
        with self.assertRaisesRegex(ValueError, "ownership conflict"):
            self.build("conflict", reuse=self.root / "base")

    def test_missing_shore_is_not_an_excuse_to_claim_inland_water(self):
        self.geo["entities"][-3]["physical_class"] = "land"
        self.geo["category_bindings"].pop(0)
        with self.assertRaisesRegex(ValueError, "no eligible reference shores"):
            self.build()
