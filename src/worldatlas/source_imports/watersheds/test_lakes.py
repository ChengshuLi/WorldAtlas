"""Exercise lake outlet selection, network direction and terrain masks."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from pyproj import Transformer
from shapely.geometry import LineString, Polygon, box, mapping

from worldatlas.source_imports.boundaries.sources import Sources
from worldatlas.source_imports.watersheds.lakes import (
    read_lake_destinations,
    seed_lake_outlets,
)
from worldatlas.source_imports.watersheds.terrain import TerrainGrid
from worldatlas.source_imports.watersheds.waterways import Waterways


class LakeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.lake = box(1.2, 1.2, 7.8, 7.8)
        self.outflow = [(7.8, 4), (9, 4)]

    def read(self, ways, groups, *, outlet='1', reverse=(), bounds=(0, 0, 9, 9)):
        path = self.root / 'lake.geojson'
        path.write_text(json.dumps({
            'type': 'Feature', 'properties': {'id': 'lake'},
            'geometry': mapping(self.lake),
        }))
        xml = self.root / 'rivers.osm'
        nodes = {p: i for i, p in enumerate(dict.fromkeys(p for way in ways for p in way), 1)}
        xml.write_text('<osm version="0.6">' +
                       ''.join(f'<node id="{i}" lon="{x}" lat="{y}"/>' for (x, y), i in nodes.items()) +
                       ''.join(f'<way id="{i}">' + ''.join(f'<nd ref="{nodes[p]}"/>' for p in way)
                               + '<tag k="waterway" v="river"/></way>' for i, way in enumerate(ways, 1)) +
                       '</osm>')
        network = Waterways([xml], reverse=reverse)
        assigned, _ = network.trace_destinations_from_ways(groups)
        return read_lake_destinations(
            Sources({'water': path}),
            [{'source': 'water', 'id_field': 'id', 'outlets': {'lake': outlet}}],
            network, assigned, [bounds],
        )

    def test_contact_direction_and_downstream_group(self):
        inlet = [(0, 4), (1.2, 4)]
        self.assertEqual(self.read([self.outflow, inlet], {'8': [1, 2]}), {8: [self.lake]})
        self.assertEqual(self.read([[(0, 4), (9, 4)]], {'8': [1]}), {8: [self.lake]})
        self.assertEqual(self.read([[(4, 4), (9, 4)]], {'8': [1]}), {8: [self.lake]})
        with self.assertRaisesRegex(ValueError, 'expected outlet'):
            self.read([self.outflow], {'8': [1]}, reverse=[1])
        with self.assertRaisesRegex(ValueError, 'expected outlet'):
            self.read([self.outflow, inlet], {'8': [1, 2]}, outlet=2)
        with self.assertRaisesRegex(ValueError, 'conflicting drainage'):
            self.read([self.outflow, inlet], {'8': [1], '9': [2]})
        with self.assertRaisesRegex(ValueError, 'known drainage'):
            self.read([self.outflow], {})
        with self.assertRaisesRegex(ValueError, 'known drainage'):
            self.read([self.outflow], {'8': [1], '9': [1]})

    def test_lake_outlet_can_start_on_either_copy_of_the_same_shore(self):
        for sign in (-1, 1):
            edge = sign * 180
            self.lake = box(sign * 179, 0, edge, 1)
            bounds = self.lake.bounds
            for x in (edge, -edge):
                exit_way = [(x, .5), (-sign * 179, .5)]
                self.assertEqual(
                    self.read([exit_way], {'8': [1]}, bounds=bounds),
                    {8: [self.lake]},
                )
                with self.assertRaisesRegex(ValueError, 'expected outlet'):
                    self.read([exit_way], {'8': [1]}, reverse=[1], bounds=bounds)

    def test_opposite_shore_sign_preserves_outlet_direction_and_water_cells(self):
        for sign in (-1, 1):
            with self.subTest(sign=sign):
                self.lake = box(sign * 179.5, 0, -sign * 180, 1)
                left = 179. if sign == 1 else -180.
                grid = TerrainGrid(np.zeros((2, 4)), (left, .25, 0, 1, 0, -.5), 'EPSG:4326')
                shore = (sign * 179.5, .5)
                bounds = grid.geographic_bounds()
                lakes = self.read([[shore, (sign * 178, .5)]], {'8': [1]}, bounds=bounds)
                seeds = {8: np.zeros((2, 4), bool)}
                seed_lake_outlets(grid, lakes, seeds, None)
                expected = [False, False, True, True][::sign]
                np.testing.assert_array_equal(seeds[8], [expected, expected])
                with self.assertRaisesRegex(ValueError, 'expected outlet'):
                    self.read([[shore, (sign * 179.75, .5)]], {'8': [1]}, bounds=bounds)

    def test_crossing_lake_aligns_island_before_validation_and_crop_selection(self):
        # On the raw plane the island appears outside the enclosing shoreline.
        self.lake = Polygon(box(-179, 0, 179, 1).exterior,
                            [box(-179.8, .1, -179.2, .9).exterior])
        grid = TerrainGrid(np.zeros((1, 5)), (-180., .2, 0, .6, 0, -.2), 'EPSG:4326')
        lakes = self.read([[(179, .5), (178, .5)]], {'8': [1]}, bounds=grid.geographic_bounds())
        seeds = {8: np.zeros((1, 5), bool)}
        seed_lake_outlets(grid, lakes, seeds, None)
        self.assertTrue(seeds[8][0, 0])
        self.assertFalse(seeds[8][0, 2])
        self.assertTrue(seeds[8][0, 4])

    def test_crossing_lake_is_drawn_once_per_distinct_grid_position(self):
        self.lake = box(-179.98, .98, 179.98, 1.02)
        x, y = Transformer.from_crs(4326, 3832, always_xy=True).transform(180, 1)
        local = TerrainGrid(
            np.zeros((12, 12)), (x - 6000, 1000, 0, y + 6000, 0, -1000), 'EPSG:3832'
        )
        lakes = self.read(
            [[(179.98, 1), (179.97, 1)]], {'8': [1]}, bounds=local.geographic_bounds()
        )
        # Both shore queries land on the same pixels in this Pacific crop.
        self.assertEqual(len(local.pixel_geometries(lakes[8])), 1)
        seeds = {8: np.zeros((12, 12), bool)}
        seed_lake_outlets(local, lakes, seeds, None)
        self.assertTrue(seeds[8][:, 5:7].any(axis=0).all())

        # A full-width grid needs the two parts at opposite ends of the map.
        world = TerrainGrid(np.zeros((1, 360)), (-180, 1, 0, 1.5, 0, -1), 'EPSG:4326')
        self.assertEqual(len(world.pixel_geometries(lakes[8])), 2)
        seeds = {8: np.zeros((1, 360), bool)}
        seed_lake_outlets(world, lakes, seeds, None)
        np.testing.assert_array_equal(np.flatnonzero(seeds[8]), [0, 359])

    def test_wide_lake_keeps_exact_outlet_even_outside_the_selected_crop(self):
        x = -100.1
        self.lake = box(x, 0, 179, 1)
        for shore, bounds in ((x, (-101, 0, -100, 1)), (179, (179, 0, 180, 1))):
            with self.subTest(shore=shore):
                lakes = self.read([[(x, .5), (x + .5, .5)]], {'8': [1]}, bounds=bounds)
                self.assertEqual(len(lakes[8]), 1)
                self.assertIn((shore, 0), lakes[8][0].exterior.coords)
                with self.assertRaisesRegex(ValueError, 'expected outlet'):
                    self.read([[(x + .01, .5), (x + .5, .5)]], {'8': [1]}, bounds=bounds)

    def test_an_invalid_lake_still_fails_after_alignment(self):
        self.lake = Polygon([(179, 0), (-180, 1), (179, 1), (-180, 0)])
        with self.assertRaisesRegex(ValueError, 'valid geometry'):
            self.read([self.outflow], {'8': [1]}, bounds=(179, 0, 180, 1))

    def test_date_line_contact_does_not_paint_lake_area_across_the_edge(self):
        grid = TerrainGrid(np.zeros((2, 2)), (-180., .5, 0., 1., 0., -.5), 'EPSG:4326')
        lakes = {8: [box(179.5, 0, 180, 1)], 9: [box(-180, 0, -179.5, 1)]}
        seeds = {group: np.zeros(grid.elevation.shape, bool) for group in lakes}
        seed_lake_outlets(grid, lakes, seeds, None)
        self.assertFalse(seeds[8].any())
        np.testing.assert_array_equal(seeds[9], [[True, False], [True, False]])

    def test_two_outlets_require_one_destination(self):
        ways = [self.outflow, [(1.2, 4), (0, 4)]]
        for outlet in [1, 2]:
            with self.subTest(outlet=outlet):
                self.assertEqual(self.read(ways, {'8': [1, 2]}, outlet=outlet), {8: [self.lake]})
                with self.assertRaisesRegex(ValueError, 'conflicting drainage'):
                    self.read(ways, {'8': [1], '9': [2]}, outlet=outlet)
                with self.assertRaisesRegex(ValueError, 'known drainage'):
                    self.read(ways, {'8': [outlet]}, outlet=outlet)

    def test_downstream_junction_does_not_count_as_a_second_outlet(self):
        branches = [[(7.8, 4), (8, 4), (9, 4)], [(8, 4), (8, 5)]]
        self.assertEqual(self.read(branches, {'8': [1, 2]}), {8: [self.lake]})

    def test_non_outlets(self):
        for path in (
            [(7.81, 4), (9, 4)],
            [(7.8, 1.2), (7.8, 4), (9, 4)],
            [(4, 0), (7.8, 1.2), (9, 4)],
            [(2, 4), (9, 4), (2, 5)],
            [(0, 3), (4, 3), (2, 5), (2, 1)],
        ):
            with self.subTest(path=path), self.assertRaisesRegex(
                ValueError, 'ambiguous lake contact|expected outlet'
            ):
                self.read([path], {'8': [1]})

    def test_source_must_select_a_local_polygon(self):
        for self.lake in (box(10, 10, 11, 11), LineString([(1, 2), (4, 5)])):
            with self.assertRaisesRegex(ValueError, 'one polygon'):
                self.read([self.outflow], {'8': [1]})

    def test_projected_crop_crossing_the_date_line(self):
        grid = TerrainGrid(np.zeros((100, 95)), (620000, 1000, 0, 7100000, 0, -1000), 'EPSG:32660')
        bounds = grid.geographic_bounds()
        self.assertGreater(bounds[0], bounds[2])
        self.lake = box(0, 63.59, 0.08, 63.63)
        with self.assertRaisesRegex(ValueError, 'one polygon'):
            self.read([[(0.08, 63.61), (0.1, 63.61)]], {'8': [1]}, bounds=bounds)
        for longitude in (179.9, -179.9):
            with self.subTest(longitude=longitude):
                self.lake = box(longitude-0.04, 63.59, longitude+0.04, 63.63)
                lakes = self.read(
                    [[(longitude, 63.61), (longitude, 63.65)]], {'8': [1]}, bounds=bounds,
                )
                seeds = {8: np.zeros(grid.elevation.shape, bool)}
                stops = seed_lake_outlets(grid, lakes, seeds, None)
                self.assertTrue(seeds[8].any())
                np.testing.assert_array_equal(stops, seeds[8])

    def test_water_stops_at_the_bank_and_leaves_island_terrain_intact(self):
        self.lake = Polygon(self.lake.exterior, [box(2.5, 2.5, 6.5, 6.5).exterior])
        with self.assertRaisesRegex(ValueError, 'ends on a lake island'):
            self.read([[(1.2, 4), (4, 4)]], {'8': [1]})
        inside_island = [(3, 4), (5, 4)]
        lakes = self.read([self.outflow, inside_island], {'8': [1], '9': [2]})
        grid = TerrainGrid(np.zeros((9, 9)), (0, 1, 0, 9, 0, -1), 'EPSG:4326')
        water = np.zeros((9, 9), bool)
        water[1:8, 1:8] = True
        water[3:6, 3:6] = False
        coast = np.zeros_like(water)
        coast[0] = True
        seeds = {8: np.zeros_like(water), 9: np.zeros_like(water)}
        seeds[9][4, 4] = True
        stops = seed_lake_outlets(grid, lakes, seeds, coast)
        np.testing.assert_array_equal(stops, water | coast)
        np.testing.assert_array_equal(seeds[8], water)
        self.assertEqual(coast.sum(), 9)
        self.assertEqual(seeds[9].sum(), 1)
        other = {8: [box(10, 10, 12, 12)]}
        self.assertIsNone(seed_lake_outlets(grid, other, seeds, None))
        # Two lakes drain to different basins inside the same terrain crop.
        lakes[9] = [box(4.2, 4.2, 4.8, 4.8)]
        both = seed_lake_outlets(grid, lakes, seeds, None)
        np.testing.assert_array_equal(both, water | seeds[9])
        self.assertFalse(seeds[8][4, 4])
        with self.assertRaisesRegex(ValueError, 'coastal outlets'):
            seed_lake_outlets(grid, lakes, seeds, water)
        seeds[9][1, 1] = True
        with self.assertRaisesRegex(ValueError, 'another drainage'):
            seed_lake_outlets(grid, lakes, seeds, None)
