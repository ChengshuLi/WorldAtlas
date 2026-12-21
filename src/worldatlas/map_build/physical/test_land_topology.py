"""Check vector connectivity with exact shapes smaller than the sample spacing."""

import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import shapely as shp

from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import write_layer
from worldatlas.map_build.execution.runtime import RunLock
from worldatlas.map_build.execution.timing import Timing
from worldatlas.map_build.physical import components
from worldatlas.map_build.physical.land_topology import (
    Window,
    _coverage,
    _overlaps,
    land_tile,
)


class LandTopologyTests(unittest.TestCase):
    grid = Grid(360, 180, 1)

    def sample(self, land, water=()):
        labels, _, _ = land_tile(
            self.grid, Window(*self.grid.bounds), shp.STRtree(land), shp.STRtree(water)
        )
        return labels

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
        for name in ('land', 'coast'):
            np.savez_compressed(
                root / f"{name}-0.npz",
                labels=np.zeros((1, 4), dtype="i4"),
                count=1,
                west=[],
                south=[],
                east=[],
                north=[],
            )
        output = root / "components"
        grid = Grid(4, 1, 90)
        components.write_components(grid, root, [0], output)
        with ComponentGrid(output / "land", grid) as land:
            self.assertEqual(land.cell_counts_by_component, {})

    def test_real_inputs_parallel_and_serial_agree_including_wrap(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        timing = self.enterContext(closing(Timing(root / 'events')))
        lock = self.enterContext(closing(RunLock(root / 'lock')))
        grid = Grid(2560, 12, 360 / 2560)
        land = root / 'land.geojson'
        # The first and last polygons meet across the seam. A river through
        # the western one separates dry land but leaves one coastal footprint.
        features = [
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
        pq.write_table(
            pa.table(
                {
                    'subtype': ['river', 'ocean', 'lake'],
                    'geometry': [
                        shp.box(-177.01, 88, -177, 90).wkb,
                        shp.box(-180, 88, 180, 90).wkb,
                        shp.Point(-175, 89).wkb,
                    ],
                }
            ),
            path,
        )
        for n in (1, 2):
            directory = root / str(n)
            components.build(
                grid,
                directory,
                [{'dataset': str(land), 'where': None}],
                [path],
                1,
                n,
                timing,
                lock,
            )
            self.assertFalse((root / f'.{n}-work').exists())
            with (
                ComponentGrid(directory / 'land', grid) as dry,
                ComponentGrid(directory / 'coast', grid) as coast,
            ):
                self.assertEqual(len(dry.cell_counts_by_component), 2)
                self.assertEqual(len(coast.cell_counts_by_component), 1)
                self.assertEqual(
                    dry.component_id_at_cell(0, 1),
                    dry.component_id_at_cell(grid.width - 1, 1),
                )
                self.assertNotEqual(
                    dry.component_id_at_cell(0, 1), dry.component_id_at_cell(45, 1)
                )
        mask = root / "water-only"
        write_layer(mask, grid, ((y, [(0, grid.width, 1)]) for y in range(grid.height)))
        with self.assertRaisesRegex(ValueError, "physical grid at row 0"):
            components.verify_coverage(grid, root / "1", mask)
        for file in (root / '1').glob('*/*'):
            self.assertEqual(
                file.read_bytes(),
                (root / '2' / file.relative_to(root / '1')).read_bytes(),
            )
