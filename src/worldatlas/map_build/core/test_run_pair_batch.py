import math
import random
import unittest

import numpy as np

from worldatlas.geodesy.wgs84 import MIN_RADIUS, geodesic_distances
from worldatlas.map_build.core.distances import (
    DISTANCE_BOUND_ROUNDING_METRES,
    measure_run_pairs,
)
from worldatlas.map_build.core.grid import Grid


def reference_run_pair(y, a, b, yy, c, d, width, incumbent):
    """Calculate one run pair by enumerating its unique longitude gaps."""
    step = 360 / width
    lat1 = 90 - (y + 0.5) * step
    lat2 = 90 - (yy + 0.5) * step
    diffs = np.arange(c - (b - 1), (d - 1) - a + 1, dtype=np.int64)
    mod = diffs % width
    gaps = np.unique(np.minimum(mod, width - mod))
    dl = np.deg2rad(gaps * step)
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    xx = math.cos(p2) * np.sin(dl)
    yy0 = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * np.cos(dl)
    dot = math.sin(p1) * math.sin(p2) + math.cos(p1) * math.cos(p2) * np.cos(dl)
    angles = np.arctan2(np.hypot(xx, yy0), dot)
    keep = np.flatnonzero(
        angles * MIN_RADIUS <= incumbent + DISTANCE_BOUND_ROUNDING_METRES
    )
    if not len(keep):
        return None
    return float(geodesic_distances(0.0, lat1, gaps[keep] * step, lat2).min())


class RunPairTests(unittest.TestCase):
    def measure(self, row, left, right, records, width, limit):
        n = len(records)
        return measure_run_pairs(
            Grid(width, width // 2, 360 / width),
            np.full(n, row),
            np.full(n, left),
            np.full(n, right),
            np.asarray(records, np.uint32),
            np.full(n, limit, float),
        )

    def test_prune_distant_runs_and_keep_equal_distance(self):
        y, width = 32768, 131072
        keep, distances = self.measure(
            y, 0, 1, [(y, 0, 1, 17), (y, 1, 2, 18)], width, 0.0
        )
        self.assertEqual(keep.tolist(), [0])
        self.assertEqual(distances.tolist(), [0.0])
        keep, distances = self.measure(y, 0, 1, [(y, 10, 11, 18)], width, 0.0)
        self.assertEqual((keep.tolist(), distances.tolist()), ([], []))

    def test_bound_keeps_a_tied_candidate_when_a_near_equator_bound_rounds_up(self):
        width = 2**32 - 1
        source_row, reference_row = 1073741799, 1073741804
        step = 360 / width
        distance = float(
            geodesic_distances(
                0,
                90 - (source_row + 0.5) * step,
                0,
                90 - (reference_row + 0.5) * step,
            )
        )
        keep, d = self.measure(
            source_row, 0, 1, [(reference_row, 0, 1, 17)], width, distance
        )
        self.assertEqual((keep.tolist(), d.tolist()), ([0], [distance]))

    def test_matches_individual_wgs84_results_random_and_seams(self):
        rng = random.Random(61724)
        width = 360
        records = []
        for _ in range(200):
            row = rng.randrange(180)
            start = rng.randrange(width)
            end = min(width, start + rng.randrange(1, 35))
            records.append((row, start, end, rng.randrange(17, 23)))
        for y, a, b, upper in [
            (0, 0, 1, 1e7),
            (179, 359, 360, 2e7),
            (90, 0, 30, 1e6),
            (100, 330, 360, 2e7),
            (30, 5, 60, 1e5),
        ] + [
            (
                rng.randrange(180),
                rng.randrange(340),
                rng.randrange(340, 361),
                rng.uniform(1e4, 2e7),
            )
            for _ in range(15)
        ]:
            keep, d = self.measure(y, a, b, records, width, upper)
            measured = dict(zip(keep, d, strict=True))
            for i, (reference_row, start, end, _) in enumerate(records):
                distance = reference_run_pair(
                    y, a, b, reference_row, start, end, width, upper
                )
                if distance is not None:
                    self.assertAlmostEqual(measured[i], distance, places=7)
