from worldatlas.geodesy.wgs84 import unit_sphere

"""Independent dense/brute-force checks for sparse shore execution."""
import unittest
import numpy as np
from worldatlas.geodesy.wgs84 import geodesic_distances
from worldatlas.map_build.water import shore_distance as shore


class SparseShoreTests(unittest.TestCase):
    def test_batch_minima_match_complete_wgs84_distances(self):
        rng = np.random.default_rng(98831)
        lat = rng.uniform(-89.9, 89.9, 300)
        lon = rng.uniform(-180, 180, 300)
        data = {
            "latitudes": lat,
            "longitudes": lon,
            "unit_sphere_points": unit_sphere(lat, lon),
            "owner_entity_ids": np.full(len(lat), 17, dtype=np.uint8),
        }
        (_, tree) = shore.build_owner_shore_indexes(data, [17])[17]
        qlat = np.r_[rng.uniform(-90, 90, 50), 90.0, -90.0, 0.0, 0.0]
        qlon = np.r_[rng.uniform(-180, 180, 50), 180.0, -180.0, 180.0, -180.0]
        expected = np.array(
            [
                geodesic_distances(
                    np.full(len(lat), x), np.full(len(lat), y), lon, lat
                ).min()
                for (y, x) in zip(qlat, qlon)
            ]
        )
        actual = shore.measure_nearest_shore_distances(
            unit_sphere(qlat, qlon), qlon, qlat, data, tree
        )
        np.testing.assert_array_equal(actual, expected)

    def test_wide_equal_chord_prefix_does_not_cap_candidates(self):
        lat = np.r_[np.zeros(5000), 1.003]
        lon = np.r_[np.ones(5000), 0.0]
        data = {
            "latitudes": lat,
            "longitudes": lon,
            "unit_sphere_points": unit_sphere(lat, lon),
            "owner_entity_ids": np.full(len(lat), 17, dtype=np.uint8),
        }
        (_, tree) = shore.build_owner_shore_indexes(data, [17])[17]
        expected = geodesic_distances([0.0], [0.0], [0.0], [1.003])[0]
        actual = shore.measure_nearest_shore_distances(
            unit_sphere([0.0], [0.0]), np.array([0.0]), np.array([0.0]), data, tree
        )
        self.assertEqual(actual[0], expected)

    def test_spherical_nearest_class_is_not_assumed_wgs84_winner(self):
        owners = [17, 18]
        (lat, lon) = (np.array([0.0, 1.003]), np.array([1.0, 0.0]))
        centers = {
            "latitudes": lat,
            "longitudes": lon,
            "unit_sphere_points": unit_sphere(lat, lon),
            "owner_entity_ids": np.array([17, 18], dtype=np.uint8),
        }
        indexes = shore.build_owner_shore_indexes(centers, owners)
        codes = shore.assign_points_to_nearest_shore(
            np.array([0.0]),
            np.array([0.0]),
            indexes,
        )
        self.assertEqual(codes.tolist(), [18])

    def test_real_witnesses_bound_unlimited_searches(self):
        owners = [17, 18, 19]
        lat, lon = np.array([1.0, 2.0, 3.0]), np.array([1.0, 2.0, 3.0])
        centers = dict(
            latitudes=lat, longitudes=lon, unit_sphere_points=unit_sphere(lat, lon), owner_entity_ids=np.array([17, 18, 19])
        )
        indexes = shore.build_owner_shore_indexes(centers, owners)
        checked = []

        class BoundedTree:
            def __init__(self, tree):
                self.tree = tree

            def query(self, *args, **kwargs):
                checked.append(kwargs.get("distance_upper_bound"))
                return self.tree.query(*args, **kwargs)

        for code, (data, tree) in list(indexes.items()):
            indexes[code] = (data, BoundedTree(tree))
        q = np.zeros(20)
        lower, best, upper = shore.bound_nearest_shore_distances(
            q, q, unit_sphere(q, q), owners, indexes
        )
        self.assertEqual(len(checked), 3)
        self.assertTrue(all(0 < limit < 0.1 for limit in checked))
        self.assertTrue(np.all(np.isfinite(upper)))
        self.assertTrue(np.all(best == 0))


if __name__ == "__main__":
    unittest.main()
