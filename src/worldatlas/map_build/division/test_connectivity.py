"""Connectivity scopes exclude disconnected pockets without changing geometry."""

import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path

import numpy as np

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import patch_rows, write_layer
from worldatlas.map_build.core.rle import open_grid
from worldatlas.map_build.division.connectivity import build_eligible_components
from worldatlas.map_build.division.contracts import RuleIndex
from worldatlas.map_build.division.engine import ParentDivision, execute_rule
from worldatlas.map_build.execution.runtime import Checkpoints
from worldatlas.map_build.execution.timing import Timing
from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.test_support import open_test_scope_grids, selection


class ConnectedScopes(unittest.TestCase):
    grid = Grid(24, 12, 15)

    def point(self, x, y):
        return dict(type="Point", coordinates=[-180 + x * 15, 90 - y * 15])

    @contextmanager
    def open_scope(self, root, *, points=None, assigned=False, parent=None):
        grid = self.grid
        physical = np.ones((12, 24), dtype=np.uint32)
        snapshot = np.full_like(physical, 101) if assigned else np.zeros_like(physical)
        if not assigned:
            snapshot[5, [7, 9]] = 101
            snapshot[[4, 6], 8] = 101
        for name, data in (("physical", physical), ("snapshot", snapshot)):
            write_layer(root / name, grid, patch_rows(data, grid.bounds, grid))
        polygon = dict(
            type="Polygon",
            coordinates=[[[-90, -45], [60, -45], [60, 45], [-90, 45], [-90, -45]]],
        )
        geo = selection()["geography"]
        geo["entities"] += [
            dict(id=e, parent_id=0, physical_class="mixed") for e in (101, 807)
        ]
        geo["features"] = [dict(id="extent", geometry=polygon)]
        if points is None:
            points = [self.point(12.5, 5.5)]
        references = [
            dict(id=f"reference-{i}", geometry=point) for i, point in enumerate(points)
        ]
        geo["features"].extend(references)
        for ident in ("first", "second"):
            geo["rules"].append(
                dict(
                    id=ident,
                    parent_id=0,
                    operation="assign_area",
                    physical_class="water",
                    unit="cell",
                    unassigned_only=True,
                )
            )
            geo["rule_targets"].append(
                dict(rule_id=ident, entity_id=807, label_point_id=None)
            )
            geo["rule_features"].append(
                dict(rule_id=ident, feature_id="extent", role="scope_area")
            )
            geo["rule_features"].extend(
                dict(rule_id=ident, feature_id=feature["id"], role="connected_to")
                for feature in references
            )
        parent_directory = None
        if parent is not None:
            parent_directory = root / "parent"
            write_layer(parent_directory, grid, patch_rows(parent, grid.bounds, grid))
        with (
            closing(Timing(root / "timing-events.jsonl")) as timing,
            closing(
                ParentDivision(
                    0,
                    grid,
                    root / "physical",
                    root / "calculation",
                    rule_workers=1,
                    tile_workers=1,
                    compiled=RuleIndex(geo).compile(0),
                    shared_reuse_inputs={"land_owner_order": [101, 807]},
                    saved_rule_group_receipts={},
                    checkpoints=Checkpoints(root / "checkpoints", "test"),
                    timing=timing,
                    get_physical_shore_geometry=self.fail,
                    empty_ownership_directory=root / "empty",
                    temporary_directory=root / "temporary",
                    membership_directory=parent_directory,
                )
            ) as context,
        ):
            yield context

    @contextmanager
    def values(self, directory):
        with open_grid(directory, self.grid) as data:
            yield lambda x, y: int(data.crop(y, x, x + 1)[0])

    def test_eligible_components_use_the_parent_class_and_starting_owners(self):
        grid = Grid(8, 2, 45)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_layer(root / "physical", grid, [(0, np.array([(0, 3, 17), (3, 8, 1)]))])
            write_layer(root / "parent", grid, [(0, np.array([(0, 7, 1)]))])
            write_layer(root / "snapshot", grid, [(0, np.array([(0, 2, 101), (5, 6, 807)]))])
            with open_test_scope_grids(root, grid) as data:
                for physical_class, unassigned_only, expected in (
                    ("mixed", False, [(0, 7)]),
                    ("water", False, [(3, 7)]),
                    ("mixed", True, [(2, 5), (6, 7)]),
                ):
                    with self.subTest(
                        physical_class=physical_class, unassigned_only=unassigned_only
                    ):
                        output = root / f"{physical_class}-{unassigned_only}"
                        build_eligible_components(
                            data[0], data[1], data[2] if unassigned_only else None, physical_class, output
                        )
                        with ComponentGrid(output / "components", grid) as components:
                            self.assertEqual(
                                [
                                    tuple(map(int, span[:2]))
                                    for span in components.row(0)
                                ],
                                expected,
                            )

    def test_component_rows_keep_empty_gaps_and_wrap_at_the_longitude_seam(self):
        grid = Grid(12, 6, 30)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_layer(
                root / "physical",
                grid,
                [(y, np.array([(0, 12, 1)])) for y in (1, 2, 4, 5)],
            )
            write_layer(root / "parent", grid, [(y, np.array([(0, 12, 1)])) for y in range(1, 6)])
            write_layer(
                root / "snapshot",
                grid,
                [(1, np.array([(0, 12, 101)])), (2, np.array([(1, 11, 101)])), (5, np.array([(0, 12, 101)]))],
            )
            output = root / "eligible"
            with open_test_scope_grids(root, grid) as data:
                build_eligible_components(*data, "water", output)
            with ComponentGrid(output / "components", grid) as components:
                self.assertEqual(
                    list(components.cell_counts_by_component.values()), [2, 12]
                )
                self.assertEqual(components.row(2).tolist(), [[0, 1, 0], [11, 12, 0]])
                self.assertEqual(components.row(3).tolist(), [])
                self.assertEqual(components.row(4).tolist(), [[0, 12, 2]])
                self.assertEqual(components.row_bounds([0, 2]), (2, 5))

    def test_execute_rule_rejects_an_unsupported_operation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.open_scope(root) as context:
                rule = dict(context.rules[0], operation="unexpected")
                with self.assertRaisesRegex(
                    ValueError, "unsupported rule operation: 'unexpected'"
                ):
                    execute_rule(context, rule, root / "snapshot", root / "claims")
                self.assertFalse((root / "claims").exists())

    def test_water_components_share_parent_mask_and_keep_empty_interior_rows(self):
        parent = np.zeros((self.grid.height, self.grid.width), dtype=np.uint32)
        parent[[3, 5], 1:5] = 1
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.open_scope(root, parent=parent) as context:
                self.assertFalse((root / "temporary").exists())
                water = context.eligible_component_grid("water", None)
                self.assertNotIn("cell_counts_by_component", vars(water))
                self.assertIs(water, context.physical_component_grid("water"))
                self.assertEqual(sorted(water.cell_counts_by_component.values()), [4, 4])
                self.assertEqual(water.row(3)[:, :2].tolist(), [[1, 5]])
                self.assertEqual(water.row(4).tolist(), [])
                self.assertEqual(water.row(5)[:, :2].tolist(), [[1, 5]])
                self.assertNotEqual(water.row(3)[0, 2], water.row(5)[0, 2])

    def test_reference_excludes_pocket_and_shares_snapshot_components(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.open_scope(root) as context:
                results = [
                    execute_rule(context, rule, root / "snapshot", root / rule["id"])
                    for rule in context.rules
                ]
                self.assertEqual(len(context._eligible_components_by_scope), 1)
            for result in results:
                with self.values(result["directory"]) as value:
                    self.assertEqual(value(8, 5), 0)  # Unassigned, disconnected pocket.
                    self.assertEqual(value(7, 5), 0)  # Already assigned ring.
                    self.assertEqual(value(12, 5), 807)
                    self.assertEqual(value(0, 0), 0)  # Outside source area.

    def test_explicit_point_can_select_the_other_component(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.open_scope(root, points=[self.point(8.5, 5.5)]) as context:
                result = execute_rule(
                    context, context.rules[0], root / "snapshot", root / "claims"
                )
            self.assertEqual(result["counts"], {"807": 1})

    def test_ineligible_reference_fails_but_an_empty_query_is_valid(self):
        for assigned in (False, True):
            with (
                self.subTest(assigned=assigned),
                tempfile.TemporaryDirectory() as temp,
            ):
                root = Path(temp)
                with self.open_scope(
                    root, points=[self.point(7.5, 5.5)], assigned=assigned
                ) as context:
                    if assigned:
                        result = execute_rule(
                            context,
                            context.rules[0],
                            root / "snapshot",
                            root / "claims",
                        )
                        self.assertEqual(result["counts"], {})
                    else:
                        with self.assertRaisesRegex(
                            ValueError, "not eligible parent territory"
                        ):
                            execute_rule(
                                context,
                                context.rules[0],
                                root / "snapshot",
                                root / "claims",
                            )

    def test_reference_connectivity_wraps_and_stays_inside_parent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            parent = np.zeros((12, 24), dtype=np.uint32)
            parent[3, [0, 23]] = 1
            parent[5, 12] = 1
            with self.open_scope(
                root, points=[self.point(0.5, 3.5)], parent=parent
            ) as context:
                # No area restriction: use the exact inherited parent membership.
                for rule in context.rules:
                    rule["features"]["scope_area"] = []
                result = execute_rule(
                    context, context.rules[0], root / "snapshot", root / "claims"
                )
            self.assertEqual(result["counts"], {"807": 2})

    def test_multiple_points_select_either_connected_component(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.open_scope(
                root, points=[self.point(8.5, 5.5), self.point(12.5, 5.5)]
            ) as context:
                result = execute_rule(
                    context, context.rules[0], root / "snapshot", root / "claims"
                )
            with self.values(result["directory"]) as value:
                self.assertEqual(value(8, 5), 807)
                self.assertEqual(value(12, 5), 807)
                self.assertEqual(value(7, 5), 0)
