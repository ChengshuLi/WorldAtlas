"""Parent selection, operative reuse identity and exact descendant membership."""

from contextlib import closing
from itertools import product
from pathlib import Path
import errno
import tempfile
import threading
from types import SimpleNamespace
from typing import get_args
import unittest
from unittest.mock import Mock, patch
import numpy as np
import shapely as shp

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import write_layer, patch_rows
from worldatlas.map_build.core.rle import ROW_WINDOW_INDEX, open_grid, open_row_index
from worldatlas.map_build.division.contracts import (
    OPERATION_REQUIREMENTS,
    RuleIndex,
)
from worldatlas.map_build.division.hierarchy import (
    _tile_workers,
    assigned_rows,
    parent_division_reuse_inputs,
    assemble_ownership,
    HierarchyDivision,
    write_parent_membership_mask,
)
from worldatlas.map_build.division.engine import (
    ParentDivision,
    land_phase_rule_groups,
    rule_directory,
    water_phase_rule_groups,
)
from worldatlas.map_build.execution.control import cancellation_context, check_cancelled
from worldatlas.map_build.execution.timing import Timing
from worldatlas.map_build.execution.runtime import (
    Checkpoints,
    RunFilePins,
    RunLock,
)
from worldatlas.map_build.inputs.selection_types import EligibleClass, RuleUnit
from worldatlas.map_build.test_support import selection, write_test_coastline
from worldatlas.shared.files import json_bytes, sha256_file


def write_test_land(root: Path, physical: np.ndarray) -> None:
    """Give the synthetic islands separate identities on the single shared tile."""
    from worldatlas.map_build.physical.components import pack_tiles
    from worldatlas.map_build.physical.land_topology import Borders
    from worldatlas.map_build.physical.land_tiles import SOURCE_INDEX, save_tile
    from scipy.ndimage import label

    directory = root / 'components'
    directory.mkdir()
    ids, count = label(physical == 17)
    for name in ('dry-land', 'landmass'):
        save_tile(root / f'{name}-0.npz', ids, count, Borders([], [], [], []))
    pack_tiles(root, [0], directory)
    np.savez(directory / SOURCE_INDEX)


