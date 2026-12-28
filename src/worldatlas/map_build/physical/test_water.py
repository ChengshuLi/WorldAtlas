import hashlib
import json
import struct
import tempfile
import unittest
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import ctypes
import subprocess
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from pydantic import TypeAdapter
from osgeo import gdal, ogr
from shapely import box, contains_xy, from_wkb, to_wkb
from worldatlas.geodesy.ogr import PolygonStrips
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.inputs.configuration import WaterSettings
from worldatlas.map_build.execution.runtime import RunFilePins
from worldatlas.map_build.physical import water as build
from worldatlas.shared.text import UNICODE_WHITESPACE
from worldatlas.map_build.physical import water_batch
from worldatlas.map_build.physical.sources import create_mask
from worldatlas.map_build.physical.water_batch import WaterBatch
from worldatlas.shared.files import sha256_file


class WaterShardTests(unittest.TestCase):
    def test_arrow_policy_handles_whitespace_and_dictionary_strings(self):
        values = [
            'ocean',
            'physical',
            'lake',
            ' ocean ',
            '',
            None,
            *UNICODE_WHITESPACE,
            '\x1c\x1d\x1e\x1f',
            '\u2000\u3000',
            '\u200blake',
            '\u200b',
        ]
        expected = [
            False, False, True, True, False, False,
            *([False] * len(UNICODE_WHITESPACE)),
            True, False, True, True,
        ]
        for array in (pa.array(values), pa.array(values).dictionary_encode()):
            eligible, missing, excluded = build.classify_water_subtypes(array)
            self.assertEqual(eligible.tolist(), expected)
            self.assertEqual(missing, len(UNICODE_WHITESPACE) + 3)
            self.assertEqual(excluded, 2)
        eligible, _, _ = build.classify_water_subtypes(pa.array([1, 2, None]))
        self.assertEqual(eligible.tolist(), [0, 0, 0])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)
        self.inputs = self.path / 'inputs'
        self.inputs.mkdir()
        self.grid = Grid(32, 16, 11.25)
        cfg = {
            'schema': 'water-shard-candidate-v2',
            'tile_size': 4,
            'selection_notes': 'synthetic test',
        }
        self.config = self.inputs / 'config.json'
        self.config.write_text(json.dumps(cfg))

    def tearDown(self):
        self.tmp.cleanup()

    def rasterize(self, source, digest, output, config, grid, batch_size=None, **kwargs):
        settings = json.loads(config.read_bytes())
        reserve = settings.pop('minimum_free_bytes', 0)
        if batch_size is not None:
            settings['batch_size'] = batch_size
        return build.run(
            source, digest, output, sha256_file(config), grid,
            settings=TypeAdapter(WaterSettings).validate_python(settings, strict=True),
            minimum_free_bytes=reserve, files=RunFilePins(), **kwargs,
        )

    def fixture(self):
        def wkt(s):
            return bytes(ogr.CreateGeometryFromWkt(s).ExportToWkb())

        osm = [{'property': '', 'dataset': 'OpenStreetMap'}]
        alt = [{'property': '', 'dataset': 'Other'}]
        polygon = wkt('POLYGON ((-170 80,-120 80,-120 40,-170 40,-170 80))')
        rows = [
            {'id': 'lake', 'subtype': 'lake', 'class': 'lake', 'sources': osm, 'geometry': polygon},
            {
                'id': 'ocean',
                'subtype': 'ocean',
                'class': 'ocean',
                'sources': osm,
                'geometry': polygon,
            },
            {
                'id': 'label',
                'subtype': 'physical',
                'class': 'bay',
                'sources': osm,
                'geometry': polygon,
            },
            {'id': 'other', 'subtype': 'lake', 'class': 'sea', 'sources': alt, 'geometry': polygon},
            {
                'id': 'line',
                'subtype': 'river',
                'class': 'river',
                'sources': osm,
                'geometry': wkt('LINESTRING (-170 80,-120 40)'),
            },
            {
                'id': 'pool',
                'subtype': 'human_made',
                'class': 'swimming_pool',
                'sources': osm,
                'geometry': polygon,
            },
        ]
        table = pa.Table.from_pylist(rows).replace_schema_metadata(
            {
                b'geo': json.dumps(
                    {'primary_column': 'geometry', 'columns': {'geometry': {'encoding': 'WKB'}}}
                ).encode()
            }
        )
        p = self.inputs / 'water.parquet'
        pq.write_table(table, p)
        return p, hashlib.sha256(p.read_bytes()).hexdigest()

    def test_policy_and_batch_invariance(self):
        p, digest = self.fixture()
        for n in (1, 10):
            out = self.path / f'o{n}'
            mask, rasterizer = self.rasterize(p, digest, out, self.config, self.grid, n)
            report_path = out / 'report.json'
            report = json.loads(report_path.read_text())
            self.assertEqual(mask['sha256'], report['output_sha256'])
            self.assertEqual(mask['report']['sha256'], sha256_file(report_path))
            self.assertEqual(
                rasterizer, (report['script_sha256'], report['gdal_kernel']['binding_sha256'])
            )
            self.assertEqual(report['policy'], {'method': 'overture-inland-subtype-v1'})
            self.assertEqual(report['tile_size'], 4)
            self.assertEqual(report['counts']['polygons'], 3)
            self.assertEqual(report['counts']['excluded_classification'], 2)
            self.assertEqual(report['counts']['non_polygon'], 1)
            self.assertNotIn('no_selected_geometry_provenance', report['counts'])
            self.assertEqual(report['status'], 'candidate-only')
        a = gdal.Open(str(self.path / 'o1/water.tif')).ReadAsArray()
        b = gdal.Open(str(self.path / 'o10/water.tif')).ReadAsArray()
        np.testing.assert_array_equal(a, b)
        self.assertGreater(a.sum(), 0)
        self.assertLess(a.sum(), a.size)
        target = gdal.GetDriverByName('MEM').Create('', 32, 16, 1, gdal.GDT_Byte)
        target.SetGeoTransform((-180, 11.25, 0, 90, 0, -11.25))
        ds = ogr.GetDriverByName('Memory').CreateDataSource('')
        layer = ds.CreateLayer('x', geom_type=ogr.wkbPolygon)
        feat = ogr.Feature(layer.GetLayerDefn())
        feat.SetGeometry(
            ogr.CreateGeometryFromWkt('POLYGON ((-170 80,-120 80,-120 40,-170 40,-170 80))')
        )
        layer.CreateFeature(feat)
        gdal.RasterizeLayer(target, [1], layer, burn_values=[1])
        np.testing.assert_array_equal(a, target.ReadAsArray())

    def test_water_mask_with_holes_edges_and_nonpolygons(self):
        p, _ = self.fixture()
        table = pq.read_table(p)
        rows = table.to_pylist()
        geometries = [
            'POLYGON ((-180 90,-180 45,-135 45,-135 90,-180 90))',
            'POLYGON ((-174.375 84.375,-174.375 50.625,-140.625 50.625,-140.625 84.375,-174.375 84.375))',
            'POLYGON ((-180 90,0 90,0 -45,-180 -45,-180 90),(-135 45,-135 0,-90 0,-90 45,-135 45))',
            'MULTIPOLYGON (((-170 75,-160 75,-160 65,-170 65,-170 75)),((170 75,180 75,180 65,170 65,170 75)))',
            'POLYGON Z ((-160 60 1,-150 60 2,-150 50 3,-160 50 4,-160 60 1))',
            'POLYGON ((200 80,210 80,210 70,200 70,200 80))',
            'POINT (0 0)',
            'LINESTRING (-180 90,180 -45)',
            'GEOMETRYCOLLECTION (POINT (0 0))',
        ]
        for i, wkt in enumerate(geometries):
            rows.append(
                {
                    'id': str(i),
                    'subtype': 'lake',
                    'geometry': bytes(ogr.CreateGeometryFromWkt(wkt).ExportToWkb()),
                }
            )
        rng = np.random.default_rng(714)
        for i in range(100):
            x, y = rng.uniform(-200, 180), rng.uniform(-60, 95)
            w, h = rng.uniform(0.001, 80), rng.uniform(0.001, 60)
            geom = ogr.CreateGeometryFromWkt(
                f'POLYGON (({x} {y},{x+w} {y},{x+w} {y-h},{x} {y-h},{x} {y}))'
            )
            rows.append(
                {'id': f'random-{i}', 'subtype': 'lake', 'geometry': bytes(geom.ExportToWkb())}
            )
        table = pa.Table.from_pylist(rows).replace_schema_metadata(table.schema.metadata)
        pq.write_table(table, p)
        digest = sha256_file(p)
        out = self.path / 'water'
        self.rasterize(p, digest, out, self.config, self.grid, 17)
        report = json.loads((out / 'report.json').read_text())
        self.assertEqual(report['counts'], {
            'rows': 115, 'polygons': 109, 'excluded_classification': 2, 'non_polygon': 4,
        })
        # The expected wet column ranges are half-open and ordered by grid row.
        wet_columns_by_row = [
            [(0, 18), (20, 27)],
            [(0, 29), (31, 32)],
            [(0, 19), (20, 29)],
            [(0, 29)],
            [(0, 4), (5, 6), (8, 31)],
            [(0, 6), (8, 32)],
            [(0, 7), (8, 32)],
            [(0, 7), (8, 32)],
            *([[(0, 32)]] * 4),
            [(0, 4), (6, 11), (12, 21), (22, 23), (26, 32)],
            [(0, 4), (6, 32)],
            [(0, 4), (6, 21), (24, 32)],
            [(0, 1), (3, 4), (7, 16), (17, 18), (26, 27)],
        ]
        expected = np.zeros((self.grid.height, self.grid.width), dtype=np.uint8)
        for row, wet_columns in enumerate(wet_columns_by_row):
            for start, stop in wet_columns:
                expected[row, start:stop] = 1
        np.testing.assert_array_equal(
            gdal.Open(str(out / 'water.tif')).ReadAsArray(), expected
        )

    def test_gdal_arrow_slices_large_offsets_and_validity_bitmap(self):
        out = self.path / 'kernel'
        out.mkdir()
        kernel = WaterBatch()
        polygon = bytes(
            ogr.CreateGeometryFromWkt(
                'POLYGON ((-180 90,-135 90,-135 45,-180 45,-180 90))'
            ).ExportToWkb()
        )
        for dtype in (pa.binary(), pa.large_binary()):
            geometry = pa.array(
                [polygon, None, polygon, None, polygon], type=dtype
            ).slice(2, 3)
            raster = gdal.GetDriverByName('MEM').Create('', 8, 4, 1, gdal.GDT_Byte)
            raster.SetGeoTransform((-180, 45, 0, 90, 0, -45))
            status, failed = kernel.burn(
                raster, geometry, [1, 0, 1], Grid(8, 4, 45), 4
            )
            self.assertIsNone(failed)
            self.assertEqual(status.tolist(), [1, 0, 1])
            self.assertEqual(int(raster.ReadAsArray().sum()), 1)
            status, failed = kernel.burn(
                raster, geometry, [1, 1, 1], Grid(8, 4, 45), 4
            )
            self.assertEqual(failed, 1)
            self.assertEqual(status.tolist(), [1, 5, 0])

    def test_batch_backend_does_not_compile_or_start_processes(self):
        p, digest = self.fixture()
        with mock.patch.object(
            subprocess, 'Popen', side_effect=AssertionError('unexpected subprocess')
        ), mock.patch.object(
            ctypes, 'CDLL', side_effect=AssertionError('unexpected ctypes bridge')
        ), mock.patch.object(
            ogr, 'Feature', side_effect=AssertionError('unexpected per-row Feature creation')
        ):
            first = WaterBatch()
            second = WaterBatch()
            self.rasterize(p, digest, self.path / 'python-api', self.config, self.grid)
        self.assertEqual(first.provenance, second.provenance)
        first.timings['tile_burn_seconds'] = 1
        self.assertEqual(second.timings['tile_burn_seconds'], 0)

    def test_vector_point_status_preserves_first_failure_and_unselected_rows(self):
        kernel = WaterBatch()
        point = struct.pack('<BIdd', 1, 1, 1.0, 2.0)
        for values, selected, expected in (
            ([point, None, point], [1, 1, 1], [3, 5, 0]),
            ([None, point, None], [0, 1, 0], [0, 3, 0]),
        ):
            raster = gdal.GetDriverByName('MEM').Create('', 8, 4, 1, gdal.GDT_Byte)
            status, failed = kernel.burn(
                raster, pa.array(values), selected, Grid(8, 4, 45), 4
            )
            self.assertEqual(status.tolist(), expected)
            self.assertEqual(failed, 1 if expected == [3, 5, 0] else None)

    def test_arrow_tile_layers_preserve_big_endian_m_zm_and_trailing_wkb(self):
        p, _ = self.fixture()
        metadata = pq.read_schema(p).metadata
        rows = []
        for i, wkt in enumerate(
            (
                'POLYGON ((-170 80,-120 80,-120 -20,-170 -20,-170 80))',
                'POLYGON M ((-100 80 1,-40 80 2,-40 -20 3,-100 -20 4,-100 80 1))',
                'POLYGON ZM ((20 80 1 2,100 80 3 4,100 -20 5 6,20 -20 7 8,20 80 1 2))',
            )
        ):
            geometry = ogr.CreateGeometryFromWkt(wkt)
            for order in (ogr.wkbXDR, ogr.wkbNDR):
                value = bytes(geometry.ExportToWkb(order))
                rows.append({'id': str(len(rows)), 'subtype': 'lake', 'geometry': value})
            rows.append({'id': str(len(rows)), 'subtype': 'lake', 'geometry': value + b'extra'})
        pq.write_table(pa.Table.from_pylist(rows).replace_schema_metadata(metadata), p)
        out = self.path / 'water'
        self.rasterize(p, sha256_file(p), out, self.config, self.grid)
        report = json.loads((out / 'report.json').read_text())
        self.assertEqual(report['counts']['polygons'], 9)
        expected = np.zeros((self.grid.height, self.grid.width), dtype=np.uint8)
        expected[1:10, 1:5] = 1
        expected[1:10, 7:12] = 1
        expected[1:10, 18:25] = 1
        np.testing.assert_array_equal(
            gdal.Open(str(out / 'water.tif')).ReadAsArray(), expected
        )

    def test_point_status_matches_ogr_for_endianness_dimensions_and_nonfinite_values(
        self,
    ):
        out = self.path / 'point-kernel'
        out.mkdir()
        kernel = WaterBatch()
        points = [
            struct.pack(order + 'BIdd', endian, 1, x, y)
            for order, endian in (('<', 1), ('>', 0))
            for x, y in (
                (0.0, 0.0),
                (-180.0, 90.0),
                (1e300, -1e300),
                (float('nan'), 0.0),
                (0.0, float('inf')),
                (float('nan'), float('nan')),
            )
        ]
        points.extend(
            bytes(ogr.CreateGeometryFromWkt(wkt).ExportToWkb())
            for wkt in ('POINT Z (1 2 3)', 'POINT M (1 2 3)', 'POINT ZM (1 2 3 4)')
        )
        points.extend((points[0] + b'extra', points[0][:-1], b'\x02' + points[0][1:]))
        for value in points:
            with self.subTest(wkb=value.hex()):
                try:
                    geometry = ogr.CreateGeometryFromWkb(value)
                except RuntimeError:
                    geometry = None
                expected = 2 if geometry is None or geometry.IsEmpty() else 3
                raster = gdal.GetDriverByName('MEM').Create('', 8, 4, 1, gdal.GDT_Byte)
                raster.SetGeoTransform((-180, 45, 0, 90, 0, -45))
                status, failed = kernel.burn(
                    raster, pa.array([value]), [1], Grid(8, 4, 45), 4
                )
                self.assertEqual(status.tolist(), [expected])
                self.assertEqual(failed, 0 if expected == 2 else None)
                self.assertEqual(int(raster.ReadAsArray().sum()), 0)

    def test_standard_points_and_lines_use_batch_decoding(self):
        kernel = WaterBatch()
        raster = gdal.GetDriverByName('MEM').Create('', 8, 4, 1, gdal.GDT_Byte)
        raster.SetGeoTransform((-180, 45, 0, 90, 0, -45))
        line = ogr.CreateGeometryFromWkt('LINESTRING (0 0, 1 2)')
        point = ogr.CreateGeometryFromWkt('POINT (1 2)')
        records = [
            bytes(shape.ExportToWkb(order))
            for order in (ogr.wkbXDR, ogr.wkbNDR)
            for shape in (line, point)
        ]
        with mock.patch.object(
            ogr, 'CreateGeometryFromWkb', side_effect=AssertionError('per-row decode')
        ):
            status, failed = kernel.burn(
                raster, pa.array(records), [1] * 4, Grid(8, 4, 45), 4
            )
        self.assertEqual(status.tolist(), [3] * 4)
        self.assertIsNone(failed)
        self.assertFalse(raster.ReadAsArray().any())

    def test_line_status_preserves_gdal_interpretation_and_first_failure(self):
        # GDAL can read a one-vertex line even though GEOS cannot. A truncated
        # line is malformed, and records after it must remain skipped.
        single = struct.pack('<BIIdd', 1, ogr.wkbLineString, 1, 1.0, 2.0)
        line = bytes(ogr.CreateGeometryFromWkt('LINESTRING (0 0, 1 2)').ExportToWkb())
        empty = struct.pack('>BII', 0, ogr.wkbLineString, 0)
        for bad in (line[:-1], empty, b'\x02' + line[1:]):
            with self.subTest(bad=bad):
                geometry = pa.array([None, single, line, bad, line], type=pa.large_binary())
                raster = gdal.GetDriverByName('MEM').Create('', 8, 4, 1, gdal.GDT_Byte)
                status, failed = WaterBatch().burn(
                    raster, geometry.slice(1), [1] * 4, Grid(8, 4, 45), 4
                )
                self.assertEqual(status.tolist(), [3, 3, 2, 0])
                self.assertEqual(failed, 2)
                self.assertFalse(raster.ReadAsArray().any())

    def test_failed_batches_release_parsed_geometry(self):
        kernel = WaterBatch()
        raster = gdal.GetDriverByName('MEM').Create('', 8, 4, 1, gdal.GDT_Byte)
        polygon = bytes(
            ogr.CreateGeometryFromWkt(
                'POLYGON ((-180 90,-135 90,-135 45,-180 45,-180 90))'
            ).ExportToWkb()
        )
        created = []
        create = water_batch.shp.from_wkb

        def tracked(value, **kwargs):
            geometry = create(value, **kwargs)
            created.append(weakref.ref(geometry))
            return geometry

        with mock.patch.object(water_batch.shp, 'from_wkb', side_effect=tracked):
            status, failed = kernel.burn(
                raster, pa.array([polygon, None, polygon]), [1, 1, 1], Grid(8, 4, 45), 4
            )
        self.assertEqual(status.tolist(), [1, 5, 0])
        self.assertEqual(failed, 1)
        self.assertEqual(len(created), 1)
        self.assertIsNone(created[0]())
        self.assertEqual(int(raster.ReadAsArray().sum()), 0)

    def test_rounded_bounds_cannot_index_a_tile_past_the_grid(self):
        grid = Grid(32, 12, 11.25)
        # The two slivers overlap the grid, but their first column or row
        # rounds to the exclusive end. Only the last polygon covers a centre.
        geometry = pa.array([
            to_wkb(box(np.nextafter(180.0, 0.0), -44, 180, -39)),
            to_wkb(box(-130, -46, -129, np.nextafter(-45.0, 0.0))),
            to_wkb(box(170, -44, 179, -35)),
        ])
        with create_mask(self.path / 'edges.tif', grid) as raster:
            status, failed = WaterBatch().burn(raster, geometry, [1, 1, 1], grid, 4)
            self.assertIsNone(failed)
            self.assertEqual(status.tolist(), [1, 1, 1])
            expected = np.zeros((grid.height, grid.width), dtype=np.uint8)
            expected[-1, -1] = 1
            np.testing.assert_array_equal(raster.ReadAsArray(), expected)

    def test_borrowed_tile_buffer_preserves_existing_burns_and_partial_edge_tiles(self):
        out = self.path / 'edge-kernel'
        out.mkdir()
        kernel = WaterBatch()
        grid = Grid(8, 4, 45)
        raster = gdal.GetDriverByName('MEM').Create('', 8, 4, 1, gdal.GDT_Byte)
        raster.SetGeoTransform((-180, 45, 0, 90, 0, -45))
        initial = np.zeros((4, 8), dtype=np.uint8)
        initial[0, 0] = 1
        raster.GetRasterBand(1).WriteArray(initial)
        polygon = bytes(
            ogr.CreateGeometryFromWkt(
                'POLYGON ((90 -45,180 -45,180 -90,90 -90,90 -45))'
            ).ExportToWkb()
        )
        status, failed = kernel.burn(
            raster, pa.array([polygon]), [1], grid, 3
        )
        self.assertIsNone(failed)
        self.assertEqual(status.tolist(), [1])
        initial[3, 6:8] = 1
        np.testing.assert_array_equal(raster.ReadAsArray(), initial)

    def test_water_kernel_accepts_tagged_wkb_and_rejects_other_arrow_arrays(self):
        class Wkb(pa.ExtensionType):
            def __init__(self):
                super().__init__(pa.binary(), 'geoarrow.wkb')

            def __arrow_ext_serialize__(self):
                return b''

        kernel = WaterBatch()
        grid = Grid(8, 4, 45)
        raster = gdal.GetDriverByName('MEM').Create('', 8, 4, 1, gdal.GDT_Byte)
        raster.SetGeoTransform((-180, 45, 0, 90, 0, -45))
        point = ogr.CreateGeometryFromWkt('POINT (12 34)')
        storage = pa.array([bytes(point.ExportToWkb())])
        wrapped = pa.ExtensionArray.from_storage(Wkb(), storage)
        status, failure = kernel.burn(raster, wrapped, [1], grid, 4)
        self.assertEqual((status.tolist(), failure), ([3], None))
        with self.assertRaisesRegex(ValueError, 'must be a binary WKB array'):
            kernel.burn(raster, pa.array(['POINT (12 34)']), [1], grid, 4)
        with self.assertRaisesRegex(ValueError, 'unexpected strip geometry type'):
            PolygonStrips(point)

    def test_tile_setup_and_rasterization_errors_do_not_write_water(self):
        kernel = WaterBatch()
        grid = Grid(8, 4, 45)
        raster = gdal.GetDriverByName('MEM').Create('', 8, 4, 1, gdal.GDT_Byte)
        raster.SetGeoTransform((-180, 45, 0, 90, 0, -45))
        polygon = ogr.CreateGeometryFromWkt(
            'POLYGON ((-180 90,-135 90,-135 45,-180 45,-180 90))'
        )
        geometry = pa.array([bytes(polygon.ExportToWkb())])
        for owner, function, result, message in (
            (water_batch.gdal_array, 'OpenArray', None, 'GDAL tile transform failed'),
            (gdal, 'RasterizeLayer', 1, 'GDAL water geometry rasterization failed'),
        ):
            with self.subTest(function=function), mock.patch.object(owner, function, return_value=result):
                with self.assertRaisesRegex(ValueError, message):
                    kernel.burn(raster, geometry, [1], grid, 4)
                self.assertFalse(raster.ReadAsArray().any())

    def test_empty_polygon_does_not_create_a_strip(self):
        source = ogr.CreateGeometryFromWkt(
            'MULTIPOLYGON (EMPTY, ((-1 0,1 0,1 1,-1 1,-1 0)))'
        )
        strips = PolygonStrips(source)
        self.assertIsNone(strips.wkb(top=3, bottom=2, step=0.25))
        visible = ogr.CreateGeometryFromWkb(strips.wkb(top=1, bottom=0, step=0.25))
        self.assertEqual(visible.GetGeometryCount(), 1)
        self.assertTrue(visible.GetGeometryRef(0).Equals(source.GetGeometryRef(1)))

    def test_multipart_water_skips_empty_and_outside_parts(self):
        kernel = WaterBatch()
        grid = Grid(8, 4, 45)
        raster = self.enterContext(create_mask(self.path / 'multipart.tif', grid))
        polygon = ogr.CreateGeometryFromWkt(
            'MULTIPOLYGON (EMPTY, ((-180 90,-120 90,-120 10,-180 10,-180 90)), '
            '((190 45,200 45,200 0,190 0,190 45)))'
        )
        geometry = pa.array([bytes(polygon.ExportToWkb())])
        with mock.patch.object(PolygonStrips, 'wkb', return_value=None) as strip:
            status, failure = kernel.burn(raster, geometry, [1], grid, 1)
        # The visible part spans two columns in each of two tile rows.
        self.assertEqual(strip.call_count, 2)
        self.assertEqual((status.tolist(), failure), ([1], None))
        self.assertFalse(raster.ReadAsArray().any())
        status, failure = kernel.burn(raster, geometry, [1], grid, 1)
        self.assertEqual((status.tolist(), failure), ([1], None))
        expected = np.zeros((4, 8), dtype=np.uint8)
        expected[:2, 0] = 1
        np.testing.assert_array_equal(raster.ReadAsArray(), expected)

    def test_nonstandard_polygons_and_bad_headers_keep_gdal_status(self):
        def encode(wkt):
            return bytes(ogr.CreateGeometryFromWkt(wkt).ExportToWkb())

        batch = pa.array([
            encode("POLYGON Z ((0 0 2, 0 3 1, 3 3 1, 3 0 1, 0 0 2))"),
            encode("POLYGON Z ((0 0 2, 3 3 1, 0 3 1, 3 0 1, 0 0 2))"),
            b"abcde",
            encode("POLYGON ((0 0, 0 3, 3 3, 3 0, 0 0))"),
        ])
        raster = gdal.GetDriverByName("MEM").Create("", 8, 4, 1, gdal.GDT_Byte)
        status, failure = WaterBatch().burn(
            raster, batch, [1] * 4, Grid(8, 4, 45), 1
        )
        self.assertEqual((status.tolist(), failure), ([1, 4, 2, 0], 2))
        self.assertFalse(raster.ReadAsArray().any())

    def test_nonfinite_polygon_envelope_aborts_before_rasterization(self):
        raster = gdal.GetDriverByName('MEM').Create('', 8, 4, 1, gdal.GDT_Byte)
        polygon = ogr.CreateGeometryFromWkt(
            'POLYGON ((-180 90,-135 90,-135 45,-180 45,-180 90))'
        )
        geometry = pa.array([bytes(polygon.ExportToWkb())])
        with mock.patch.object(water_batch.shp, 'bounds', return_value=np.array([[np.nan,0,0,0]])):
            status, failure = WaterBatch().burn(
                raster, geometry, [1], Grid(8, 4, 45), 1
            )
        self.assertEqual((status.tolist(), failure), ([6], 0))
        self.assertFalse(raster.ReadAsArray().any())

    def test_water_mask_at_pixel_centres_across_tile_edges(self):
        p, _ = self.fixture()
        metadata = pq.read_schema(p).metadata
        cfg = json.loads(self.config.read_text())
        self.grid = Grid(3600, 24, 0.1)
        cfg['tile_size'] = 4
        self.config.write_text(json.dumps(cfg))
        rows = []
        for column in (0, 3, 4, 7, 8, 31, 60):
            x = self.grid.longitude(column)
            for edge in (np.nextafter(x, -np.inf), x, np.nextafter(x, np.inf)):
                for y in (89.95, 89.65, 89.60):
                    geom = ogr.CreateGeometryFromWkt(
                        f'POLYGON (({edge} {y},{edge+.8} {y},{edge+.8} {y-1.6},{edge} {y-1.6},{edge} {y}))'
                    )
                    rows.append(
                        {
                            'id': str(len(rows)),
                            'subtype': 'lake',
                            'geometry': bytes(geom.ExportToWkb()),
                        }
                    )
        pq.write_table(pa.Table.from_pylist(rows).replace_schema_metadata(metadata), p)
        out = self.path / 'tile-edges'
        self.rasterize(p, sha256_file(p), out, self.config, self.grid, 19)
        expected = np.zeros((self.grid.height, self.grid.width), dtype=np.uint8)
        for first, end in ((0, 17), (31, 40), (60, 69)):
            expected[:20, first:end] = 1
        np.testing.assert_array_equal(
            gdal.Open(str(out / 'water.tif')).ReadAsArray(), expected
        )

    def test_gdal_rejects_bad_and_empty_wkb_without_burning_batch(self):
        out = self.path / 'kernel'
        out.mkdir()
        kernel = WaterBatch()
        polygon = bytes(
            ogr.CreateGeometryFromWkt(
                'POLYGON ((-180 90,-135 90,-135 45,-180 45,-180 90))'
            ).ExportToWkb()
        )
        for bad in (
            b'',
            b'invalid',
            bytes(ogr.CreateGeometryFromWkt('POLYGON EMPTY').ExportToWkb()),
        ):
            raster = gdal.GetDriverByName('MEM').Create('', 8, 4, 1, gdal.GDT_Byte)
            raster.SetGeoTransform((-180, 45, 0, 90, 0, -45))
            status, failed = kernel.burn(
                raster, pa.array([polygon, bad]), [1, 1], Grid(8, 4, 45), 4
            )
            self.assertEqual(failed, 1)
            self.assertEqual(status.tolist(), [1, 2])
            self.assertEqual(int(raster.ReadAsArray().sum()), 0)

    def test_first_bad_row_prevents_any_water_from_being_drawn(self):
        polygon = bytes(
            ogr.CreateGeometryFromWkt(
                'POLYGON ((-180 90,0 90,0 -45,-180 -45,-180 90))'
            ).ExportToWkb()
        )
        multipart = bytes(
            ogr.CreateGeometryFromWkt(
                'MULTIPOLYGON (((-180 90,-135 90,-135 45,-180 45,-180 90)),((135 0,180 0,180 -45,135 -45,135 0)))'
            ).ExportToWkb()
        )
        grid = Grid(8, 4, 45)
        kernel = WaterBatch()
        raster = gdal.GetDriverByName('MEM').Create('', 8, 4, 1, gdal.GDT_Byte)
        raster.SetGeoTransform((-180, 45, 0, 90, 0, -45))
        status, failed = kernel.burn(
            raster, pa.array([polygon, multipart] * 25), [1] * 50, grid, 2
        )
        self.assertIsNone(failed)
        self.assertEqual(status.tolist(), [1] * 50)
        expected = np.zeros((4, 8), dtype=np.uint8)
        expected[:3, :4] = 1
        expected[2, 7] = 1
        np.testing.assert_array_equal(raster.ReadAsArray(), expected)

        # A missing row wins over a later malformed row, and nothing is drawn.
        raster.GetRasterBand(1).Fill(0)
        status, failed = kernel.burn(
            raster, pa.array([polygon, None, polygon, b'bad', polygon]), [1] * 5, grid, 2
        )
        self.assertEqual(failed, 1)
        self.assertEqual(status.tolist(), [1, 5, 0, 0, 0])
        self.assertEqual(int(raster.ReadAsArray().sum()), 0)

    def test_production_grid_center_tie_edges_keep_reference_values(self):
        p, _ = self.fixture()
        metadata = pq.read_schema(p).metadata
        # Actual incident edges, from official Overture shards29/31. Extending
        # the opposite edge preserves each incident interior and makes tiny cases.
        edges = [
            [(27.97825, 66.2405), (27.978, 66.24075)],
            [(88.01575, 68.32825), (88.0155, 68.328)],
        ]
        rows = []
        for i, (a, b) in enumerate(edges):
            shift = -3 if i == 0 else 3
            points = [a, b, (b[0] + shift, b[1]), (a[0] + shift, a[1]), a]
            wkt = 'POLYGON ((' + ','.join(f'{x} {y}' for x, y in points) + '))'
            rows.append(
                {
                    'id': str(i),
                    'subtype': 'lake',
                    'geometry': bytes(ogr.CreateGeometryFromWkt(wkt).ExportToWkb()),
                }
            )
        pq.write_table(pa.Table.from_pylist(rows).replace_schema_metadata(metadata), p)
        cfg = json.loads(self.config.read_text())
        self.grid = Grid(131072, 54614, 360 / 131072)
        cfg['tile_size'] = 1024
        self.config.write_text(json.dumps(cfg))
        out = self.path / 'water'
        self.rasterize(p, sha256_file(p), out, self.config, self.grid)
        raster = gdal.Open(str(out / 'water.tif'))
        self.assertEqual(int(raster.ReadAsArray(75722, 8650, 1, 1)[0, 0]), 1)
        self.assertEqual(int(raster.ReadAsArray(97581, 7890, 1, 1)[0, 0]), 0)

    def test_strip_pruning_preserves_dense_rings_holes_multipart_and_z(self):
        p, _ = self.fixture()
        metadata = pq.read_schema(p).metadata

        def wave(center, amplitude):
            xs = np.linspace(-170, 170, 1001)
            ys = center + amplitude * np.sin(xs / 7)
            points = list(zip(xs, ys + 2)) + list(zip(xs[::-1], (ys - 2)[::-1]))
            outer = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in points + [points[0]]:
                outer.AddPoint_2D(float(x), float(y))
            polygon = ogr.Geometry(ogr.wkbPolygon)
            polygon.AddGeometry(outer)
            hole = ogr.Geometry(ogr.wkbLinearRing)
            for angle in np.linspace(0, 2 * np.pi, 81):
                hole.AddPoint_2D(float(0.1 * np.cos(angle)), float(center + 0.5 * np.sin(angle)))
            hole.CloseRings()
            polygon.AddGeometry(hole)
            self.assertTrue(polygon.IsValid())
            return polygon

        north, south = wave(40, 12), wave(-35, 10)
        multi = ogr.Geometry(ogr.wkbMultiPolygon)
        multi.AddGeometry(north)
        multi.AddGeometry(south)
        elevated = north.Clone()
        elevated.Set3D(True)
        rows = [
            {'id': str(i), 'subtype': 'lake', 'geometry': bytes(g.ExportToWkb())}
            for i, g in enumerate((north, multi, elevated))
        ]
        pq.write_table(pa.Table.from_pylist(rows).replace_schema_metadata(metadata), p)
        cfg = json.loads(self.config.read_text())
        self.grid = Grid(64, 32, 5.625)
        cfg['tile_size'] = 4
        self.config.write_text(json.dumps(cfg))
        out = self.path / 'water'
        self.rasterize(p, sha256_file(p), out, self.config, self.grid)
        grid = self.grid
        longitudes = grid.west + (np.arange(grid.width) + 0.5) * grid.step
        latitudes = grid.north - (np.arange(grid.height) + 0.5) * grid.step
        # The two-dimensional multipolygon contains all parts burned by this fixture.
        expected = contains_xy(
            from_wkb(bytes(multi.ExportToWkb())), longitudes[None, :], latitudes[:, None]
        )
        np.testing.assert_array_equal(
            gdal.Open(str(out / 'water.tif')).ReadAsArray(), expected
        )

    def test_batch_size_comes_from_settings(self):
        p, digest = self.fixture()
        cfg = json.loads(self.config.read_text())
        cfg['batch_size'] = 2
        self.config.write_text(json.dumps(cfg))
        out = self.path / 'batch-configured'
        self.rasterize(p, digest, out, self.config, self.grid)
        self.assertEqual(json.loads((out / 'report.json').read_text())['batch_size'], 2)

    def test_subtype_only_accepts_without_sources_or_class(self):
        polygon = bytes(
            ogr.CreateGeometryFromWkt(
                'POLYGON ((-170 80,-120 80,-120 40,-170 40,-170 80))'
            ).ExportToWkb()
        )
        rows = [
            {'id': 'valid', 'subtype': 'lake', 'geometry': polygon},
            {'id': 'ocean', 'subtype': 'ocean', 'geometry': polygon},
            {'id': 'label', 'subtype': 'physical', 'geometry': polygon},
        ]
        table = pa.Table.from_pylist(rows).replace_schema_metadata(
            {
                b'geo': json.dumps(
                    {'primary_column': 'geometry', 'columns': {'geometry': {'encoding': 'WKB'}}}
                ).encode()
            }
        )
        p = self.inputs / 'minimal.parquet'
        pq.write_table(table, p)
        out = self.path / 'minimal-output'
        self.rasterize(p, hashlib.sha256(p.read_bytes()).hexdigest(), out, self.config, self.grid)
        report = json.loads((out / 'report.json').read_text())
        self.assertEqual(report['counts']['polygons'], 1)
        self.assertEqual(report['counts']['excluded_classification'], 2)

    def test_unsupported_water_settings_schema_is_rejected(self):
        p, digest = self.fixture()
        cfg = json.loads(self.config.read_text())
        cfg['schema'] = 'water-shard-candidate-v1'
        self.config.write_text(json.dumps(cfg))
        out = self.path / 'old-schema'
        with self.assertRaisesRegex(ValueError, 'schema'):
            self.rasterize(p, digest, out, self.config, self.grid)
        self.assertFalse(out.exists())

    def test_retired_rasterizers_are_rejected_before_output(self):
        p, digest = self.fixture()
        cfg = json.loads(self.config.read_bytes())
        for rasterizer in ('native', 'python'):
            with self.subTest(rasterizer=rasterizer):
                self.config.write_text(json.dumps(dict(cfg, rasterizer=rasterizer)))
                out = self.path / rasterizer
                with self.assertRaisesRegex(ValueError, 'rasterizer'):
                    self.rasterize(p, digest, out, self.config, self.grid)
                self.assertFalse(out.exists())

    def test_free_space_guard(self):
        p, digest = self.fixture()
        cfg = json.loads(self.config.read_text())
        cfg['minimum_free_bytes'] = 1 << 60
        self.config.write_text(json.dumps(cfg))
        out = self.path / 'no-space'
        with self.assertRaisesRegex(ValueError, 'free disk below configured reserve'):
            self.rasterize(p, digest, out, self.config, self.grid)
        self.assertFalse(out.exists())

    def test_water_shard_leaves_no_report_when_disk_space_drops_during_rasterization(self):
        source, digest = self.fixture()
        cfg = json.loads(self.config.read_text())
        self.config.write_text(json.dumps(dict(cfg, minimum_free_bytes=1)))
        out = self.path / 'low-space'
        with mock.patch.object(
            build.shutil, 'disk_usage',
            side_effect=lambda path: SimpleNamespace(free=0 if Path(path) == out.resolve() else 1024),
        ):
            with self.assertRaisesRegex(ValueError, 'partial output left in place'):
                self.rasterize(source, digest, out, self.config, self.grid)
        self.assertFalse((out / 'report.json').exists())

    def test_interrupted_shard_closes_input_and_mask(self):
        source, digest = self.fixture()
        out = self.path / 'interrupted'
        reader = pq.ParquetFile(source)
        raster = build.create_mask(self.path / 'partial.tif', self.grid)
        with (
            mock.patch.object(pq, 'ParquetFile', return_value=reader),
            mock.patch.object(build, 'create_mask', return_value=raster),
            mock.patch.object(raster, 'Close', wraps=raster.Close) as close,
            self.assertRaises(InterruptedError),
        ):
            self.rasterize(
                source, digest, out, self.config, self.grid, batch_size=2,
                emit=mock.Mock(side_effect=InterruptedError),
            )
        self.assertTrue(reader.closed)
        close.assert_called_once()
        self.assertFalse((out / 'report.json').exists())

    def test_water_report_requires_unchanged_source(self):
        source, digest = self.fixture()
        original = source.read_bytes()
        out = self.path / 'changed-source'

        def change(*_, **__):
            source.write_bytes(original + b'\n')

        with self.assertRaisesRegex(ValueError, 'source changed during processing'):
            self.rasterize(source, digest, out, self.config, self.grid, emit=change)
        self.assertFalse((out / 'report.json').exists())

    def test_reports_file_row_for_missing_and_empty_selected_geometry(self):
        source, _ = self.fixture()
        table = pq.read_table(source)
        empty_polygon = bytes(ogr.CreateGeometryFromWkt('POLYGON EMPTY').ExportToWkb())
        for replacement, message in (
            (None, 'missing geometry'),
            (empty_polygon, 'invalid or empty WKB geometry'),
        ):
            rows = table.to_pylist()
            rows[3]['geometry'] = replacement
            pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), source)
            with self.subTest(message=message):
                out = self.path / f'invalid-{replacement is None}'
                with self.assertRaisesRegex(
                    ValueError, rf'water\.parquet, row 3: {message}'
                ):
                    self.rasterize(source, sha256_file(source), out, self.config, self.grid, 2)
                self.assertFalse((out / 'report.json').exists())

    def test_invalid_polygons_report_file_rows_across_batches(self):
        source, _ = self.fixture()
        table = pq.read_table(source)
        rows = table.to_pylist()
        invalid_polygon = bytes(
            ogr.CreateGeometryFromWkt(
                'POLYGON ((-170 80,-120 40,-170 40,-120 80,-170 80))'
            ).ExportToWkb()
        )
        rows[0]['geometry'] = rows[5]['geometry'] = invalid_polygon
        pq.write_table(
            pa.Table.from_pylist(rows, schema=table.schema).drop_columns(['id']),
            source,
            row_group_size=2,
        )
        out = self.path / 'invalid'
        with self.assertRaisesRegex(ValueError, 'incomplete water shard'):
            self.rasterize(source, sha256_file(source), out, self.config, self.grid, 2)
        filename = 'invalid-feature-rows.json'
        self.assertEqual(json.loads((out / filename).read_text()), [0, 5])
        report = json.loads((out / 'report.json').read_text())
        self.assertEqual(report['invalid_feature_rows'], filename)
        self.assertEqual(report['counts']['invalid_polygon'], 2)
        self.assertEqual(report['status'], 'incomplete-input-issues')

    def test_unprocessed_rows_leave_an_incomplete_report(self):
        source, digest = self.fixture()
        out = self.path / 'incomplete-rows'
        with mock.patch.object(build, 'gdal_batch'):
            with self.assertRaisesRegex(ValueError, 'incomplete water shard'):
                self.rasterize(source, digest, out, self.config, self.grid)
        report = json.loads((out / 'report.json').read_text())
        self.assertEqual(report['status'], 'incomplete-input-issues')
        self.assertEqual(report['rows_in_source'], 6)
        self.assertEqual(report['counts'].get('rows', 0), 0)

    def test_missing_geoparquet_metadata_names_the_input_file(self):
        source, _ = self.fixture()
        table = pq.read_table(source).replace_schema_metadata(None)
        pq.write_table(table, source)
        out = self.path / 'missing-metadata'
        with self.assertRaisesRegex(
            ValueError, r'water\.parquet: missing GeoParquet metadata'
        ):
            self.rasterize(source, sha256_file(source), out, self.config, self.grid)
        self.assertFalse(out.exists())

    def test_shard_input_declares_expected_grid_policy_and_geometry_format(self):
        source, digest = self.fixture()
        cfg = json.loads(self.config.read_text())
        out = self.path / 'invalid'
        table = pq.read_table(source)
        for column, message in (
            (dict(encoding='WKT'), 'unexpected GeoParquet geometry encoding'),
            (dict(encoding='WKB', crs=None), 'unsupported explicit CRS'),
        ):
            with self.subTest(column=column):
                metadata = dict(primary_column='geometry', columns=dict(geometry=column))
                pq.write_table(
                    table.replace_schema_metadata({b'geo': json.dumps(metadata).encode()}),
                    source,
                )
                with self.assertRaisesRegex(ValueError, message):
                    self.rasterize(source, sha256_file(source), out, self.config, self.grid)
                self.assertFalse(out.exists())

    def test_integrity_and_collision(self):
        p, digest = self.fixture()
        with self.assertRaises(ValueError):
            self.rasterize(p, '0' * 64, self.path / 'bad', self.config, self.grid)
        self.assertFalse((self.path / 'bad').exists())
        existing = self.path / 'existing'
        existing.mkdir()
        with self.assertRaises(FileExistsError):
            self.rasterize(p, digest, existing, self.config, self.grid)
        with self.assertRaises(FileExistsError):
            self.rasterize(p, digest, self.path, self.config, self.grid)


if __name__ == '__main__':
    unittest.main()
