import tempfile, unittest, pathlib, hashlib, collections, math
import numpy as np
from pyproj import Geod
from worldatlas.map_build.land.exact_search import ExactShoreSearch
from worldatlas.map_build.core.grid import Grid
from worldatlas.geodesy.wgs84 import unit_sphere
from worldatlas.map_build.core.tiles import tile_cell_bounds
from worldatlas.map_build.land.reference_index import (
    ReferenceTile,
    ShoreReferenceIndex,
    ShoreTileGeometry,
)
from worldatlas.map_build.land.certificates import ShoreTileBoundsIndex

G = Geod(ellps='WGS84')


def shore_bounds(grid, seeds, tile_columns, side_cells):
    geometry = ShoreTileGeometry.from_cell_bounds(
        grid,
        (
            (tile_cell_bounds(grid, row, col, side_cells), owners)
            for row, col, owners in tile_columns
        ),
    )
    return ShoreTileBoundsIndex(grid, np.array(seeds), [geometry])


class Exact(unittest.TestCase):
    def make(self, seeds, w=36, C=4):
        t = tempfile.TemporaryDirectory()
        d = pathlib.Path(t.name)
        tiles = collections.defaultdict(list)
        for y, x, c in sorted(seeds):
            tiles[y // C, x // C].append((y, x, x + 1, c))
        manifest = []
        ctiles = []
        for (ty, tx), rows in sorted(tiles.items()):
            raw = np.asarray(rows, dtype='<u4').tobytes()
            (d / f'{ty:05d}-{tx:05d}.bin').write_bytes(raw)
            codes = sorted(set(x[3] for x in rows))
            manifest.append(
                ReferenceTile(ty, tx, codes, len(rows), hashlib.sha256(raw).hexdigest())
            )
            ctiles.append((ty, tx, codes))
        idx = ExactShoreSearch(
            Grid(w, w // 2, 360 / w),
            ShoreReferenceIndex(pathlib.Path(d), C, manifest, np.array(seeds)),
        )
        cert = shore_bounds(idx.grid, seeds, ctiles, C)
        return t, idx, cert

    def oracle(self, runs, seeds, w):
        best = {}
        step = 360 / w
        for y, a, b in runs:
            for x in range(a, b):
                for yy, xx, c in seeds:
                    v = G.inv(
                        -180 + (x + 0.5) * step,
                        90 - (y + 0.5) * step,
                        -180 + (xx + 0.5) * step,
                        90 - (yy + 0.5) * step,
                    )[2]
                    best[c] = min(best.get(c, math.inf), v)
        return min(best, key=lambda code: (best[code], code))

    def run_case(self, seeds, runs, hint, w=36):
        tmp, idx, cert = self.make(seeds, w)
        self.addCleanup(tmp.cleanup)
        u = cert.distances_to_sampled_shores(
            np.array([runs[0][0]]), np.array([runs[0][1]]), np.array([hint])
        )
        best_match = (float(u[0]), hint)
        for row, first_column, end_column in runs:
            best_match = idx.best_shore_match_for_run(
                row, first_column, end_column, best_match
            )
        self.assertEqual(best_match[1], self.oracle(runs, seeds, w))

    def test_random(self):
        rng = np.random.default_rng(312)
        for _ in range(60):
            seeds = [
                (int(rng.integers(18)), int(rng.integers(36)), 17 + i) for i in range(6)
            ]
            # Unique cell coordinates avoid a non-physical overlapping code fixture.
            if len({(y, x) for y, x, c in seeds}) < 6:
                continue
            runs = [
                (int(rng.integers(18)), int(x), int(x) + 1)
                for x in rng.integers(36, size=3)
            ]
            self.run_case(seeds, runs, 17 + int(rng.integers(6)))

    def test_random_long_query_and_seed_runs(self):
        rng = np.random.default_rng(687)
        w = 36
        C = 4
        for _ in range(50):
            seeds = []
            tiles = collections.defaultdict(list)
            occupied = set()
            for code in range(17, 23):
                while True:
                    y = int(rng.integers(w // 2))
                    x = int(rng.integers(w))
                    end = min((x // C + 1) * C, w, x + int(rng.integers(1, 5)))
                    if not any((y, z) in occupied for z in range(x, end)):
                        break
                occupied.update((y, z) for z in range(x, end))
                seeds.extend((y, z, code) for z in range(x, end))
                tiles[y // C, x // C].append((y, x, end, code))
            runs = []
            for _ in range(3):
                y = int(rng.integers(w // 2))
                x = int(rng.integers(w))
                runs.append((y, x, min(w, x + int(rng.integers(1, 12)))))
            with tempfile.TemporaryDirectory() as d:
                manifest = []
                ctiles = []
                for (ty, tx), rows in sorted(tiles.items()):
                    raw = np.asarray(sorted(rows), dtype='<u4').tobytes()
                    (pathlib.Path(d) / f'{ty:05d}-{tx:05d}.bin').write_bytes(raw)
                    codes = sorted({r[3] for r in rows})
                    manifest.append(
                        ReferenceTile(
                            ty, tx, codes, len(rows), hashlib.sha256(raw).hexdigest()
                        )
                    )
                    ctiles.append((ty, tx, codes))
                idx = ExactShoreSearch(
                    Grid(w, w // 2, 360 / w),
                    ShoreReferenceIndex(pathlib.Path(d), C, manifest, np.array(seeds)),
                )
                cert = shore_bounds(idx.grid, seeds, ctiles, C)
                hint = int(rng.integers(17, 23))
                u = cert.distances_to_sampled_shores(
                    np.array([runs[0][0]]), np.array([runs[0][1]]), np.array([hint])
                )
                best_match = (float(u[0]), hint)
                for row, first_column, end_column in runs:
                    best_match = idx.best_shore_match_for_run(
                        row, first_column, end_column, best_match
                    )
                self.assertEqual(best_match[1], self.oracle(runs, seeds, w))

    def test_antimeridian_poles(self):
        self.run_case(
            [
                (0, 35, 17),
                (0, 1, 18),
                (8, 9, 19),
                (8, 18, 20),
                (9, 27, 21),
                (17, 20, 22),
            ],
            [(0, 0, 1)],
            20,
        )

    def test_tie(self):
        self.run_case(
            [
                (9, 17, 17),
                (9, 19, 18),
                (4, 9, 19),
                (4, 18, 20),
                (9, 27, 21),
                (17, 20, 22),
            ],
            [(9, 18, 19)],
            18,
        )

    def test_late_competitor(self):
        self.run_case(
            [
                (6, 1, 17),
                (6, 8, 18),
                (6, 14, 19),
                (6, 20, 20),
                (6, 26, 21),
                (6, 32, 22),
            ],
            [(6, 2, 3), (6, 8, 9)],
            17,
        )

    def test_tampered_tile_fails(self):
        seeds = [
            (6, 1, 17),
            (6, 8, 18),
            (6, 14, 19),
            (6, 20, 20),
            (6, 26, 21),
            (6, 32, 22),
        ]
        tmp, idx, cert = self.make(seeds)
        self.addCleanup(tmp.cleanup)
        for p in pathlib.Path(tmp.name).glob('*.bin'):
            p.write_bytes(b'x' * p.stat().st_size)
        with self.assertRaisesRegex(ValueError, 'shore tile checksum mismatch'):
            idx.best_shore_match_for_run(6, 2, 3, (20e6, 17))

    def test_tile_file_size_runs_and_owners_are_checked_before_use(self):
        grid = Grid(36, 18, 10)
        with tempfile.TemporaryDirectory() as temp:
            directory = pathlib.Path(temp)
            tile_path = directory / '00000-00000.bin'
            for data, count, message in (
                ([(1, 1, 3, 17)], 2, 'run count does not match'),
                ([(1, 3, 2, 17)], 1, 'shore run outside tile or empty'),
                ([(1, 4, 7, 17)], 1, 'shore run outside tile or empty'),
                ([(1, 1, 3, 18)], 1, 'owner IDs do not match'),
            ):
                with self.subTest(data=data):
                    raw = np.array(data, dtype='<u4').tobytes()
                    tile_path.write_bytes(raw)
                    tile = ReferenceTile(
                        0, 0, [17], count, hashlib.sha256(raw).hexdigest()
                    )
                    index = ExactShoreSearch(
                        grid,
                        ShoreReferenceIndex(
                            directory, 4, [tile], np.array([(1, 1, 17)])
                        ),
                    )
                    with self.assertRaisesRegex(ValueError, message):
                        index.small_tile_geometry

    def test_fine_tiles_keep_only_reference_runs_in_each_subtile(self):
        t, index, _ = self.make([(0, 150, 17)], w=512, C=256)
        self.addCleanup(t.cleanup)
        self.assertEqual(index.small_tile_geometry.owner_entity_ids_by_tile, ((17,),))
        np.testing.assert_array_equal(
            index.small_tile_geometry.unit_sphere_centers, unit_sphere([45], [-45])
        )
        self.assertEqual(
            index.best_shore_match_for_run(0, 150, 151, (0.0, 18)), (0.0, 17)
        )
        t, unaligned, _ = self.make([(0, 150, 17)], w=512, C=192)
        self.addCleanup(t.cleanup)
        self.assertEqual(unaligned.small_tile_side_cells, 64)
        self.assertEqual(
            unaligned.small_tile_geometry.owner_entity_ids_by_tile, ((17,),)
        )
        np.testing.assert_array_equal(
            unaligned.small_tile_geometry.unit_sphere_centers,
            unit_sphere([67.5], [-67.5]),
        )
        self.assertEqual(
            unaligned.best_shore_match_for_run(0, 150, 151, (0.0, 18)), (0.0, 17)
        )


if __name__ == '__main__':
    unittest.main()
