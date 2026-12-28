"""Check distance pruning against exhaustive exact projections."""

import unittest
from fractions import Fraction
from itertools import pairwise

import numpy as np

from worldatlas.geodesy.longitude import hint_point_copies
from worldatlas.source_imports.boundaries.proximity import PlanarPath, nearest_line


def exhaustive(xy, point, shifts):
    """Project onto every edge and measure the exact residual vector."""
    distances = []
    vertices = [(Fraction(x) + int(turn), Fraction(y)) for (x, y), turn in zip(xy, shifts)]
    for (x, y), (u, v) in pairwise(vertices):
        dx, dy = u - x, v - y
        a, b = point[0] - x, point[1] - y
        denominator = dx**2 + dy**2
        t = min(1, max(0, (a * dx + b * dy) / denominator)) if denominator else 0
        distances.append((a - t * dx)**2 + (b - t * dy)**2)
    best = min(distances)
    return best, distances.index(best)


class ProximityTests(unittest.TestCase):
    def test_pruning_matches_every_segment_including_displaced_hints(self):
        rng = np.random.default_rng(55)
        for _ in range(32):
            xy = rng.uniform([-180, -90], [180, 90], (12, 2))
            xy[2] = xy[1]
            for point in hint_point_copies(xy[0]) + hint_point_copies(xy.mean(axis=0)):
                for shifts in (np.zeros(len(xy)), 360 * (xy[:, 0] < 0)):
                    path = PlanarPath(xy, shifts)
                    self.assertEqual(path.nearest_edge(point), exhaustive(xy, point, shifts))

    def test_only_ties_at_the_minimum_matter(self):
        left, right, middle = [
            PlanarPath(np.array([(x, -1), (x, 1)], dtype=float)) for x in (-1, 1, 0)
        ]
        for order in ((left, right, middle), (middle, right, left)):
            self.assertIs(nearest_line(order, hint_point_copies((0, 0)), 'line'), middle)

    def test_neighboring_longitudes_survive_a_whole_turn(self):
        # These hints coincide if the turn is added in floating point.
        x = -100.1
        west = float(np.nextafter(x, -180))
        self.assertEqual(west + 360, x + 360)
        edge = np.array([[x + 360, -1.], [x + 360, 1.]])
        for lon in (x, west):
            distance, _ = PlanarPath(edge).nearest_edge(hint_point_copies((lon, 0))[-1])
            self.assertEqual(distance, (Fraction(lon) + 360 - Fraction(x + 360))**2)

    def test_shifted_queries_share_one_alignment_and_keep_exact_vertices(self):
        x = -100.1
        west = np.nextafter(x, -180.)
        paths = [
            PlanarPath(np.array([[lon, 0.], [lon, 1.]]), np.array([360, 360]))
            for lon in (west, x)
        ]
        first, second = paths
        aligned = first.aligned
        np.testing.assert_array_equal(aligned, second.aligned)
        for order in (paths, paths[::-1]):
            for lon, expected in zip((west, x), paths):
                result = nearest_line(order, hint_point_copies((lon, .5)), 'arc')
                self.assertIs(result, expected)
        self.assertIs(first.aligned, aligned)
