import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import shapely as sh
from osgeo import gdal

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import patch_rows, write_layer
from worldatlas.map_build.physical import land_links as links


class LandLinkTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.grid = Grid(36, 12, 10.0)
        self.coast = gdal.GetDriverByName('MEM').Create('', 36, 12, 1, gdal.GDT_Byte)
        self.coast.GetRasterBand(1).Fill(1)

    def make_links(self, dry, *, bbox=True):
        wet = sh.difference(sh.box(-180, -30, 180, 90), dry)
        x, y = np.meshgrid(
            self.grid.longitude(np.arange(36)), self.grid.latitude(np.arange(12))
        )
        values = np.where(sh.contains_xy(dry, x, y), 17, 1).astype('u4')
        physical = self.root / 'physical'
        write_layer(
            physical, self.grid, patch_rows(values, self.grid.bounds, self.grid)
        )
        source = self.root / 'water.parquet'
        data = {'geometry': [wet.wkb, dry.wkb], 'subtype': ['river', 'physical']}
        if bbox:
            data['bbox'] = [
                dict(zip(('xmin', 'ymin', 'xmax', 'ymax'), s.bounds))
                for s in (wet, dry)
            ]
        pq.write_table(pa.table(data), source)
        return links.land_links(self.grid, physical, self.coast, [source], 2).tolist()

    def test_diagonal_strip_has_a_dry_path(self):
        self.assertEqual(
            self.make_links(sh.LineString([(-155, 65), (-145, 55)]).buffer(2)),
            [[2, 2, 3, 3], [3, 3, 2, 2]],
        )

    def test_water_features_form_one_barrier_together(self):
        box = sh.box(0, 0, 10, 10)
        water = sh.STRtree([sh.box(4, -1, 6, 6), sh.box(4, 5, 6, 11)])
        parts, indices = links._dry_parts(np.array([box]), water)
        self.assertEqual(indices.tolist(), [0, 0])
        self.assertEqual(sh.area(parts).tolist(), [40, 40])

    def test_missing_water_does_not_prove_continuity(self):
        with patch.object(links, "_water_polygons", return_value=[]):
            self.assertEqual(
                self.make_links(sh.LineString([(-155, 65), (-145, 55)]).buffer(2)), []
            )

    def test_channel_between_diagonal_cells_stays_open(self):
        self.assertEqual(
            self.make_links(
                sh.MultiPoint([(-155, 65), (-145, 55)]).buffer(2), bbox=False
            ),
            [],
        )

    def test_curved_dry_route_can_miss_the_intermediate_center(self):
        path = sh.LineString([(-155, 65), (-145, 69), (-135, 65)]).buffer(0.7)
        self.assertEqual(self.make_links(path), [[2, 2, 4, 2], [4, 2, 2, 2]])

    def test_one_component_spanning_separate_source_islands_is_ambiguous(self):
        strip = sh.LineString([(-155, 65), (-145, 55)]).buffer(2)
        separate = sh.Point(-165, 65).buffer(2)
        self.assertEqual(self.make_links(strip.union(separate)), [[3, 3, 2, 2]])

    def test_no_crossing_an_ocean_cell(self):
        self.coast.GetRasterBand(1).WriteArray(np.zeros((1, 1), dtype='u1'), 3, 2)
        path = sh.LineString([(-155, 65), (-145, 69), (-135, 65)]).buffer(0.7)
        self.assertEqual(self.make_links(path), [])

    def test_mask_read_failure(self):
        with self.assertRaisesRegex(ValueError, "coastline mask"):
            list(
                links._inland_pairs(
                    Mock(grid=self.grid),
                    Mock(ReadAsArray=Mock(return_value=None)),
                    np.zeros(1, bool),
                )
            )

    def test_invalid_fast_clip_retries_with_original_water_shape(self):
        box = sh.box(0, 0, 10, 10)
        water = sh.STRtree([sh.box(4, -1, 6, 11)])
        bow = sh.Polygon([(0, 0), (1, 1), (1, 0), (0, 1)])
        with patch.object(sh, "clip_by_rect", return_value=np.array([bow])):
            parts, index = links._dry_parts(np.array([box]), water)
        self.assertEqual(index.tolist(), [0, 0])
        self.assertEqual(sh.area(parts).tolist(), [40, 40])
