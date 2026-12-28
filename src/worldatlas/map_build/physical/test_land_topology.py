"""Check vector connectivity with exact shapes smaller than the sample spacing."""

import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import shapely as shp

from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.grid import Grid, GridWindow
from worldatlas.map_build.execution.runtime import RunLock
from worldatlas.map_build.execution.timing import Timing
from worldatlas.map_build.physical import components
from worldatlas.map_build.physical.land_tiles import (
    SOURCE_INDEX,
    TILE_SIDE,
    LandMasks,
    LandSources,
    index_tile_sources,
    save_tile,
)
from worldatlas.map_build.physical.land_topology import (
    Borders,
    LandTile,
    _coverage,
    _overlaps,
    label_land,
    polygon_contacts,
)
from worldatlas.map_build.physical.sources import create_mask
from worldatlas.map_build.test_support import physical_mask
from worldatlas.shared.files import pin_file


class LandTopologyTests(unittest.TestCase):
    grid = Grid(360, 180, 1)

    def sample(self, land, water=()):
        mask = physical_mask(self.grid, self.grid.bounds, land, water)
        labels, _, _ = LandTile(
            self.grid, self.grid.bounds, shp.STRtree(land)
        ).components(shp.STRtree(water), mask=mask)
        return labels

    def test_cut_blocks_only_the_intervals_it_follows_on_a_tile_edge(self):
        box = shp.box(0, 0, 10, 10)
        parts = np.array([shp.box(0, 0, 4, 6), shp.box(0, 7, 4, 10)])
        # Two blocked intervals in one ring and a point on another ring.
        cuts = shp.MultiLineString([
            [(0, 1), (0, 2)], [(0, 3), (0, 5)], [(-1, 8), (1, 8)]
        ])
        edges = polygon_contacts(parts, box, cuts=cuts)
        self.assertEqual(edges.west, [(0, 1, 1), (2, 3, 1), (5, 6, 1), (7, 10, 2)])
        self.assertEqual(edges.south, [(0, 4, 1)])
        self.assertEqual(edges.north, [(0, 4, 2)])

    def test_mask_preserves_the_island_inside_a_lake_and_the_unsampled_bridge(self):
        west = shp.box(-66, -60, -56, -47)
        east = shp.box(80, -60, 86, -50)
        neck = shp.box(-57, -55.2, 81, -55.1)
        island = shp.box(-64, -54, -62, -51)
        lake = shp.box(-65, -57, -60, -49).difference(island)
        land = [west, neck, east]
        tile = LandTile(self.grid, self.grid.bounds, shp.STRtree(land))
        mask = physical_mask(self.grid, self.grid.bounds, land, [lake])
        labels, total, _ = tile.components(shp.STRtree([lake]), mask=mask)
        coast = physical_mask(self.grid, self.grid.bounds, land)
        landmass, total_landmasses, _ = tile.components(None, mask=coast)
        self.assertEqual(total_landmasses, 1)
        self.assertEqual(landmass[142, 117], landmass[144, 261])
        self.assertEqual(total, 2)
        np.testing.assert_array_equal(labels != 0, mask)
        self.assertEqual(labels[144, 121], labels[144, 261])
        self.assertNotEqual(labels[142, 117], labels[144, 261])
        self.assertGreater(labels[142, 117], 0)
        self.assertEqual(labels[140, 118], 0)

    def test_rounding_at_a_river_edge_cannot_move_a_cell_to_another_island(self):
        # The centre (-149.5, -82.5) lies on the triangular island's edge.
        # Clipping the triangle at the river shifts that edge by roundoff.
        other = shp.Point(-158, -82).buffer(1.5)
        island = shp.Polygon([(-152, -87), (-153, -76), (-147, -78)])
        river = shp.Polygon([(-156, -82), (-145, -81), (-145, -72), (-156, -72)])
        window = self.grid.bounds
        mask = physical_mask(self.grid, window, [other, island], [river])
        self.assertTrue(mask[172, 30])
        labels, _, _ = LandTile(
            self.grid, window, shp.STRtree([other, island])
        ).components(
            shp.STRtree([river]),
            mask=mask,
        )
        self.assertNotEqual(labels[172, 30], 0)
        self.assertEqual(labels[172, 30], labels[172, 29])
        self.assertNotEqual(labels[172, 30], labels[172, 22])

    def test_two_islands_in_one_cell_use_the_unique_shore_at_its_centre(self):
        window = GridWindow(180, 181, 89, 90)
        west = shp.box(0, 0, 0.5, 1)
        east = shp.box(0.85, 0.25, 0.95, 0.75)
        mask = physical_mask(self.grid, window, [west, east])
        self.assertTrue(mask[0, 0])
        for parts, expected in [([west, east], 1), ([east, west], 2)]:
            labels = label_land(np.array(parts), self.grid, window, mask, {})
            self.assertEqual(labels.tolist(), [[expected]])

    def test_shore_choice_is_independent_of_vertex_count_and_polygon_order(self):
        # Only the east bank touches the centre. Converting both polygons to
        # pixel coordinates can round the west bank onto that same centre.
        window = GridWindow(178, 183, 87, 92)
        west = shp.box(-1, -1, np.nextafter(0.5, 0), 2)
        east = shp.box(0.5, -1, 2, 2)
        mask = physical_mask(self.grid, window, [west, east])
        self.assertTrue(mask[2, 2])
        for a, b in [
            (shp.segmentize(west, 0.25), east),
            (west, shp.segmentize(east, 0.25)),
        ]:
            for parts, expected in [([a, b], 2), ([b, a], 1)]:
                labels = label_land(np.array(parts), self.grid, window, mask, {})
                self.assertEqual(labels[2, 2], expected)

    def test_cut_hits_only_apply_to_masked_cells(self):
        window = GridWindow(180, 181, 89, 91)
        parts = np.array([shp.box(0, -1, 0.5, 1), shp.box(0.5, -1, 1, 1)])
        mask = np.array([[1], [0]], dtype=np.int8)
        labels = label_land(parts, self.grid, window, mask, {(0, 0): 1, (1, 0): 1})
        self.assertEqual(labels.tolist(), [[1], [0]])
        self.assertEqual(mask.tolist(), [[1], [0]])

    def test_shore_cell_requires_a_unique_nearest_local_polygon(self):
        window = GridWindow(180, 181, 89, 90)
        left = shp.box(0, 0, 0.25, 1)
        right = shp.box(0.75, 0, 1, 1)
        touches = shp.box(1, 0, 2, 1)
        mask = np.ones((1, 1), dtype=bool)
        # Only area overlap counts. Touching the side does not qualify.
        labels = label_land(np.array([left, touches]), self.grid, window, mask, {})
        self.assertEqual(labels.tolist(), [[1]])
        # Roundoff can move the original edge just past the centre.
        near = shp.box(0, 0, np.nextafter(0.5, 0), 1)
        labels = label_land(np.array([near, right]), self.grid, window, mask, {})
        self.assertEqual(labels.tolist(), [[1]])
        with self.assertRaisesRegex(ValueError, 'unique land polygon at cell 180,89'):
            label_land(np.array([left, right]), self.grid, window, mask, {})

    def test_completely_submerged_land_has_no_dry_component(self):
        land = shp.box(-50, -5, -45, 5)
        self.assertFalse(self.sample([land], [land]).any())

    def test_unsampled_bridge_spans_an_entire_tile(self):
        a, b = shp.box(-60, -60, -55, -50), shp.box(80, -60, 86, -50)
        bridge = shp.box(-56, -55.2, 81, -55.1)
        labels = self.sample([a, b, bridge])
        self.assertFalse(labels[:, 128:256].any())
        self.assertEqual(labels[144, 121], labels[144, 261])
        self.assertGreater(labels[144, 121], 0)
        channel = shp.box(60.1, -60, 60.2, -50)
        cut = self.sample([a, bridge, b], [channel])
        np.testing.assert_array_equal(labels != 0, cut != 0)
        self.assertNotEqual(cut[144, 121], cut[144, 261])

    def test_invisible_channel_between_adjacent_land_centres(self):
        land = shp.box(-55, -41, -49, -35)
        labels = self.sample([land], [shp.box(-52.1, -42, -51.9, -34)])
        self.assertTrue(labels[125:131, 125:131].all())
        self.assertNotEqual(labels[127, 127], labels[127, 128])
        self.assertEqual(labels[127, 128], labels[128, 128])

    def test_point_contact_and_partial_intervals(self):
        self.assertEqual(list(_overlaps([(0, 1, 1)], [(1, 2, 2)])), [])
        self.assertEqual(
            list(_overlaps([(0, 4, 1)], [(0, 1, 2), (2, 5, 3)])), [(1, 2), (1, 3)]
        )
        labels = self.sample([shp.box(-55, -41, -52, -38), shp.box(-52, -38, -49, -35)])
        self.assertNotEqual(labels[128, 127], labels[127, 128])

    def test_only_isolated_interior_lakes_can_skip_the_connectivity_overlay(self):
        land = shp.box(0, 0, 20, 20)
        lake = shp.box(1, 1, 3, 3)
        contact = shp.box(4, 1, 6, 3)
        neighbour = shp.box(6, 3, 7, 5)
        channel = shp.box(8, 0, 9, 20)
        island = shp.box(10, 1, 13, 5).difference(shp.box(11, 2, 12, 3))
        multiple = shp.MultiPolygon([shp.box(14, 1, 15, 2), island])
        required = [contact, neighbour, channel, multiple]
        water = shp.STRtree([lake, *required])
        self.assertTrue(
            _coverage(water, land, masked_land=land).equals(shp.union_all(required))
        )
        self.assertTrue(_coverage(water, land).covers(lake))
        self.assertTrue(
            _coverage(shp.STRtree([island]), land, masked_land=land).equals(island)
        )

    def test_river_envelope_does_not_make_an_isolated_lake_a_channel(self):
        land = shp.box(0, 0, 10, 10)
        river = shp.Polygon([(0, 0), (1, 0), (10, 9), (10, 10)])
        lake = shp.box(6, 2, 7, 3)
        water = shp.STRtree([river, lake])
        self.assertTrue(_coverage(water, land, masked_land=land).equals(river))
        self.assertTrue(_coverage(water, land).covers(lake))

    def test_invalid_fast_clip_retries_original_geometry(self):
        box = shp.box(0, 0, 4, 4)
        source = shp.box(-1, -1, 2, 3)
        broken = shp.Polygon([(0, 0), (2, 3), (0, 3), (2, 0)])
        with patch.object(shp, 'clip_by_rect', return_value=np.array([broken])):
            self.assertTrue(
                _coverage(shp.STRtree([source]), box).equals(shp.box(0, 0, 2, 3))
            )

    def test_unsampled_strip_leaves_no_phantom_land(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ('dry-land', 'landmass'):
            np.savez_compressed(
                root / f"{name}-0.npz",
                runs=np.empty((4, 0), dtype="u4"),
                count=1,
                west=[],
                south=[],
                east=[],
                north=[],
            )
        output = root / "components"
        grid = Grid(4, 1, 90)
        output.mkdir()
        components.pack_tiles(root, [0], output)
        components.write_world_grid(grid, output / 'dry-land.zip', output / 'dry-land')
        with ComponentGrid(output / "dry-land", grid) as land:
            self.assertEqual(land.cell_counts_by_component, {})

    def test_index_preserves_filtered_row_addresses_and_skips_ocean_tiles(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        grid = Grid(2560, 12, 360 / 2560)
        land = root / 'land.geojson'
        land.write_text(shp.to_geojson(shp.box(-180, 89, -170, 90)))
        coastline = [{'dataset': str(land), 'where': None}]
        path = root / 'rivers.parquet'
        a, b = shp.box(-178, 89, -177, 90), shp.box(-175, 89, -174, 90)
        outside = shp.box(176, 89, 177, 90)
        pq.write_table(
            pa.table(
                {
                    'subtype': ['ocean', 'river', 'lake', 'river'],
                    'geometry': [b.wkb, a.wkb, b.wkb, outside.wkb],
                }
            ),
            path,
            row_group_size=2,
        )
        timing = self.enterContext(closing(Timing(root / 'events')))
        lock = self.enterContext(closing(RunLock(root / 'lock')))
        keys = index_tile_sources(
            grid, root, root / SOURCE_INDEX, coastline, [path], 1, timing, 1, lock
        )
        self.assertEqual(keys, [0])

        def get_file(i):
            self.assertEqual(i, 0)
            return path

        sources = LandSources(root / SOURCE_INDEX, coastline, get_file)
        with (
            np.load(root / SOURCE_INDEX) as tiles,
            sources.open_tiles() as reader,
            sources._replace(water=None).open_tiles() as land_only,
        ):
            records = tiles['0']
            coast = reader.coastline_polygons(records)
            water = reader.water_index(records)
            self.assertEqual(list(water.geometries), [a, b])
            with (
                patch('worldatlas.map_build.physical.land_tiles.open_coastline_layer') as reopen,
                patch.object(Path, 'open') as reread,
            ):
                np.testing.assert_array_equal(reader.coastline_polygons(records), coast)
                self.assertEqual(list(reader.water_index(records).geometries), [a, b])
                reopen.assert_not_called()
                reread.assert_not_called()
            for rows in (records, records[:, :1]):
                polygons = land_only.coastline_polygons(rows)
                np.testing.assert_array_equal(polygons, coast)
                self.assertIsNone(land_only.water_index(rows))
            # An extra scope polygon can extend into a tile without coastal land.
            polygons = reader.coastline_polygons(records[:, :0])
            self.assertEqual(len(polygons), 0)
            self.assertIsNone(reader.water_index(records[:, :0]))

    def test_pack_tiles_preserves_map_order_across_a_shared_edge(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        grid = Grid(2 * TILE_SIDE, 1, 180 / TILE_SIDE)
        edge = [(grid.north - grid.step, grid.north, 1)]
        west = np.zeros((1, TILE_SIDE), np.int32)
        west[0, -1] = 1
        for name in ('dry-land', 'landmass'):
            save_tile(root / f'{name}-0.npz', west, 1, Borders([], [], edge, []))
            save_tile(
                root / f'{name}-1.npz', west[:, ::-1], 1, Borders(edge, [], [], [])
            )
        components.pack_tiles(root, [1, 0], root)
        for name in ('dry-land', 'landmass'):
            with ZipFile(root / f'{name}.zip') as archive:
                self.assertEqual(archive.namelist(), ['0.npz', '1.npz'])
        components.write_world_grid(grid, root / 'dry-land.zip', root / 'world')
        with ComponentGrid(root / 'world', grid) as world:
            self.assertEqual(world.row(0).tolist(), [[TILE_SIDE - 1, TILE_SIDE + 1, 0]])

    def test_a_local_tile_can_split_but_does_not_change_the_shared_grid(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        grid = Grid(4, 1, 90)
        borders = Borders([], [], [], [])
        for name in ('dry-land', 'landmass'):
            save_tile(root / f'{name}-0.npz', np.ones((1, 4), np.int32), 1, borders)
        components.pack_tiles(root, [0], root)
        patches = root / 'changed'
        patches.mkdir()
        save_tile(patches / '0.npz', np.array([[1, 1, 2, 2]]), 2, borders)
        with ZipFile(root / 'dry-land.zip') as archive:
            components.write_component_grid(
                grid, archive, {0: patches / '0.npz'}, [0], root / 'local'
            )
        components.write_world_grid(grid, root / 'dry-land.zip', root / 'world')
        with (
            ComponentGrid(root / 'local', grid) as local,
            ComponentGrid(root / 'world', grid) as world,
        ):
            self.assertEqual(local.cell_counts_by_component, {0: 2, 1: 2})
            self.assertEqual(world.cell_counts_by_component, {0: 4})

    def test_real_inputs_parallel_and_serial_agree_including_wrap(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        timing = self.enterContext(closing(Timing(root / 'events')))
        lock = self.enterContext(closing(RunLock(root / 'lock')))
        grid = Grid(2560, 12, 360 / 2560)
        land = root / 'land.geojson'
        # The first and last polygons meet across the seam. A river through
        # the western one separates dry land but leaves one landmass.
        submerged = shp.box(0, 89, 1, 90)
        features = [
            submerged,
            shp.box(-180, 89, -170, 90),
            shp.box(175, 89, 180, 90),
            shp.box(-10, 89, -9.99, 89.01),
        ]
        land.write_text(
            json.dumps(
                {
                    'type': 'FeatureCollection',
                    'features': [
                        {
                            'type': 'Feature',
                            'properties': {},
                            'geometry': shp.geometry.mapping(geom),
                        }
                        for geom in features
                    ],
                }
            )
        )
        path = root / 'rivers.parquet'
        river = shp.box(-177.01, 88, -177, 90)
        pq.write_table(
            pa.table(
                {
                    'subtype': ['river', 'ocean', 'lake', 'lake'],
                    'geometry': [
                        river.wkb,
                        shp.box(-180, 88, 180, 90).wkb,
                        shp.Point(-175, 89).wkb,
                        submerged.wkb,
                    ],
                }
            ),
            path,
        )

        def make_mask(name, water):
            raster = root / f'{name}.tif'
            mask = physical_mask(grid, grid.bounds, features, water)
            with create_mask(raster, grid) as dataset:
                dataset.GetRasterBand(1).WriteArray(mask.astype(np.uint8))
            return pin_file(raster), int(np.count_nonzero(mask))

        dry, _ = make_mask("dry-land", [river, submerged])
        landmass, landmass_cells = make_mask("landmass", [])
        masks = LandMasks(dry, landmass)

        def build(directory, workers=1):
            components.build(
                grid,
                directory,
                [{'dataset': str(land), 'where': None}],
                [path],
                masks,
                1,
                workers,
                timing,
                lock,
                landmass_cells=landmass_cells,
            )

        for n in (1, 2):
            directory = root / str(n)
            build(directory, n)
            self.assertFalse((root / f'.{n}-work').exists())
            for name in ('dry-land', 'landmass'):
                components.write_world_grid(
                    grid, directory / f'{name}.zip', directory / name
                )
            with (
                ComponentGrid(directory / 'dry-land', grid) as dry_land,
                ComponentGrid(directory / 'landmass', grid) as landmass,
            ):
                self.assertEqual(len(dry_land.cell_counts_by_component), 2)
                self.assertEqual(len(landmass.cell_counts_by_component), 2)
                self.assertEqual(
                    dry_land.component_id_at_cell(0, 1),
                    dry_land.component_id_at_cell(grid.width - 1, 1),
                )
                self.assertNotEqual(
                    dry_land.component_id_at_cell(0, 1),
                    dry_land.component_id_at_cell(45, 1),
                )

        def missing_tile(*args):
            return [key for key in index_tile_sources(*args) if key != 1]

        # Removing the middle tile loses a landmass but no dry cells.
        with patch.object(components, "index_tile_sources", missing_tile):
            with self.assertRaisesRegex(ValueError, "cover all landmass cells"):
                build(root / "missing")

        # Move one dry cell to water while keeping the total unchanged.
        original = LandTile.components

        def misplaced(tile, water, **kwargs):
            labels, count, edges = original(tile, water, **kwargs)
            return np.roll(labels, 1, axis=1), count, edges

        with patch.object(LandTile, "components", misplaced):
            with self.assertRaisesRegex(ValueError, "physical mask in tile"):
                build(root / "mismatch")
        for file in (root / '1').rglob('*'):
            if not file.is_file():
                continue
            self.assertEqual(
                file.read_bytes(),
                (root / '2' / file.relative_to(root / '1')).read_bytes(),
            )
