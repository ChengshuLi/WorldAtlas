"""Check source identity and planar incidence independently of longitude storage."""

import unittest
from unittest.mock import patch

import numpy as np
from shapely.geometry import GeometryCollection, LineString, MultiPolygon, Polygon, box

from worldatlas.geodesy import longitude
from worldatlas.geodesy.topology import line_topology, polygon_parts, topology_paths


class TopologyTests(unittest.TestCase):
    def test_polygon_parts_drop_contacts_in_single_and_batched_overlays(self):
        west, east = box(-180, 0, -179, 1), box(179, 0, 180, 1)
        clipped = GeometryCollection(
            [east, LineString([(180, 2), (180, 3)]), Polygon()]
        )
        self.assertEqual(list(polygon_parts(clipped)), [east])
        batch = np.array([clipped, MultiPolygon([west, east])])
        self.assertEqual(list(polygon_parts(batch)), [east, west, east])

    def test_continuity_and_alignment_share_each_crossing_decision(self):
        # Both edges cross the date line. They intersect each other
        # on the continuous grid even though the net shift is zero.
        xy = np.array([[179., 0.], [-179., 2.], [-178., 0.], [178., 2.]])
        with patch.object(longitude, 'edge_longitude_offset', wraps=longitude.edge_longitude_offset) as shift:
            result = line_topology(xy)
        self.assertEqual(shift.call_count, 2)
        self.assertFalse(result.is_simple)
        np.testing.assert_array_equal(result.vertices, xy)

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
                self.assertEqual(line_topology(path).is_simple, expected)

    def test_wide_crossing_with_exact_shift_uses_the_original_polygon_edges(self):
        # This triangle extends beyond 90° from the date line. Its shift
        # is still exact, so GEOS can use the edges without subdividing them.
        ring = np.array([[50., 0.], [175., 2.], [-150., 1.], [50., 0.]])
        for xy in (ring, ring[::-1]):
            plane = topology_paths([xy])
            expected = np.column_stack((xy[:, 0] % 360 - 180, xy[:, 1]))
            np.testing.assert_array_equal(plane.paths[0], expected)
            np.testing.assert_array_equal(plane.source_line(LineString(expected)).coords, xy)

    def test_touch_and_one_digit_gap_remain_distinct_across_a_wide_path(self):
        x = -.1
        for end in (x, np.nextafter(x, 0.), np.nextafter(x, -1.)):
            # The vertical side at x runs from latitude 0 to 2.
            values = np.array([[.1, 0], [180., 0], [x, 0], [x, 2],
                               [180., 2], [180., 1], [end, 1]])
            for points in (values, values[::-1]):
                line = LineString(topology_paths([points]).paths[0])
                self.assertEqual(line.is_simple, end < x)
                self.assertEqual(line_topology(points).is_simple, end < x)

    def test_aligned_polygons_distinguish_a_gap_a_shared_edge_and_an_overlap(self):
        # Shifting the eastern polygon by 180° rounds all three starts to 179.9°.
        x = -0.1
        west = np.array([[179.99, 0], [x, 0], [x, 1], [179.99, 1], [179.99, 0]])
        for start in (np.nextafter(x, -1.), x, np.nextafter(x, 0.)):
            east = np.array([
                [start, 0], [-0.01, 0], [-0.01, 1], [start, 1], [start, 0]
            ])
            with self.subTest(start=start):
                a, b = map(Polygon, topology_paths([west, east]).paths)
                self.assertEqual(a.disjoint(b), start > x)
                self.assertEqual(a.touches(b), start == x)
                self.assertEqual(a.overlaps(b), start < x)

    def test_wide_path_ignores_repeated_positions_but_rejects_backtracking(self):
        path = [(50., 0.), (170., 0.), (-150., 0.), (-150., 0.), (-150., 2.)]
        for suffix, simple, closed in [
            ([], True, False),
            ([(-150., 1.)], False, False),
            ([(170., 2.), (50., 0.)], True, True),
            ([(170., 2.), (80., 0.), (50., 0.)], False, True),
            ([(170., 0.)], False, False),
            ([(170., -1.)], False, False),
        ]:
            source = np.array(path + suffix)
            for points in (source, source[::-1]):
                with self.subTest(points=points):
                    result = line_topology(points)
                    self.assertEqual(result.is_simple, simple)
                    self.assertEqual(result.is_closed, closed)
                    self.assertEqual(result.is_ring, simple and closed)
                    np.testing.assert_array_equal(result.vertices, points)

    def test_parallel_crossings_use_only_the_original_edges(self):
        # Every long diagonal has a box that overlaps the other diagonals.
        # A sweep across the vertex coordinates would add 25,440 points.
        i = np.arange(320)
        side = (i % 4 == 1) | (i % 4 == 2)
        x = 50 + side * 150 + i / len(i)
        y = -60 + side * 120 - i / len(i)
        xy = np.column_stack((np.where(x > 180, x - 360, x), y))
        result = line_topology(xy)
        self.assertTrue(result.is_simple)
        self.assertIs(result.vertices, xy)
