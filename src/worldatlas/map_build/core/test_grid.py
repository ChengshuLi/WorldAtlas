"""Check the global grid origin, window bounds, and longitude seam."""

import math
import unittest

import numpy as np

from worldatlas.geodesy.wgs84 import geodesic_distances
from worldatlas.map_build.core.grid import Grid, GridWindow
from worldatlas.map_build.core.tiles import (
    expand_index_ranges,
    group_tile_indices,
    tile_centers_and_radii,
)


class GridTests(unittest.TestCase):
    def test_expand_ranges_preserves_repeated_queries_and_tile_order(self):
        labels, indices = expand_index_ranges(
            np.array([8, 8, 4]),
            np.array([5, 0, 5], dtype=np.uint64),
            np.array([7, 1, 7], dtype=np.uint64),
        )
        self.assertEqual(labels.tolist(), [8, 8, 8, 4, 4])
        self.assertEqual(indices.dtype, np.intp)
        self.assertEqual(indices.tolist(), [5, 6, 0, 5, 6])

    def test_tile_groups_preserve_record_order_and_skip_empty_tiles(self):
        self.assertEqual(list(group_tile_indices(np.array([], dtype=int))), [])
        keys = np.array([5, 1, 5, 3, 1])
        self.assertEqual(
            [(k, ids.tolist()) for k, ids in group_tile_indices(keys)],
            [(1, [1, 4]), (3, [3]), (5, [0, 2])],
        )

    def test_tile_radius_bounds_every_cell_center(self):
        grid = Grid(360, 180, 1)
        # A single cell, polar tiles at the seam, and an equator crossing.
        boxes = np.array([
            [15, 16, 6, 7],
            [0, 35, 0, 4],
            [325, 360, 176, 180],
            [110, 145, 83, 96],
            [0, 360, 0, 180],
        ])
        lon, lat, radius = tile_centers_and_radii(grid, *boxes.T)
        self.assertEqual((lon[0], lat[0]), (-164.5, 83.5))
        self.assertEqual(radius[0], 0)
        self.assertLess(radius[1], radius[3])
        for (left, right, top, bottom), x, y, bound in zip(boxes, lon, lat, radius):
            rows, cols = np.mgrid[top:bottom, left:right]
            distances = geodesic_distances(x, y, grid.longitude(cols), grid.latitude(rows))
            self.assertLessEqual(distances.max(), bound)

    def test_grid_rejects_bad_origins_steps_and_dimensions(self):
        for change in (
            {"west": 0}, {"north": 80}, {"width": 0}, {"height": 3},
            {"height": 0}, {"width": True}, {"height": 2.0},
            {"step": 0}, {"step": math.inf}, {"step": 91},
        ):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "aligned"):
                Grid(**(dict(width=4, height=2, step=90) | change))

    def test_cell_lookup_respects_retained_rows(self):
        grid = Grid(4, 1, 90)
        self.assertEqual(grid.cell_at(-180, 90), (0, 0))
        self.assertEqual(grid.cell_at(180, 90), (0, 0))
        self.assertEqual(grid.cell_at(math.nextafter(180, 0), 90), (3, 0))
        self.assertIsNone(grid.cell_at(181, 90))
        self.assertIsNone(grid.cell_at(0, 91))
        self.assertIsNone(grid.cell_at(0, 0))
        self.assertIsNone(grid.cell_at(0, -10))

    def test_full_world_grid_fits_by_row_count(self):
        grid = Grid(338, 169, 360 / 338)
        self.assertEqual(grid.bounds, (0, 338, 0, 169))
        with self.assertRaisesRegex(ValueError, "aligned"):
            Grid(338, 170, 360 / 338)

    def test_full_world_lookup_uses_exact_southern_edge(self):
        for width in (38, 338):
            with self.subTest(width=width):
                grid = Grid(width, width // 2, 360 / width)
                self.assertIsNone(grid.cell_at(-180, -90))
                self.assertEqual(
                    grid.cell_at(-180, math.nextafter(-90, 0)),
                    (0, grid.height - 1),
                )

    def test_longitude_turn_covers_both_edges_for_nonbinary_steps(self):
        for width in (19, 39, 169):
            with self.subTest(width=width):
                grid = Grid(width, 1, 360 / width)
                self.assertEqual(grid.cell_at(180, 90), (0, 0))
                self.assertEqual(
                    grid.cell_at(math.nextafter(180, 0), 90), (width - 1, 0)
                )
                self.assertEqual(grid.cell_at(math.nextafter(-180, 0), 90), (0, 0))
                self.assertIsNone(grid.cell_at(math.nextafter(180, math.inf), 90))

    def test_window_slices_use_local_rows_then_columns(self):
        outer = GridWindow(20, 31, 10, 15)
        corner = list(outer.tiles(4))[-1]
        self.assertEqual(corner.slices_in(outer), (slice(4, 5), slice(8, 11)))

    def test_window_for_extent_clips_to_the_grid_without_wrapping(self):
        grid = Grid(8, 3, 45)
        self.assertEqual(grid.window_for_extent((-200, 0, -135, 100)), (0, 2, 0, 3))
        self.assertIsNone(grid.window_for_extent((180, 0, 185, 45)))
        self.assertIsNone(grid.window_for_extent((0, -80, 20, -50)))
