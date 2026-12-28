"""Test cropping a height map and filling its gaps from a second map."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from osgeo import gdal
from pyproj import CRS
from shapely.geometry import LineString

from worldatlas.source_imports.boundaries.boundary_import import calculate_boundary
from worldatlas.source_imports.boundaries.sources import Sources
from worldatlas.source_imports.watersheds import terrain
from worldatlas.source_imports.watersheds.boundary import cell_containing_point
from worldatlas.source_imports.watersheds.waterways import rasterize_waterways


def read_crop(paths, bounds, secondary=(), height_offset=None, *, bounds_crs=4326):
    """Read a single fixture crop and fill any gaps."""
    with terrain.open_elevation_crops(paths, [(bounds, bounds_crs)]) as (crop,):
        return crop.read(secondary, height_offset)


class TerrainTests(unittest.TestCase):
    """Check that replacement heights leave the primary grid and valid heights intact."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_failed_array_wrapper_reports_the_terrain_error(self):
        cells = np.zeros((2, 2), dtype=np.float32)
        grid = terrain.TerrainGrid(cells, (0, 1, 0, 2, 0, -1), "EPSG:4326")
        with patch.object(terrain.gdal_array, 'OpenArray', return_value=None):
            with self.assertRaisesRegex(ValueError, 'could not open the terrain array'):
                terrain.wrap_array_as_raster(cells, grid)

    def raster(self, name, values, transform=(0., 1., 0., 2., 0., -1.), crs=4326, metadata=None):
        """Write a georeferenced test raster.

        Args:
            name: Filename under the fixture directory.
            values: Rows of raster values.
            transform: GDAL coefficients for the fixture grid.
            crs: Coordinate reference of the raster.
            metadata: Optional publisher metadata for a tile.

        Returns:
            The path of the written raster.
        """
        values = np.array(values, dtype='float64')
        path = self.root / name
        dataset = gdal.GetDriverByName('GTiff').Create(str(path), values.shape[1],
                                                    values.shape[0], 1, gdal.GDT_Float64)
        dataset.SetGeoTransform(transform)
        dataset.SetProjection(CRS.from_user_input(crs).to_wkt())
        if metadata:
            dataset.SetMetadata(metadata)
        dataset.GetRasterBand(1).SetNoDataValue(float('nan'))
        dataset.GetRasterBand(1).WriteArray(values)
        dataset = None
        return path

    def test_crop_preserves_native_values_and_alignment(self):
        path = self.raster('primary.tif', [[1, 2], [3, 4]])
        grid = read_crop([path], [.4, .4, 1.6, 1.6])
        np.testing.assert_array_equal(grid.elevation, [[1, 2], [3, 4]])

    def test_crop_wholly_beyond_the_date_line_still_shifts_signed_points(self):
        for west, longitude, column in ((184, -169.5, 6), (-200, 170.5, 10)):
            grid = terrain.TerrainGrid(
                np.zeros((1, 16)), (west, 1., 0., 1., 0., -1.), 'EPSG:4326'
            )
            self.assertEqual(cell_containing_point(grid, (longitude, .5)), (0, column))

    def test_remote_tile_cannot_move_a_date_line_point_or_stream(self):
        # A tile centred on 180° extends half a cell beyond the date line.
        local = self.raster('local.tif', [[1, 2]], (178.5, 1., 0., 1., 0., -1.))
        remote = self.raster('remote.tif', [[3, 4]], (-45.5, 1., 0., 1., 0., -1.))
        for files in ([local], [local, remote], [remote, local]):
            grid = read_crop(files, (179., 0., 180., 1.))
            for edge in (-180., 180.):
                with self.subTest(files=files, edge=edge):
                    self.assertEqual(cell_containing_point(grid, (edge, .5)), (0, 1))
                    river = LineString([(edge, .75), (edge, .25)])
                    np.testing.assert_array_equal(rasterize_waterways([river], grid),
                                                  [[False, True]])

    def test_equivalent_hints_on_geographic_rasters_select_the_same_contour(self):
        for code in (4326, 4979, 4269):
            dem = self.raster(f'{code}.tif', [[2, 8, 8, 2]] * 4,
                              (-180., 1., 0., 55., 0., -1.), crs=code)
            for hint in (-180., 180., 179.9):
                with self.subTest(code=code, hint=hint):
                    contour = dict(rasters=['dem'], bounds=[-179.9, 51.1, -176.1, 54.9],
                                   elevation_m=5., near=[hint, 53.])
                    geometry, _ = calculate_boundary(
                        {'dem': dem}, line_selections={'rim': dict(contour=contour)},
                        sections=[dict(line='rim')], joins=[],
                        start=dict(line='rim', vertex=0), end=dict(line='rim', vertex=5),
                    )
                    for x, _ in geometry['coordinates']:
                        self.assertAlmostEqual(x, -179, places=3)

    def test_dateline_contour_matches_one_continuous_grid_after_smoothing(self):
        values = np.arange(36).reshape(6, 6)
        paths = [self.raster('west.tif', values[:, :3], (177., 1., 0., 3., 0., -1.)),
                 self.raster('east.tif', values[:, 3:], (-180., 1., 0., 3., 0., -1.))]
        bounds = (177., -3., -177., 3.)
        for order in (paths, paths[::-1]):
            grid = read_crop(order, bounds)
            np.testing.assert_array_equal(grid.elevation, values)
            self.assertEqual(grid.transform, (177., 1., 0., 3., 0., -1.))

        # Compare against the same heights away from the date line.
        recipe = {'contour': {'bounds': bounds, 'rasters': ['w', 'e'],
                  'near': (-179., 0.), 'elevation_m': 17.5, 'smoothing_sigma_cells': 1.}}
        files = {'w': paths[0], 'e': paths[1]}
        line = Sources(files).read_source_lines({'level': recipe})['level']
        reference = self.raster('reference.tif', values, (0., 1., 0., 3., 0., -1.))
        other = {'contour': {**recipe['contour'], 'bounds': (0., -3., 6., 3.),
                             'near': (4., 0.), 'rasters': ['dem']}}
        expected = Sources({'dem': reference}).read_source_lines({'level': other})['level']
        np.testing.assert_allclose(line.coords, np.array(expected.coords) + [177, 0],
                                   rtol=0, atol=1e-12)
        geometry, _ = calculate_boundary(
            files, line_selections={'level': recipe}, sections=[{'line': 'level'}],
            joins=[], start={'line': 'level', 'vertex': 0},
            end={'line': 'level', 'vertex': len(line.coords) - 1})
        self.assertEqual(geometry['type'], 'LineString')
        signed = np.array(line.coords)
        signed[signed[:, 0] > 180, 0] -= 360
        np.testing.assert_array_equal(geometry['coordinates'], signed)

    def test_dateline_hint_selects_between_disconnected_contours(self):
        path = self.raster('world.tif', [[0, 8, 0, 0, 8, 0]] * 2, (-180., 60., 0., 2., 0., -1.))
        bounds = (60., 0., -60., 2.)
        grid = read_crop([path], bounds)
        np.testing.assert_array_equal(grid.elevation, [[8, 0, 0, 8]] * 2)
        lines = Sources({'dem': path}).read_source_lines({
            name: {'contour': {'bounds': bounds, 'rasters': ['dem'],
                               'near': (lon, 1.), 'elevation_m': 4.}}
            for name, lon in [('left', 120.), ('right', -120.)]})
        self.assertTrue(90 < lines['left'].bounds[0] < 150)
        self.assertTrue(210 < lines['right'].bounds[0] < 270)

    def test_dateline_tiles_with_rounded_extent_keep_native_columns(self):
        # GEBCO 15" stores the east edge at 180 and computes the column
        # width from a west edge rounded down by one ULP at the seam.
        step = 1 / 240
        metadata = {
            'NC_GLOBAL#geospatial_lon_min': '-180',
            'NC_GLOBAL#geospatial_lat_max': '90',
            'NC_GLOBAL#geospatial_lon_resolution': str(step),
            'NC_GLOBAL#geospatial_lat_resolution': str(step),
        }
        values = np.arange(21600)[None, :]
        east = self.raster('east.tif', values, (-180., step, 0., step, 0., -step))
        west = self.raster('west.tif', values,
                           (89.99999999999997, .004166666666666668, 0., step, 0., -step),
                           metadata=metadata)
        bounds = (179., 0., -179., step)
        for order in ([west, east], [east, west]):
            grid = read_crop(order, bounds)
            self.assertEqual(grid.transform, (179., step, 0., step, 0., -step))
            np.testing.assert_array_equal(grid.elevation,
                                          np.hstack((values[:, -240:], values[:, :240])))

        # A shifted origin or a different spacing anchored to the same
        # seam is not a rounding artifact.
        for start, width in [(np.nextafter(90., 0.), step),
                             (90.01, (180 - 90.01) / 21600)]:
            shifted = self.raster('shift.tif', values,
                                  (start, width, 0., step, 0., -step))
            with self.assertRaisesRegex(ValueError, 'not aligned|share one native grid'):
                read_crop([east, shifted], bounds)

    def test_published_grid_is_independent_of_outside_tiles(self):
        # A rounded tile origin used to include an extra row at 57 degrees
        # when only one file was opened. A different origin can also change
        # the coordinates of cell centers used to resolve drainage paths.
        step = 1 / 240
        metadata = {
            'NC_GLOBAL#geospatial_lon_min': '-180',
            'NC_GLOBAL#geospatial_lat_max': '90',
            'NC_GLOBAL#geospatial_lon_resolution': str(step),
            'NC_GLOBAL#geospatial_lat_resolution': str(step),
        }
        tile = self.raster('tile.tif', [[1, 2], [3, 4]],
                           (159., step, 0., np.nextafter(57., 0.), 0., -step),
                           metadata=metadata)
        outside = self.raster('outside.tif', [[9]],
                              (-180., step, 0., 90., 0., -step), metadata=metadata)
        bounds = (159., 57 - 2 * step, 159 + 2 * step, 57.)
        for paths in ([tile], [tile, outside], [outside, tile]):
            grid = read_crop(paths, bounds)
            np.testing.assert_array_equal(grid.elevation, [[1, 2], [3, 4]])
            self.assertEqual(grid.native_origin, (-180., step, 0., 90., 0., -step))
            self.assertEqual(grid.window_offset, (33 * 240, 339 * 240))
            self.assertEqual(cell_containing_point(grid, (159., 57.)), (0, 0))

        metadata['NC_GLOBAL#geospatial_lat_resolution'] = '1'
        other = self.raster('other.tif', [[9]], (-180., step, 0., 90., 0., -1.),
                            metadata=metadata)
        with self.assertRaisesRegex(ValueError, 'different geographic grids'):
            read_crop([tile, other], bounds)

    def test_four_tiles_meet_at_equator_and_date_line(self):
        # Horizontal and vertical spacing are independent. The tiny
        # latitude offset in the southern tiles comes from GEBCO 2026.
        metadata = {
            'NC_GLOBAL#geospatial_lon_min': '-180',
            'NC_GLOBAL#geospatial_lat_max': '90',
            'NC_GLOBAL#geospatial_lon_resolution': '1',
            'NC_GLOBAL#geospatial_lat_resolution': '0.5',
        }
        paths = []
        for y in (np.nextafter(.5, 0.), 1.8947517166356675e-15):
            for x in (179., -180.):
                i = len(paths)
                paths.append(self.raster(f'{i}.tif', [[i]], (x, 1, 0, y, 0, -.5),
                                         metadata=metadata))
        bounds = (179., -.5, -179., .5)
        for order in (paths, paths[::-1]):
            grid = read_crop(order, bounds)
            self.assertEqual(grid.transform, (179., 1., 0., .5, 0., -.5))
            np.testing.assert_array_equal(grid.elevation, [[0, 1], [2, 3]])

        for x, dx in [(179.01, 1.), (179., 1.01)]:
            bad = self.raster('bad.tif', [[0]], (x, dx, 0, .5, 0, -.5), metadata=metadata)
            with self.assertRaisesRegex(ValueError, 'tile edges'):
                read_crop([bad, *paths[1:]], bounds)
        metadata['NC_GLOBAL#geospatial_lat_resolution'] = '0'
        bad = self.raster('bad.tif', [[0]], (179., 1, 0, .5, 0, -.5), metadata=metadata)
        with self.assertRaisesRegex(ValueError, 'invalid geographic grid metadata'):
            read_crop([bad, *paths[1:]], bounds)

    def test_global_crop_preserves_column_count_and_outward_rounding(self):
        # Multiplying the stored width back by 39 does not give exactly 360.
        width = 360 / 39
        path = self.raster('world.tif', [range(39)], (-180., width, 0., 1., 0., -1.))
        stop = -180 + width
        for east, expected in [(stop, [38, 0]), (np.nextafter(stop, 0), [38, 0, 1])]:
            grid = read_crop([path], (179., 0., east, 1.))
            np.testing.assert_array_equal(grid.elevation, [expected])

    def test_point_registered_seam_keeps_one_sample_and_rejects_missing_tiles(self):
        a = self.raster('a.tif', [[1, 2]], (178.5, 1., 0., 1., 0., -1.))
        b = self.raster('b.tif', [[3, 4]], (-180.5, 1., 0., 1., 0., -1.))
        bounds = (179., 0., -179., 1.)
        grid = read_crop([a, b], bounds)
        np.testing.assert_array_equal(grid.elevation, [[1, 3, 4]])
        with self.assertRaisesRegex(ValueError, '1 missing cells'):
            read_crop([a], bounds)

    def test_date_line_needs_a_geographic_grid_with_whole_columns_per_turn(self):
        for step, crs, message in [(1., 3857, 'WGS84 grid'), (7., 4326, 'whole native columns')]:
            path = self.raster('tile.tif', [[1]], (179., step, 0., 1., 0., -1.), crs)
            with self.assertRaisesRegex(ValueError, message):
                read_crop([path], (179., 0., -179., 1.))

    def test_invalid_crop_requests_are_rejected(self):
        path = self.raster('primary.tif', [[1, 2], [3, 4]])
        for paths, bounds, error in (
            ([], [0, 0, 2, 2], 'source tiles and finite analysis bounds'),
            ([path], [0, 0, float('nan'), 2], 'source tiles and finite analysis bounds'),
            ([path], [2, 0, 1, 2], 'invalid analysis bounds'),
            ([path], [0, 0, 2, 91], 'invalid WGS84 analysis bounds'),
        ):
            with self.subTest(bounds=bounds, paths=paths), self.assertRaisesRegex(ValueError, error):
                read_crop(paths, bounds)

    def test_rotated_primary_grid_is_rejected(self):
        path = self.raster('rotated.tif', [[1, 2], [3, 4]], transform=(0., 1., .1, 2., 0., -1.))
        with self.assertRaisesRegex(ValueError, 'north-up native grid'):
            read_crop([path], [0, 0, 2, 2])

    def test_different_primary_crs_is_rejected(self):
        primary = self.raster('primary.tif', [[1, 2], [3, 4]])
        other = self.raster('other.tif', [[5, 6], [7, 8]], crs=3857)
        with self.assertRaisesRegex(ValueError, 'share one native grid and CRS'):
            read_crop([primary, other], [0, 0, 2, 2])

    def test_primary_tile_outside_crop_leaves_inside_values_unchanged(self):
        primary = self.raster('primary.tif', [[1, 2], [3, 4]])
        outside = self.raster('outside.tif', [[5, 6]], transform=(5., 1., 0., 2., 0., -1.))
        grid = read_crop([primary, outside], [0, 0, 2, 2])
        np.testing.assert_array_equal(grid.elevation, [[1, 2], [3, 4]])
        self.assertEqual(grid.transform, (0., 1., 0., 2., 0., -1.))

    def test_projected_bounds_select_the_exact_native_cells(self):
        values = np.arange(20).reshape(4, 5)
        path = self.raster('polar.tif', values,
                           transform=(2249900., 2., 0., 900100., 0., -2.), crs=3413)
        grid = read_crop([path], [2249902.5, 900094.5, 2249907.5, 900099.5], bounds_crs=3413)
        np.testing.assert_array_equal(grid.elevation, values[:3, 1:4])
        self.assertEqual(grid.transform, (2249902., 2., 0., 900100., 0., -2.))
        self.assertEqual(grid.window_offset, (0, 1))

    def test_projected_domain_gap_fill_preserves_valid_primary_heights(self):
        transform = (2249900., 2., 0., 900100., 0., -2.)
        primary = self.raster('polar.tif', [[3, np.nan], [np.nan, 8]], transform, 3413)
        secondary = self.raster('secondary.tif', [[11, 12], [13, 14]], transform, 3413)
        grid = read_crop([primary], [2249900, 900096, 2249904, 900100], [secondary], bounds_crs=3413)
        np.testing.assert_array_equal(grid.elevation, [[3, 12], [13, 8]])

    def test_crop_offset_preserves_both_sides_of_native_cell_edges(self):
        full = self.raster('full.tif', np.arange(16).reshape(4, 4),
                           (-.2, .1, 0., .2, 0., -.1))
        corner = self.raster('corner.tif', [[15]], (.1, .1, 0., -.1, 0., -.1))
        bounds = (-.2, -.2, .2, .2)
        original = read_crop([full], bounds)
        # Filling the north and west from secondary terrain shifts both axes.
        filled = read_crop([corner], bounds, [full])
        self.assertEqual(filled.window_offset, (-3, -3))
        np.testing.assert_array_equal(filled.elevation, original.elevation)
        west = np.nextafter(.1, 0.)
        north = np.nextafter(-.1, 0.)
        for grid in (original, filled):
            self.assertEqual(cell_containing_point(grid, (west, -.1)), (3, 2))
            self.assertEqual(cell_containing_point(grid, (.1, north)), (2, 3))
            self.assertEqual(cell_containing_point(grid, (.1, -.1)), (3, 3))

    def test_gap_fill_and_height_offset_leave_valid_primary_values_unchanged(self):
        primary = self.raster('primary.tif', [[np.nan, 2], [3, np.nan]])
        secondary = self.raster('secondary.tif', [[11, 12], [13, 14]])
        offset = self.raster('offset.tif', [[1, 2], [3, 4]])
        grid = read_crop([primary], [0, 0, 2, 2], [secondary], offset)
        # Read 11 + 1 and 14 + 4 for the two gaps. Keep the primary 2 and 3.
        np.testing.assert_array_equal(grid.elevation, [[12, 2], [3, 18]])
        self.assertEqual(grid.secondary_cells, 2)

    def test_secondary_uses_bilinear_interpolation(self):
        primary = self.raster('primary.tif', [[np.nan] * 2] * 2,
                              transform=(1., 1., 0., 3., 0., -1.))
        secondary = self.raster('secondary.tif', [[10, 14], [18, 22]],
                                transform=(0., 2., 0., 4., 0., -2.))
        grid = read_crop([primary], [1, 1, 3, 3], [secondary])
        np.testing.assert_allclose(grid.elevation, [[13, 15], [17, 19]])

    def test_unfilled_gaps_are_rejected(self):
        primary = self.raster('primary.tif', [[np.nan, 2], [3, 4]])
        with self.assertRaisesRegex(ValueError, '1 missing cells'):
            read_crop([primary], [0, 0, 2, 2])

    def test_tiles_are_mosaicked_without_resampling(self):
        first = self.raster('first.tif', [[1, 2], [3, 4]])
        second = self.raster('second.tif', [[5, 6], [7, 8]],
                             transform=(2., 1., 0., 2., 0., -1.))
        grid = read_crop([first, second], [0, 0, 4, 2])
        np.testing.assert_array_equal(grid.elevation, [[1, 2, 5, 6], [3, 4, 7, 8]])

    def test_point_grid_tiles_meet_at_independently_rounded_origins(self):
        """Read both sides of a seam, including crops starting or ending on it."""
        step = 1 / 3600
        half = step / 2
        heights = np.arange(3600)
        for horizontal in (True, False):
            values = heights[None, :] if horizontal else heights[:, None]
            tiles = []
            for i in range(2):
                x, y = (32 + i, 3) if horizontal else (33, 4 - i)
                transform = (x - half, step, 0, y + half, 0, -step)
                tiles.append(self.raster(f'tile-{i}.tif', values, transform))

            seam = 33 - half if horizontal else 3 + half
            direction = 1 if horizontal else -1
            before = np.nextafter(seam, -direction * np.inf)
            after = np.nextafter(seam, direction * np.inf)
            start = seam - direction * half
            stop = seam + direction * half
            for lo, hi, expected in (
                (start, stop, [3599, 0]),
                (seam, stop, [0]),
                (before, stop, [3599, 0]),
                (after, stop, [0]),
                (start, seam, [3599]),
                (start, before, [3599]),
                (start, after, [3599, 0]),
            ):
                bounds = ((lo, 3 - half / 2, hi, 3) if horizontal
                          else (33, hi, 33 + half / 2, lo))
                with self.subTest(horizontal=horizontal, bounds=bounds):
                    forward = read_crop(tiles, bounds)
                    reverse = read_crop(tiles[::-1], bounds)
                    self.assertEqual(forward.transform, reverse.transform)
                    self.assertEqual(forward.native_origin, reverse.native_origin)
                    self.assertEqual(forward.window_offset, reverse.window_offset)
                    np.testing.assert_array_equal(forward.elevation, reverse.elevation)
                    np.testing.assert_array_equal(forward.elevation.ravel(), expected)
                    if lo == seam:
                        self.assertEqual(forward.transform[0 if horizontal else 3], seam)

    def test_overlap_keeps_the_last_valid_sample_in_input_order(self):
        west = self.raster('west.tif', [[1, 2, 3, 4]], (0, 1, 0, 1, 0, -1))
        east = self.raster('east.tif', [[5, np.nan, 7, 8]], (1, 1, 0, 1, 0, -1))
        bounds = (0, 0, 5, 1)
        a = read_crop([west, east], bounds)
        b = read_crop([east, west], bounds)
        self.assertEqual(a.transform, b.transform)
        np.testing.assert_array_equal(a.elevation, [[1, 5, 3, 7, 8]])
        np.testing.assert_array_equal(b.elevation, [[1, 2, 3, 4, 8]])

    def test_shift_of_either_point_tile_is_rejected(self):
        """One floating-point step can disappear when adding the tile width."""
        step = 1 / 3600
        for tile in (0, 1):
            for toward in (-np.inf, np.inf):
                edges = [32 - step / 2, 33 - step / 2]
                edges[tile] = np.nextafter(edges[tile], toward)
                tiles = [
                    self.raster(f'tile-{i}.tif', [[1]], (x, step, 0, 1, 0, -step))
                    for i, x in enumerate(edges)
                ]
                for order in (tiles, tiles[::-1]):
                    with self.subTest(tile=tile, toward=toward, order=order):
                        with self.assertRaisesRegex(ValueError, 'not aligned'):
                            read_crop(order, (32, 1 - step, 33, 1))

    def test_decimal_area_grid_keeps_exact_edges_and_bounds(self):
        west = self.raster('west.tif', [[1, 2, 3]], (0, .1, 0, .1, 0, -.1))
        east = self.raster('east.tif', [[4, 5, 6]], (.3, .1, 0, .1, 0, -.1))
        bounds = (.3, 0., .6, .1)
        for order in ([west, east], [east, west]):
            grid = read_crop(order, bounds)
            np.testing.assert_array_equal(grid.elevation, [[4, 5, 6]])
            self.assertEqual(grid.geographic_bounds(), bounds)

    def test_projected_tiles_preserve_their_local_affine_grid(self):
        # Subtracting a tile width from the next tile's edge loses precision.
        origin = .02
        step = 30.
        tiles = [
            self.raster(f'tile-{i}-{j}.tif', [[2 * i + j]],
                        (origin + j * step, step, 0, origin - i * step, 0, -step), 3857)
            for i in range(2) for j in range(2)
        ]
        for order in (tiles, tiles[::-1]):
            grid = read_crop(
                order, (origin, origin - 60, origin + 60, origin), bounds_crs=3857
            )
            np.testing.assert_array_equal(grid.elevation, [[0, 1], [2, 3]])
            self.assertEqual(grid.transform, (origin, step, 0, origin, 0, -step))

    def test_misaligned_primary_tiles_are_rejected(self):
        first = self.raster('first.tif', [[1, 2], [3, 4]])
        for shifted_origin in (.5, np.nextafter(2.0, np.inf)):
            with self.subTest(shifted_origin=shifted_origin):
                second = self.raster('second.tif', [[5, 6], [7, 8]],
                                     transform=(shifted_origin, 1., 0., 2., 0., -1.))
                with self.assertRaisesRegex(ValueError, 'not aligned'):
                    read_crop([first, second], [0, 0, 4, 2])

    def test_wrapped_and_local_crops_share_tiles_but_keep_separate_windows(self):
        east = self.raster('east.tif', [[1, 2]], (178., 1., 0., 1., 0., -1.))
        west = self.raster('west.tif', [[3, 4]], (-180., 1., 0., 1., 0., -1.))
        domains = [((179., 0., -179., 1.), 4326), ((-180., 0., -178., 1.), 4326)]
        with terrain.open_elevation_crops([east, west], domains) as (wrapped, local):
            for crop, expected in [(wrapped, [[2, 3]]), (local, [[3, 4]])]:
                grid = crop.read()
                np.testing.assert_array_equal(grid.elevation, expected)
                self.assertEqual(crop.geographic_bounds(), grid.geographic_bounds())

    def test_overlapping_crops_share_native_grid_node_identity(self):
        path = self.raster('primary.tif', np.arange(16).reshape(4, 4),
                           transform=(0., 1., 0., 4., 0., -1.))
        domains = [((0, 0, 3, 3), 4326), ((1, 1, 4, 4), 4326)]
        with terrain.open_elevation_crops([path], domains) as crops:
            first, second = (crop.read_native() for crop in crops)
        self.assertEqual(first.cell_coordinates(1, 1, center=False),
                         second.cell_coordinates(2, 0, center=False))
        self.assertEqual((first.window_offset[0] + 1, first.window_offset[1] + 1),
                         (second.window_offset[0] + 2, second.window_offset[1]))


if __name__ == '__main__':
    unittest.main()
