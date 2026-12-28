"""Verify the reference stream through the same mapping used in a land search."""

import tempfile
import unittest
from pathlib import Path

import numpy as np

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.land.reference_index import build_reference_index


class ReferenceIntervals(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'shore'

    def test_tile_splits_preserve_every_cell_and_owner_across_batches(self):
        rows = [
            (0, np.array([[3, 19, 807], [25, 33, 777]])),
            (7, np.array([[0, 36, 101]])),
            (8, np.array([[35, 36, 999]])),
            (257, np.array([[1, 19, 205]])),
        ]
        expected = sorted(
            (y, x, owner)
            for y, parts in rows
            for a, b, owner in parts
            for x in range(a, b)
        )
        index = build_reference_index(rows, self.path, tile_side_cells=8)
        cells = []
        tiles = set()
        with index.open_runs(Grid(720, 360, 0.5)) as runs:
            self.assertEqual(index.offsets[0], 0)
            self.assertEqual(index.offsets[-1], len(runs))
            for lo, hi in zip(index.offsets[:-1], index.offsets[1:], strict=True):
                keys = set()
                for y, a, b, owner in runs[lo:hi]:
                    for x in range(a, b):
                        cells.append((y, x, owner))
                        keys.add((y // 8, x // 8))
                self.assertEqual(len(keys), 1)
                self.assertFalse(tiles & keys)
                tiles.update(keys)
        self.assertEqual(sorted(cells), expected)

    def test_rejects_changed_scratch_data(self):
        index = build_reference_index([(0, np.array([[1, 3, 33]]))], self.path)
        index.path.write_bytes(bytes(16))
        with (
            self.assertRaisesRegex(ValueError, "file changed"),
            index.open_runs(Grid(4, 2, 90)),
        ):
            self.fail('invalid file accepted')

    def test_outside_grid(self):
        index = build_reference_index([(0, np.array([[1, 5, 33]]))], self.path)
        with (
            self.assertRaisesRegex(ValueError, "outside grid"),
            index.open_runs(Grid(4, 2, 90)),
        ):
            self.fail('invalid run accepted')

    def test_invalid_records(self):
        for i, (row, record) in enumerate(
            [
                (-1, [0, 1, 1]),
                (2**32, [0, 1, 1]),
                (1, [-1, 1, 1]),
                (1, [2, 2, 3]),
                (1, [1, 2, 0]),
                (1, [1, 3, 2**32]),
                (1, [1, 2**32, 3]),
            ]
        ):
            with (
                self.subTest(row=row, record=record),
                self.assertRaisesRegex(ValueError, 'invalid reference runs'),
            ):
                build_reference_index(
                    [(row, np.array([record]))], self.path.with_name(str(i))
                )

    def test_requires_shores_and_positive_tile_size(self):
        with self.assertRaisesRegex(ValueError, "positive"):
            build_reference_index((), self.path, tile_side_cells=0)
        with self.assertRaisesRegex(ValueError, "no owned shore runs"):
            build_reference_index((), self.path)
