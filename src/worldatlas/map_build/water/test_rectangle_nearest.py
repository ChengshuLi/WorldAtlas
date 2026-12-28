import unittest
from unittest.mock import patch
import numpy as np
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.water import nearest_shore_rectangles as r
from worldatlas.map_build.water import shore_distance as s

GRID = Grid(360, 180, 1)


class RectangleNearest(unittest.TestCase):
    def test_empty_selection_needs_no_point_calculations(self):
        with patch.object(s, "assign_points_to_nearest_shore") as search_points:
            result = r.assign_water_cells_to_nearest_shore(
                np.zeros((2, 3), dtype=bool), 0, 0, GRID, {}, band=22224,
            )
        search_points.assert_not_called()
        self.assertFalse(result.any())

    def test_single_cells_skip_rectangle_classification(self):
        indexes = s.build_owner_shore_indexes(
            dict(
                latitudes=np.array([0.5]),
                longitudes=np.array([-0.5]),
                owner_entity_ids=np.array([17]),
            ),
            [17],
        )
        water = np.array([[True, False, True]])
        with patch.object(r._ShoreSearch, "classify", side_effect=AssertionError):
            result = r.assign_water_cells_to_nearest_shore(
                water, 180, 89, GRID, indexes, block=1, band=250_000.0
            )
        np.testing.assert_array_equal(result, [[17, 0, 0]])

    def test_rejects_inconsistent_rectangle_inputs(self):
        valid = dict(
            water=np.ones((2, 3), dtype=bool), first_column=0, first_row=0,
            grid=GRID, indexes={},
        )
        for definitions, error in (
            (dict(water=np.ones((2, 3))), "boolean selection grid required"),
            (dict(first_column=359), "water mask extends outside the grid"),
            (dict(first_row=181), "water mask extends outside the grid"),
            (dict(block=0), "tile side length must be positive"),
        ):
            with self.subTest(definitions=definitions):
                with self.assertRaisesRegex(ValueError, error):
                    r.assign_water_cells_to_nearest_shore(**(valid | definitions))

    def test_incomplete_rectangle_search_never_publishes_codes(self):
        owners = [17, 18]
        lat, lon = np.array([0, 0]), np.array([-5, 5])
        indexes = s.build_owner_shore_indexes(
            dict(latitudes=lat, longitudes=lon, owner_entity_ids=np.array([17, 18])),
            owners,
        )
        settings = (
            np.ones((4, 4), dtype=bool), 179, 85, GRID, indexes,
        )
        with patch.object(
            r,
            "count_selected_cells",
            side_effect=lambda _table, rectangles: np.zeros_like(rectangles.first_rows),
        ):
            with self.assertRaisesRegex(RuntimeError, "rectangle classification accounting mismatch"):
                r.assign_water_cells_to_nearest_shore(*settings, block=4)

    def test_block_counts_match_direct_sums_including_partial_edges(self):
        rng = np.random.default_rng(1729)
        for shape, block in (
            ((95, 197), 64),
            ((1, 137), 64),
            ((37, 1), 9),
            ((3, 7), 100),
        ):
            water = rng.random(shape) > 0.4
            if shape == (95, 197):
                water[:64, :64] = True
                water[:64, 64:128] = False
            rectangles = []
            for y in range(0, shape[0], block):
                for x in range(0, shape[1], block):
                    for _ in range(20):
                        a = int(rng.integers(y, min(y + block, shape[0])))
                        b = int(rng.integers(a + 1, min(y + block, shape[0]) + 1))
                        c = int(rng.integers(x, min(x + block, shape[1])))
                        d = int(rng.integers(c + 1, min(x + block, shape[1]) + 1))
                        rectangles.append((a, b, c, d))
            bounds = r._RectangleBatch(*np.array(rectangles).T)
            expected = [water[a:b, c:d].sum() for a, b, c, d in rectangles]
            np.testing.assert_array_equal(
                r.count_selected_cells(water, bounds), expected
            )

    def test_coastal_band_filters_distant_cells(self):
        owners = [17, 18]
        (lat, lon) = (np.array([0.5, 0.5]), np.array([-0.5, 5.5]))
        indexes = s.build_owner_shore_indexes(
            {
                "latitudes": lat,
                "longitudes": lon,
                "owner_entity_ids": np.array([17, 18], dtype="u1"),
            },
            owners,
        )

        def point(lat, lon):
            return s.assign_points_to_nearest_shore(
                lat, lon, indexes, band=100000.0
            )

        water = np.ones((7, 40), dtype=bool)
        actual = r.assign_water_cells_to_nearest_shore(
            water, 160, 86, GRID, indexes, band=100000.0
        )
        (yy, xx) = np.indices(water.shape)
        expected = point(
            (90 - (86 + yy + 0.5)).ravel(), (-180 + (160 + xx + 0.5)).ravel()
        ).reshape(water.shape)
        np.testing.assert_array_equal(actual, expected)
        self.assertTrue(np.any(actual == 0))
        self.assertTrue(np.any(actual != 0))

    def test_global_masks_and_seams_against_complete_point_classifier(self):
        rng = np.random.default_rng(29485)
        owners = [18, 17, 19]
        lat = rng.uniform(-85, 85, 120)
        lon = rng.uniform(-180, 180, 120)
        categories = np.tile([17, 18, 19], 40).astype("u1")
        indexes = s.build_owner_shore_indexes(
            {"latitudes": lat, "longitudes": lon, "owner_entity_ids": categories},
            owners,
        )
        point = lambda lat, lon: s.assign_points_to_nearest_shore(
            lat, lon, indexes
        )
        for x0, y0, nr, nc in (
            (0, 0, 5, 30),
            (350, 20, 11, 10),
            (0, 150, 13, 10),
            (160, 80, 9, 30),
        ):
            water = rng.random((nr, nc)) > 0.2
            actual = r.assign_water_cells_to_nearest_shore(
                water, x0, y0, GRID, indexes, block=8
            )
            (yy, xx) = np.nonzero(water)
            expected = point(90 - (y0 + yy + 0.5), -180 + (x0 + xx + 0.5))
            np.testing.assert_array_equal(actual[water], expected)
            self.assertTrue(np.all(actual[~water] == 0))

    def test_coastal_band_accepts_one_participant(self):
        data = {
            "latitudes": np.array([0.5]),
            "longitudes": np.array([0.5]),
            "owner_entity_ids": np.array([17], dtype="u1"),
        }
        indexes = s.build_owner_shore_indexes(data, [17])
        water = np.ones((5, 8), dtype=bool)
        actual = r.assign_water_cells_to_nearest_shore(
            water, 177, 87, GRID, indexes, band=100000.0
        )
        yy, xx = np.indices(water.shape)
        expected = s.assign_points_to_nearest_shore(
            (90 - (87 + yy + 0.5)).ravel(),
            (-180 + (177 + xx + 0.5)).ravel(),
            indexes, band=100000.0,
        ).reshape(water.shape)
        np.testing.assert_array_equal(actual, expected)

    def test_exact_tie_uses_lowest_entity_id(self):
        owners = [18, 17]
        (lat, lon) = (np.array([0.5, 0.5]), np.array([-0.5, 1.5]))
        indexes = s.build_owner_shore_indexes(
            {
                "latitudes": lat,
                "longitudes": lon,
                "owner_entity_ids": np.array([17, 18], dtype="u1"),
            },
            owners,
        )
        actual = r.assign_water_cells_to_nearest_shore(
            np.ones((3, 12), dtype=bool), 175, 88, GRID, indexes
        )
        # Column 5 is equidistant from both shores on every row.
        np.testing.assert_array_equal(actual, np.tile([17] * 6 + [18] * 6, (3, 1)))


if __name__ == "__main__":
    unittest.main()
