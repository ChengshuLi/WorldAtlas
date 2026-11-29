"""Check the two production shore steps against edge neighbors in a small grid."""

import unittest

import numpy as np

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.rle import RowRunGrid, RowRunIndex
from worldatlas.map_build.division.shores import ShoreGeometry
from worldatlas.map_build.water.shore_index import PhysicalShoreRuns
from worldatlas.map_build.water.test_helpers import rle


def expected_shores(physical):
    water = physical == 1
    neighboring_water = np.roll(water, 1, axis=1) | np.roll(water, -1, axis=1)
    neighboring_water[1:] |= water[:-1]
    neighboring_water[:-1] |= water[1:]
    return (physical == 17) & neighboring_water


def expand_spans(row_index, starts, ends, values, shape):
    expanded = np.zeros(shape, dtype=np.uint32)
    for y in range(shape[0]):
        runs = row_index.run_slice(y)
        for a, b, value in zip(starts[runs], ends[runs], values[runs]):
            expanded[y, a:b] = value
    return expanded


class BatchIndexTests(unittest.TestCase):
    def compare(self, physical, land, rows_per_batch):
        source = ShoreGeometry(rle(physical), rows_per_batch=rows_per_batch)
        physical_shore_runs = source.physical_shore_runs
        shores = expected_shores(physical)
        np.testing.assert_array_equal(
            expand_spans(
                physical_shore_runs.row_index,
                physical_shore_runs.start_columns,
                physical_shore_runs.end_columns,
                np.ones(len(physical_shore_runs.start_columns)),
                physical.shape,
            ),
            shores,
        )
        owners = source.label_by_land_owner(rle(land))
        np.testing.assert_array_equal(
            expand_spans(
                owners.row_index,
                owners.starts,
                owners.ends,
                owners.owner_entity_ids_by_run,
                physical.shape,
            ),
            np.where(shores, land, 0),
        )
        return owners

    def test_arbitrary_grids_categories_seams_poles_and_batch_boundaries(self):
        rng = np.random.default_rng(20261111)
        for trial in range(120):
            width = int(rng.integers(2, 80))
            height = int(rng.integers(1, width // 2 + 1))
            physical = np.where(
                rng.random((height, width)) < rng.uniform(0, 1), 1, 17
            ).astype(np.uint32)
            land = np.where(
                physical == 17, rng.integers(17, 23, (height, width)), 0
            ).astype(np.uint32)
            with self.subTest(trial=trial):
                self.compare(physical, land, int(rng.integers(1, height + 3)))

    def test_all_land_all_water_and_an_empty_band_between_shores(self):
        for height, width in ((1, 2), (1, 8), (3, 8)):
            for code in (1, 17):
                physical = np.full((height, width), code, dtype=np.uint32)
                labelled = self.compare(physical, np.where(physical == 17, 22, 0), 1)
                centers = labelled.shore_cell_centers()
                self.assertEqual(centers["unit_sphere_points"].shape, (0, 3))
        physical = np.ones((20, 40), dtype=np.uint32)
        physical[0, :] = physical[-1, :] = 17
        land = np.where(physical == 17, 22, 0)
        for batch in (1, 2, 4, 8, 20, 100):
            actual = self.compare(physical, land, batch)
            self.assertEqual(actual.row_index.offsets[1:-1].tolist(), [1] * 19)
            self.assertEqual(
                [row for row, _ in actual.iter_shore_runs_by_row()], [0, 19]
            )
            np.testing.assert_array_equal(
                actual.shore_cell_centers()["latitudes"],
                np.repeat([85.5, -85.5], 40),
            )

    def test_run_batching_does_not_narrow_columns_or_expand_the_whole_grid(self):
        width = 2**32 - 1
        half = width // 2
        offsets = np.asarray([0, 2, 3, 5], dtype=np.uint32)
        runs = np.asarray(
            [half, 17, width, 1, width, 1, half, 1, width, 17], dtype=np.uint32
        )
        physical = RowRunGrid(
            Grid(width, 3, 360 / width), RowRunIndex(0, offsets), runs
        )
        actual = PhysicalShoreRuns(physical, rows_per_batch=2)
        self.assertEqual(actual.row_index.offsets.tolist(), [0, 1, 1, 2])
        self.assertEqual(actual.start_columns.tolist(), [0, half])
        self.assertEqual(actual.end_columns.tolist(), [half, width])

    def test_adjacent_land_runs_do_not_create_shore(self):
        physical = RowRunGrid(
            Grid(8, 1, 45),
            RowRunIndex(0, np.asarray([0, 3], dtype=np.uint32)),
            np.asarray([3, 17, 7, 17, 8, 1], dtype=np.uint32),
        )
        actual = PhysicalShoreRuns(physical)
        self.assertEqual(actual.start_columns.tolist(), [0, 6])
        self.assertEqual(actual.end_columns.tolist(), [1, 7])

    def test_labelled_shores_omit_outer_rows_and_keep_global_coordinates(self):
        physical = np.ones((12, 24), dtype=np.uint32)
        physical[3:5, 10:14] = 17
        owners = np.where(physical == 17, 22, 0)
        labelled = self.compare(physical, owners, 2)
        self.assertEqual(labelled.row_index.first_row, 3)
        self.assertEqual(labelled.row_index.end_row, 5)
        self.assertEqual(labelled.row_index.offsets.tolist(), [0, 1, 2])
        self.assertEqual([row for row, _ in labelled.iter_shore_runs_by_row()], [3, 4])
