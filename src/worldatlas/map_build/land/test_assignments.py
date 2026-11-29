"""Compare the reusable distance engine with complete independent cell searches."""

from collections import defaultdict
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
from pyproj import Geod

from worldatlas.map_build.core.rle import open_grid, write_row_index
from worldatlas.map_build.execution.control import cancellation_context
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import patch_rows, write_layer
from worldatlas.map_build.core.physical_codes import LAND_CELL_CODE
from worldatlas.map_build.land.assignments import assign_components
from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.component_builder import build_components
from worldatlas.map_build.land.reference_index import build_reference_index
from worldatlas.map_build.land.search_engine import (
    iter_component_run_blocks,
    component_shore_distance_upper_bounds,
    resolve_owners_by_exact_shore_distance,
    iter_component_query_runs,
    first_component_cells,
)


def reference_rows(path, grid):
    with open_grid(path, grid) as data:
        for y in range(grid.height):
            ends, owners = data.row(y)
            starts = np.r_[0, ends[:-1]]
            active = owners != 0
            if active.any():
                yield y, np.column_stack((starts[active], ends[active], owners[active]))


def open_component_run_fixture(directory, grid, first_row, offsets, runs):
    np.asarray(runs, dtype="<u4").tofile(directory / "runs.u32le")
    write_row_index(directory, grid.height, first_row, offsets)
    return ComponentGrid(directory, grid)


class AssignmentTests(unittest.TestCase):
    def fixture(self, extra):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        grid = Grid(36, 18, 10.0)
        seed_cells = [(8, 2, 301, 81), (8, 17, 999, 42), (8, 32, 5555, 707)]
        physical = np.ones((18, 36), dtype=np.uint32)
        seeds = np.zeros_like(physical)
        for y, x, code, _ in seed_cells:
            physical[y, x], seeds[y, x] = 17, code
        for y, x in extra:
            physical[y, x] = 17
        for name, values in [("physical", physical), ("seeds", seeds)]:
            write_layer(root / name, grid, patch_rows(values, grid.bounds, grid))
        build_components(
            grid,
            root / "physical",
            root / "components",
            included_cell_code=LAND_CELL_CODE,
        )
        bindings = [
            dict(entity_id=entity, code=code, physical_class="land")
            for _, _, code, entity in seed_cells
        ]
        return root, grid, seed_cells, bindings

    def test_complete_component_distances_match_brute_force(self):
        root, grid, seed_cells, bindings = self.fixture(
            [(10, 1), (10, 2), (7, 16), (13, 29), (13, 30), (8, 35)]
        )
        index = build_reference_index(
            reference_rows(root / "seeds", grid), root / "index", tile_side_cells=8
        )
        with ComponentGrid(root / "components", grid) as components:
            mainland = {
                components.component_id_at_point(
                    float(grid.longitude(x)), float(grid.latitude(y))
                )
                for y, x, _, _ in seed_cells
            }
            island_ids = set(components.cell_counts_by_component) - mainland
            component_ids, owners = assign_components(
                components,
                index,
                component_ids_to_assign=island_ids,
            )
            observed = dict(zip(component_ids.tolist(), owners.tolist(), strict=True))
            cells = defaultdict(list)
            for y in range(grid.height):
                for a, b, ident in components.row(y):
                    cells[int(ident)] += [(y, x) for x in range(int(a), int(b))]
        geod = Geod(ellps="WGS84")
        expected = {}
        for ident, points in cells.items():
            if ident in mainland:
                continue
            distances = {
                code: min(
                    geod.inv(
                        float(grid.longitude(x)),
                        float(grid.latitude(y)),
                        float(grid.longitude(xx)),
                        float(grid.latitude(yy)),
                    )[2]
                    for y, x in points
                )
                for yy, xx, code, _ in seed_cells
            }
            winner = min(distances, key=lambda code: (distances[code], code))
            expected[ident] = winner
        self.assertEqual(observed, expected)

    def test_exact_distance_can_replace_the_candidate_from_the_sphere(self):
        grid = Grid(3600, 1800, 0.1)
        island_row, island_column = 900, 1800
        # The eastern sample is closest on the sphere. The northern sample
        # wins on WGS84 because a degree north is shorter near the equator.
        reference_rows = (
            (885, np.array([[1801, 1802, 101]], dtype=np.uint32)),
            (900, np.array([[1815, 1816, 205]], dtype=np.uint32)),
        )
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            shore_index = build_reference_index(reference_rows, directory / "shore")
            with (
                open_component_run_fixture(
                    directory,
                    grid,
                    island_row,
                    [0, 1],
                    [[island_column, island_column + 1, 8]],
                ) as components,
                patch(
                    "worldatlas.map_build.land.assignments.engine.component_shore_distance_upper_bounds",
                    wraps=component_shore_distance_upper_bounds,
                ) as measure_bounds,
            ):
                component_ids, owners = assign_components(
                    components, shore_index, component_ids_to_assign={8}
                )

        self.assertEqual(measure_bounds.call_args.args[-1].tolist(), [205])
        self.assertEqual(component_ids.tolist(), [8])
        self.assertEqual(owners.tolist(), [101])

    def test_island_with_certified_owner_skips_exact_search(self):
        root, grid, seeds, _ = self.fixture([(10, 2)])
        reference_code = seeds[0][2]
        index = build_reference_index(
            (
                (y, records[records[:, 2] == reference_code])
                for y, records in reference_rows(root / "seeds", grid)
                if reference_code in records[:, 2]
            ),
            root / "index",
            tile_side_cells=8,
        )
        with ComponentGrid(root / "components", grid) as components:
            island = components.component_id_at_point(
                float(grid.longitude(2)), float(grid.latitude(10))
            )
            with patch(
                'worldatlas.map_build.land.assignments.engine.resolve_owners_by_exact_shore_distance',
                side_effect=AssertionError('one owner is already certified'),
            ):
                component_ids, owners = assign_components(
                    components, index, component_ids_to_assign={island}
                )
        self.assertEqual(component_ids.tolist(), [island])
        self.assertEqual(owners.tolist(), [seeds[0][2]])

    def test_exact_search_carries_the_best_match_to_the_next_run(self):
        runs = [[0, 1, 0], [1, 2, 1], [2, 3, 2], [3, 4, 3], [4, 5, 0]]
        with (
            tempfile.TemporaryDirectory() as temp,
            open_component_run_fixture(
                Path(temp), Grid(6, 1, 60), 0, [0, 5], runs
            ) as components,
        ):
            best_matches_by_column = {
                0: (10.0 - 1e-6, 999),
                1: (10.0, 301),
                3: (7.0, 301),
                4: (10.0 - 1e-6, 999),
            }
            tested_matches = []

            def search(row, start, end, best_match):
                tested_matches.append((start, best_match))
                return best_matches_by_column[start]

            index = SimpleNamespace(best_shore_match_for_run=search)
            owners = resolve_owners_by_exact_shore_distance(
                components,
                np.array([0, 1, 2, 3], dtype=np.uint32),
                index,
                np.array([301, 999, 999, 301], dtype=np.uint32),
                np.array([True, True, False, True]),
                np.array([10.0, 10.0, 2.0, 7.0]),
            )
            self.assertEqual(owners.tolist(), [999, 301, 999, 301])
            self.assertEqual(
                tested_matches,
                [
                    (0, (10.0, 301)),
                    (1, (10.0, 999)),
                    (3, (7.0, 301)),
                    (4, (10.0 - 1e-6, 999)),
                ],
            )


