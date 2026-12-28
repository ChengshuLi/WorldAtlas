"""Compare projected coastal bands with exhaustive WGS84 point searches."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import numpy as np
from pyproj import Geod

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.rle import RowRunIndex, open_grid
from worldatlas.map_build.division.coastal import coastal_rows
from worldatlas.map_build.division.nearest_rules import nearest_water
from worldatlas.map_build.division.shores import OwnedShoreRuns


class CoastalProjection(unittest.TestCase):
    def setUp(self):
        self.geod = Geod(ellps="WGS84")

    def compare(self, width, start, shores, eligible, distance, *, through_rule=False):
        grid = Grid(width, len(eligible), 360 / width)
        y, x = np.nonzero(shores)
        owner = shores[y, x]
        # Store uninterrupted stretches as one shore run.
        ends = np.r_[
            np.flatnonzero(
                (np.diff(y) != 0) | (np.diff(x) != 1) | (np.diff(owner) != 0)
            )
            + 1,
            len(y),
        ][: len(y)]
        first = np.r_[0, ends[:-1]][: len(y)].astype(int)
        counts = np.bincount(y[first], minlength=len(shores))
        references = OwnedShoreRuns(
            grid,
            RowRunIndex(start, np.r_[0, counts.cumsum()].astype('u8')),
            x[first].astype('u4'),
            (x[ends - 1] + 1).astype('u4'),
            owner[first].astype('u4'),
        )

        def runs(row):
            selected = eligible[row]
            stops = np.r_[np.flatnonzero(np.diff(selected)) + 1, width].astype('u4')
            return stops, selected[stops - 1].astype('u4')

        scope = SimpleNamespace(
            grid=grid,
            assignment_row_range=range(grid.height),
            eligible_cell_runs_for_row=runs,
            starting_ownership=None,
            assignment_column_windows=((0, width),),
            iter_eligible_cell_rows=lambda: iter(
                (i, np.array([[0, width, 1]], dtype=np.uint32)) for i in range(grid.height)
            ),
        )
        actual = np.zeros_like(eligible, dtype='u4')
        if through_rule:
            assert eligible.all()
            context = SimpleNamespace(shore_references_for_water=lambda _: references)
            with TemporaryDirectory() as temp:
                path = Path(temp) / 'claims'
                nearest_water(context, scope, path, distance_limit=distance)
                with open_grid(path, grid) as claim:
                    for j in range(grid.height):
                        stops, codes = claim.row(j)
                        actual[j] = np.repeat(codes, np.diff(np.r_[0, stops]))
        else:
            for j, stops, codes in coastal_rows(scope, references, distance):
                actual[j] = np.repeat(codes, np.diff(np.r_[0, stops]))
        expected = np.zeros_like(actual)
        best = np.full(eligible.shape, np.inf)
        rr, cc = np.nonzero(eligible)
        for row, col, code in zip(y, x, owner, strict=True):
            _, _, d = self.geod.inv(
                np.full(len(rr), grid.longitude(col)),
                np.full(len(rr), grid.latitude(start + row)),
                grid.longitude(cc),
                grid.latitude(rr),
            )
            take = (d <= distance) & (
                (d < best[rr, cc]) | ((d == best[rr, cc]) & (code < expected[rr, cc]))
            )
            best[rr[take], cc[take]] = d[take]
            expected[rr[take], cc[take]] = code
        np.testing.assert_array_equal(actual, expected)
        return actual

    def test_sparse_scopes_partial_words_and_polar_wrap(self):
        rng = np.random.default_rng(743)
        for width in (13, 63, 64, 65, 128, 193, 360):
            grid = Grid(width, 6, 360 / width)
            eligible = rng.random((6, width)) < 0.8
            shores = rng.choice(
                [0, 3, 2**32 - 1], size=(4, width), p=[0.96, 0.02, 0.02]
            )
            shores[0, [0, 1, -1]] = 3
            threshold = self.geod.inv(
                grid.longitude(0),
                grid.latitude(1),
                grid.longitude(-1),
                grid.latitude(1),
            )[2]
            for band in (0, threshold, 100_000, 450_000, 1_000_000):
                with self.subTest(width=width, band=band):
                    self.compare(width, 1, shores, eligible, band)

    def test_long_runs_narrow_gaps_and_ties(self):
        water = np.ones((9, 360), bool)
        shores = np.zeros((2, 360), int)
        shores[0, 32:60] = 14
        shores[0, 82:108] = 14
        shores[0, 112] = 6
        shores[1, 195] = 4
        actual = self.compare(360, 1, shores, water, 70_000, through_rule=True)
        self.assertEqual(actual[1, 110], 6)
        self.compare(360, 1, shores, water, 350_000, through_rule=True)
        self.compare(360, 1, shores, water, 110_600, through_rule=True)
        self.compare(360, 1, shores, water, 10_000_000, through_rule=True)

    def test_missing_references_and_multiple_batches(self):
        water = np.ones((260, 540), bool)
        shore = np.zeros((1, 540), int)
        self.compare(540, 255, shore, water, 22224, through_rule=True)
        shore[0, 0] = 123
        shore[0, 1] = 13
        self.compare(540, 255, shore, water, 160000, through_rule=True)
