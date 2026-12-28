"""Compare the common distance kernels with complete independent WGS84 searches."""

import unittest
import unittest.mock
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from pyproj import Geod

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import write_layer
from worldatlas.map_build.core.rle import RowRunGrid, RowRunIndex, open_grid
from worldatlas.map_build.division.nearest_rules import nearest_land, nearest_water
from worldatlas.map_build.division.nearest_shore_claims import write_nearest_water_cell_claims
from worldatlas.map_build.division.scope import Scope
from worldatlas.map_build.division.shores import OwnedShoreRuns, ShoreGeometry
from worldatlas.map_build.water import shore_distance as nearest
from worldatlas.map_build.water.nearest_shore_rectangles import assign_water_cells_to_nearest_shore
from worldatlas.map_build.water.test_helpers import rle


class StrictNearest(unittest.TestCase):
    def references(self, latitude, longitude, owners):
        centers = dict(
            latitudes=np.asarray(latitude, dtype=float),
            longitudes=np.asarray(longitude, dtype=float),
            owner_entity_ids=np.asarray(owners, dtype=np.uint32),
        )
        order = list(dict.fromkeys(owners))
        return centers, order, nearest.build_owner_shore_indexes(centers, order)

    def test_nearest_land_in_an_empty_parent_has_no_claims(self):
        grid = Grid(8, 2, 45)
        offsets = np.arange(3, dtype=np.uint32)
        water = RowRunGrid(
            grid, RowRunIndex(0, offsets), np.array([8, 1, 8, 1], dtype=np.uint32)
        )
        context = unittest.mock.Mock()
        with TemporaryDirectory() as temp:
            root = Path(temp)
            write_layer(root / "empty", grid, ())
            with open_grid(root / "empty", grid) as empty:
                scope = Scope(
                    dict(
                        physical_class="land",
                        unit="component",
                        unassigned_only=True,
                        features={},
                    ),
                    grid,
                    water,
                    empty,
                    empty,
                    context.physical_component_grid,
                )
                result = nearest_land(context, scope, root / "claims")
        self.assertEqual(result["counts"], {})
        context.get_physical_shore_geometry.assert_not_called()

    def test_island_selection_retains_only_eligible_parts_and_component_zero(self):
        grid = Grid(12, 2, 30)

        def layer(records):
            return RowRunGrid(
                grid,
                RowRunIndex(
                    0, np.array([0, len(records), len(records) + 1], dtype=np.uint32)
                ),
                np.array(records + [(12, 0)], dtype=np.uint32).ravel(),
            )

        physical = layer([(1, 1), (5, 17), (6, 1), (9, 17), (12, 1)])
        membership = layer([(12, 1)])
        previous = layer([(2, 0), (3, 11), (8, 0), (9, 12), (12, 0)])
        land = unittest.mock.Mock()
        runs = np.array([[1, 5, 0], [6, 9, 3]], dtype=np.uint32)
        land.row.side_effect = lambda y: runs if y == 0 else runs[:0]
        land.component_id_at_cell.return_value = 0
        land.row_bounds.return_value = (0, 1)
        point = {"geometry": {"coordinates": [-135, 75]}}
        for features, unassigned, expected in [
            ({}, True, [[1, 2, 0], [3, 5, 0], [6, 8, 3]]),
            ({}, False, runs.tolist()),
            ({"scope_component": [point]}, True, [[1, 2, 0], [3, 5, 0]]),
        ]:
            rule = dict(
                physical_class="land",
                unit="component",
                unassigned_only=unassigned,
                features=features,
            )
            scope = Scope(
                rule, grid, physical, membership, previous, {"land": land}.__getitem__
            )
            self.assertEqual(list(scope.eligible_land_runs), [0])
            self.assertEqual(scope.eligible_land_runs[0].tolist(), expected)
        self.assertEqual(runs.tolist(), [[1, 5, 0], [6, 9, 3]])

    def test_water_rules_skip_shore_lookup_when_all_water_is_assigned(self):
        grid = Grid(8, 2, 45)
        index = RowRunIndex(0, np.arange(3, dtype=np.uint32))
        water = RowRunGrid(grid, index, np.array([8, 1, 8, 1], dtype=np.uint32))
        ownership = RowRunGrid(grid, index, np.array([8, 101, 8, 101], dtype=np.uint32))
        context = unittest.mock.Mock()
        with TemporaryDirectory() as temp:
            for distance_limit in (None, 22_224):
                with self.subTest(distance_limit=distance_limit):
                    scope = Scope(
                        dict(
                            physical_class="water",
                            unit="cell",
                            unassigned_only=True,
                            features={},
                        ),
                        grid,
                        water,
                        water,
                        ownership,
                        context.physical_component_grid,
                    )
                    result = nearest_water(
                        context,
                        scope,
                        Path(temp) / str(distance_limit),
                        distance_limit=distance_limit,
                    )
                    self.assertEqual(result["counts"], {})
        context.shore_references_for_water.assert_not_called()

    def test_random_queries_match_all_reference_distances(self):
        rng = np.random.default_rng(1927)
        centers, pairs, indexes = self.references(
            rng.uniform(-70, 70, 72), rng.uniform(-180, 180, 72), [101, 807, 99] * 24
        )
        lat, lon = rng.uniform(-75, 75, 160), rng.uniform(-180, 180, 160)
        actual = nearest.assign_points_to_nearest_shore(lat, lon, indexes)
        expected = []
        geod = Geod(ellps="WGS84")
        for y, x in zip(lat, lon):
            distance = np.asarray(
                geod.inv(
                    np.full(72, x), np.full(72, y), centers["longitudes"], centers["latitudes"]
                )[2]
            )
            minima = [distance[centers["owner_entity_ids"] == owner].min() for owner in pairs]
            expected.append(min(zip(minima, pairs, strict=True))[1])
        self.assertEqual(actual.tolist(), expected)

    def test_exact_equality_uses_lowest_entity_id(self):
        _, _, indexes = self.references([0, 0], [-1, 1], [807, 101])
        query = np.array([0.0])
        self.assertEqual(nearest.assign_points_to_nearest_shore(query, query, indexes).tolist(), [101])

    def test_a_smaller_distance_wins_even_when_difference_is_tiny(self):
        _, _, indexes = self.references([0, 0], [-1, 1], [807, 101])
        answer = nearest.assign_points_to_nearest_shore(np.array([0.0]), np.array([-1e-11]), indexes)
        self.assertEqual(answer.tolist(), [807])

    def test_coastal_limit_includes_exact_threshold(self):
        _, _, indexes = self.references([0], [1], [101])
        limit = Geod(ellps="WGS84").inv(0, 0, 1, 0)[2]
        query = np.array([0.0])
        self.assertEqual(
            nearest.assign_points_to_nearest_shore(query, query, indexes, band=limit).tolist(), [101]
        )
        self.assertEqual(
            nearest.assign_points_to_nearest_shore(query, query, indexes, band=limit - 1e-6).tolist(), [0]
        )

    def test_coastal_rule_includes_exact_limit_and_breaks_ties_across_the_seam(self):
        # Column zero is one step from both shores. The lower ID is across 180°.
        land = np.zeros((1, 360), dtype=np.uint32)
        land[0, -1], land[0, 1] = 17, 18
        physical = rle(np.where(land, 17, 1))
        grid = physical.grid
        scope = Scope(
            dict(physical_class="water", unit="cell", unassigned_only=False, features={}),
            grid, physical, rle(np.ones_like(land)), rle(land), unittest.mock.Mock(),
        )
        context = unittest.mock.Mock()
        context.shore_references_for_water = ShoreGeometry(physical).label_by_land_owner
        limit = Geod(ellps="WGS84").inv(179.5, 89.5, -179.5, 89.5)[2]
        with TemporaryDirectory() as temp:
            path = Path(temp) / "coastal"
            nearest_water(context, scope, path, distance_limit=limit)
            with open_grid(path, grid) as saved:
                ends, codes = saved.row(0)
                self.assertEqual(ends.tolist(), [1, 2, 3, 358, 359, 360])
                self.assertEqual(codes.tolist(), [17, 0, 18, 0, 17, 0])

    def test_index_builder_requires_a_shore_for_each_requested_owner(self):
        centers, _, _ = self.references([0], [0], [101])
        with self.assertRaisesRegex(ValueError, "no shore"):
            nearest.build_owner_shore_indexes(centers, [807])

    def test_reference_index_rejects_missing_shores(self):
        grid = Grid(8, 4, 45)
        empty = np.empty(0, dtype=np.uint32)
        offsets = RowRunIndex(0, np.array([0], dtype=np.uint32))
        references = OwnedShoreRuns(grid, offsets, empty, empty, empty)
        with self.assertRaisesRegex(ValueError, "no eligible physical shores"):
            references.indexes

    def test_single_owner_preserves_shared_physical_spans(self):
        grid = Grid(24, 12, 15)
        references = OwnedShoreRuns(
            grid,
            RowRunIndex(2, np.array([0, 1], dtype=np.uint32)),
            np.array([0], dtype=np.uint32),
            np.array([2], dtype=np.uint32),
            np.array([807], dtype=np.uint32),
        )
        spans = np.array([[0, 2, 1], [5, 8, 1]], dtype=np.uint32)
        spans.flags.writeable = False
        with TemporaryDirectory() as temp:
            claims = Path(temp) / "claims"
            with unittest.mock.patch.object(references, "shore_cell_centers") as centers:
                write_nearest_water_cell_claims(
                    grid, iter([(3, spans)]), references,
                    column_windows=((0, grid.width),), directory=claims,
                    eligible_shore_owner_entity_ids=(807,),
                )
                centers.assert_not_called()
            with open_grid(claims, grid) as saved:
                ends, codes = saved.row(3)
                self.assertEqual(ends.tolist(), [2, 5, 8, grid.width])
                self.assertEqual(codes.tolist(), [807, 0, 807, 0])

    def test_water_claims_reject_owner_missing_from_complete_shores(self):
        grid = Grid(8, 4, 45)
        references = OwnedShoreRuns(
            grid,
            RowRunIndex(1, np.array([0, 1], dtype=np.uint32)),
            np.array([1], dtype=np.uint32),
            np.array([2], dtype=np.uint32),
            np.array([17], dtype=np.uint32),
        )
        for owners in ((18,), (17, 18)):
            with self.subTest(owners=owners), TemporaryDirectory() as temp:
                claims = Path(temp) / "claims"
                with self.assertRaisesRegex(ValueError, "missing participant shore for entity 18"):
                    write_nearest_water_cell_claims(
                        grid,
                        iter([(1, np.array([[3, 4, 1]], dtype=np.uint32))]),
                        references,
                        column_windows=((0, grid.width),),
                        directory=claims,
                        eligible_shore_owner_entity_ids=owners,
                    )
                self.assertFalse(claims.exists())

    def test_rectangle_acceleration_preserves_point_results(self):
        _, _, indexes = self.references(
            [12, -13, 20], [-30, 60, 170], [101, 807, 99]
        )
        mask = np.ones((10, 15), dtype=bool)
        mask[::2, ::3] = False

        actual = assign_water_cells_to_nearest_shore(
            mask, 170, 80, Grid(360, 180, 1), indexes
        )
        y, x = np.nonzero(mask)
        expected = nearest.assign_points_to_nearest_shore(
            90 - (80 + y + 0.5), -180 + (170 + x + 0.5), indexes
        )
        self.assertEqual(actual[mask].tolist(), expected.tolist())
        self.assertTrue(np.all(actual[~mask] == 0))
