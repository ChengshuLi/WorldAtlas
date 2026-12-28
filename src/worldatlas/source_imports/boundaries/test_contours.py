"""Check elevation contours and ocean contours from synthetic NOAA profiles."""

import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from pyproj import Transformer
from shapely.geometry import LineString

from worldatlas.source_imports.boundaries import contours
from worldatlas.source_imports.boundaries.assembly import Join, ResolvedSection, trim_and_join
from worldatlas.source_imports.boundaries.boundary_import import calculate_boundary
from worldatlas.source_imports.boundaries.sources import Sources
from worldatlas.source_imports.boundaries.test_sources import line_collection
from worldatlas.source_imports.watersheds.terrain import TerrainGrid

HEADER = ('#WOA23 one-degree ANNUAL temperature Climatological mean\n'
          '#COMMA SEPARATED LATITUDE, LONGITUDE, AND VALUES AT DEPTHS (M):0,100\n')


def selector(depth=0, west=-180, near=(0., 0.)):
    return {'woa_contour': {'source': 'ocean', 'depth_m': depth, 'level': 5.,
                            'near': near, 'longitude_origin': west}}


class ElevationTests(unittest.TestCase):
    def test_geographic_crop_selects_across_the_date_line_and_rejects_a_tie(self):
        cells = np.tile([2., 8., 8., 2.], (4, 1))
        grid = TerrainGrid(cells, (-180, 1, 0, 2, 0, -1), 'EPSG:4326')
        for lon in (-180, -179.9, 179.9, 180):
            line = contours.trace_elevation_contour(grid, 5, (lon, 0), None)
            self.assertAlmostEqual(line.centroid.x, -179, places=6)
        with self.assertRaisesRegex(ValueError, 'unique contour'):
            contours.trace_elevation_contour(grid, 5, (-178, 0), None)

    def test_projected_crops_choose_the_same_contour_from_either_side(self):
        cells = np.tile([2., 8., 8., 2.], (4, 1))
        for code in (3857, 3395):
            east, _ = Transformer.from_crs(4326, code, always_xy=True).transform(180, 0)
            step = east / 180
            for sign in (-1, 1):
                origin = -east if sign == -1 else east - 4 * step
                grid = TerrainGrid(cells, (origin, step, 0, 2 * step, 0, -step), f'EPSG:{code}')
                for lon in (-180, -179.9, 179.9, 180):
                    with self.subTest(code=code, side=sign, lon=lon):
                        line = contours.trace_elevation_contour(grid, 5, (lon, 0), None)
                        self.assertAlmostEqual(line.centroid.x, sign * 179, places=6)

    def test_projected_world_grid_compares_candidates_at_both_edges(self):
        east, _ = Transformer.from_crs(4326, 3857, always_xy=True).transform(180, 0)
        step = east / 180
        cells = np.full((4, 360), 8.)
        cells[:, :3] = cells[:, -1:] = 2.
        grid = TerrainGrid(cells, (-east, step, 0, 2 * step, 0, -step), 'EPSG:3857')
        for lon in (-180, 180, -179.9, 179.9):
            line = contours.trace_elevation_contour(grid, 5, (lon, 0), None)
            self.assertAlmostEqual(line.centroid.x, 179, places=6)

    def test_signed_hint_selects_the_western_peak_on_a_projected_grid(self):
        cells = np.zeros((7, 11))
        cells[3, [2, 8]] = 10
        # Peaks at -900 m and -300 m. Adding 360 to the projected
        # easting would select the wrong peak.
        grid = TerrainGrid(cells, (-1150, 100, 0, 350, 0, -100), 'EPSG:3857')
        line = contours.trace_elevation_contour(grid, 5, (-.008085, 0.), None)
        self.assertTrue(line.is_ring)
        self.assertAlmostEqual(line.centroid.x, -.008085, places=6)
        self.assertAlmostEqual(line.centroid.y, 0., places=6)

    def test_gaussian_smoothing_removes_a_single_elevation_spike(self):
        cells = np.zeros((7, 7))
        cells[3, 3] = 10
        grid = TerrainGrid(cells, (0, 1, 0, 7, 0, -1), 'EPSG:4326')
        line = contours.trace_elevation_contour(grid, 5, (3.5, 3.5), None)
        self.assertTrue(line.is_ring)
        with self.assertRaisesRegex(ValueError, 'no contour at 5 m'):
            contours.trace_elevation_contour(grid, 5, (3.5, 3.5), 1)


class OceanTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / 'profiles.csv.gz'

    def write(self, data, header=HEADER):
        self.path.write_bytes(gzip.compress((header + data).encode('ascii')))
        return Sources({'ocean': self.path})

    def test_one_scan_selects_two_depths_and_ignores_missing_deep_samples(self):
        src = self.write('0.5,-0.5,2,2\n0.5,0.5,8,2\n-0.5,-0.5,2,8\n'
                         '-0.5,0.5,8,8\n-1.5,0.5,8,\n-1.5,-0.5,2\n')
        with patch.object(gzip, 'open', wraps=gzip.open) as read:
            lines = src.read_source_lines({'surface': selector(), 'deep': selector(100)})
        read.assert_called_once()
        np.testing.assert_allclose(lines['surface'].bounds, (0., -2., 0., 1.), atol=2e-7, rtol=0)
        np.testing.assert_allclose(lines['deep'].bounds, (-1., 0., 1., 0.), atol=2e-7, rtol=0)

    def test_unreadable_ocean_grid_stops_contour_selection(self):
        src = self.write('0.5,-0.5,2\n0.5,0.5,8\n')
        with (
            patch.object(contours.gdal_array, 'OpenArray', return_value=None),
            self.assertRaisesRegex(ValueError, 'GDAL could not open the ocean grid'),
        ):
            src.read_source_lines({'surface': selector()})

    def test_missing_samples_do_not_create_contours_in_constant_water(self):
        data = ''.join(f'{lat},{lon},8\n' for lat in (-.5, .5, 1.5)
                       for lon in (-.5, .5, 1.5) if (lat, lon) != (.5, .5))
        with self.assertRaisesRegex(ValueError, 'no contour at 5'):
            self.write(data).read_source_lines({'surface': selector()})

    def test_ocean_selection_agrees_on_both_grids_across_either_seam(self):
        for center in (0, 180):
            samples = [(.5, 2), (1.5, 8), (-20.5, 2), (-19.5, 8)]
            src = self.write(''.join(
                f'{lat},{(lon + center + 180) % 360 - 180},{value}\n'
                for lat in (-.5, .5) for lon, value in samples
            ))
            for west in (-180, 0):
                for sign in (-1, 1):
                    for hint in (center, center - .1):
                        with self.subTest(west=west, lon=sign * hint):
                            line = src.read_source_lines({
                                'water': selector(0, west, (sign * hint, 0)),
                            })['water']
                            expected = -179 if center and west == -180 else center + 1
                            self.assertAlmostEqual(line.centroid.x, expected, places=6)

    def test_quarter_degree_grid_and_western_hint(self):
        data = ''.join(f'{lat},{lon},{v}\n' for lat in (-.125, .125)
                       for lon, v in [(-10.125, 2), (-9.875, 8), (9.875, 2), (10.125, 8)])
        src = self.write(data, HEADER.replace('one-degree', '1/4 degree'))
        line = src.read_source_lines({'x': selector(0, 0, (-10., 0.))})['x']
        np.testing.assert_allclose(line.bounds, (350., -.25, 350., .25), atol=5e-8, rtol=0)

    def test_trim_at_true_intersection_west_of_dateline(self):
        rows = ''.join(f'{lat},{lon},{v},{w}\n'
                       for lat, v in [(-.5, 1), (.5, 7)]
                       for lon, w in [(-12.5, 1), (-11.5, 1), (-10.5, 7), (-9.5, 7)])
        self.write(rows)
        lines = {'surface': selector(0, 0, (-11., 0.)),
                 'deep': selector(100, 0, (-11., 0.))}
        geom, report = calculate_boundary(
            {'ocean': self.path}, line_selections=lines,
            sections=[{'line': 'surface'}, {'line': 'deep'}],
            start={'line': 'surface', 'vertex': 0},
            joins=[{'near': [-11., 0.]}],
            end={'line': 'deep', 'vertex': 0},
        )
        self.assertEqual(geom['type'], 'LineString')
        self.assertIn(report['joins'][0], geom['coordinates'])
        np.testing.assert_allclose(report['joins'][0], [-11 + 1/6, 1/6], atol=1e-12, rtol=0)

    def test_smoothing_wraps_longitude_and_preserves_constant_water_across_gaps(self):
        data = np.full((16, 16), np.nan)
        data[0, -1] = 8
        smoothed = contours._smooth_ocean_grid(data, 1)
        self.assertAlmostEqual(smoothed[0, 0], 8.)
        self.assertTrue(np.isnan(smoothed[-1, -1]))
        self.assertTrue(np.isnan(smoothed[0, 5]))

    def test_reject_malformed_or_ambiguous_profiles(self):
        for title, data, error in [
            ('wrong\n', '', 'profile CSV'),
            (HEADER.replace('one-degree', 'unknown'), '', 'resolution'),
            (HEADER.replace('100', '0'), '', 'duplicate.*depth'),
            (HEADER.replace('100', '10'), '', 'depth is missing'),
            (HEADER, '0,0.5,1,2', 'cell center'),
            (HEADER, '0.5,180.5,1,2', 'cell center'),
            (HEADER, '0.5,0.5,1,2\n0.5,0.5,3,4', 'duplicate.*cell'),
            (HEADER, '0.5,0.5,1,inf', 'measurement'),
            (HEADER, '0.5,0.5,1,nan', 'measurement'),
            (HEADER, '0.5,0.5,1,', 'no measurements'),
        ]:
            with self.subTest(error), self.assertRaisesRegex(ValueError, error):
                self.write(data, title).read_source_lines({'x': selector(100)})

    def test_greenwich_endpoint_matches_on_both_ocean_grids(self):
        for side in (-1, 1):
            self.write(''.join(f'{lat},{side * lon},{v}\n' for lat, v in [(-.5, 2), (.5, 8)]
                               for lon in (.5, 1.5, 2.5)))
            files = {'ocean': self.path}
            results = []
            for origin in (-180, 0):
                lines = {'front': selector(west=origin, near=(side, 0.))}
                source = Sources(files).read_source_lines(lines)['front']
                first = {'line': 'front', 'vertex': 0}
                last = {'line': 'front', 'vertex': len(source.coords) - 1}
                for start, end in [(first, last), (last, first)]:
                    geom, _ = calculate_boundary(
                        files, line_selections=lines, sections=[{'line': 'front'}],
                        joins=[], start=start, end=end,
                    )
                    self.assertEqual(geom['type'], 'LineString')
                    results.append(geom['coordinates'])
            forward, reverse, wrapped, wrapped_reverse = results
            self.assertEqual(forward, wrapped)
            self.assertEqual(reverse, wrapped_reverse)
            self.assertEqual(forward, reverse[::-1])
            self.assertEqual({forward[0][0], forward[-1][0]}, {0., side * 3.})

    def test_one_wrapped_contour_between_signed_vector_intersections(self):
        self.write(''.join(f'{lat},{lon},{v}\n' for lat, v in [(-.5, 2), (.5, 8)]
                           for lon in (178.5, 179.5, -179.5, -178.5)))
        path = self.path.with_suffix('.geojson')
        path.write_text(json.dumps(line_collection(
            [[179.25, -1], [179.25, 1]], [[-179.25, -1], [-179.25, 1]]
        )))
        lines = {'front': selector(west=0, near=(180., 0.)),
                 'east': {'source': 'ridges', 'id_field': '@fid', 'source_feature_id': 0},
                 'west': {'source': 'ridges', 'id_field': '@fid', 'source_feature_id': 1}}
        first = {'intersection': ['east', 'front'], 'near': [179., 0.]}
        last = {'intersection': ['front', 'west'], 'near': [-179., 0.]}
        def crossing(start, end):
            geom, _ = calculate_boundary(
                {'ocean': self.path, 'ridges': path}, line_selections=lines,
                sections=[{'line': 'front'}], joins=[], start=start, end=end,
            )
            self.assertEqual(geom['type'], 'LineString')
            return geom['coordinates']

        front = crossing(first, last)
        self.assertEqual([p[0] for p in front], [179.25, 179.5, -179.5, -179.25])
        self.assertEqual(crossing(last, first), front[::-1])

        # The same ridge can continue the boundary beyond the intersection.
        geom, _ = calculate_boundary(
            {'ocean': self.path, 'ridges': path}, line_selections=lines,
            sections=[{'line': 'front'}, {'line': 'west'}],
            joins=[{'near': [-179., 0.]}], start=first, end={'line': 'west', 'vertex': 1},
        )
        self.assertEqual(geom['coordinates'], [*front, [-179.25, 1.]])

    def test_following_the_dateline_does_not_split_a_line(self):
        seam = [(-180, 0), (-180, 1), (-180, 2)]
        east = [(179, 0), (180, 1), (180, 2), (179, 3)]
        for points, expected in [
            (seam, seam),
            ([(180, 0), (180, 1), (180, 2)], seam),
            (east, east),
        ]:
            result = trim_and_join(
                [ResolvedSection(LineString(points))], [Join(points[0]), Join(points[-1])],
            ).geometry
            self.assertEqual(result, {'type': 'LineString', 'coordinates': list(map(list, expected))})

    def test_crossing_keeps_each_source_vertex_on_the_dateline_once(self):
        points = [(181, 0), (180, 1), (180, 2), (179, 3)]
        result = trim_and_join(
            [ResolvedSection(LineString(points))], [Join(points[0]), Join(points[-1])],
        ).geometry
        self.assertEqual(result, {'type': 'LineString', 'coordinates': [
            [-179, 0], [180, 1], [180, 2], [179, 3],
        ]})

    def test_multiple_crossings_retain_order_and_exact_contacts(self):
        line = LineString([(179, 0), (181, 2), (179, 4)])
        result = trim_and_join(
            [ResolvedSection(line)], [Join((179, 0)), Join((179, 4))],
        ).geometry
        self.assertEqual(result, {'type': 'LineString', 'coordinates': [
            [179, 0], [-179, 2], [179, 4],
        ]})
        result = trim_and_join(
            [ResolvedSection(line)], [Join((180, 1)), Join((181, 2))],
        ).geometry
        # Only the western span remains, so its endpoint belongs on the west.
        self.assertEqual(result, {'type': 'LineString', 'coordinates': [[-180, 1], [-179, 2]]})
