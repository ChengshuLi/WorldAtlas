"""Reference tiling preserves every supplied cell and never fills interval gaps."""

import tempfile
import unittest
from pathlib import Path

import numpy as np

from worldatlas.map_build.land.reference_index import build_reference_index


class ReferenceIntervals(unittest.TestCase):
    def test_tile_splits_preserve_reference_cells_and_real_witnesses(self):
        rows = [
            (0, np.array([[3, 19, 807]])),
            (7, np.array([[0, 36, 101]])),
            (8, np.array([[35, 36, 999]])),
        ]
        expected = {
            (y, x, owner)
            for y, parts in rows
            for a, b, owner in parts
            for x in range(a, b)
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "index"
            index = build_reference_index(iter(rows), root, tile_side_cells=8)
            observed = set()
            tile_files = set()
            for tile in index.tile_metadata:
                ty, tx = tile.tile_row, tile.tile_column
                path = root / f"{ty:05d}-{tx:05d}.bin"
                tile_files.add(path)
                parts = np.fromfile(path, dtype="<u4").reshape(-1, 4)
                self.assertEqual(len(parts), tile.run_count)
                self.assertEqual(np.unique(parts[:, 3]).tolist(), tile.owner_entity_ids)
                for y, a, b, owner in parts:
                    self.assertEqual(int(y) // 8, ty)
                    self.assertEqual(int(a) // 8, tx)
                    self.assertEqual((int(b) - 1) // 8, tx)
                    observed.update(
                        (int(y), x, int(owner)) for x in range(int(a), int(b))
                    )
            self.assertEqual(observed, expected)
            self.assertEqual(set(root.iterdir()), tile_files)
            self.assertEqual(index.sampled_shore_cells.dtype, np.uint32)
            for y, x, owner in index.sampled_shore_cells:
                self.assertIn((int(y), int(x), int(owner)), expected)

    def test_sample_cap_applies_to_each_owner_in_each_tile(self):
        runs = np.array([[0, 1, 101], [1, 2, 205], [8, 9, 101]], dtype=np.uint32)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "index"
            index = build_reference_index(
                ((row, runs) for row in range(3)),
                root,
                tile_side_cells=8,
                max_samples_per_owner_per_tile=2,
            )
            self.assertEqual(
                index.sampled_shore_cells.tolist(),
                [
                    [0, 0, 101],
                    [2, 0, 101],
                    [0, 1, 205],
                    [2, 1, 205],
                    [0, 8, 101],
                    [2, 8, 101],
                ],
            )

    def test_empty_reference_index_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(
                ValueError, "reference index has no owned shore runs"
            ):
                build_reference_index((), Path(temp) / "index")

    def test_nonpositive_tile_and_sample_sizes_are_rejected(self):
        for settings in ({"tile_side_cells": 0}, {"max_samples_per_owner_per_tile": 0}):
            with self.subTest(settings=settings), tempfile.TemporaryDirectory() as temp:
                with self.assertRaisesRegex(
                    ValueError, "needs positive tile and sample sizes"
                ):
                    build_reference_index((), Path(temp) / "index", **settings)
