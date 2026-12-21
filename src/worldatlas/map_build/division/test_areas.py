"""Area operations preserve geometric context and label all eligible cells."""

from contextlib import nullcontext
from pathlib import Path
import tempfile
import unittest

import numpy as np

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import patch_rows, write_layer
from worldatlas.map_build.core.physical_codes import LAND_CELL_CODE
from worldatlas.map_build.core.rle import open_grid
from worldatlas.map_build.division.areas import divide_area
from worldatlas.map_build.division.scope import Scope
from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.component_builder import build_components
from worldatlas.map_build.test_support import open_test_scope_grids


class AreaOperations(unittest.TestCase):
    grid = Grid(24, 12, 15)

    def coordinate(self, x, y):
        return [
            self.grid.west + x * self.grid.step,
            self.grid.north - y * self.grid.step,
        ]

    def geometry(self, kind, positions):
        coordinates = [self.coordinate(x, y) for x, y in positions]
        return dict(
            type=kind, coordinates=[coordinates] if kind == "Polygon" else coordinates
        )

    def solve(
        self,
        root,
        labels,
        *,
        unit="cell",
        physical=None,
        cuts=None,
        scope_area=None,
        snapshot=None,
    ):
        grid = self.grid
        if scope_area is None:
            scope_area = self.geometry(
                "Polygon", [(4, 2), (20, 2), (20, 10), (4, 10), (4, 2)]
            )
        rule = dict(
            id="four-faces",
            physical_class="land" if unit == "component" else "mixed",
            unit=unit,
            unassigned_only=snapshot is not None,
            features={"scope_area": [dict(geometry=scope_area)]},
        )
        if physical is None:
            physical = np.ones((12, 24), dtype=np.uint32)
            physical[3:5, 6:10] = 17
            physical[7:9, 15:18] = 17
        if cuts is None:
            cuts = ([(12, 2), (12, 10)], [(4, 6), (12, 6), (20, 6)])
        for name, data in [
            ("physical", physical),
            ("parent", np.ones_like(physical)),
            ("snapshot", np.zeros_like(physical) if snapshot is None else snapshot),
        ]:
            write_layer(root / name, grid, patch_rows(data, grid.bounds, grid))
        component_context = nullcontext()
        if unit == "component":
            build_components(
                grid,
                root / "physical",
                root / "components",
                included_cell_code=LAND_CELL_CODE,
            )
            component_context = ComponentGrid(root / "components", grid)
        with component_context as components, open_test_scope_grids(root, grid) as data:

            def component_grid(physical_class):
                self.assertEqual(physical_class, "land")
                self.assertIsNotNone(components)
                return components

            scope = Scope(
                rule,
                grid,
                *data,
                component_grid,
            )
            lines = [
                dict(geometry=self.geometry("LineString", positions))
                for positions in cuts
            ]
            targets = [
                dict(
                    entity_id=entity,
                    point=dict(
                        type="Point", coordinates=self.coordinate(x + 0.5, y + 0.5)
                    ),
                )
                for entity, x, y in labels
            ]
            return divide_area(scope, lines, targets, root / "division")

    def test_two_lines_label_four_faces_including_land_and_context_water(self):
        with tempfile.TemporaryDirectory() as temp:
            result = self.solve(
                Path(temp), [(101, 8, 4), (807, 16, 4), (503, 8, 8), (999, 16, 8)]
            )
            self.assertEqual(
                result["counts"], {str(code): 32 for code in (101, 807, 503, 999)}
            )
            with open_grid(result["directory"], self.grid) as data:
                ends, owners = data.row(4)
                self.assertEqual(
                    int(owners[np.searchsorted(ends, 8, side="right")]), 101
                )
                self.assertEqual(
                    int(owners[np.searchsorted(ends, 16, side="right")]), 807
                )

    def test_missing_fourth_label_rejects_eligible_unowned_cells(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError, "has no face label"):
                self.solve(Path(temp), [(101, 8, 4), (807, 16, 4), (503, 8, 8)])

    def test_label_outside_the_grid_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError, "label is outside the grid"):
                self.solve(Path(temp), [(101, -1, 4)])

    def test_last_column_accepts_a_label_just_west_of_the_seam(self):
        grid = Grid(169, 4, 360 / 169)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name, start, code in (("physical", 0, 1), ("parent", 160, 1)):
                records = ((y, [(start, grid.width, code)]) for y in range(grid.height))
                write_layer(root / name, grid, records)
            write_layer(root / "snapshot", grid, ())
            with open_test_scope_grids(root, grid) as streams:
                rule = dict(physical_class="water", unit="cell", unassigned_only=False, features={})
                scope = Scope(rule, grid, *streams, lambda physical_class: self.fail("cell rule needs no components"))
                cut = grid.west + 165 * grid.step
                line = dict(geometry=dict(type="LineString", coordinates=[[cut, 90], [cut, 80]]))
                targets = [dict(entity_id=owner, point=dict(type="Point", coordinates=[lon, 86]))
                           for owner, lon in ((101, grid.longitude(161)), (807, np.nextafter(180, 0)))]
                result = divide_area(scope, [line], targets, root / "division")
                self.assertEqual(result["counts"], {"101": 20, "807": 16})

    def test_boundary_segments_may_meet_inside_the_division_scope(self):
        with tempfile.TemporaryDirectory() as temp:
            result = self.solve(
                Path(temp), [(101, 8, 4), (807, 16, 4), (503, 8, 8), (999, 16, 8)],
                cuts=([(12, 2), (12, 10)], [(4, 6), (12, 6)], [(12, 6), (20, 6)]),
            )
        self.assertEqual(result["counts"], {str(code): 32 for code in (101, 807, 503, 999)})

    def test_disjoint_scope_keeps_empty_rows_between_faces(self):
        patches = [
            self.geometry("Polygon", [(4, y), (20, y), (20, y + 2), (4, y + 2), (4, y)])
            for y in (2, 8)
        ]
        scope = dict(type="MultiPolygon", coordinates=[p["coordinates"] for p in patches])
        physical = np.ones((12, 24), dtype=np.uint32)
        physical[3, 5:7] = physical[8, 15:18] = 17
        for unit, counts in (
            ("cell", {"101": 32, "202": 32}),
            ("component", {"101": 2, "202": 3}),
        ):
            with self.subTest(unit=unit), tempfile.TemporaryDirectory() as temp:
                result = self.solve(
                    Path(temp), [(101, 6, 3), (202, 16, 8)],
                    unit=unit, physical=physical, cuts=([(4, 6), (20, 6)],),
                    scope_area=scope,
                )
                self.assertEqual(result["counts"], counts)

    def test_component_majority_counts_all_faces_for_each_owner(self):
        physical = np.ones((12, 24), dtype=np.uint32)
        physical[4, 5:15] = 17
        labels = [(101, 6, 4), (202, 10, 4), (101, 14, 4)]

        def solve(root, second_cut):
            return self.solve(
                root,
                labels,
                unit="component",
                physical=physical,
                cuts=([(8, 2), (8, 10)], [(second_cut, 2), (second_cut, 10)]),
            )

        for second_cut, owner in ((12, "101"), (14, "202")):
            with self.subTest(owner=owner), tempfile.TemporaryDirectory() as temp:
                # Owner 101 wins with two pieces of 3 cells. Owner 202 wins
                # when its middle piece grows to 6 cells.
                self.assertEqual(solve(Path(temp), second_cut)["counts"], {owner: 10})
        with tempfile.TemporaryDirectory() as temp:
            # Each owner has 5 cells, so neither has a strict majority.
            with self.assertRaisesRegex(ValueError, "has no majority owner"):
                solve(Path(temp), 13)

    def test_only_eligible_components_require_a_majority(self):
        physical = np.ones((12, 24), dtype=np.uint32)
        physical[4, 6:18] = 17
        physical[7, 8:11] = 17
        assigned = np.zeros_like(physical)
        assigned[4, 6:12] = 101
        assigned[4, 12:18] = 202

        def solve(root):
            return self.solve(
                root,
                [(101, 6, 4), (202, 16, 4)],
                unit="component",
                physical=physical,
                cuts=([(12, 2), (12, 10)],),
                snapshot=assigned,
            )

        # The previously divided mainland is tied. Only the island needs a vote.
        with tempfile.TemporaryDirectory() as temp:
            self.assertEqual(solve(Path(temp))["counts"], {"101": 3})
        # One uncovered mainland cell still needs a majority of the entire piece.
        assigned[4, 6] = 0
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(
                ValueError, "has no majority owner"
            ):
                solve(Path(temp))

    def test_land_fill_defers_only_a_fully_labelled_tie(self):
        physical = np.ones((12, 24), dtype=np.uint32)
        physical[4, 11:13] = 17
        physical[7, 8:11] = 17

        def vote(root, labels):
            return self.solve(
                root, labels, unit="component", physical=physical,
                cuts=([(12, 2), (12, 10)],), snapshot=np.zeros_like(physical),
            )

        with tempfile.TemporaryDirectory() as temp:
            result = vote(Path(temp), [(101, 6, 4), (202, 16, 4)])
            self.assertEqual(result["counts"], {"101": 3})
            with open_grid(result["directory"], self.grid) as layer:
                self.assertEqual(layer.crop(4, 11, 13).tolist(), [0, 0])
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError, "has no majority owner"):
                vote(Path(temp), [(101, 6, 4)])
