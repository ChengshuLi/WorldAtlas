import unittest
import numpy as np
from scipy.spatial import cKDTree
from worldatlas.geodesy.wgs84 import earth_centered_points
from worldatlas.geodesy.wgs84 import geodesic_distances
from worldatlas.map_build.water import shore_distance as s


def run(lat, lon, qlat, qlon):
    d = {"latitudes": np.asarray(lat, dtype=float), "longitudes": np.asarray(lon, dtype=float)}
    t = cKDTree(earth_centered_points(d["latitudes"], d["longitudes"]))
    p = earth_centered_points([qlat], [qlon])[0]

    class Track:
        n = t.n
        data = t.data

        def __init__(self):
            self.max_k = 0

        def query(self, *args, **kwargs):
            self.max_k = max(self.max_k, kwargs["k"])
            return t.query(*args, **kwargs)

    t2 = Track()
    got = s.measure_nearest_shore_distances(
        p[None], np.array([qlon]), np.array([qlat]), d, t2
    )[0]
    expect = float(
        np.min(
            geodesic_distances(
                np.full(len(lat), qlon), np.full(len(lat), qlat), d["longitudes"], d["latitudes"]
            )
        )
    )
    return (got, expect, t2.max_k)


class Tests(unittest.TestCase):
    def test_more_than_one_block_of_identical_shores(self):
        (got, expected, k) = run([20] * 10001, [30] * 10001, 20, 30)
        self.assertEqual(got, expected)
        self.assertLessEqual(k, 4097)

    def test_more_than_old_limit_is_complete_and_ties_choose_lowest_entity_id(self):
        n = 100005
        data = {"latitudes": np.zeros(n), "longitudes": np.zeros(n)}
        points = earth_centered_points(data["latitudes"], data["longitudes"])
        tree = cKDTree(points)
        data["sample_index"] = (np.array([0]), cKDTree(points[:1]))
        indexes = {18: (data, tree), 17: (data, tree)}
        codes = s.assign_points_to_nearest_shore(
            np.array([0.0]),
            np.array([0.0]),
            indexes,
        )
        self.assertEqual(codes.tolist(), [17])

    def test_tied_chord_order_can_change_between_prefix_queries(self):
        # Pick an eastward shore with the same chord as the northern
        # shore but a shorter surface distance. The fake index supplies
        # the common chord to isolate the reordering between lookups.
        lat = np.full(33, 9.043034850855566)
        lon = np.zeros(33)
        lat[16] = 0.0
        lon[16] = 8.983119323728861
        data = {"latitudes": lat, "longitudes": lon}
        points = earth_centered_points(lat, lon)
        point = earth_centered_points([0.0], [0.0])[0]
        chord = np.linalg.norm(points[0] - point)
        self.assertAlmostEqual(chord, np.linalg.norm(points[16] - point), delta=0.001)

        class TiedTree:
            n = 33

            def query(self, point, k, workers):
                order = (
                    list(range(33))
                    if k < 33
                    else [16] + list(range(16)) + list(range(17, 33))
                )
                return (np.full(k, chord), np.asarray(order[:k]))

        got = s.measure_nearest_shore_distances(
            point[None], np.array([0.0]), np.array([0.0]), data, TiedTree()
        )[0]
        expected = float(geodesic_distances([0.0], [0.0], [lon[16]], [0.0])[0])
        self.assertAlmostEqual(got, expected, places=6)

    def test_antipodal_near_ties_and_poles(self):
        rng = np.random.default_rng(77)
        for qlat, qlon in [
            (0, 179.999999),
            (89.999999, -179.9),
            (-89.999999, 20),
            (0, 0),
        ]:
            lat = qlat + rng.normal(0, 1e-08, 9000)
            lon = qlon + rng.normal(0, 1e-08, 9000)
            lat = np.clip(lat, -90, 90)
            lon = (lon + 180) % 360 - 180
            lat[-1] = -qlat
            lon[-1] = (qlon + 360) % 360 - 180
            (got, expected, k) = run(lat, lon, qlat, qlon)
            self.assertAlmostEqual(got, expected, places=6)

    def test_mixed_global_population(self):
        rng = np.random.default_rng(89)
        lat = np.r_[np.full(9000, 4.0), rng.uniform(-90, 90, 6000)]
        lon = np.r_[np.full(9000, 8.0), rng.uniform(-180, 180, 6000)]
        (got, expected, k) = run(lat, lon, 4, 8)
        self.assertEqual(got, expected)


if __name__ == "__main__":
    unittest.main()
