import unittest
import numpy as np
from pyproj import Geod
from worldatlas.map_build.water.test_helpers import production_shore_centers
from worldatlas.map_build.water import shore_distance as s


class CenterSearch(unittest.TestCase):
    def test_random_against_brute_wgs84(self):
        rng = np.random.default_rng(2026)
        p = np.ones((180, 360), dtype=np.uint32)
        l = np.zeros_like(p)
        choices = rng.choice(180 * 360, 60, replace=False)
        for j, k in enumerate(choices):
            p[k // 360, k % 360] = 17
            l[k // 360, k % 360] = 17 + j % 3
        owners = [17, 18, 19]
        v = production_shore_centers(p, l)
        idx = s.build_owner_shore_indexes(v, owners)
        query = rng.choice(np.flatnonzero(p.ravel() == 1), 100, replace=False)
        lat = 90 - (query // 360 + 0.5)
        lon = -180 + (query % 360 + 0.5)
        actual = s.assign_points_to_nearest_shore(lat, lon, idx)
        g = Geod(ellps="WGS84")
        expected = []
        for y, x in zip(lat, lon):
            (_, _, ds) = g.inv(
                np.full(len(v["latitudes"]), x), np.full(len(v["latitudes"]), y), v["longitudes"], v["latitudes"]
            )
            mind = [np.min(ds[v["owner_entity_ids"] == c]) for c in (17, 18, 19)]
            expected.append(owners[int(np.argmin(mind))])
        self.assertEqual(actual.tolist(), expected)

    def test_coast_centers_only_and_wrap(self):
        p = np.ones((180, 360), dtype=np.uint32)
        l = np.zeros_like(p)
        p[88:91, 358:] = 17
        l[88:91, 358:] = 17
        p[88:91, :2] = 17
        l[88:91, :2] = 17
        v = production_shore_centers(p, l)
        got = set(zip(v["latitudes"], v["longitudes"]))
        self.assertNotIn((0.5, -179.5), got)
        self.assertNotIn((0.5, 179.5), got)
        self.assertIn((1.5, 179.5), got)
        self.assertIn((-0.5, -179.5), got)

    def test_exact_equality_uses_lowest_entity_id(self):
        p = np.ones((180, 360), dtype=np.uint32)
        l = np.zeros_like(p)
        p[89, 4] = p[89, 6] = 17
        l[89, 4] = 17
        l[89, 6] = 18
        owners = [18, 17]
        v = production_shore_centers(p, l)
        idx = s.build_owner_shore_indexes(v, owners)
        answer = s.assign_points_to_nearest_shore(
            np.array([0.5]), np.array([-174.5]), idx
        )
        self.assertEqual(answer.tolist(), [17])
    def test_ignores_bad_land_codes_on_physical_water_cells(self):
        p = np.ones((4, 8), dtype=np.uint32)
        l = np.zeros_like(p)
        p[2, 2] = 17
        l[2, 2] = 17
        l[2, 3] = 255
        v = production_shore_centers(p, l)
        self.assertEqual(list(zip(v["latitudes"], v["longitudes"])), [(-22.5, -67.5)])

    def test_diagonal_contact_not_coastal(self):
        p = np.full((180, 360), 17, dtype=np.uint32)
        l = np.full_like(p, 17)
        p[88, 4] = 1
        l[88, 4] = 0
        v = production_shore_centers(p, l)
        got = set(zip(v["latitudes"], v["longitudes"]))
        self.assertNotIn((0.5, -174.5), got)
        self.assertIn((0.5, -175.5), got)
        self.assertIn((1.5, -174.5), got)


if __name__ == "__main__":
    unittest.main()
