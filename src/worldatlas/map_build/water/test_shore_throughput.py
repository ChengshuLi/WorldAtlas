"""Independent dense/brute-force checks for sparse shore execution."""
import unittest
import numpy as np
from pyproj import Geod
from worldatlas.geodesy.wgs84 import earth_centered_points, geodesic_distances
from worldatlas.map_build.water import shore_distance as shore


class SparseShoreTests(unittest.TestCase):
    def competing_shores(self, count):
        """Place northern cells 10 m farther along the surface than the eastern cell."""
        geod = Geod(ellps="WGS84")
        east, _, _ = geod.fwd(0, 0, 90, 1_000_000)
        _, north, _ = geod.fwd(0, 0, 0, 1_000_010)
        return np.r_[np.full(count, north), 0.0], np.r_[np.zeros(count), east]

    def test_batch_minima_match_complete_wgs84_distances(self):
        rng = np.random.default_rng(98831)
        lat = rng.uniform(-89.9, 89.9, 300)
        lon = rng.uniform(-180, 180, 300)
        data = {
            "latitudes": lat,
            "longitudes": lon,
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
            earth_centered_points(qlat, qlon), qlon, qlat, data, tree
        )
        np.testing.assert_array_equal(actual, expected)

    def test_wide_equal_chord_prefix_does_not_cap_candidates(self):
        lat, lon = self.competing_shores(5000)
        data = {
            "latitudes": lat,
            "longitudes": lon,
            "owner_entity_ids": np.full(len(lat), 17, dtype=np.uint8),
        }
        (_, tree) = shore.build_owner_shore_indexes(data, [17])[17]
        # The northern shores have shorter chords but are 10 m farther
        # along the surface. The eastern shore must survive the fallback.
        query = earth_centered_points([0.0], [0.0])
        self.assertEqual(tree.query(query, k=5001)[1][0, -1], 5000)
        expected = geodesic_distances([0.0], [0.0], [lon[-1]], [0.0])[0]
        actual = shore.measure_nearest_shore_distances(
            query, np.array([0.0]), np.array([0.0]), data, tree
        )
        self.assertEqual(actual[0], expected)

    def test_shorter_chord_is_not_assumed_wgs84_winner(self):
        owners = [17, 18]
        lat, lon = self.competing_shores(1)
        centers = {
            "latitudes": lat,
            "longitudes": lon,
            "owner_entity_ids": np.array([17, 18], dtype=np.uint8),
        }
        indexes = shore.build_owner_shore_indexes(centers, owners)
        codes = shore.assign_points_to_nearest_shore(
            np.array([0.0]),
            np.array([0.0]),
            indexes,
        )
        self.assertEqual(codes.tolist(), [18])

    def test_unlimited_search_uses_finite_bounds_and_skips_distant_shores(self):
        owners = [17, 18, 19]
        lat, lon = np.array([1.0, 2.0, 3.0]), np.array([1.0, 2.0, 170.0])
        centers = dict(
            latitudes=lat, longitudes=lon, owner_entity_ids=np.array([17, 18, 19])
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
            q, q, earth_centered_points(q, q), owners, indexes
        )
        self.assertEqual(len(checked), 2)
        chord = np.linalg.norm(
            earth_centered_points(lat, lon)[0] - earth_centered_points(q, q)[0]
        )
        self.assertTrue(all(chord < limit < 400000 for limit in checked))
        self.assertTrue(np.all(lower[:, 2] > upper))
        self.assertTrue(np.all(np.isfinite(upper)))
        self.assertTrue(np.all(best == 0))


if __name__ == "__main__":
    unittest.main()
