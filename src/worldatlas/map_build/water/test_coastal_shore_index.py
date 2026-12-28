from collections import Counter
import unittest

import numpy as np

from worldatlas.map_build.core.rle import RowRunGrid, RowRunIndex, nonzero_row_spans
from worldatlas.map_build.division.shores import ShoreGeometry
from worldatlas.map_build.water.basins import count_basin_water_cells_and_shore_edges
from worldatlas.map_build.water.shore_index import PhysicalShoreRuns
from worldatlas.map_build.water.test_helpers import dense_shore_centers, rle


class ShoreIndexTest(unittest.TestCase):
    def test_shore_centers_match_dense_reference_in_row_order(self):
        rng = np.random.default_rng(200411)
        for _ in range(50):
            width = int(rng.integers(8, 80))
            height = width // 2
            physical = np.where(
                rng.random((height, width)) < rng.uniform(0.01, 0.99), 1, 17
            )
            land = np.where(physical == 17, rng.integers(17, 23, (height, width)), 0)
            p, l = rle(physical), rle(land)
            index = ShoreGeometry(p).label_by_land_owner(l)
            expected = dense_shore_centers(physical, land)
            actual = index.shore_cell_centers()
            for key in expected:
                np.testing.assert_array_equal(actual[key], expected[key])

    def test_seam_poles_and_invalid_inputs(self):
        physical = np.ones((4, 8), dtype=np.uint32)
        physical[0, 0] = physical[3, 7] = 17
        land = np.where(physical == 17, 22, 0)
        index = ShoreGeometry(rle(physical)).label_by_land_owner(rle(land))
        centers = index.shore_cell_centers()
        np.testing.assert_array_equal(centers["latitudes"], [67.5, -67.5])
        np.testing.assert_array_equal(centers["longitudes"], [-157.5, 157.5])
        np.testing.assert_array_equal(centers["owner_entity_ids"], [22, 22])
        physical[3, 7] = 273
        with self.assertRaisesRegex(ValueError, "invalid physical row"):
            ShoreGeometry(rle(physical))

    def test_invalid_streams_and_crops_never_produce_shore_coordinates(self):
        grid = rle(np.ones((4, 8), dtype=np.uint32))
        with self.assertRaisesRegex(ValueError, "invalid crop"):
            grid.crop(4, 0, 8)
        with self.assertRaisesRegex(ValueError, "rows_per_batch must be positive"):
            ShoreGeometry(grid, rows_per_batch=0)
        incomplete_grid = RowRunGrid(
            grid.grid, RowRunIndex(0, grid.row_index.offsets[:-1]), grid.runs
        )
        with self.assertRaisesRegex(ValueError, "needs all map rows"):
            PhysicalShoreRuns(incomplete_grid)
        invalid_runs = RowRunGrid(grid.grid, grid.row_index, grid.runs - 1)
        with self.assertRaisesRegex(ValueError, "invalid row-run row"):
            PhysicalShoreRuns(invalid_runs)

    def test_basin_counts_match_individual_edges_for_fragmented_water(self):
        rng = np.random.default_rng(28)
        for width in (4, 16, 64):
            height = width // 2
            land = rng.integers(0, 4, size=(height, width))
            physical = np.where(land, 17, 1)
            shores = ShoreGeometry(rle(physical)).label_by_land_owner(
                rle(land), excluded_owner_entity_ids={2}
            )
            basin = (land == 0) & (rng.random(land.shape) < 0.8)
            rows = rle(basin)
            expected = Counter()
            for y, x in zip(*np.nonzero(basin), strict=True):
                for row, col in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
                    if 0 <= row < height:
                        owner = land[row, col % width]
                        if owner not in (0, 2):
                            expected[int(owner)] += 1
            counts = count_basin_water_cells_and_shore_edges(
                ((y, nonzero_row_spans(*rows.row(y))) for y in range(height)), shores
            )
            self.assertEqual(counts["water_cell_count"], int(basin.sum()))
            self.assertEqual(counts["shore_edge_counts_by_entity_id"], dict(expected))

    def test_basin_shore_counts_cross_the_longitude_seam_and_stop_at_the_poles(self):
        physical = np.ones((4, 8), dtype=np.uint32)
        physical[0, 7] = physical[1, 0] = 17
        physical[3, 0] = 17
        owners = np.zeros_like(physical)
        owners[0, 7], owners[1, 0], owners[3, 0] = 101, 202, 303
        # Row zero has one water cell, at column zero.
        basin_water_rows = [(0, np.array([[0, 1, 1]], dtype=np.uint32))]
        shores = ShoreGeometry(rle(physical)).label_by_land_owner(rle(owners))
        self.assertEqual(
            count_basin_water_cells_and_shore_edges(basin_water_rows, shores),
            {
                "water_cell_count": 1,
                "shore_edge_counts_by_entity_id": {101: 1, 202: 1},
            },
        )


if __name__ == "__main__":
    unittest.main()
