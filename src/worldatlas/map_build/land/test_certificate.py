import unittest, math, numpy as np
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.tiles import tile_cell_bounds
from worldatlas.map_build.land.certificates import ShoreTileBoundsIndex
from worldatlas.map_build.land.reference_index import ShoreTileGeometry
from pyproj import Geod

G = Geod(ellps='WGS84')


def tile_geometry(grid, side_cells, tiles):
    return ShoreTileGeometry.from_cell_bounds(
        grid,
        ((tile_cell_bounds(grid, row, column, side_cells), owners) for row, column, owners in tiles),
    )


def build(seeds, w=360):
    # One grid cell per tile; every seed itself is a representative.
    tiles = [(y, x, [code]) for y, x, code in seeds]
    grid = Grid(w, w // 2, 360 / w)
    return ShoreTileBoundsIndex(grid, np.array(seeds), [tile_geometry(grid, 1, tiles)])


def brute(runs, seeds, w=360):
    step = 360 / w
    best = {}
    for y, a, b in runs:
        for x in range(a, b):
            for yy, xx, c in seeds:
                d = G.inv(
                    -180 + (x + 0.5) * step,
                    90 - (y + 0.5) * step,
                    -180 + (xx + 0.5) * step,
                    90 - (yy + 0.5) * step,
                )[2]
                best[c] = min(best.get(c, math.inf), d)
    z = min(best.values())
    return {c for c, d in best.items() if d == z}


class Cert(unittest.TestCase):
    def check(self, seeds, runs, hint, w=360, force_cert=False):
        idx = build(seeds, w)
        upper = idx.distances_to_sampled_shores(np.array([runs[0][0]]), np.array([runs[0][1]]), np.array([hint]))
        a = np.asarray(runs)
        ok = idx.prove_run_owners(
            a[:, 0], a[:, 1], a[:, 2], np.full(len(a), upper[0]), np.full(len(a), hint)
        )
        if np.all(ok):
            self.assertEqual(brute(runs, seeds, w), {hint})
        if force_cert:
            self.assertTrue(np.all(ok))

    def test_far_separated(self):
        self.check(
            [
                (60, 12, 17),
                (60, 60, 18),
                (60, 120, 19),
                (60, 180, 20),
                (60, 240, 21),
                (60, 300, 22),
            ],
            [(60, 11, 12)],
            17,
            force_cert=True,
        )

    def test_missed_category_hint(self):
        seeds = [
            (60, 12, 17),
            (60, 60, 18),
            (60, 120, 19),
            (60, 180, 20),
            (60, 240, 21),
            (60, 300, 22),
        ]
        self.check(seeds, [(60, 11, 12)], 20)
        x = build(seeds)
        u = x.distances_to_sampled_shores(np.array([60]), np.array([11]), np.array([20]))
        self.assertFalse(x.prove_run_owners(np.array([60]), np.array([11]), np.array([12]), u, np.array([20]))[0])

    def test_competitor_only_last_run(self):
        seeds = [
            (60, 12, 17),
            (60, 60, 18),
            (60, 120, 19),
            (60, 180, 20),
            (60, 240, 21),
            (60, 300, 22),
        ]
        x = build(seeds)
        u = x.distances_to_sampled_shores(np.array([60]), np.array([11]), np.array([17]))
        z = x.prove_run_owners(np.array([60, 60]), np.array([11, 60]), np.array([12, 61]), np.repeat(u, 2), np.array([17, 17]))
        self.assertTrue(z[0])
        self.assertFalse(z[1])

    def test_dateline_pole_and_tie(self):
        self.check(
            [(0, 359, 17), (0, 1, 18), (45, 90, 19), (45, 180, 20), (90, 270, 21), (150, 200, 22)],
            [(0, 0, 1)],
            17,
        )
        self.check(
            [
                (90, 179, 17),
                (90, 181, 18),
                (45, 90, 19),
                (45, 180, 20),
                (90, 270, 21),
                (150, 200, 22),
            ],
            [(90, 180, 181)],
            17,
        )

    def test_random_multirun(self):
        rng = np.random.default_rng(2309)
        for i in range(100):
            w = 36
            seeds = [(int(rng.integers(18)), int(rng.integers(w)), 17 + j) for j in range(6)]
            runs = []
            for _ in range(3):
                y = int(rng.integers(18))
                x = int(rng.integers(w - 1))
                runs.append((y, x, min(w, x + int(rng.integers(1, 4)))))
            self.check(seeds, runs, 17 + i % 6, w)

    def test_shore_layouts_must_cover_the_sampled_owners_and_fit_the_grid(self):
        grid = Grid(360, 180, 1.0)
        samples = np.array([(0, 0, 17)])
        valid_tiles = tile_geometry(grid, 1, [(0, 0, [17])])
        with self.assertRaisesRegex(ValueError, 'need at least one sample'):
            ShoreTileBoundsIndex(grid, np.empty((0, 3), dtype=np.uint32), [valid_tiles])
        for layout, message in (
            ([(180, 0, [17])], 'tile outside grid'),
            ([(0, 0, [17, 18])], 'cover different owners'),
            ([(0, 0, [18])], 'cover different owners'),
        ):
            with self.subTest(layout=layout):
                with self.assertRaisesRegex(ValueError, message):
                    ShoreTileBoundsIndex(grid, samples, [valid_tiles, tile_geometry(grid, 1, layout)])

    def test_invalid_distances_cannot_rule_out_an_owner(self):
        index = build([(0, 0, 17)])
        cell = np.array([0])
        with self.assertRaisesRegex(ValueError, 'missing sampled shore for a candidate owner'):
            index.distances_to_sampled_shores(cell, cell, np.array([999]))
        for upper in (np.inf, -1):
            with self.subTest(upper=upper):
                with self.assertRaisesRegex(ValueError, 'invalid shore distance bound'):
                    index.prove_run_owners(
                        cell, cell, np.array([1]), np.array([upper]), np.array([17])
                    )

    def test_smaller_tiles_settle_runs_that_the_larger_tiles_leave_open(self):
        seeds = [
            (60, 12, 17),
            (60, 60, 18),
            (60, 120, 19),
            (60, 180, 20),
            (60, 240, 21),
            (60, 300, 22),
        ]
        grid = Grid(360, 180, 1.0)
        large_tiles = tile_geometry(grid, 16, [(y // 16, x // 16, [code]) for y, x, code in seeds])
        small_tiles = tile_geometry(grid, 1, [(y, x, [code]) for y, x, code in seeds])
        coarse = ShoreTileBoundsIndex(grid, np.array(seeds), [large_tiles])
        fine = ShoreTileBoundsIndex(grid, np.array(seeds), [small_tiles])
        hierarchy = ShoreTileBoundsIndex(grid, np.array(seeds), [large_tiles, small_tiles])
        rows = np.full(30, 60)
        starts = np.arange(1, 31)
        ends = starts + 1
        candidate_owner_entity_ids = np.full(30, 17)
        upper = coarse.distances_to_sampled_shores(rows, starts, candidate_owner_entity_ids)
        known = coarse.prove_run_owners(rows, starts, ends, upper, candidate_owner_entity_ids)
        refined = fine.prove_run_owners(rows, starts, ends, upper, candidate_owner_entity_ids)
        self.assertTrue(known.any())
        self.assertTrue((~known & refined).any())
        actual = hierarchy.prove_run_owners(rows, starts, ends, upper, candidate_owner_entity_ids)
        np.testing.assert_array_equal(actual, known | refined)


if __name__ == '__main__':
    unittest.main()
