from worldatlas.geodesy.wgs84 import unit_sphere
from worldatlas.map_build.water.shore_distance import build_owner_shore_indexes
import unittest

import numpy as np
from pyproj import Geod

from worldatlas.map_build.water import shore_distance

REFERENCE_GEOD = Geod(ellps="WGS84")


class CoastalDistanceBoundTests(unittest.TestCase):
    def test_band_search_keeps_a_proven_finite_bound_for_distant_shores(self):
        owners = [70000, 300]
        shore_lat = np.array([0.0, 0.2, 70.0, 72.0])
        shore_lon = np.array([0.0, 0.2, 40.0, 42.0])
        categories = np.array([70000, 70000, 300, 300])
        centers = dict(
            latitudes=shore_lat,
            longitudes=shore_lon,
            owner_entity_ids=categories,
            unit_sphere_points=unit_sphere(shore_lat, shore_lon),
        )
        indexes = build_owner_shore_indexes(centers, owners)
        lat, lon = np.array([0.0, 0.1, 89.0]), np.array([0.0, 0.1, 120.0])
        lower, _, upper = shore_distance.bound_nearest_shore_distances(
            lat, lon, unit_sphere(lat, lon), owners, indexes, upper_limit=22224
        )
        for i in range(len(lat)):
            for col, code in enumerate(owners):
                take = categories == code
                exact = REFERENCE_GEOD.inv(
                    np.full(int(take.sum()), lon[i]),
                    np.full(int(take.sum()), lat[i]),
                    shore_lon[take],
                    shore_lat[take],
                )[2]
                self.assertLessEqual(lower[i, col], float(np.min(exact)))
        self.assertTrue(np.isfinite(lower).all())
        self.assertTrue(np.all(lower[2] > 22224))
        self.assertTrue(np.isinf(upper[2]))