class HierarchyTests(unittest.TestCase):
    def test_tile_workers_share_the_level_budget(self):
        for parents, expected in (
            (3, [6, 6, 6]),
            (10, [2] * 8 + [1, 1]),
            (50, [1] * 50),
        ):
            with self.subTest(parents=parents):
                self.assertEqual(
                    [_tile_workers(18, parents, i) for i in range(parents)], expected
                )

    def test_every_allowed_rule_setting_is_scheduled_once(self):
        settings = tuple(
            product(
                get_args(EligibleClass.__value__),
                get_args(RuleUnit.__value__),
                (False, True),
            )
        )
        rules = [
            dict(
                id=(operation, physical_class, unit, unassigned_only),
                operation=operation,
                physical_class=physical_class,
                unit=unit,
                unassigned_only=unassigned_only,
            )
            for operation, requirements in OPERATION_REQUIREMENTS.items()
            for physical_class, unit, unassigned_only in settings
            if requirements.required_physical_class in (None, physical_class)
            and requirements.required_unit in (None, unit)
        ]
        groups = (*land_phase_rule_groups(rules), *water_phase_rule_groups(rules))
        self.assertCountEqual(
            [rule["id"] for rule in rules],
            [rule["id"] for _, members in groups for rule in members],
        )

    def test_membership_keeps_empty_rows_inside_an_owners_bounds(self):
        grid = Grid(16, 8, 22.5)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ownership = root / "ownership"
            write_layer(
                ownership,
                grid,
                [(2, np.array([(3, 7, 11)])), (3, np.array([(0, 16, 12)])), (4, np.array([(8, 9, 11)]))],
            )
            mask = root / "membership"
            bounds = assigned_rows(ownership / "report.json", 11)
            self.assertEqual(bounds, range(2, 5))
            write_parent_membership_mask(grid, ownership, 11, mask, bounds)
            with open_grid(mask, grid) as data:
                self.assertEqual(data.row(2)[0].tolist(), [3, 7, 16])
                self.assertEqual(data.row(3)[1].tolist(), [0])
                self.assertEqual(data.row(4)[0].tolist(), [8, 9, 16])

    def checkpoint_arguments(self, directory):
        directory.mkdir()
        timing = Timing(directory / "timing-events.jsonl")
        self.addCleanup(timing.close)
        checkpoints = Checkpoints(directory / "checkpoints", "test")
        checkpoints.source_checks.mkdir(parents=True)
        return dict(checkpoints=checkpoints, timing=timing)

    def hierarchy_arguments(self, directory):
        arguments = self.checkpoint_arguments(directory)
        run_lock = RunLock(directory / "run.lock")
        self.addCleanup(run_lock.close)
        return dict(arguments, run_lock=run_lock, physical_inputs={"landmass.zip": "a" * 64})

    def test_failed_rule_skips_queued_rules(self):
        calculate = Mock(side_effect=ValueError("invalid geography"))
        context = SimpleNamespace(
            calculation_directory=Path("."),
            rule_workers=1,
            run_checkpointed_task=calculate,
        )
        rules = [
            {"id": ident, "operation": "assign_area"}
            for ident in ("first", "second", "third")
        ]
        with self.assertRaisesRegex(ValueError, "invalid geography"):
            ParentDivision.prepare_group_claims(context, rules, None, [], {}, {})
        self.assertEqual(calculate.call_count, 1)

    def test_parallel_rules_report_the_original_failure(self):
        context = SimpleNamespace(
            calculation_directory=Path("."),
            rule_workers=2,
            run_checkpointed_task=Mock(side_effect=ValueError("invalid geography")),
        )
        rules = [{"id": ident, "operation": "assign_area"} for ident in ("first", "second")]
        with self.assertRaisesRegex(ValueError, "invalid geography"):
            ParentDivision.prepare_group_claims(context, rules, None, [], {}, {})

    def test_failed_rule_preserves_cause_when_a_peer_stops(self):
        peer_started = threading.Event()
        cancelled = threading.Event()

        def calculate(_name, operation, _outputs, **kwargs):
            if operation.args[1]["id"] == "first":
                peer_started.set()
                self.assertTrue(cancelled.wait(timeout=5))
                check_cancelled()
            self.assertTrue(peer_started.wait(timeout=5))
            raise ValueError("invalid geography")

        context = SimpleNamespace(
            calculation_directory=Path("."),
            rule_workers=2,
            run_checkpointed_task=calculate,
        )
        rules = [
            {"id": ident, "operation": "assign_area"} for ident in ("first", "second")
        ]
        with (
            cancellation_context(cancelled),
            self.assertRaisesRegex(ValueError, "invalid geography"),
        ):
            ParentDivision.prepare_group_claims(context, rules, None, [], {}, {})

    def test_coastal_rule_leaves_water_for_later_rules_when_no_shore_can_own_it(self):
        grid = Grid(24, 12, 15)
        geography = selection()["geography"]
        geography["entities"] += [
            dict(id=101, parent_id=0, physical_class="land"),
            dict(id=202, parent_id=0, physical_class="water"),
        ]
        geography["category_bindings"] = [
            dict(code=1, entity_id=101, physical_class="land"),
            dict(code=2, entity_id=202, physical_class="water"),
        ]
        geography["rules"] = [
            dict(
                id=ident,
                parent_id=0,
                operation=operation,
                physical_class=physical_class,
                unit="cell",
                unassigned_only=unassigned,
            )
            for ident, operation, physical_class, unassigned in (
                ("land", "assign_area", "land", False),
                ("coastal", "nearest_coastal_water", "water", False),
                ("water", "assign_area", "water", True),
            )
        ]
        geography["rule_targets"] = [
            dict(rule_id=ident, entity_id=owner, label_point_id=None)
            for ident, owner in (("land", 101), ("water", 202))
        ]
        geography["rules"][1]["coastal_band_metres"] = 22224
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_layer(
                root / "physical",
                grid,
                ((y, np.array([(0, 12, 17), (12, 24, 1)])) for y in range(grid.height)),
            )
            built = HierarchyDivision(
                geography,
                grid,
                root / "physical",
                root / "division",
                division_workers=1,
                compiled_divisions=RuleIndex(geography).compile_divisions(),
                **self.hierarchy_arguments(root / "division"),
            ).run()
            with open_grid(built["directory"], grid) as owners:
                ends, ids = owners.row(0)
                self.assertEqual(ends.tolist(), [12, 24])
                self.assertEqual(ids.tolist(), [101, 202])

            geography["rules"][1]["coastal_band_metres"] = 0
            smaller_band = HierarchyDivision(
                geography,
                grid,
                root / "physical",
                root / "smaller-band",
                division_workers=1,
                compiled_divisions=RuleIndex(geography).compile_divisions(),
                reuse=root / "division",
                **self.hierarchy_arguments(root / "smaller-band"),
            ).run()
            groups = smaller_band["parents"]["0"]["groups"]
            self.assertTrue(groups["explicit"]["reused"])
            self.assertFalse(groups["shore-water"]["claims"]["coastal"]["reused"])
            self.assertTrue(groups["geographic-water-fill"]["reused"])

            write_layer(
                root / "all-land",
                grid,
                ((y, np.array([(0, grid.width, 17)])) for y in range(grid.height)),
            )
            all_land = HierarchyDivision(
                geography,
                grid,
                root / "all-land",
                root / "all-land-division",
                division_workers=1,
                compiled_divisions=RuleIndex(geography).compile_divisions(),
                **self.hierarchy_arguments(root / "all-land-division"),
            ).run()
            with open_grid(all_land["directory"], grid) as owners:
                self.assertEqual(owners.row(0)[1].tolist(), [101])

            geography["rules"][1]["operation"] = "nearest_water"
            del geography["rules"][1]["coastal_band_metres"]
            geography["rules"].pop()
            geography["rule_targets"].pop()
            with self.assertRaisesRegex(ValueError, "no eligible reference shores"):
                HierarchyDivision(
                    geography,
                    grid,
                    root / "physical",
                    root / "unbounded",
                    division_workers=1,
                    compiled_divisions=RuleIndex(geography).compile_divisions(),
                    **self.hierarchy_arguments(root / "unbounded"),
                ).run()

    def test_finished_division_rejects_unassigned_parent_water(self):
        grid = Grid(24, 12, 15)
        geo = selection()["geography"]
        geo["entities"].append(dict(id=101, parent_id=0, physical_class="land"))
        geo["category_bindings"].append(
            dict(code=17, entity_id=101, physical_class="land")
        )
        geo["rules"].append(
            dict(
                id="land",
                parent_id=0,
                operation="assign_area",
                physical_class="land",
                unit="cell",
                unassigned_only=False,
            )
        )
        geo["rule_targets"].append(
            dict(rule_id="land", entity_id=101, label_point_id=None)
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            physical = np.ones((grid.height, grid.width), dtype=np.uint32)
            physical[0, 0] = 17
            write_layer(
                root / "physical", grid, patch_rows(physical, grid.bounds, grid)
            )
            with self.assertRaisesRegex(ValueError, "unassigned geographic cell 1,0"):
                HierarchyDivision(
                    geo,
                    grid,
                    root / "physical",
                    root / "division",
                    division_workers=1,
                    compiled_divisions=RuleIndex(geo).compile_divisions(),
                    **self.hierarchy_arguments(root / "division"),
                ).run()

    def test_group_reuse_checks_rules_and_starting_ownership(self):
        grid = Grid(24, 12, 15)
        geo = selection()["geography"]
        geo["entities"] += [
            dict(id=101, parent_id=0, physical_class="land"),
            dict(id=102, parent_id=0, physical_class="land"),
            dict(id=807, parent_id=0, physical_class="water"),
            dict(id=808, parent_id=0, physical_class="water"),
        ]
        geo["features"] = [
            dict(id="reference", geometry=dict(type="Point", coordinates=[0, 0])),
        ]
        geo["category_bindings"] = [
            dict(code=17, entity_id=101, physical_class="land"),
            dict(code=18, entity_id=102, physical_class="land"),
            dict(code=1, entity_id=807, physical_class="water"),
            dict(code=2, entity_id=808, physical_class="water"),
        ]
        for ident, physical_class, remaining, entity in (
            ("land", "land", False, 101),
            ("water", "water", True, 807),
            ("water-peer", "water", True, 807),
        ):
            geo["rules"].append(
                dict(
                    id=ident,
                    parent_id=0,
                    operation="assign_area",
                    physical_class=physical_class,
                    unit="cell",
                    unassigned_only=remaining,
                )
            )
            geo["rule_targets"].append(
                dict(rule_id=ident, entity_id=entity, label_point_id=None)
            )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            physical = np.ones((12, 24), dtype=np.uint32)
            physical[5, 3:5] = 17
            write_layer(
                root / "physical", grid, patch_rows(physical, grid.bounds, grid)
            )
            first = HierarchyDivision(
                geo,
                grid,
                root / "physical",
                root / "first",
                division_workers=1,
                compiled_divisions=RuleIndex(geo).compile_divisions(),
                **self.hierarchy_arguments(root / "first"),
            ).run()
            geo["rule_features"].append(
                dict(rule_id="water", feature_id="reference", role="connected_to")
            )
            second = HierarchyDivision(
                geo,
                grid,
                root / "physical",
                root / "second",
                division_workers=1,
                compiled_divisions=RuleIndex(geo).compile_divisions(),
                reuse=root / "first",
                **self.hierarchy_arguments(root / "second"),
            ).run()
            self.assertFalse(second["parents"]["0"]["reused"])
            second_groups = second["parents"]["0"]["groups"]
            self.assertTrue(second_groups["explicit"]["reused"])
            self.assertFalse(second_groups["geographic-water-fill"]["reused"])
            first_claims = first["parents"]["0"]["groups"]["geographic-water-fill"][
                "claims"
            ]
            second_claims = second_groups["geographic-water-fill"]["claims"]
            self.assertFalse(second_claims["water"]["reused"])
            self.assertTrue(second_claims["water-peer"]["reused"])
            self.assertEqual(
                second_claims["water-peer"]["directory"],
                first_claims["water-peer"]["directory"],
            )
            self.assertFalse(
                rule_directory(
                    root / "second/parent-0/calculation", "water-peer"
                ).exists()
            )
            self.assertEqual(
                second_groups["explicit"]["directory"],
                first["parents"]["0"]["groups"]["explicit"]["directory"],
            )
            for name in ("rows.u32le", "runs.u32le"):
                self.assertEqual(
                    sha256_file(Path(first["directory"]) / name),
                    sha256_file(Path(second["directory"]) / name),
                )
            geo["rules"][0]["unassigned_only"] = True
            third = HierarchyDivision(
                geo,
                grid,
                root / "physical",
                root / "third",
                division_workers=1,
                compiled_divisions=RuleIndex(geo).compile_divisions(),
                reuse=root / "second",
                **self.hierarchy_arguments(root / "third"),
            ).run()
            third_groups = third["parents"]["0"]["groups"]
            self.assertFalse(third_groups["geographic-land-fill"]["reused"])
            self.assertTrue(third_groups["geographic-water-fill"]["reused"])

            # Changing a land owner also changes the ownership grid passed to
            # the unchanged water group, so its old output cannot be reused.
            geo["rule_targets"][0]["entity_id"] = 102
            fourth = HierarchyDivision(
                geo,
                grid,
                root / "physical",
                root / "fourth",
                division_workers=1,
                compiled_divisions=RuleIndex(geo).compile_divisions(),
                reuse=root / "third",
                **self.hierarchy_arguments(root / "fourth"),
            ).run()
            fourth_water = fourth["parents"]["0"]["groups"]["geographic-water-fill"]
            self.assertFalse(fourth_water["reused"])
            self.assertFalse(
                any(claim["reused"] for claim in fourth_water["claims"].values())
            )
            with open_grid(fourth["directory"], grid) as ownership:
                _, codes = ownership.row(5)
                self.assertIn(102, codes)

            geo["rule_targets"][-1]["entity_id"] = 808
            with self.assertRaisesRegex(ValueError, "ownership conflict"):
                HierarchyDivision(
                    geo,
                    grid,
                    root / "physical",
                    root / "conflict",
                    division_workers=1,
                    compiled_divisions=RuleIndex(geo).compile_divisions(),
                    reuse=root / "fourth",
                    **self.hierarchy_arguments(root / "conflict"),
                ).run()
            conflict_calculation = root / "conflict/parent-0/calculation"
            self.assertFalse(rule_directory(conflict_calculation, "water").exists())
            self.assertTrue(rule_directory(conflict_calculation, "water-peer").is_dir())

            claim_report = (
                Path(fourth_water["claims"]["water"]["directory"]) / "report.json"
            )
            claim_report.write_bytes(claim_report.read_bytes() + b"\n")
            with self.assertRaisesRegex(ValueError, "checkpoint/input hash mismatch"):
                HierarchyDivision(
                    geo,
                    grid,
                    root / "physical",
                    root / "corrupt-claim",
                    division_workers=1,
                    compiled_divisions=RuleIndex(geo).compile_divisions(),
                    reuse=root / "fourth",
                    **self.hierarchy_arguments(root / "corrupt-claim"),
                ).run()

    def test_requested_parent_includes_ancestors_without_sibling_divisions(self):
        geo = selection()["geography"]
        geo["entities"] += [
            dict(id=child, parent_id=parent, physical_class="mixed")
            for child, parent in (
                (101, 0),
                (807, 0),
                (503, 101),
                (504, 503),
                (808, 807),
            )
        ]
        geo["rules"] = [
            dict(
                id=str(parent),
                parent_id=parent,
                operation="nearest_water",
                physical_class="water",
                unit="cell",
                unassigned_only=True,
            )
            for parent in (503, 807, 101, 0)
        ]
        index = RuleIndex(geo)
        self.assertEqual(list(index.compile_divisions([503, 101])), [0, 101, 503])
        self.assertEqual(list(index.compile_divisions()), [0, 101, 807, 503])
        with self.assertRaisesRegex(ValueError, "requested parent has no selected"):
            index.compile_divisions([999])
        geo["rules"] = [r for r in geo["rules"] if r["parent_id"] != 101]
        with self.assertRaisesRegex(ValueError, "ancestor has no selected"):
            RuleIndex(geo).compile_divisions([503])

    def test_invalid_ancestor_graph_cannot_be_divided(self):
        for parent, message in ((999, "missing ancestor"), (0, "contains a cycle")):
            with self.subTest(parent=parent):
                geography = selection()["geography"]
                geography["entities"][0]["parent_id"] = parent
                geography["rules"] = [dict(id="test", parent_id=0)]
                with self.assertRaisesRegex(ValueError, message):
                    RuleIndex(geography).compile_divisions([0])

    def test_parallel_resume_keeps_finished_rules_and_waits_for_ancestors(self):
        grid = Grid(16, 8, 22.5)
        geography = selection()["geography"]
        assignments = (
            ("land", 0, 101, "land"),
            ("water", 0, 102, "water"),
            ("first", 101, 201, "land"),
            ("second", 101, 201, "land"),
            ("ocean", 102, 202, "water"),
            ("grandchild", 201, 301, "land"),
        )
        for name, parent, child, kind in assignments:
            if name != "second":
                geography["entities"].append(
                    dict(id=child, parent_id=parent, physical_class=kind)
                )
            geography["rules"].append(dict(
                id=name, parent_id=parent, operation="assign_area",
                physical_class=kind, unit="cell", unassigned_only=False,
            ))
            geography["rule_targets"].append(
                dict(rule_id=name, entity_id=child, label_point_id=None)
            )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            physical = root / "physical"
            write_layer(
                physical, grid,
                ((row, np.array([(0, 8, 17), (8, 16, 1)])) for row in range(grid.height)),
            )
            compiled = RuleIndex(geography).compile_divisions()
            serial_args = self.hierarchy_arguments(root / "serial")
            serial = HierarchyDivision(
                geography, grid, physical, root / "serial",
                division_workers=1, compiled_divisions=compiled,
                **serial_args,
            ).run()

            # The parent and its descendant overlap. The deeper assignment
            # wins, and the unrequested ocean stays outside both results.
            local = HierarchyDivision(
                geography, grid, physical, root / "local",
                division_workers=1, compiled_divisions=compiled,
                reuse=root / "serial", **self.hierarchy_arguments(root / "local"),
            ).run({201, 101})
            with open_grid(local["directory"], grid) as result:
                self.assertEqual(result.row(0)[1].tolist(), [301, 0])

            changed = self.hierarchy_arguments(root / "changed")
            changed["physical_inputs"]["landmass.zip"] = "b" * 64
            rebuilt = HierarchyDivision(
                geography, grid, physical, root / "changed",
                division_workers=1, compiled_divisions=compiled,
                reuse=root / "serial", **changed,
            ).run()
            # Even the water-only parent must use the new physical inputs.
            self.assertFalse(rebuilt["parents"]["102"]["reused"])

            run = root / "parallel"
            run.mkdir()
            run_lock = RunLock(run / "run.lock")
            self.addCleanup(run_lock.close)
            journal = run / "timing-events.jsonl"
            initial = Timing(journal, attempt="initial")
            self.addCleanup(initial.close)
            checkpoint_dir = run / "checkpoints"
            first = f'parent-101-{rule_directory(Path("."), "first").name}'
            second = f'parent-101-{rule_directory(Path("."), "second").name}'
            begin = initial.start_interval

            def interrupt_second_rule(stage, name, kind):
                token = begin(stage, name, kind)
                if name == second:
                    self.assertTrue((checkpoint_dir / first / "complete.json").is_file())
                    cancelled.set()
                return token

            with (
                cancellation_context() as cancelled,
                patch.object(initial, "start_interval", side_effect=interrupt_second_rule),
                self.assertRaises(InterruptedError),
            ):
                HierarchyDivision(
                    geography, grid, physical, run / "division",
                    division_workers=2, compiled_divisions=compiled,
                    physical_inputs=serial_args["physical_inputs"],
                    checkpoints=Checkpoints(checkpoint_dir, initial.attempt),
                    timing=initial,
                    run_lock=run_lock,
                ).run()
            initial.close()
            self.assertFalse((checkpoint_dir / second / "complete.json").exists())
            self.assertFalse((run / "division/parent-201").exists())

            checkpoints = Checkpoints(checkpoint_dir, "resume")
            for saved in checkpoints.verify_resume_journal():
                checkpoints.verify_checkpoint_files(saved)
            resumed = Timing(journal, resume=True, attempt="resume")
            self.addCleanup(resumed.close)
            parallel = HierarchyDivision(
                geography, grid, physical, run / "division",
                division_workers=3, compiled_divisions=compiled,
                physical_inputs=serial_args["physical_inputs"],
                checkpoints=checkpoints, timing=resumed,
                run_lock=run_lock,
            ).run()
            self.assertEqual(list(parallel["parents"]), ["0", "101", "102", "201"])
            self.assertTrue(any(
                event["event"] == "checkpoint-reused"
                and event["id"] == f"division/{first}"
                and event["completed_in_attempt"] == "initial"
                for event in resumed.records
            ))
            self.assertTrue((checkpoint_dir / second / "complete.json").is_file())
            interrupted = resumed.summary()["division"]["interrupted_interval_details"]
            self.assertIn(f"division/{second}", [item["id"] for item in interrupted])
            for saved in checkpoints.verify_resume_journal():
                checkpoints.verify_checkpoint_files(saved)
            for filename in ("rows.u32le", "runs.u32le"):
                self.assertEqual(
                    (Path(serial["directory"]) / filename).read_bytes(),
                    (Path(parallel["directory"]) / filename).read_bytes(),
                )

    def test_child_division_changes_only_its_parent_cells_and_can_resume(self):
        grid = Grid(24, 12, 15)
        geography = selection()["geography"]
        geography["entities"] += [
            dict(id=101, parent_id=0, physical_class="land"),
            dict(id=202, parent_id=0, physical_class="water"),
            dict(id=303, parent_id=101, physical_class="land"),
            dict(id=404, parent_id=101, physical_class="land"),
        ]
        for ident, parent, physical_class, owner in (
            ("land", 0, "land", 101),
            ("water", 0, "water", 202),
        ):
            geography["rules"].append(
                dict(
                    id=ident,
                    parent_id=parent,
                    operation="assign_area",
                    physical_class=physical_class,
                    unit="cell",
                    unassigned_only=False,
                )
            )
            geography["rule_targets"].append(
                dict(rule_id=ident, entity_id=owner, label_point_id=None)
            )
            geography["category_bindings"].append(
                dict(code=owner, entity_id=owner, physical_class=physical_class)
            )
        geography["rules"].append(
            dict(
                id="split",
                parent_id=101,
                operation="divide_area",
                physical_class="land",
                unit="cell",
                unassigned_only=False,
            )
        )
        geography["features"].append(
            dict(
                id="boundary",
                geometry=dict(type="LineString", coordinates=[[0, 55], [0, 5]]),
            )
        )
        geography["rule_features"].append(
            dict(rule_id="split", feature_id="boundary", role="boundary_line")
        )
        for name, longitude, owner in (("west", -15, 303), ("east", 15, 404)):
            geography["features"].append(
                dict(id=name, geometry=dict(type="Point", coordinates=[longitude, 30]))
            )
            geography["rule_targets"].append(
                dict(rule_id="split", entity_id=owner, label_point_id=name)
            )
            geography["category_bindings"].append(
                dict(code=owner, entity_id=owner, physical_class="land")
            )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            physical = np.ones((grid.height, grid.width), dtype=np.uint32)
            physical[3:5, 10:14] = 17
            write_layer(
                root / "physical", grid, patch_rows(physical, grid.bounds, grid)
            )
            write_test_land(root, physical)
            with (
                closing(Timing(root / "events")) as timing,
                closing(RunLock(root / "lock")) as lock,
            ):
                write_test_coastline(root, grid, [shp.box(-30, 15, 30, 45)], timing, lock)
            with self.assertRaisesRegex(
                ValueError, "requires inherited parent membership"
            ):
                ParentDivision(
                    101,
                    grid,
                    root / "physical",
                    root / "no-membership",
                    rule_workers=1,
                    tile_workers=1,
                    compiled=RuleIndex(geography).compile(101),
                    shared_reuse_inputs={"land_owner_order": [303, 404]},
                    saved_rule_group_receipts={},
                    get_physical_shore_geometry=self.fail,
                    empty_ownership_directory=root / "empty",
                    temporary_directory=root / "no-membership/temporary",
                    **self.checkpoint_arguments(root / "no-membership"),
                )
            parent = ParentDivision(
                0,
                grid,
                root / "physical",
                root / "parent",
                rule_workers=1,
                tile_workers=1,
                compiled=RuleIndex(geography).compile(0),
                shared_reuse_inputs={"land_owner_order": [101]},
                saved_rule_group_receipts={},
                get_physical_shore_geometry=self.fail,
                empty_ownership_directory=root / "empty",
                temporary_directory=root / "parent/temporary",
                **self.checkpoint_arguments(root / "parent"),
            )
            try:
                previous = parent.current_ownership_directory
                parent.run_rule_group("empty-group", ())
                self.assertEqual(parent.current_ownership_directory, previous)
            finally:
                parent.close()
            build = HierarchyDivision(
                geography,
                grid,
                root / "physical",
                root / "division",
                division_workers=1,
                compiled_divisions=RuleIndex(geography).compile_divisions([101]),
                **self.hierarchy_arguments(root / "division"),
            )
            self.assertIs(
                build.get_physical_shore_geometry(), build.get_physical_shore_geometry()
            )
            child = root / "division/parent-101"
            original_land = ParentDivision.run_land_phase

            def land_with_components(parent):
                if parent.parent_id == 101:
                    parent.physical_component_grid("land")
                original_land(parent)

            def interrupted(parent):
                land_with_components(parent)
                if parent.parent_id == 101:
                    raise KeyboardInterrupt

            with patch.object(ParentDivision, "run_land_phase", interrupted):
                with self.assertRaises(KeyboardInterrupt):
                    build.run()
            components = child / "temporary/dry-land-components"
            with open_row_index(components, grid.height) as index:
                self.assertEqual((index.first_row, index.end_row), (3, 5))
            self.assertFalse((child / "result.json").exists())

            def unexpected_rebuild(*args, **kwargs):
                self.fail("resume should reuse the saved components")

            with (
                patch.object(ParentDivision, "run_land_phase", land_with_components),
                patch(
                    "worldatlas.map_build.division.engine.scoped_components",
                    unexpected_rebuild,
                ),
            ):
                result = build.run()
            for receipt in build.checkpoints.verify_resume_journal():
                build.checkpoints.verify_checkpoint_files(receipt)
            self.assertEqual(build.run(), result)
            calculation = child / "calculation"
            local_layers = [
                child / "membership",
                rule_directory(calculation, "split") / "claims",
                Path(result["parents"]["101"]["directory"]),
            ]
            self.assertFalse((child / "temporary").exists())
            self.assertEqual(
                (root / "division/report.json").read_text().count("definition_sha256"),
                0,
            )
            self.assertFalse((calculation / "empty").exists())
            self.assertTrue((root / "division/empty" / ROW_WINDOW_INDEX).is_file())
            self.assertFalse((rule_directory(calculation, "split") / "faces").exists())
            for layer in local_layers:
                with open_grid(layer, grid) as saved:
                    self.assertEqual(saved.stored_rows, range(3, 5), layer)
                self.assertFalse((layer / "rows.u32le").exists(), layer)
            self.assertEqual(
                result["parents"]["101"]["outputs"][0]["path"],
                str(local_layers[-1] / ROW_WINDOW_INDEX),
            )

            # Build the expected world directly from the two halves of the island.
            expected = np.full_like(physical, 202)
            expected[3:5, 10:12] = 303
            expected[3:5, 12:14] = 404
            full_height = root / "full-height"
            write_layer(full_height, grid, patch_rows(expected, grid.bounds, grid))
            for stream in ("rows.u32le", "runs.u32le"):
                self.assertEqual(
                    (Path(result["directory"]) / stream).read_bytes(),
                    (full_height / stream).read_bytes(),
                )
            report = Path(result["parents"]["0"]["directory"]) / "report.json"
            self.assertEqual(assigned_rows(report, 101), range(3, 5))
            self.assertEqual(assigned_rows(report, 999), range(0))
            self.assertEqual(Path(result["directory"]), root / "division/ownership")
            self.assertFalse((root / "division/parent-101/finest").exists())
            with patch(
                "worldatlas.map_build.division.hierarchy.write_run_rows",
                side_effect=AssertionError("assembled checkpoint was recomputed"),
            ):
                resumed = build.run()
            self.assertEqual(resumed, result)

            # World recalculates with changed settings, but gives the child the
            # same exact cells. The child's previous assignment remains valid.
            geography["rules"][0]["unassigned_only"] = True
            changed_build = HierarchyDivision(
                geography,
                grid,
                root / "physical",
                root / "changed",
                division_workers=1,
                compiled_divisions=RuleIndex(geography).compile_divisions([101]),
                reuse=root / "division",
                **self.hierarchy_arguments(root / "changed"),
            )
            changed = changed_build.run()
            self.assertFalse(changed["parents"]["0"]["reused"])
            self.assertTrue(changed["parents"]["101"]["reused"])
            for ident, shared in ((0, False), (101, True)):
                name = f"parent-{ident}/definition.json"
                self.assertEqual((root / "changed" / name).samefile(root / "division" / name), shared)
            self.assertEqual(
                changed["parents"]["101"]["membership"],
                result["parents"]["101"]["membership"],
            )
            self.assertFalse((root / "changed/parent-101/membership").exists())
            self.assertEqual(changed_build.run(), changed)
            for filename in ("rows.u32le", "runs.u32le"):
                self.assertEqual(
                    sha256_file(Path(changed["directory"]) / filename),
                    sha256_file(Path(result["directory"]) / filename),
                )
            geography["rules"][0]["unassigned_only"] = False
            geography["features"][0]["geometry"]["coordinates"] = [[1, 55], [1, 5]]
            with self.assertRaisesRegex(ValueError, "parent definition changed"):
                build.run()

    def test_division_without_selected_rules_fails(self):
        geography = selection()["geography"]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaisesRegex(ValueError, "no geographic division selected"):
                HierarchyDivision(
                    geography,
                    Grid(24, 12, 15),
                    root / "physical",
                    root / "division",
                    division_workers=1,
                    compiled_divisions=RuleIndex(geography).compile_divisions(),
                    **self.hierarchy_arguments(root / "division"),
                ).run()

    def test_reuse_ignores_display_and_notes_but_tracks_operative_rules(self):
        geo = selection()["geography"]
        geo["entities"].append(
            dict(id=101, parent_id=0, physical_class="mixed", name="Before")
        )
        geo["rules"].append(
            dict(
                id="area",
                parent_id=0,
                operation="assign_area",
                physical_class="mixed",
                unit="cell",
                unassigned_only=False,
                rationale="Explanation",
            )
        )
        geo["rule_targets"].append(
            dict(rule_id="area", entity_id=101, label_point_id=None)
        )
        grid = Grid(24, 12, 15)
        physical_inputs = {"runs.u32le": "a" * 64}
        files = RunFilePins()

        def inputs():
            return parent_division_reuse_inputs(
                0, grid, physical_inputs, None, compiled=RuleIndex(geo).compile(0), files=files
            )

        original = inputs()
        geo["entities"][1]["name"] = "After"
        geo["rules"][0]["rationale"] = "Clearer explanation"
        self.assertEqual(inputs(), original)
        geo["rules"][0]["unassigned_only"] = True
        self.assertNotEqual(inputs(), original)

    def test_nearest_ties_and_division_reuse_ignore_map_code_order(self):
        geo = selection()["geography"]
        geo["entities"] += [
            dict(id=owner, parent_id=0, physical_class="mixed") for owner in (101, 807)
        ]
        grid = Grid(24, 12, 15)
        for owner, column in ((101, 3), (807, 9)):
            ident = f"land-{owner}"
            west = grid.west + column * grid.step
            east = west + grid.step
            geo["features"].append(
                dict(
                    id=ident,
                    geometry=dict(
                        type="Polygon",
                        coordinates=[[[west, 0], [east, 0], [east, 15], [west, 15], [west, 0]]],
                    ),
                )
            )
            geo["rules"].append(
                dict(
                    id=ident,
                    parent_id=0,
                    operation="assign_area",
                    physical_class="land",
                    unit="cell",
                    unassigned_only=False,
                )
            )
            geo["rule_features"].append(
                dict(rule_id=ident, feature_id=ident, role="scope_area")
            )
            geo["rule_targets"].append(
                dict(rule_id=ident, entity_id=owner, label_point_id=None)
            )
            reference_id = f"shore-{owner}"
            geo["features"].append(
                dict(
                    id=reference_id,
                    geometry=dict(
                        type="Point",
                        coordinates=[float(grid.longitude(column)), float(grid.latitude(5))],
                    ),
                )
            )
            geo["rule_features"].append(
                dict(
                    rule_id="remaining-land", feature_id=reference_id, role="reference_component"
                )
            )
        geo["rules"].append(
            dict(
                id="remaining-land",
                parent_id=0,
                operation="nearest_land",
                physical_class="land",
                unit="component",
                unassigned_only=True,
            )
        )
        geo["rules"].append(
            dict(
                id="remaining-water",
                parent_id=0,
                operation="nearest_water",
                physical_class="water",
                unit="cell",
                unassigned_only=True,
            )
        )
        geo["category_bindings"] = [
            dict(code=4, entity_id=101, physical_class="land"),
            dict(code=1, entity_id=807, physical_class="land"),
            dict(code=2, entity_id=101, physical_class="water"),
            dict(code=3, entity_id=807, physical_class="water"),
        ]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            physical = np.ones((grid.height, grid.width), dtype=np.uint32)
            physical[5, [3, 9]] = 17
            physical[9, 6] = 17
            write_layer(
                root / "physical", grid, patch_rows(physical, grid.bounds, grid)
            )

            write_test_land(root, physical)

            def build(directory, *, reuse=None):
                return HierarchyDivision(
                    geo,
                    grid,
                    root / "physical",
                    directory,
                    division_workers=1,
                    compiled_divisions=RuleIndex(geo).compile_divisions(),
                    reuse=reuse,
                    **self.hierarchy_arguments(directory),
                ).run()

            first = build(root / "first")
            # Column 6 is equidistant from the two reference shores. The lower
            # ID wins for both the water at row 5 and the island at row 9.
            with open_grid(first["directory"], grid) as owners:
                self.assertEqual(owners.crop(5, 6, 7).tolist(), [101])
                self.assertEqual(owners.crop(9, 6, 7).tolist(), [101])
            geo["category_bindings"][0]["code"] = 1
            geo["category_bindings"][1]["code"] = 4
            second = build(root / "second", reuse=root / "first")
            self.assertTrue(second["parents"]["0"]["reused"])
            self.assertEqual(second["directory"], first["directory"])
            definition = "parent-0/definition.json"
            saved = root / "first" / definition
            self.assertEqual(len(saved.read_bytes().splitlines()), 1)
            with patch(
                "worldatlas.map_build.division.hierarchy.compact_json_bytes", json_bytes
            ):
                build(root / "published")
            baseline = root / "published" / definition
            self.assertGreater(baseline.stat().st_size, saved.stat().st_size)
            repeated = build(root / "repeat", reuse=root / "published")
            self.assertTrue(repeated["parents"]["0"]["reused"])
            self.assertTrue((root / "repeat" / definition).samefile(baseline))
            with patch.object(Path, "hardlink_to", side_effect=OSError(errno.EXDEV, "cross-device")):
                build(root / "copy", reuse=root / "first")
            copied = root / "copy" / definition
            self.assertFalse(copied.samefile(saved))
            self.assertEqual(copied.read_bytes(), saved.read_bytes())
            with patch.object(Path, "hardlink_to", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    build(root / "denied", reuse=root / "first")
            copied.write_text("{}")
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                build(root / "damaged", reuse=root / "copy")

    def test_assembly_keeps_siblings_and_applies_three_levels(self):
        grid = Grid(720, 360, 0.5)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            layers = {
                "world": [
                    (2, np.array([(0, 3, 101), (3, 9, 202), (9, 720, 303)])),
                    (259, np.array([(0, 720, 202)])),
                ],
                "west": [(2, np.array([(0, 3, 711)]))],
                "east": [(2, np.array([(3, 9, 815)])), (259, np.array([(0, 720, 816)]))],
                "nested": [(2, np.array([(0, 3, 719)]))],
                "empty": [],
            }
            for name, rows in layers.items():
                write_layer(root / name, grid, rows)
            result = assemble_ownership(
                grid,
                root / "world",
                {
                    # A descendant can appear before its parent.
                    711: root / "nested",
                    101: root / "west",
                    202: root / "east",
                    404: root / "empty",
                },
                depths={0: 0, 101: 1, 202: 1, 404: 1, 711: 2},
                directory=root / "result",
            )
            with open_grid(result["directory"], grid) as data:
                ends, owners = data.row(2)
                self.assertEqual(ends.tolist(), [3, 9, 720])
                self.assertEqual(owners.tolist(), [719, 815, 303])
                self.assertEqual(data.row(259)[1].tolist(), [816])
            self.assertEqual(
                result["counts"], {"719": 3, "815": 6, "303": 711, "816": 720}
            )
