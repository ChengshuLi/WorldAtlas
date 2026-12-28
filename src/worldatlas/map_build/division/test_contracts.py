"""Rule filters may overlap physical classes without changing owner eligibility."""

import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from shapely.geometry import box, shape

from worldatlas.map_build.division.contracts import RuleIndex
from worldatlas.map_build.division.database_contracts import main as generate_database_contracts
from worldatlas.map_build.test_support import selection


class DatabaseContractGeneration(unittest.TestCase):
    def test_command_writes_current_sql_and_rejects_stale_sql(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "geographic_rule_contracts.sql"
            with patch("sys.argv", ["database_contracts", str(output)]):
                generate_database_contracts()
            generated = output.read_text()
            self.assertIn("CREATE FUNCTION atlas.geographic_feature_role_geometry_types", generated)
            self.assertIn("CREATE FUNCTION atlas.geographic_operation_requirements", generated)
            self.assertIn("CREATE FUNCTION atlas.geographic_operation_feature_limits", generated)
            with patch("sys.argv", ["database_contracts", str(output), "--check"]):
                generate_database_contracts()
                output.write_text("-- Stale SQL\n")
                errors = StringIO()
                with redirect_stderr(errors), self.assertRaises(SystemExit) as failure:
                    generate_database_contracts()
                self.assertEqual(failure.exception.code, 1)
                self.assertIn("Geographic rule checks are stale", errors.getvalue())
                self.assertEqual(output.read_text(), "-- Stale SQL\n")


class PhysicalEligibility(unittest.TestCase):
    def setUp(self):
        self.rule = dict(
            id="area", parent_id=0, operation="assign_area", physical_class="land",
            unit="cell", unassigned_only=False,
        )
        self.target = dict(rule_id="area", entity_id=807, label_point_id=None)
        self.link = dict(rule_id="area", feature_id="inside", role="scope_component")
        self.geo = selection()["geography"]
        self.geo["entities"].append(dict(id=807, parent_id=0, physical_class="mixed"))
        self.geo["rules"].append(self.rule)
        self.geo["rule_targets"].append(self.target)
        self.geo["features"].append(dict(id="inside", geometry={"type": "Point"}))

    def test_envelope_only_expands_the_linked_boundary(self):
        self.rule["operation"] = "divide_area"
        self.target["label_point_id"] = "inside"
        for name, points in (
            ("canal", [[2, 3], [4, 5], [3, 7]]),
            ("other", [[8, 9], [9, 10]]),
        ):
            self.geo["features"].append(
                dict(id=name, geometry=dict(type="LineString", coordinates=points))
            )
        links = self.geo["rule_features"]
        links.extend(
            [
                dict(self.link, role="scope_envelope", feature_id="canal"),
                dict(self.link, role="boundary_line", feature_id="other"),
            ]
        )
        with self.assertRaisesRegex(ValueError, "must also be a boundary_line"):
            RuleIndex(self.geo).compile(0)
        links.append(dict(self.link, role="boundary_line", feature_id="canal"))
        for order in (links, links[::-1]):
            self.geo["rule_features"] = order
            features = RuleIndex(self.geo).compile(0).rules[0]["features"]
            self.assertEqual(set(features), {"scope_area", "boundary_line"})
            self.assertEqual(len(features["boundary_line"]), 2)
            (area,) = features["scope_area"]
            self.assertEqual(area["id"], "canal")
            self.assertTrue(shape(area["geometry"]).equals(box(2, 3, 4, 7)))

    def test_missing_parent_and_parent_without_rules_fail(self):
        index = RuleIndex(self.geo)
        with self.assertRaisesRegex(ValueError, "missing geographic parent 404"):
            index.compile(404)
        with self.assertRaisesRegex(
            ValueError, "parent 807: .*needs child entities and rules"
        ):
            index.compile(807)
        self.assertEqual(list(index.compile_divisions()), [0])

    def test_links_for_other_parents_are_outside_this_division(self):
        self.geo["rule_features"].extend([dict(self.link, rule_id="elsewhere"), self.link])
        self.geo["rule_targets"].append(dict(self.target, rule_id="elsewhere"))
        self.geo["features"][0]["construction_id"] = "from-catalog"
        self.rule["rationale"] = "Why this assignment is needed"
        compiled = RuleIndex(self.geo).compile(0)
        self.assertEqual(compiled.children_by_id[807], self.geo["entities"][-1])
        self.assertEqual(
            compiled.rules[0],
            dict(
                id="area", operation="assign_area", physical_class="land",
                unit="cell", unassigned_only=False,
                features={"scope_component": [dict(id="inside", geometry={"type": "Point"})]},
                targets=[dict(entity_id=807, point=None)],
            ),
        )

    def test_landmass_scope_requires_a_land_rule(self):
        self.geo["rule_features"].append(dict(self.link, role="scope_landmass"))
        for physical_class in ("water", "mixed"):
            self.rule["physical_class"] = physical_class
            with self.subTest(physical_class=physical_class), self.assertRaisesRegex(
                ValueError, "landmass scopes require a land rule"
            ):
                RuleIndex(self.geo).compile(0)

    def test_nearest_land_counts_references_together_but_keeps_both_roles(self):
        self.rule.update(operation="nearest_land", unit="component")
        self.geo["rule_targets"].clear()
        self.geo["features"].append(dict(id="island", geometry={"type": "Point"}))
        self.geo["rule_features"].extend([
            dict(self.link, role="reference_landmass"),
            dict(self.link, role="reference_component", feature_id="island"),
        ])
        features = RuleIndex(self.geo).compile(0).rules[0]["features"]
        self.assertEqual(features["reference_landmass"][0]["id"], "inside")
        self.assertEqual(features["reference_component"][0]["id"], "island")

    def test_feature_roles_and_target_points_are_checked(self):
        for link, error in (
            (
                dict(self.link, role="typo"),
                "rule 'area': .*role 'typo' and feature 'inside'",
            ),
            (
                dict(self.link, role="scope_area"),
                "rule 'area'.*invalid scope_area geometry: feature 'inside' is Point",
            ),
            (dict(self.link, role="reference_component"), "reference link count must be zero"),
            (dict(self.link, role="reference_landmass"), "reference link count must be zero"),
            (
                dict(self.link, feature_id="missing"),
                "rule 'area': .*role 'scope_component' and feature 'missing'",
            ),
        ):
            self.geo["rule_features"][:] = [link]
            with self.subTest(link=link), self.assertRaisesRegex(ValueError, error):
                RuleIndex(self.geo).compile(0)
        self.geo["rule_features"].clear()
        for overrides, error in (
            ({"entity_id": 0}, "rule 'area': target 0 is not a direct child of 0"),
            (
                {"label_point_id": "missing"},
                "rule 'area': target 807's label 'missing' must reference a Point",
            ),
            ({"label_point_id": "inside"}, "target label points are forbidden"),
        ):
            self.geo["rule_targets"][:] = [self.target | overrides]
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, error):
                RuleIndex(self.geo).compile(0)

    def test_operation_validates_required_roles_and_output_class(self):
        original = self.rule.copy()
        cases = (
            ({"operation": "unknown"}, [], "invalid operation settings"),
            ({"physical_class": "ice"}, [], "invalid operation settings"),
            ({"unit": "row"}, [], "invalid operation settings"),
            ({"unassigned_only": "false"}, [], "invalid operation settings"),
            ({"operation": "divide_area"}, [], "boundary_line link count must be at least one"),
            ({"operation": "nearest_land"}, [], "reference link count must be at least one"),
            ({"operation": "nearest_basin_water"}, [], "scope_area link count must be exactly one"),
            ({"operation": "assign_area"}, [], "target link count must be exactly one"),
            ({"operation": "nearest_water"}, [], "requires physical_class=water"),
            (
                {"operation": "nearest_water", "physical_class": "water", "unit": "component"},
                [],
                "requires unit=cell",
            ),
        )
        for overrides, links, error in cases:
            self.geo["rules"][:] = [original | overrides]
            self.geo["rule_features"][:] = links
            self.geo["rule_targets"].clear()
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, error):
                RuleIndex(self.geo).compile(0)
        self.geo["rules"][:] = [original | {"operation": "nearest_land"}]
        self.geo["rule_features"][:] = [self.link | {"role": "reference_component"}]
        with self.assertRaisesRegex(ValueError, "requires unit=component"):
            RuleIndex(self.geo).compile(0)

    def test_divide_area_requires_distinct_label_points_for_its_targets(self):
        self.rule["operation"] = "divide_area"
        self.geo["features"].append(
            dict(id="cut", geometry=dict(type="LineString", coordinates=[[0, 0], [0, 1]]))
        )
        self.geo["rule_features"].append(
            dict(self.link, feature_id="cut", role="boundary_line")
        )
        with self.assertRaisesRegex(ValueError, "target label points are required"):
            RuleIndex(self.geo).compile(0)

        self.target["label_point_id"] = "inside"
        self.geo["rule_targets"].append(dict(self.target, id="second"))
        with self.assertRaisesRegex(ValueError, "duplicate label point 'inside'"):
            RuleIndex(self.geo).compile(0)

        # A child can own several pieces if each has its own label point.
        self.geo["features"].append(
            dict(id="other", geometry=dict(type="Point", coordinates=[1, 1]))
        )
        self.geo["rule_targets"][1]["label_point_id"] = "other"
        targets = RuleIndex(self.geo).compile(0).rules[0]["targets"]
        self.assertEqual([target["entity_id"] for target in targets], [807, 807])

    def test_only_coastal_rules_accept_a_finite_nonnegative_cutoff(self):
        self.rule["coastal_band_metres"] = 22224
        with self.assertRaisesRegex(ValueError, "coastal_band_metres is forbidden"):
            RuleIndex(self.geo).compile(0)
        self.rule.update(operation="nearest_coastal_water", physical_class="water")
        self.geo["rule_targets"].clear()
        for distance in (-1, float("inf"), float("nan")):
            self.rule["coastal_band_metres"] = distance
            with self.subTest(distance=distance):
                with self.assertRaisesRegex(ValueError, "invalid operation settings"):
                    RuleIndex(self.geo).compile(0)
        self.rule["coastal_band_metres"] = 0
        self.assertEqual(RuleIndex(self.geo).compile(0).rules[0]["coastal_band_metres"], 0)

    def test_rule_cannot_assign_incompatible_physical_class_within_parent(self):
        self.geo["entities"][0]["physical_class"] = "water"
        with self.assertRaisesRegex(
            ValueError, r"rule 'area': .*'land' is incompatible with its parent 0 \(water\)"
        ):
            RuleIndex(self.geo).compile(0)

    def test_duplicate_rule_ids_are_rejected_in_saved_input(self):
        geo = selection()["geography"]
        geo["rules"] = [dict(id="shared", parent_id=parent) for parent in (0, 101)]
        with self.assertRaisesRegex(ValueError, "duplicate .* rule identity"):
            RuleIndex(geo).compile(0)

    def test_mixed_filter_can_target_a_water_only_child(self):
        geo = selection()["geography"]
        geo["entities"].append(dict(id=807, parent_id=0, physical_class="water"))
        geo["rules"].append(
            dict(
                id="area",
                parent_id=0,
                operation="assign_area",
                physical_class="mixed",
                unit="cell",
                unassigned_only=False,
            )
        )
        geo["rule_targets"].append(
            dict(rule_id="area", entity_id=807, label_point_id=None)
        )
        self.assertEqual(RuleIndex(geo).compile(0).rules[0]["targets"][0]["entity_id"], 807)
        geo["rules"][0]["physical_class"] = "land"
        with self.assertRaisesRegex(
            ValueError,
            r"rule 'area': .*'land' is incompatible with its target 807 \(water\)",
        ):
            RuleIndex(geo).compile(0)
