"""Scope bounds skip empty rows without clipping majority-selected components."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import patch_rows, write_layer
from worldatlas.map_build.core.physical_codes import LAND_CELL_CODE
from worldatlas.map_build.core.rle import (
    RowRunGrid,
    RowRunIndex,
    open_grid,
    row_index_path,
)
from worldatlas.map_build.division.areas import assign_area, divide_area
from worldatlas.map_build.division.connectivity import build_eligible_components
from worldatlas.map_build.division.nearest_shore_claims import (
    write_nearest_water_cell_claims,
    iter_shore_search_masks,
)
from worldatlas.map_build.division.nearest_rules import (
    nearest_basin_water,
    nearest_land,
)
from worldatlas.map_build.division.scope import Scope, selected
from worldatlas.map_build.division.shores import ShoreGeometry, _label_shore_spans
from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.component_builder import build_components
from worldatlas.map_build.test_support import open_test_scope_grids
from worldatlas.map_build.water.test_helpers import rle


class ScopeRows(unittest.TestCase):
    def test_land_references_include_channels_without_raster_water(self):
        # Independent cell-by-cell oracle for the run-based shore search.
        # Some dry centres are outside the parent (-1). ID zero is valid.
        rng = np.random.default_rng(714)
        height, width = 12, 24
        ids = rng.integers(-1, 5, (height, width))
        ids[0] = 0
        ids[1] = 0
        ids[1, 0] = 2
        ids[2] = -1
        ids[3, 4:16] = 1
        ids[4, 8:16] = 0
        ids[-1] = 4
        ids[-2] = 4
        owners = np.where(ids >= 0, rng.integers(11, 14, ids.shape), 0)
        owners[1, 0] = 0
        physical = np.where((ids == -1) & (rng.random(ids.shape) < 0.5), 1, 17)
        geometry = ShoreGeometry(rle(physical))

        def runs(y):
            row = ids[y]
            starts = np.r_[0, np.flatnonzero(np.diff(row)) + 1]
            spans = np.column_stack((starts, np.r_[starts[1:], width], row[starts]))
            return spans[spans[:, 2] >= 0].astype(np.uint32)

        components = SimpleNamespace(row=runs, grid=geometry.grid)
        for selected in (None, {0, 1, 3, 4}, {2}):
            expected = np.zeros_like(ids)
            for y, x in np.ndindex(ids.shape):
                if not owners[y, x] or selected is not None and ids[y, x] not in selected:
                    continue
                for yy, xx in ((y, x - 1), (y, x + 1), (y - 1, x), (y + 1, x)):
                    if not 0 <= yy < height:
                        continue
                    other = ids[yy, xx % width]
                    if physical[yy, xx % width] == 1 or (
                        selected is not None and other >= 0 and other != ids[y, x]
                    ):
                        expected[y, x] = owners[y, x]
            result = geometry.label_by_land_owner(
                rle(owners),
                reference_components=None if selected is None else (components, selected),
            )
            actual = np.zeros_like(ids)
            for y in range(height):
                span = result.row_index.run_slice(y)
                for i in range(span.start, span.stop):
                    cells = actual[y, result.starts[i]:result.ends[i]]
                    self.assertFalse(cells.any())
                    cells[:] = result.owner_entity_ids_by_run[i]
            np.testing.assert_array_equal(actual, expected)

    def test_reference_shore_changes_component_within_a_single_owner(self):
        components = np.array(
            [[1, 3, 0], [3, 6, 7], [6, 9, 2], [10, 13, 7]], dtype=np.uint32
        )

        def labelled():
            return _label_shore_spans(
                np.array([2, 10], dtype=np.uint32),
                np.array([8, 13], dtype=np.uint32),
                np.array([9, 13], dtype=np.uint32),
                np.array([11, 12], dtype=np.uint32),
                np.empty(0, dtype=np.uint32),
                (components, components[:, 2] == 7),
            )

        self.assertEqual(labelled().tolist(), [[3, 6, 11], [10, 13, 12]])
        components[2, 0] = 7
        with self.assertRaisesRegex(ValueError, "outside parent land components"):
            labelled()

    def test_no_components_match_an_empty_selection(self):
        self.assertEqual(selected(np.array([5, 6]), []).tolist(), [False, False])

    def test_polygon_rows_reuse_the_rasterizer_beyond_the_first_batch(self):
        grid = Grid(360, 180, 1)
        offsets = np.arange(grid.height + 1, dtype=np.uint32)
        water = RowRunGrid(
            grid,
            RowRunIndex(0, offsets),
            np.tile(np.array([grid.width, 1], dtype=np.uint32), grid.height),
        )
        blank = RowRunGrid(
            grid,
            RowRunIndex(0, offsets),
            np.tile(np.array([grid.width, 0], dtype=np.uint32), grid.height),
        )
        geometry = dict(
            type="Polygon",
            coordinates=[
                [
                    [0, -30],
                    [2, -30],
                    [2, 90],
                    [0, 90],
                    [0, -30],
                ]
            ],
        )
        rule = dict(
            physical_class="water",
            unit="cell",
            unassigned_only=False,
            features={"scope_area": [{"geometry": geometry}]},
        )
        scope = Scope(rule, grid, water, water, blank, lambda physical_class: None)
        for y in (0, 100):
            with self.subTest(y=y):
                ends, on = scope.eligible_cell_runs_for_row(y)
                self.assertEqual(
                    (ends.tolist(), on.tolist()), ([180, 182, 360], [0, 1, 0])
                )
        self.assertEqual(scope.polygon_coverage_runs_for_row(150)[1].tolist(), [0])
        self.assertEqual(scope.eligible_cell_runs_for_row(150)[1].tolist(), [0])

        # The polygon covers columns 180 and 181, and only 180 belongs to the parent.
        parent = RowRunGrid(
            grid,
            RowRunIndex(0, offsets * 2),
            np.tile(np.array([181, 1, grid.width, 0], dtype=np.uint32), grid.height),
        )
        clipped = Scope(rule, grid, water, parent, blank, lambda _: None)
        ends, on = clipped.eligible_cell_runs_for_row(0)
        self.assertEqual((ends.tolist(), on.tolist()), ([180, 181, 360], [0, 1, 0]))

        rejected = dict(
            rule,
            features={
                "connected_to": [{"geometry": dict(type="Point", coordinates=[0, 0])}]
            },
        )
        scope = Scope(rejected, grid, water, water, blank, lambda physical_class: None)
        with self.assertRaisesRegex(
            ValueError, "requires eligible parent connectivity"
        ):
            scope.eligible_cell_runs_for_row(0)

        no_land = dict(rule, features={}, physical_class="land")
        scope = Scope(no_land, grid, water, water, blank, lambda physical_class: None)
        self.assertEqual(
            list(
                iter_shore_search_masks(
                    scope.iter_eligible_cell_rows(), scope.assignment_column_windows
                )
            ),
            [],
        )

    def test_points_are_checked_against_grid_physical_class_and_parent(self):
        grid = Grid(24, 6, 15)
        data = [
            RowRunGrid(
                grid,
                RowRunIndex(0, np.arange(grid.height + 1, dtype=np.uint32)),
                np.tile(np.array([grid.width, code], dtype=np.uint32), grid.height),
            )
            for code in (0, 1, 17)
        ]
        missing_component = SimpleNamespace(
            component_id_at_cell=lambda column, row_index: None
        )
        for lat, physical, message in (
            (-60, data[2], "outside the grid"),
            (60, data[0], "outside the physical domain"),
            (60, data[1], "incompatible physical class"),
            (60, data[2], "outside the parent"),
        ):
            with self.subTest(message=message):
                rule = dict(
                    physical_class="land",
                    unit="component",
                    unassigned_only=False,
                    features={
                        "scope_component": [
                            {"geometry": dict(type="Point", coordinates=[0, lat])}
                        ]
                    },
                )
                with self.assertRaisesRegex(ValueError, message):
                    Scope(
                        rule,
                        grid,
                        physical,
                        data[1],
                        data[0],
                        lambda physical_class: missing_component,
                    )

    def test_polygon_south_of_retained_grid_has_no_claims(self):
        grid = Grid(24, 6, 15)
        geometry = dict(
            type="Polygon",
            coordinates=[[[10, -30], [20, -30], [20, -10], [10, -10], [10, -30]]],
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name, code in (("physical", 1), ("parent", 1), ("snapshot", 0)):
                rows = ((y, np.array([(0, grid.width, code)])) for y in range(grid.height))
                write_layer(root / name, grid, rows if code else ())
            with open_test_scope_grids(root, grid) as data:
                rule = dict(
                    id="south",
                    physical_class="water",
                    unit="cell",
                    unassigned_only=False,
                    features=dict(scope_area=[dict(geometry=geometry)]),
                )
                scope = Scope(
                    rule,
                    grid,
                    *data,
                    lambda physical_class: self.fail("no components needed"),
                )
                self.assertEqual(assign_area(scope, 101, root / "area")["counts"], {})
                self.assertEqual(
                    divide_area(scope, (), (), root / "divide")["counts"], {}
                )
                context = SimpleNamespace(parent_physical_grid=data[0])
                basin = nearest_basin_water(context, scope, root / "basin")
                self.assertEqual(basin["counts"], {})
                components = Scope(
                    dict(rule, unit="component"),
                    grid,
                    *data,
                    scope.physical_component_grid,
                )
                self.assertEqual(
                    assign_area(components, 101, root / "components")["counts"], {}
                )

    def test_wrapped_basin_uses_the_normal_scope_for_cell_eligibility(self):
        grid = Grid(36, 18, 10)
        physical = np.ones((18, 36), dtype=np.uint32)
        ownership = np.zeros_like(physical)
        for y, x, owner in ((7, 35, 807), (9, 0, 101), (10, 0, 101)):
            physical[y, x] = 17
            ownership[y, x] = owner
        ownership[8, 35] = 807
        # Leave two eligible cells. Each is isolated by land or assigned water.
        for row, column in ((7, 0), (8, 1), (9, 34), (10, 35)):
            ownership[row, column] = 101
        geometry = dict(
            type="MultiPolygon",
            coordinates=[
                [[[170, -10], [180, -10], [180, 10], [170, 10], [170, -10]]],
                [[[-180, -10], [-170, -10], [-170, 10], [-180, 10], [-180, -10]]],
            ],
        )
        rule = dict(
            id="wrapped",
            physical_class="water",
            unit="cell",
            unassigned_only=True,
            features=dict(scope_area=[dict(geometry=geometry)]),
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name, values in (
                ("physical", physical),
                ("parent", np.ones_like(physical)),
                ("snapshot", ownership),
            ):
                write_layer(root / name, grid, patch_rows(values, grid.bounds, grid))
            with open_test_scope_grids(root, grid) as data:
                scope = Scope(rule, grid, *data, lambda physical_class: None)
                batches = list(
                    iter_shore_search_masks(
                        scope.iter_eligible_cell_rows(), scope.assignment_column_windows
                    )
                )
                self.assertEqual(
                    [bounds for bounds, _ in batches[0]],
                    [(35, 36, 8, 10), (0, 1, 8, 10)],
                )
                eligible_cells = {
                    (first_row + row, first_column + column)
                    for windows in batches
                    for (first_column, _, first_row, _), mask in windows
                    for row, column in zip(*np.nonzero(mask))
                }
                self.assertEqual(eligible_cells, {(8, 0), (9, 35)})
                shores = ShoreGeometry(data[0])
                with self.assertRaisesRegex(
                    ValueError, "outside parent land components"
                ):
                    shores.label_by_land_owner(
                        data[2],
                        reference_components=(
                            SimpleNamespace(
                                grid=grid,
                                row=lambda _: np.empty((0, 3), dtype=np.uint32)
                            ),
                            {0},
                        ),
                    )
                references = shores.label_by_land_owner(data[2])
                context = SimpleNamespace(
                    parent_physical_grid=data[0],
                    shore_references_for_water=lambda _: references,
                )
                first = write_nearest_water_cell_claims(
                    scope.grid,
                    scope.iter_eligible_cell_rows(),
                    references,
                    column_windows=scope.assignment_column_windows,
                    directory=root / "raw",
                )
                second = nearest_basin_water(context, scope, root / "basin")
                self.assertEqual(sum(first["counts"].values()), 2)
                self.assertEqual(first["counts"], second["counts"])
                # The water already owned by 807 still counts as part of the basin.
                self.assertEqual(second["physical_water_cells"], 3)
                self.assertEqual(second["participant_shore_edges"], {101: 2, 807: 1})
                first_directory, second_directory = root / "raw", root / "basin"
                for first_file, second_file in (
                    (row_index_path(first_directory), row_index_path(second_directory)),
                    (first_directory / "runs.u32le", second_directory / "runs.u32le"),
                ):
                    self.assertEqual(
                        first_file.read_bytes(),
                        second_file.read_bytes(),
                    )
                no_gaps = Scope(
                    dict(rule, unassigned_only=False),
                    grid,
                    *data,
                    lambda physical_class: None,
                )
                self.assertEqual(sum(no_gaps.eligible_cell_runs_for_row(8)[1]), 2)

                build_eligible_components(*data, "water", True, root / "eligible")
                with ComponentGrid(
                    root / "eligible" / "components", grid
                ) as components:
                    connected_rule = dict(
                        rule,
                        features={
                            **rule["features"],
                            "connected_to": [
                                {"geometry": dict(type="Point", coordinates=[-175, 5])}
                            ],
                        },
                    )
                    connected_scope = Scope(
                        connected_rule,
                        grid,
                        *data,
                        lambda _: self.fail("no physical components needed"),
                        get_eligible_component_grid=lambda *_: components,
                    )
                    result = nearest_basin_water(
                        context, connected_scope, root / "connected"
                    )
                    self.assertEqual(result["counts"], {"101": 1})
                    self.assertEqual(result["physical_water_cells"], 3)
                    with open_grid(result["directory"], grid) as claims:
                        self.assertEqual(claims.crop(8, 0, 1).tolist(), [101])
                        self.assertEqual(claims.crop(9, 35, 36).tolist(), [0])

                blocked_scope = Scope(
                    rule, grid, data[0], data[1], data[1], lambda _: None
                )
                no_shores = SimpleNamespace(
                    parent_physical_grid=data[0],
                    shore_references_for_water=lambda _: self.fail(
                        "no claims to assign"
                    ),
                )
                blocked = nearest_basin_water(
                    no_shores, blocked_scope, root / "blocked"
                )
                self.assertEqual(blocked["counts"], {})

    def test_component_selection_retains_rows_beyond_polygon_extent(self):
        grid = Grid(36, 18, 10)
        physical = np.ones((18, 36), dtype=np.uint32)
        physical[8:11, 18] = 17
        polygon = dict(
            type="Polygon",
            coordinates=[[[0, -10], [10, -10], [10, 10], [0, 10], [0, -10]]],
        )
        rule = dict(
            id="area",
            physical_class="land",
            unit="component",
            unassigned_only=False,
            features=dict(scope_area=[dict(geometry=polygon)]),
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name, values in [
                ("physical", physical),
                ("parent", np.ones_like(physical)),
                ("snapshot", np.zeros_like(physical)),
            ]:
                write_layer(root / name, grid, patch_rows(values, grid.bounds, grid))
            build_components(
                grid,
                root / "physical",
                root / "components",
                included_cell_code=LAND_CELL_CODE,
            )
            with (
                ComponentGrid(root / "components", grid) as components,
                open_test_scope_grids(root, grid) as data,
            ):
                scope = Scope(rule, grid, *data, lambda physical_class: components)
                self.assertEqual(list(scope.geographic_scope_row_range), [8, 9])
                self.assertEqual(list(scope.assignment_row_range), [8, 9, 10])
                result = assign_area(scope, 807, root / "claims")
                self.assertEqual(result["counts"], {"807": 3})

                point = dict(type="Point", coordinates=[5, 5])
                by_point = dict(
                    rule,
                    unit="cell",
                    features={"scope_component": [{"geometry": point}]},
                )
                scope = Scope(by_point, grid, *data, lambda physical_class: components)
                self.assertEqual(
                    scope.geographic_scope_runs_for_row(8)[1].tolist(), [0, 1, 0]
                )
                self.assertEqual(
                    scope.geographic_scope_runs_for_row(1)[1].tolist(), [0]
                )
                # A point selects the whole component for either assignment unit.
                self.assertEqual(
                    scope.polygon_coverage_runs_for_row(8)[1].tolist(), [0]
                )
                expected_rows = [(row, [[18, 19, 1]]) for row in (8, 9, 10)]
                self.assertEqual(
                    [(y, spans.tolist()) for y, spans in scope.iter_eligible_cell_rows()],
                    expected_rows,
                )
                component_scope = Scope(
                    dict(by_point, unit="component"), grid, *data, lambda _: components
                )
                self.assertEqual(
                    [
                        (y, spans.tolist())
                        for y, spans in component_scope.iter_eligible_cell_rows()
                    ],
                    expected_rows,
                )
                # A polygon and a component point contribute to the same area.
                separate_polygon = dict(
                    type="Polygon",
                    coordinates=[[[20, 0], [30, 0], [30, 10], [20, 10], [20, 0]]],
                )
                combined = dict(
                    by_point,
                    features={
                        **by_point["features"],
                        "scope_area": [{"geometry": separate_polygon}],
                    },
                )
                scope = Scope(combined, grid, *data, lambda _: components)
                ends, included = scope.geographic_scope_runs_for_row(8)
                self.assertEqual(
                    (ends.tolist(), included.tolist()),
                    ([18, 19, 20, 21, 36], [0, 1, 0, 1, 0]),
                )
                unrestricted = Scope(
                    dict(rule, features={}),
                    grid,
                    *data,
                    lambda physical_class: components,
                )
                self.assertEqual(
                    unrestricted.selected_component_ids_by_class["land"].tolist(),
                    sorted(components.cell_counts_by_component),
                )
                offshore = dict(
                    rule,
                    features={
                        "reference_component": [
                            {"geometry": dict(type="Point", coordinates=[-45, 45])}
                        ]
                    },
                )
                scope = Scope(offshore, grid, *data, lambda physical_class: components)
                with self.assertRaisesRegex(
                    ValueError, "component reference does not identify parent land"
                ):
                    nearest_land(
                        SimpleNamespace(
                            physical_component_grid=lambda physical_class: components
                        ),
                        scope,
                        root / "offshore",
                    )
                with open_grid(result["directory"], grid) as claims:
                    ends, owners = claims.row(10)
                    self.assertEqual(
                        int(owners[np.searchsorted(ends, 18, side="right")]), 807
                    )
