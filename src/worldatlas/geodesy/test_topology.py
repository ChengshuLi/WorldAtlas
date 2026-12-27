"""Check source identity and planar incidence independently of longitude storage."""

import unittest

import numpy as np
from shapely.geometry import LineString

from worldatlas.geodesy.topology import topology_paths


class TopologyTests(unittest.TestCase):
    def test_topology_preserves_the_source_vertices_in_both_directions(self):
        for xs in ([.1, 179., -179., -.1], [179., -120., -110.4, -115.2], [179., -120., -10.1],
                   [-179., 120., 10.1], [179., -100.10000000000002, -100.1]):
            original = np.column_stack((xs, np.arange(len(xs))))
            for path in (original, original[::-1]):
                plane = topology_paths([path])
                line = plane.source_line(LineString(plane.paths[0]))
                np.testing.assert_array_equal(line.coords, path)
            np.testing.assert_array_equal(original[:, 0], xs)

    def test_geos_agrees_with_continuous_paths_in_either_direction(self):
        # Generate in a known plane first. Binary fractions let us change the
        # input longitude grid without moving a vertex.
        rng = np.random.default_rng(55)
        for _ in range(64):
            x = rng.integers(760, 2060, size=10) / 8
            x[:3] = .125, 175, 195
            y = rng.integers(-80, 80, size=len(x))
            expected = LineString(np.column_stack((x, y))).is_simple
            source = np.column_stack((np.where(x > 180, x - 360, x), y))
            for path in (source, source[::-1]):
                plane = topology_paths([path])
                self.assertEqual(LineString(plane.paths[0]).is_simple, expected)

    def test_touch_and_one_digit_gap_remain_distinct_across_a_wide_path(self):
        x = -.1
        for end in (x, np.nextafter(x, 0.), np.nextafter(x, -1.)):
            # The vertical side at x runs from latitude 0 to 2.
            values = np.array([[.1, 0], [180., 0], [x, 0], [x, 2],
                               [180., 2], [180., 1], [end, 1]])
            for points in (values, values[::-1]):
                line = LineString(topology_paths([points]).paths[0])
                self.assertEqual(line.is_simple, end < x)