class ComponentRunTests(unittest.TestCase):
    def test_queries_preserve_columns_above_the_signed_limit(self):
        limit = 2**31
        width = 2**32 - 1
        runs = np.array(
            [[limit - 3, limit + 2049, 0], [width - 2, width, 1]], dtype="<u4"
        )
        component_ids = np.array([0, 1], dtype="<u4")
        with (
            tempfile.TemporaryDirectory() as temp,
            open_component_run_fixture(
                Path(temp), Grid(width, 8, 360 / width), 7, [0, 2], runs
            ) as components,
        ):
            first_rows, first_columns = first_component_cells(components, component_ids)
            [(rows, starts, ends, positions)] = iter_component_query_runs(
                components, component_ids
            )
        self.assertEqual(rows.tolist(), [7, 7, 7, 7])
        self.assertEqual(
            starts.tolist(), [limit - 3, limit + 1021, limit + 2045, width - 2]
        )
        self.assertEqual(
            ends.tolist(), [limit + 1021, limit + 2045, limit + 2049, width]
        )
        self.assertEqual(positions.tolist(), [0, 0, 0, 1])
        self.assertEqual(first_rows.tolist(), [7, 7])
        self.assertEqual(first_columns.tolist(), [limit - 3, width - 2])

    def test_large_component_is_split_without_gaps_and_unresolved_mask_is_optional(
        self,
    ):
        # A sparse fixture whose first run just exceeds one search batch.
        long_run_end = 65536 * 1024 + 1
        width = long_run_end + 10
        runs = [(0, long_run_end, 0), (long_run_end + 2, width, 1), (2, 6, 2)]
        component_ids = np.array([0, 1, 2], dtype=np.uint32)
        with (
            tempfile.TemporaryDirectory() as temp,
            open_component_run_fixture(
                Path(temp), Grid(width, 6, 360 / width), 3, [0, 2, 2, 3], runs
            ) as components,
        ):
            for mask, expected_counts in (
                (None, [65537, 1, 1]),
                (np.array([True, False, True]), [65537, 0, 1]),
            ):
                with self.subTest(expected_counts=expected_counts):
                    batches = list(
                        iter_component_query_runs(
                            components, component_ids, needs_exact_search=mask
                        )
                    )
                    self.assertEqual(
                        [len(batch[0]) for batch in batches],
                        [65536, 2 + int(mask is None)],
                    )
                    rows, starts, ends, positions = map(np.concatenate, zip(*batches))
                    self.assertEqual(np.bincount(positions).tolist(), expected_counts)
                    for component_position, (start, end, _) in enumerate(runs):
                        if expected_counts[component_position]:
                            match = positions == component_position
                            expected_starts = np.arange(start, end, 1024)
                            self.assertEqual(
                                set(rows[match]), {5 if component_position == 2 else 3}
                            )
                            np.testing.assert_array_equal(
                                starts[match], expected_starts
                            )
                            np.testing.assert_array_equal(
                                ends[match], np.minimum(expected_starts + 1024, end)
                            )

    def test_first_cells_require_valid_runs_and_find_each_requested_id(self):
        grid = Grid(4, 1, 90)
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            with open_component_run_fixture(
                directory, grid, 0, [0, 1], [[0, 5, 0]]
            ) as components:
                with self.assertRaisesRegex(ValueError, "invalid component run"):
                    first_component_cells(components, np.array([0]))
            with open_component_run_fixture(
                directory, grid, 0, [0, 1], [[0, 3, 0]]
            ) as components:
                with self.assertRaisesRegex(
                    ValueError, "incomplete component coverage"
                ):
                    first_component_cells(components, np.array([5]))
                rows, columns = first_component_cells(
                    components, np.empty(0, dtype=np.uint32)
                )
                self.assertEqual((rows.tolist(), columns.tolist()), ([], []))

    def test_batches_share_the_open_mapping_and_check_cancellation(self):
        runs = [[0, 1, 0], [1, 2, 1], [2, 3, 2]]
        with (
            tempfile.TemporaryDirectory() as temp,
            open_component_run_fixture(
                Path(temp), Grid(4, 1, 90), 0, [0, 3], runs
            ) as components,
        ):
            with self.assertRaisesRegex(ValueError, "batch size must be positive"):
                list(iter_component_run_blocks(components, runs_per_batch=0))

            batches = list(iter_component_run_blocks(components, runs_per_batch=2))
            self.assertEqual(
                [(offset, batch.tolist()) for offset, batch in batches],
                [(0, runs[:2]), (2, runs[2:])],
            )
            self.assertTrue(
                all(np.shares_memory(batch, components.runs) for _, batch in batches)
            )

            with cancellation_context() as cancelled:
                iterator = iter_component_run_blocks(components, runs_per_batch=2)
                next(iterator)
                cancelled.set()
                with self.assertRaisesRegex(InterruptedError, "cancelled"):
                    next(iterator)

    def test_upper_bounds_use_run_endpoints_for_each_candidate_owner(self):
        grid = Grid(8192, 3, 360 / 8192)
        # The first batch belongs entirely to a component we did not select.
        unselected_row = [(column, column + 1, 9) for column in range(0, grid.width, 2)]
        selected_rows = [(0, 3, 8), (4, 6, 9), (0, 1, 12), (5, 6, 8)]
        index = SimpleNamespace(
            distances_to_sampled_shores=Mock(
                return_value=np.array([30.0, 12.0, 20.0, 18.0])
            )
        )
        with (
            tempfile.TemporaryDirectory() as temp,
            open_component_run_fixture(
                Path(temp),
                grid,
                0,
                [0, 4096, 4098, 4100],
                unselected_row + selected_rows,
            ) as components,
        ):
            bounds = component_shore_distance_upper_bounds(
                components, np.array([8, 12]), index, np.array([101, 205])
            )
        self.assertEqual(index.distances_to_sampled_shores.call_count, 1)
        rows, columns, owner_ids = index.distances_to_sampled_shores.call_args.args
        np.testing.assert_array_equal(rows, [1, 2, 2, 1])
        np.testing.assert_array_equal(columns, [0, 0, 5, 2])
        np.testing.assert_array_equal(owner_ids, [101, 205, 101, 101])
        np.testing.assert_array_equal(bounds, [18, 12])


if __name__ == "__main__":
    unittest.main()
