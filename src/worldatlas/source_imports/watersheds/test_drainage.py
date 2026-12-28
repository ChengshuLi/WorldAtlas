"""Test where water goes on small grids with known heights and outlets."""

import unittest

import numpy as np
from pyproj import Geod, Transformer

from worldatlas.source_imports.watersheds.drainage import (
    cells_draining_to, compute_cell_flow, count_destinations, neighbor_distances_metres,
    trace_cell_group_labels, trace_destination_masks, unique_destination_labels,
)
from worldatlas.source_imports.watersheds.terrain import TerrainGrid


class DrainageTests(unittest.TestCase):
    """Compare small flow grids against expected routes and destinations."""

    def test_shared_river_destinations_are_preserved_upstream(self):
        flow = np.array([[1, 2, -1, -1]])
        seeds = {37: np.array([[False, True, False, False]]),
                 9000000001: np.array([[False, True, False, False]])}
        labels = trace_destination_masks(flow, seeds, np.full(flow.shape, -1))
        for group in seeds:
            np.testing.assert_array_equal(labels[group], [[True, True, False, False]])
        # The first two cells reach both groups. They cannot be labeled
        # with a single group, so the single-label grid shows -1.
        counts = count_destinations(labels, flow.shape)
        np.testing.assert_array_equal(counts, [[2, 2, 0, 0]])
        np.testing.assert_array_equal(
            unique_destination_labels(labels, counts), [[-1, -1, -1, -1]]
        )

    def test_destination_counts_preserve_empty_grids_and_large_overlaps(self):
        np.testing.assert_array_equal(count_destinations({}, (1, 2)), [[0, 0]])
        masks = dict.fromkeys(range(256), np.array([[True, False]]))
        np.testing.assert_array_equal(count_destinations(masks, (1, 2)), [[256, 0]])

    def test_three_real_groups_and_a_shared_seed_do_not_need_consecutive_ids(self):
        flow = np.array([[1, -1, 3, -1, -1]])
        seeds = {7: np.array([[False, True, False, False, False]]),
                 100: np.array([[False, True, False, False, False]])}
        terminals = np.array([[-1, -1, -1, 9999999999, -1]])
        result = trace_destination_masks(flow, seeds, terminals)
        np.testing.assert_array_equal(result[7], [[True, True, False, False, False]])
        np.testing.assert_array_equal(result[100], result[7])
        np.testing.assert_array_equal(result[9999999999], [[False, False, True, True, False]])

    def test_unique_river_seed_stops_tracing_before_a_different_terminal(self):
        flow = np.array([[1, 2, -1]])
        seeds = {7: np.array([[False, True, False]])}
        result = trace_destination_masks(flow, seeds, np.array([[-1, -1, 100]]))
        np.testing.assert_array_equal(result[7], [[True, True, False]])
        np.testing.assert_array_equal(result[100], [[False, False, True]])

    def test_unseeded_cycles_stay_unknown_and_seeded_cycles_keep_both_destinations(self):
        flow = np.array([[1, 0]])
        terminals = np.full(flow.shape, -1)
        self.assertEqual(trace_destination_masks(flow, {}, terminals), {})
        seeds = {g: np.array([[True, False]]) for g in (3, 7)}
        for cells in trace_destination_masks(flow, seeds, terminals).values():
            self.assertTrue(cells.all())

    def test_invalid_shared_destination_inputs_are_rejected_even_without_seeds(self):
        for flow, terminals in [(np.array([[2]]), np.array([[-1]])),
                                (np.array([[-1]]), np.array([[-2]])),
                                (np.array([[-1.]]), np.array([[-1]])),
                                (np.array([[-1]]), np.array([[-1], [-1]]))]:
            with self.subTest(flow=flow, terminals=terminals), self.assertRaises(ValueError):
                trace_destination_masks(flow, {}, terminals)
        with self.assertRaises(ValueError):
            trace_destination_masks(np.array([[-1]]), {3: np.array([[1]])}, np.array([[-1]]))

    def grid(self, values, crs='EPSG:4326', transform=(44., .001, 0., 43., 0., -.001)):
        """Make a grid with known heights and spacing.

        Args:
            values: Rows of elevation values.
            crs: Coordinate reference of the fixture grid.
            transform: GDAL coefficients defining the fixture grid location and spacing.

        Returns:
            The test terrain grid.
        """
        return TerrainGrid(np.array(values, dtype=float), transform, crs)

    def test_edge_can_flow_toward_a_lower_interior_cell(self):
        grid = self.grid([[4, 3, 4], [3, 2, 3], [2, 1, 2]])
        _, flow = compute_cell_flow(grid)
        self.assertEqual(flow[0, 1], 4)

    def test_all_eight_downhill_directions(self):
        for neighbor in (0, 1, 2, 3, 5, 6, 7, 8):
            with self.subTest(neighbor=neighbor):
                heights = np.full((3, 3), 5.)
                heights[1, 1] = 4.
                heights.ravel()[neighbor] = 0.
                _, flow = compute_cell_flow(self.grid(heights))
                self.assertEqual(flow[1, 1], neighbor)

    def test_fill_preserves_source_and_routes_flats_to_an_exit(self):
        raw = np.full((5, 5), 10.)
        raw[2, 2] = 0.
        grid = self.grid(raw)
        working, flow = compute_cell_flow(grid)
        np.testing.assert_array_equal(grid.elevation, raw)
        self.assertEqual(working[2, 2], 10.)
        seen = set()
        index = 12
        while index >= 0:
            self.assertNotIn(index, seen)
            seen.add(index)
            other = int(flow.ravel()[index])
            if other >= 0:
                self.assertGreaterEqual(working.ravel()[index], working.ravel()[other])
            index = other
        self.assertGreater(len(seen), 1)

    def test_source_backed_closed_sink_is_not_filled(self):
        raw = np.full((5, 5), 10.)
        raw[2, 2] = 0.
        working, flow = compute_cell_flow(self.grid(raw), closed_sinks=[(2, 2)])
        self.assertEqual(working[2, 2], 0.)
        self.assertEqual(flow[2, 2], -1)
        seeds = np.full(raw.shape, -1, dtype='int64')
        seeds[2, 2] = 17
        labels = trace_cell_group_labels(flow, seeds)
        np.testing.assert_array_equal(labels[1:4, 1:4], np.full((3, 3), 17))
        # The corner cell stops at the edge. Its route never reaches the
        # known sink in the middle, so the corner remains unknown.
        self.assertEqual(labels[0, 0], -1)

    def test_known_water_outlets_stop_flat_routing_through_the_ocean(self):
        grid = self.grid([[5, 0, 0], [4, 0, 0], [3, 0, 0]])
        outlets = grid.elevation == 0
        working, flow = compute_cell_flow(grid, outlets=outlets)
        np.testing.assert_array_equal(flow[outlets], np.full(outlets.sum(), -1))
        self.assertTrue(np.isin(flow[:, 0], [1, 4, 7]).all())
        np.testing.assert_array_equal(working, grid.elevation)

    def test_geographic_and_projected_neighbor_distances_are_supported(self):
        geographic = neighbor_distances_metres(self.grid(np.zeros((3, 3))))
        projected = neighbor_distances_metres(self.grid(np.zeros((3, 3)), 'EPSG:32640',
                                               (500000., 15., 0., 7000000., 0., -15.)))
        self.assertTrue(70 < geographic[0, 1, 1] < 100)
        self.assertTrue(14 < projected[0, 1, 1] < 16)
        self.assertGreater(projected[2, 1, 1], projected[0, 1, 1])

    def test_ural_equal_slopes_keep_the_first_downhill_neighbor(self):
        # The Copernicus cell at 60.3325 E, 56.70305556 N has equally low
        # neighbors after pit filling. Its original crop indices were
        # row 1429 and column 1007. Scan order visits west before east.
        low = 340.5435791015625
        heights = np.array([[341., 341., 341.], [low, 340.5752258300781, low],
                            [low, low, 341.]])
        dx, dy = 0.00041666666666666664, -1 / 3600
        origin = (57.99979166666667, dx, 0., 60.00013888888889, 0., dy)
        grid = TerrainGrid(
            heights, (60.331875, dx, 0., 56.703472222222224, 0., dy),
            'EPSG:4326', native_origin=origin, window_offset=(11868, 5597),
        )
        lengths = neighbor_distances_metres(grid)
        self.assertEqual(lengths[0, 1, 0], lengths[0, 1, 1])
        _, flow = compute_cell_flow(grid)
        self.assertEqual(flow[1, 1], 3)
        # The smallest representable extra drop must still win.
        heights[1, 2] = np.nextafter(low, -np.inf)
        _, flow = compute_cell_flow(grid)
        self.assertEqual(flow[1, 1], 5)

    def test_geographic_distances_use_native_spacing_at_every_longitude(self):
        step = 1 / 2400
        geod = Geod(ellps='WGS84')
        for west in (60., 180. - step, -100.1):
            grid = self.grid(
                np.zeros((2, 3)), 'OGC:CRS84', (west, step, 0., 60., 0., -1 / 3600)
            )
            lengths = neighbor_distances_metres(grid)
            _, north = grid.cell_coordinates(0, 0)
            _, south = grid.cell_coordinates(1, 0)
            east = geod.inv(0, north, step, north)[2]
            diagonal = geod.inv(0, north, step, south)[2]
            np.testing.assert_array_equal(lengths[0, 0], [east, east, 0.])
            vertical = geod.inv(0, north, 0, south)[2]
            np.testing.assert_array_equal(lengths[1, 0], [vertical] * 3)
            np.testing.assert_array_equal(lengths[1:, 1], np.zeros((3, 3)))
            np.testing.assert_array_equal(lengths[2, 0], [diagonal, diagonal, 0.])
            np.testing.assert_array_equal(lengths[3, 0], [0., diagonal, diagonal])
            self.assertNotEqual(lengths[0, 0, 0], lengths[0, 1, 0])

    def test_neighbor_distances_across_parallel_row_boundaries(self):
        geod = Geod(ellps='WGS84')
        for crs, transform in [('EPSG:4326', (44., .001, .0001, 43., .0002, -.001)),
                               ('EPSG:3413', (2150000., 10., 0., 890000., 0., -10.))]:
            with self.subTest(crs=crs):
                grid = self.grid(np.zeros((270, 4)), crs, transform)
                actual = neighbor_distances_metres(grid)
                to_geo = Transformer.from_crs(crs, 4326, always_xy=True)
                for plane, dr, dc in ((0, 0, 1), (1, 1, 0), (2, 1, 1), (3, 1, -1)):
                    for row in (0, 126, 127, 128, 129, 254, 255, 256, 268, 269):
                        for column in range(4):
                            if row + dr >= 270 or not 0 <= column + dc < 4:
                                self.assertEqual(actual[plane, row, column], 0.)
                                continue
                            first = to_geo.transform(*grid.cell_coordinates(row, column))
                            last = to_geo.transform(*grid.cell_coordinates(row + dr, column + dc))
                            self.assertEqual(actual[plane, row, column], geod.inv(*first, *last)[2])

    def test_coordinate_error_in_a_later_row_block_is_reported(self):
        grid = self.grid(np.zeros((270, 2)), transform=(44., .001, .0001, 80., 0., -1.))
        with self.assertRaises((ValueError, RuntimeError)):
            neighbor_distances_metres(grid)

    def test_actual_group_ids_include_zero_three_and_large_numbers(self):
        flow = np.array([[1, 2, -1], [4, 5, -1], [7, 8, -1]])
        seeds = np.array([[-1, -1, 0], [-1, -1, 3], [-1, -1, 3120001840]])
        expected = np.array([[0, 0, 0], [3, 3, 3], [3120001840] * 3])
        np.testing.assert_array_equal(trace_cell_group_labels(flow, seeds), expected)

    def test_unknown_exit_is_not_a_third_basin(self):
        flow = np.array([[1, -1], [3, -1]])
        seeds = np.full(flow.shape, -1, dtype='int64')
        terminals = seeds.copy()
        terminals[0, 1] = 3
        np.testing.assert_array_equal(trace_cell_group_labels(flow, seeds, terminals), [[3, 3], [-1, -1]])

    def test_river_seed_precedes_the_later_terminal_destination(self):
        flow = np.array([[1, 2, -1]])
        seeds = np.array([[-1, 9, -1]])
        terminals = np.array([[-1, -1, 4]])
        np.testing.assert_array_equal(trace_cell_group_labels(flow, seeds, terminals), [[9, 9, 4]])

    def test_cycle_remains_unknown(self):
        np.testing.assert_array_equal(trace_cell_group_labels(np.array([[1, 0]]),
                                                  np.array([[-1, -1]])), [[-1, -1]])

    def test_missing_height_and_bad_links_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'complete finite'):
            compute_cell_flow(self.grid([[1, np.nan]]))
        with self.assertRaisesRegex(ValueError, 'invalid flow'):
            trace_cell_group_labels(np.array([[2]]), np.array([[-1]]))
        with self.assertRaisesRegex(ValueError, 'integers'):
            trace_cell_group_labels(np.array([[-1]]), np.array([[1.5]]))
        with self.assertRaisesRegex(ValueError, 'matching shapes'):
            trace_cell_group_labels(np.array([[-1]]), np.array([[-1, -1]]))

    def test_outlet_and_sink_must_fit_the_grid(self):
        grid = self.grid([[1, 2]])
        with self.assertRaisesRegex(ValueError, 'outlets and terrain grid must match'):
            compute_cell_flow(grid, outlets=[[True]])
        with self.assertRaisesRegex(ValueError, 'closed sink is outside'):
            compute_cell_flow(grid, closed_sinks=[(0, 2)])

    def test_single_cell_has_no_neighbors(self):
        for crs in ('EPSG:4326', 'EPSG:3413'):
            grid = self.grid([[0]], crs)
            np.testing.assert_array_equal(neighbor_distances_metres(grid), np.zeros((4, 1, 1)))

    def test_repeated_cell_centers_are_rejected(self):
        grid = self.grid([[0, 0]], transform=(44., 0., 0., 43., 0., -.001))
        with self.assertRaisesRegex(ValueError, 'invalid neighboring-cell distance'):
            neighbor_distances_metres(grid)

    def test_upstream_search_does_not_revisit_a_cycle(self):
        np.testing.assert_array_equal(cells_draining_to(np.array([[1, 0, 1]]), 0), [0, 1, 2])

    def test_invalid_coordinate_is_rejected(self):
        with self.assertRaises((ValueError, RuntimeError)):
            neighbor_distances_metres(self.grid([[0, 0]], transform=(44., .001, 0., 100., 0., -.001)))


if __name__ == '__main__':
    unittest.main()
