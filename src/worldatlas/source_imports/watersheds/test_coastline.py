"""Check coastal classification on the source grid, including the longitude seam."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import numpy as np
from osgeo import gdal
from pyproj import CRS, Transformer
from shapely.geometry import LineString, box, mapping

from worldatlas.source_imports.watersheds.coastline import CoastalLand
from worldatlas.source_imports.watersheds.terrain import (
    TerrainGrid,
    geographic_envelope,
    open_elevation_crops,
)


class CoastalLandTests(TestCase):
    def test_inland_crop_has_no_ocean_cells(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'land.geojson'
            path.write_text(json.dumps(mapping(box(-1, -1, 2, 2))))
            grid = TerrainGrid(np.zeros((2, 2)), (0., .5, 0., 1., 0., -.5), 'EPSG:4326')
            coast = CoastalLand(path, (0., 0., 1., 1.))
            np.testing.assert_array_equal(coast.ocean_cells(grid), np.zeros((2, 2), dtype=bool))

    def test_coast_uses_the_near_side_of_the_date_line(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'land.geojson'
            for sign in (1, -1):
                path.write_text(json.dumps(mapping(box(sign * 179.5, 0, -sign * 180, 1))))
                left = 179. if sign == 1 else -180.
                grid = TerrainGrid(np.zeros((1, 4)), (left, .25, 0, 1, 0, -1), 'EPSG:4326')
                coast = CoastalLand(path, grid.geographic_bounds())
                expected = [True, True, False, False][::sign]
                np.testing.assert_array_equal(coast.ocean_cells(grid), [expected])

    def test_coastline_source_must_cover_land_with_polygons(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'line.geojson'
            path.write_text(json.dumps(mapping(LineString([(0, 0), (1, 1)]))))
            with self.assertRaisesRegex(ValueError, 'must contain polygons'):
                CoastalLand(path, (0., 0., 1., 1.))

    def test_projected_crop_sees_land_on_both_sides_of_the_antimeridian(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'land.geojson'
            path.write_text(json.dumps({
                'type': 'FeatureCollection',
                'features': [
                    {'type': 'Feature', 'properties': {}, 'geometry': mapping(polygon)}
                    for polygon in (box(179, -1, 179.5, 1), box(-179.5, -1, -179, 1))
                ],
            }))
            project = Transformer.from_crs(4326, 3832, always_xy=True)
            left, top = project.transform(179, .5)
            right, bottom = project.transform(-179, -.5)
            grid = TerrainGrid(
                np.zeros((1, 4)),
                (left, (right - left) / 4, 0., top, 0., bottom - top),
                'EPSG:3832',
            )
            with gdal.GetDriverByName('GTiff').Create(
                str(Path(directory) / 'dem.tif'), 4, 1, 1
            ) as elevation:
                elevation.SetProjection(CRS.from_epsg(3832).to_wkt())
                elevation.SetGeoTransform(grid.transform)
            with open_elevation_crops(
                [Path(directory) / 'dem.tif'], [((left, bottom, right, top), 3832)]
            ) as (crop,):
                self.assertEqual(crop.geographic_bounds(), grid.geographic_bounds())
                extent = geographic_envelope([crop.geographic_bounds()])
            self.assertEqual((extent[0], extent[2]), (-180, 180))
            coast = CoastalLand(path, extent)
            np.testing.assert_array_equal(coast.ocean_cells(grid), [[False, True, True, False]])
