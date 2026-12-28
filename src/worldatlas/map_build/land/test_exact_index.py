"""Compare the complete search to independently enumerated cell pairs."""

import tempfile
import unittest
from itertools import groupby
from pathlib import Path
from unittest.mock import patch

import numpy as np
from pyproj import Geod

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.land.assignments import assign_components
from worldatlas.map_build.land.reference_index import build_reference_index
from worldatlas.map_build.land.test_assignments import open_component_run_fixture

GEOD = Geod(ellps='WGS84')


class Exact(unittest.TestCase):
    def compare(self, grid, reference, query, side):
        def rows(records):
            for y, group in groupby(sorted(records), key=lambda r: r[0]):
                yield y, np.asarray([r[1:] for r in group], np.uint32)

        cells = {}
        for y, a, b, i in query:
            cells.setdefault(i, []).extend((y, x) for x in range(a, b))
        expected = {}
        for i, positions in cells.items():
            # Deliberately ignore spatial tiles, bounds and column-gap formulas.
            expected[i] = min(
                (
                    GEOD.inv(
                        float(grid.longitude(x)),
                        float(grid.latitude(y)),
                        float(grid.longitude(v)),
                        float(grid.latitude(u)),
                    )[2],
                    owner,
                )
                for y, x in positions
                for u, l, r, owner in reference
                for v in range(l, r)
            )[1]
        numbers, parts = zip(*rows(query))
        offsets = np.zeros(numbers[-1] - numbers[0] + 2, np.uint64)
        offsets[np.asarray(numbers) - numbers[0] + 1] = [len(p) for p in parts]
        with tempfile.TemporaryDirectory() as temp:
            d = Path(temp)
            index = build_reference_index(
                rows(reference), d / 'shore', tile_side_cells=side
            )
            with open_component_run_fixture(
                d, grid, numbers[0], offsets.cumsum(), np.concatenate(parts)
            ) as components:
                ids, owners = assign_components(
                    components, index, component_ids_to_assign=set(cells)
                )
        self.assertEqual(
            dict(zip(ids.tolist(), owners.tolist(), strict=True)), expected
        )

    def test_random_multirun_and_multiowner(self):
        rng = np.random.default_rng(312)
        grid = Grid(360, 180, 1.0)
        for j in range(100):

            def runs(n):
                ys = rng.choice(180, size=n, replace=False).tolist()
                return [
                    (y, x, min(x + int(rng.integers(1, 12)), 360), 17 + i % 5)
                    for i, (y, x) in enumerate(
                        zip(ys, rng.integers(0, 360, size=n).tolist())
                    )
                ]

            with self.subTest(case=j):
                self.compare(grid, runs(13), runs(9), [1, 4, 32, 128, 360][j % 5])

    def test_seams_poles_ties_and_late_competitor(self):
        grid = Grid(360, 180, 1.0)
        reference = [
            (0, 359, 360, 17),
            (0, 1, 2, 18),
            (90, 17, 18, 42),
            (90, 19, 20, 5),
            (170, 280, 300, 8),
            (179, 359, 360, 30),
        ]
        queries = [
            (0, 0, 1, 1),
            (90, 18, 19, 2),
            (92, 17, 18, 3),
            (170, 280, 282, 3),
            (91, 0, 2, 4),
            (91, 359, 360, 4),
            (179, 0, 1, 5),
        ]
        for side in (1, 8, 32, 360):
            self.compare(grid, reference, queries, side)

    def test_competing_owner_only_in_last_run(self):
        self.compare(
            Grid(360, 180, 1.0),
            [(60, 12, 13, 17), (60, 60, 61, 18)],
            [(60, 10, 11, 0), (60, 59, 60, 0)],
            1,
        )

    def test_missing_winner_fails_closed(self):
        with (
            patch('worldatlas.map_build.land.exact_search.ShoreSearch.compare_runs'),
            self.assertRaisesRegex(ValueError, 'no reference shore'),
        ):
            self.compare(
                Grid(36, 18, 10.0),
                [(9, 17, 18, 17), (9, 19, 20, 18)],
                [(9, 18, 19, 5)],
                32,
            )
