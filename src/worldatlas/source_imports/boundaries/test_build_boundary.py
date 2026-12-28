"""Build a small boundary from files and check how the importer saves it."""
import gzip
import hashlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import psycopg
from osgeo import gdal
from psycopg.types.json import Jsonb
from pyproj import CRS, Transformer
from shapely import line_merge
from shapely.geometry import LineString, MultiLineString, box, mapping

from worldatlas.geodesy.wgs84 import geodesic_distance
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.partition import divide_regions, geographic_cuts, split_grid_line
from worldatlas.map_build.core.rle import complete_row
from worldatlas.map_build.division.areas import divide_area
from worldatlas.shared.files import compact_json_bytes, sha256_file
from worldatlas.source_assets.test_support import insert_source
from worldatlas.source_imports.boundaries.build_boundary import (
    construct_boundary,
    section_breaks,
)
from worldatlas.source_imports.boundaries.sources import Sources
from worldatlas.source_imports.run_import import run_import
from worldatlas.source_imports.watersheds.calculation import calculate_watersheds
from worldatlas.source_imports.watersheds.terrain import ElevationCrop
from worldatlas.source_imports.watersheds.test_basins import write_basin_shapefile


def write_basin_archive(archive, *, north=.02):
    """Write the two fixture basins to the archive used by the construction.

    Args:
        archive: Destination ZIP path in the fixture directory.
        north: Northern latitude of both source polygons.
    """
    basin = archive.with_suffix('.shp')
    write_basin_shapefile(basin, 'BASIN', [(41, box(-.01, -.01, .003, north)),
                                         (99, box(.003, -.01, .02, north))])
    with zipfile.ZipFile(archive, 'w') as output:
        for suffix in ('.shp', '.shx', '.dbf', '.prj'):
            member = basin.with_suffix(suffix)
            output.write(member, member.name)


def add_coastal_land(files, recipe, directory):
    """Keep the northern row outside the land polygons in the coastal fixture."""
    land = Path(directory) / 'land.geojson'
    land.write_text(json.dumps({
        'type': 'FeatureCollection',
        'features': [{'type': 'Feature', 'properties': {},
                      'geometry': mapping(box(-.01, -.01, .02, .005))}],
    }))
    files['land'] = land
    recipe['terrains']['ridge']['coastal_land'] = 'land'


def fixtures(directory):
    """Write the tiny maps needed for a complete boundary test.

    Each row of heights is 0, 1, 2, 2, 1, 0. Water drains away from
    the two middle columns toward the two different basins.

    Args:
        directory: Temporary directory for the source files.

    Returns:
        The local source paths and the corresponding construction arguments.
    """
    raster = directory / 'dem.tif'
    ds = gdal.GetDriverByName('GTiff').Create(str(raster), 6, 6, 1, gdal.GDT_Float32)
    ds.SetGeoTransform((0., .001, 0., .006, 0., -.001))
    ds.SetProjection(CRS.from_epsg(4326).to_wkt())
    ds.GetRasterBand(1).WriteArray(np.tile([0, 1, 2, 2, 1, 0], (6, 1)))
    ds = None
    archive = directory / 'basins.zip'
    write_basin_archive(archive)
    geometry = directory / 'lines.geojson'
    geometry.write_text(json.dumps({'type': 'FeatureCollection', 'features': [
        {'type': 'Feature', 'properties': {}, 'geometry': {'type': 'LineString',
         'coordinates': [[.001, .005], [.005, .005]]}},
        {'type': 'Feature', 'properties': {}, 'geometry': {'type': 'LineString',
         'coordinates': [[.001, .001], [.005, .001]]}},
    ]}))
    files = {'dem': raster, 'basins': archive, 'lines': geometry}
    recipe = {
        'feature_id': 'test-divide',
        'sources': {name: '__watershed_' + name for name in files},
        'lines': {name: {'source': 'lines', 'geojson_feature': i}
                  for i, name in enumerate(('before', 'after'))},
        'drainage': {'local': {'basins': [{'source': 'basins', 'member': 'basins.shp'}],
                     'basin_attribute': 'BASIN', 'groups': {'3': [41], '100': [99]}}},
        'terrains': {'ridge': {'primary': ['dem'], 'domains': [{'bounds': [0, 0, .006, .006]}],
                    'drainage': 'local', 'interfaces': [[3, 100]]}},
        'sections': [{'line': 'before'}, {'divide': 'ridge'}, {'line': 'after'}],
        'joins': [{'near': [.003, .005]}, {'near': [.003, .001]}],
        'start': {'line': 'before', 'vertex': 0},
        'end': {'line': 'after', 'vertex': 1},
    }
    return files, recipe


def reference_vertices(files, recipe, points):
    """Expose the requested points as vertices of a fixture source line."""
    path = files['lines']
    data = json.loads(path.read_text())
    recipe['lines']['reference'] = {'source': 'lines', 'geojson_feature': len(data['features'])}
    data['features'].append({'geometry': {'type': 'LineString', 'coordinates': points}})
    path.write_text(json.dumps(data))
    return [{'line': 'reference', 'vertex': i} for i in range(len(points))]


def build_connector(points, step):
    """Join two reference vertices and optionally trim at a second pair."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'lines.json'
        path.write_text('{"features":[]}')
        files = {'lines': path}
        recipe = {'lines': {}}
        vertices = reference_vertices(files, recipe, points)
        connector = {'start': vertices[0], 'end': vertices[1], 'max_step_m': step}
        return construct_boundary(
            files, line_selections=recipe['lines'], sections=[{'geodesic': connector}],
            joins=[], start=vertices[-2], end=vertices[-1],
        )


def build_fixture(recipe, files):
    """Build a boundary from the fixture settings.

    Args:
        recipe: Fixture recipe containing the selected sections and terrain.
        files: Verified local source paths keyed by source alias.

    Returns:
        Constructed boundary and its calculation report.
    """
    return construct_boundary(
        files, line_selections=recipe['lines'], sections=recipe['sections'],
        joins=recipe['joins'], start=recipe['start'], end=recipe['end'],
        terrains=recipe.get('terrains'), drainage=recipe.get('drainage'),
    )


class ConstructionTests(unittest.TestCase):
    """Calculate small native-grid boundaries from local source files."""

    def test_section_breaks_count_only_real_edges_at_the_date_line(self):
        geometry = dict(type='LineString', coordinates=[
            [179, 1], [-180, 2], [-179, 3], [-178, 3], [-177, 4],
        ])
        report = dict(after_edges=[1, 2], connections={
            '0': {'point_snap_m': 15.0},
            '1': {'waypoints': [{'length_m': 2.5}, {'length_m': 3.0}]},
        })
        breaks = section_breaks(geometry, report, {}, {})
        self.assertEqual(breaks['after_edges'], [1, 2])
        self.assertEqual(breaks['connector_m'], {'0': 15.0, '1': 5.5})
    def test_numeric_and_text_waterway_reversals_produce_the_same_result(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            river = Path(directory) / 'river.osm'
            river.write_text('<osm version="0.6"><node id="1" lon=".001" lat=".005" version="1"/>'
                             '<node id="2" lon=".001" lat=".001" version="1"/>'
                             '<way id="11" version="1"><nd ref="1"/><nd ref="2"/>'
                             '<tag k="waterway" v="stream"/></way></osm>')
            files['river'] = river
            drainage = recipe['drainage']['local']
            drainage.update(waterways=['river'], waterway_groups={'3': ['11']})
            for way_id in (11, '11'):
                with self.subTest(way_id=way_id):
                    drainage['reverse_waterways'] = [way_id]
                    geometry, report = build_fixture(recipe, files)
                    self.assertEqual(geometry['coordinates'][1:-1], [
                        [.003, .005], [.003, .004], [.003, .003], [.003, .002], [.003, .001],
                    ])
                    self.assertEqual(
                        report['terrain']['ridge']['network']['reversed_waterways'], {'11': 1},
                    )

    def test_unresolved_river_stops_before_terrain_processing(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            river = Path(directory) / 'rivers.osm'
            river.write_text('<osm version="0.6"><node id="1" lon=".0001" lat=".005"/>'
                             '<node id="2" lon=".0002" lat=".003"/>'
                             '<node id="3" lon=".0001" lat=".001"/>'
                             '<node id="4" lon=".0003" lat=".001"/>'
                             '<way id="10"><nd ref="1"/><nd ref="2"/><tag k="waterway" v="stream"/></way>'
                             '<way id="20"><nd ref="2"/><nd ref="3"/><tag k="waterway" v="stream"/></way>'
                             '<way id="30"><nd ref="2"/><nd ref="4"/><tag k="waterway" v="stream"/></way></osm>')
            files['rivers'] = river
            recipe['drainage']['local'].update(waterways=['rivers'], waterway_groups={3: ['20']})
            bounds = recipe['terrains']['ridge']['domains'][0]['bounds']
            # Both requests include the same first column of the elevation grid.
            for west in (0., .0005):
                bounds[0] = west
                with self.subTest(west=west), patch.object(ElevationCrop, 'read_native') as terrain:
                    with self.assertRaisesRegex(ValueError, 'unresolved downstream route'):
                        build_fixture(recipe, files)
                    terrain.assert_not_called()

            # At the next cell edge the entire fork is outside the crop.
            bounds[0] = .001
            _, report = build_fixture(recipe, files)
            self.assertEqual(report['terrain']['ridge']['domains'][0]['seeds']['nearby_ways'], 0)

    def test_final_connector_crossing_is_rejected_by_the_pipeline(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            river = Path(directory) / 'river.osm'
            river.write_text('<osm version="0.6"><node id="1" lon=".002" lat=".0022"/>'
                             '<node id="2" lon=".002" lat=".0038"/>'
                             '<way id="10"><nd ref="1"/><nd ref="2"/>'
                             '<tag k="waterway" v="stream"/></way></osm>')
            files['river'] = river
            recipe['drainage']['local']['waterways'] = ['river']
            fork, _ = reference_vertices(files, recipe, [[.001, .003], [.001, .005]])
            recipe['sections'][1].update(via=[fork], max_step_m=10.)
            with self.assertRaisesRegex(ValueError, 'boundary crosses a river or stream'):
                build_fixture(recipe, files)

    def test_divide_waypoints_need_no_stored_attachment_coordinates(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            points = [[.0032, .004], [.0028, .002]]
            recipe['sections'][1].update(
                via=reference_vertices(files, recipe, points), max_step_m=10.
            )
            geometry, report = build_fixture(recipe, files)
            coordinates = geometry['coordinates']
            self.assertEqual(coordinates[0], [.001, .005])
            self.assertEqual(coordinates[-1], [.005, .001])
            self.assertLess(coordinates.index(points[0]), coordinates.index(points[1]))
            self.assertIn('waypoints', report['connections']['1'])

    def test_divide_can_pass_through_a_fork_with_distinct_destinations(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            river = Path(directory) / 'fork.osm'
            river.write_text('<osm version="0.6"><node id="1" lon=".0028" lat=".0035"/>'
                             '<node id="2" lon=".003" lat=".003"/>'
                             '<node id="3" lon=".001" lat=".0025"/>'
                             '<node id="4" lon=".005" lat=".0025"/>'
                             '<way id="10"><nd ref="1"/><nd ref="2"/><tag k="waterway" v="stream"/></way>'
                             '<way id="20"><nd ref="2"/><nd ref="3"/><tag k="waterway" v="stream"/></way>'
                             '<way id="30"><nd ref="2"/><nd ref="4"/><tag k="waterway" v="stream"/></way></osm>')
            files['river'] = river
            drainage = recipe['drainage']['local']
            drainage.update(waterways=['river'], waterway_groups={'3': [20], '100': [30]})
            recipe['sections'][1].update(via=[{'source': 'river', 'node': 2}], max_step_m=10.)
            geometry, report = build_fixture(recipe, files)
            self.assertIn([.003, .003], geometry['coordinates'])
            self.assertEqual(report['river_checks'][0]['shared_drainage_contacts'], [{'node': '2', 'groups': [3, 100]}])
            drainage['waterway_groups'] = {'3': [20, 30]}
            _, report = build_fixture(recipe, files)
            self.assertEqual(report['river_checks'][0]['shared_drainage_contacts'], [])

    def test_drainage_and_both_domains_share_one_open_elevation_tile(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            expected, _ = build_fixture(recipe, files)
            recipe['terrains']['ridge']['domains'] = [
                {'bounds': [0, .003, .006, .006]}, {'bounds': [0, 0, .006, .003]}]
            with patch.object(gdal, 'Open', wraps=gdal.Open) as opened:
                actual, _ = build_fixture(recipe, files)
            self.assertEqual(actual, expected)
            self.assertEqual(sum(call.args[0] == str(files['dem']) for call in opened.call_args_list), 1)

    def test_closed_sink_is_applied_only_to_domains_that_contain_it(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            expected, _ = build_fixture(recipe, files)
            recipe['terrains']['ridge']['domains'] = [
                {'bounds': [0, .003, .006, .006]}, {'bounds': [0, 0, .006, .003]}]
            recipe['terrains']['ridge']['closed_sinks'] = [
                {'point': recipe['start'], 'group': 3}]
            actual, _ = build_fixture(recipe, files)
            self.assertEqual(actual, expected)

    def test_closed_sink_outside_all_domains_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            recipe['terrains']['ridge']['closed_sinks'] = [
                {'point': [.02, .02], 'group': 3}]
            with self.assertRaisesRegex(ValueError, 'outside every analysis domain'):
                build_fixture(recipe, files)

    def test_drainage_domains_still_require_increasing_bounds(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            recipe['terrains']['ridge']['domains'][0]['bounds'] = [179, 0, -179, 1]
            with self.assertRaisesRegex(ValueError, 'requires increasing bounds'):
                build_fixture(recipe, files)

    def test_terrain_requires_a_domain_and_known_sink_groups(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            terrain = recipe['terrains']['ridge']
            valid_domains = terrain['domains']
            terrain['domains'] = []
            with self.assertRaisesRegex(ValueError, 'at least one analysis domain'):
                build_fixture(recipe, files)
            terrain['domains'] = valid_domains
            terrain['closed_sinks'] = [{'point': recipe['start'], 'group': -1}]
            with self.assertRaisesRegex(ValueError, 'known group IDs'):
                build_fixture(recipe, files)

    def test_closed_sink_must_agree_with_mapped_stream(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            river = Path(directory) / 'river.osm'
            river.write_text('<osm version="0.6"><node id="1" lon=".0012" lat=".0045"/>'
                             '<node id="2" lon=".0012" lat=".0015"/>'
                             '<way id="11"><nd ref="1"/><nd ref="2"/>'
                             '<tag k="waterway" v="stream"/></way></osm>')
            files['river'] = river
            recipe['drainage']['local'].update(waterways=['river'], waterway_groups={'3': [11]})
            expected, _ = build_fixture(recipe, files)
            sink = {'point': [.0012, .0035], 'group': 3}
            recipe['terrains']['ridge']['closed_sinks'] = [sink]
            actual, _ = build_fixture(recipe, files)
            self.assertEqual(actual, expected)
            sink['group'] = 100
            with self.assertRaisesRegex(ValueError, 'closed drainage destination conflicts'):
                build_fixture(recipe, files)

    def test_each_flow_section_resolves_its_point_once_for_seeding_and_routing(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            sources = Sources(files)
            points = [(.0045, .0035), (.0045, .0025)]
            lines = {'heads': LineString(points)}
            sections = [{'flow': {'terrain': 'ridge', 'point': {'line': 'heads', 'vertex': i},
                                  'inside_group': 100, 'outside_groups': [3], 'max_step_m': 30.}}
                        for i in range(2)]
            with patch.object(sources, 'resolve_recipe_point', wraps=sources.resolve_recipe_point) as resolve:
                result = calculate_watersheds(sources, lines, sections, recipe['terrains'], recipe['drainage'])
            self.assertEqual(resolve.call_count, 2)
            self.assertEqual([result.routes[i][0].coords[-1] for i in range(2)], points)

    def test_boundary_can_use_a_stream_head_and_explicit_geodesic_connector(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            points = [[.0045, .0035], [.0055, .0035]]
            point, last = reference_vertices(files, recipe, points)
            head = {'terrain': 'ridge', 'point': point, 'inside_group': 100,
                    'outside_groups': [3], 'max_step_m': 30.}
            recipe.update(
                sections=[{'divide': 'ridge'}, {'flow': head},
                          {'geodesic': {'start': point, 'end': last, 'max_step_m': 30.}}],
                joins=[{'near': [.003, .0035]}, {'near': points[0]}],
                start={'nearest_divide': 'ridge', 'near': [.003, .005]}, end=last,
            )
            geometry, report = build_fixture(recipe, files)
            self.assertIn(points[0], geometry['coordinates'])
            self.assertEqual(geometry['coordinates'][-1], points[1])
            self.assertGreater(report['connections']['1']['flow_cells'], 0)
            self.assertEqual(report['connectors']['2']['start'], points[0])
            domains = recipe['terrains']['ridge']['domains']
            domains.append({'bounds': [0, .003, .006, .006]})
            with self.assertRaisesRegex(ValueError, 'requires one continuous terrain domain'):
                build_fixture(recipe, files)

    def test_disconnected_terrain_does_not_constrain_a_published_section(self):
        # Two small terrain crops touch opposite map edges at different latitudes.
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            step = 1 / 16
            width = int(360 / step)
            dem = gdal.GetDriverByName('GTiff').Create(str(files['dem']), width, 12, 1, gdal.GDT_Float32)
            dem.SetProjection(CRS.from_epsg(4326).to_wkt())
            dem.SetGeoTransform((-180, step, 0, 3 * step, 0, -step))
            dem.GetRasterBand(1).WriteArray(np.tile([0, 1, 2, 2, 1, 0] * 2, (width, 1)).T)
            dem = None
            west = 180 - 6 * step
            files['basins'] = Path(directory) / 'both.shp'
            write_basin_shapefile(files['basins'], 'BASIN', [
                (41, box(west, 0, 180, 1)), (99, box(west, -1, 180, 0)),
                (42, box(-180, -6 * step, -west, 1)), (98, box(-180, -1, -west, -6 * step)),
            ])
            recipe['drainage']['local'].update(
                basins=[{'source': 'basins'}], groups={'3': [41, 42], '100': [99, 98]})
            primary = {'bounds': [west, -3 * step, 180, 3 * step]}
            remote = {'bounds': [-180, -9 * step, -west, -3 * step]}
            bank = [[180 - 2 * step, 0], [180, step]]
            data = json.loads(files['lines'].read_text())
            data['features'][0]['geometry']['coordinates'] = [[west, 0], [west, step]]
            data['features'][1]['geometry']['coordinates'] = bank
            files['lines'].write_text(json.dumps(data))
            recipe.update(
                sections=[{'divide': 'ridge'}, {'line': 'after'}], joins=[{'near': bank[0]}],
                start={'nearest_divide': 'ridge', 'near': {'line': 'before', 'vertex': 0}},
            )
            expected = [[west + i * step, 0] for i in range(5)] + [bank[-1]]
            for domains in ([primary], [primary, remote], [remote, primary]):
                recipe['terrains']['ridge']['domains'] = domains
                geometry, report = build_fixture(recipe, files)
                self.assertEqual(geometry['coordinates'], expected)
                self.assertEqual(report['joins'], bank[:1])
                self.assertEqual(report['after_edges'], [4])

    def test_projected_divide_cannot_create_a_false_greenwich_join(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            west = 830400
            with gdal.GetDriverByName('GTiff').Create(
                str(files['dem']), 6, 6, 1, gdal.GDT_Float32
            ) as dem:
                dem.SetProjection(CRS.from_epsg(32660).to_wkt())
                dem.SetGeoTransform((west, 1000, 0, 3000, 0, -1000))
                dem.GetRasterBand(1).WriteArray(np.tile([0, 1, 2, 2, 1, 0], (6, 1)).T)
            files['basins'] = Path(directory) / 'both.shp'
            write_basin_shapefile(files['basins'], 'BASIN', [
                (41, box(179, 0, 180, 1)), (99, box(179, -1, 180, 0)),
                (42, box(-180, 0, -179, 1)), (98, box(-180, -1, -179, 0)),
            ])
            recipe['drainage']['local'].update(
                basins=[{'source': 'basins'}], groups={'3': [41, 42], '100': [99, 98]})
            # The crop stops just west of 180°, but the last full cell crosses it.
            domain = {'bounds': [west, -3000, west + 3570, 3000], 'crs': 32660}
            recipe['terrains']['ridge']['domains'] = [domain]
            _, end = reference_vertices(files, recipe, [[0, -.01], [0, .01]])
            recipe.update(
                sections=[{'divide': 'ridge'}, {'line': 'reference'}],
                joins=[{'near': [0, 0]}],
                start={'nearest_divide': 'ridge', 'near': [179.995, 0]}, end=end,
            )
            with self.assertRaisesRegex(ValueError, 'divide edge crosses the date line'):
                build_fixture(recipe, files)

            # Keeping only local edges allows a real intersection in the same crop.
            domain['output_bounds'] = [west, -3000, west + 3000, 3000]
            reference_vertices(files, recipe, [[179.99, -.01], [179.99, .01]])
            recipe['joins'] = [{'near': [179.99, 0]}]
            _, report = build_fixture(recipe, files)
            self.assertEqual(report['joins'], [[179.99, 0]])

    def test_divide_endpoint_cannot_use_false_greenwich_crossing(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            reference_vertices(files, recipe, [[179., .0045], [-179., .0045]])
            recipe.update(
                sections=[{'divide': 'ridge'}], joins=[],
                start={'intersection': ['ridge', 'reference'], 'near': [.003, .0045]},
                end={'nearest_divide': 'ridge', 'near': [.003, .001]},
            )
            with self.assertRaisesRegex(ValueError, 'no source-supported intersection'):
                build_fixture(recipe, files)

    def test_ring_vertex_selection_keeps_the_closing_position(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            square = [[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]
            vertices = reference_vertices(files, recipe, square)
            recipe = dict(lines=recipe['lines'], sections=[{'line': 'reference'}], joins=[])
            for first, last, expected in (
                (3, 4, square[3:]), (4, 3, square[3:][::-1]),
                (3, 0, square[3::-1]), (0, 4, square),
            ):
                recipe.update(start=vertices[first], end=vertices[last])
                self.assertEqual(build_fixture(recipe, files)[0]['coordinates'], expected)
            recipe['sections'][0]['arc_through'] = [1, 0]
            recipe.update(start=vertices[3], end=vertices[4])
            self.assertEqual(build_fixture(recipe, files)[0]['coordinates'], square[3::-1])
            recipe['sections'][0]['arc_through'] = square[0]
            with self.assertRaisesRegex(ValueError, 'arc_through'):
                build_fixture(recipe, files)

    def test_indexed_cut_preserves_vertices_at_the_same_cumulative_distance(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            points = [[-150, 0], [1, 0], [1.0000000000000002, 0], [10, 0]]
            vertices = reference_vertices(files, recipe, points)
            single = dict(lines=recipe['lines'], sections=[{'line': 'reference'}], joins=[])
            for first, last in ((0, 2), (1, 2), (1, 3)):
                expected = points[first:last + 1]
                for start, end, ordered in (
                    (first, last, expected), (last, first, expected[::-1]),
                ):
                    selection = dict(single, start=vertices[start], end=vertices[end])
                    geometry, _ = build_fixture(selection, files)
                    self.assertEqual(geometry['coordinates'], ordered)

    def test_flow_measurements_follow_the_retained_connector(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            # Use the exact longitude of the last cell centre.
            x = 4.5 * .001
            offsets = [[x, .0039], [.004, .0035], [x, .0037]]
            head, early, partial = reference_vertices(files, recipe, offsets)
            flow = {'terrain': 'ridge', 'point': head, 'inside_group': 100,
                    'outside_groups': [3], 'max_step_m': 100.}
            recipe.update(sections=[{'divide': 'ridge'}, {'flow': flow}],
                          joins=[{'near': [.003, .0035]}],
                          start={'nearest_divide': 'ridge', 'near': [.003, .005]})
            for last, latitude in ((early, .0035), (partial, .0037), (head, .0039)):
                recipe['end'] = last
                geometry, report = build_fixture(recipe, files)
                length = geodesic_distance((x, .0035), (x, latitude))
                self.assertEqual(section_breaks(geometry, report, {}, {})['connector_m'], {'1': length})
                self.assertEqual(report['connections']['1']['point_snap_m'], length)
            recipe['start'], recipe['end'] = recipe['end'], recipe['start']
            recipe['sections'].reverse()
            geometry, report = build_fixture(recipe, files)
            self.assertEqual(section_breaks(geometry, report, {}, {})['connector_m'], {'0': length})
            recipe.update(sections=[{'flow': flow}], joins=[], start=head, end=partial)
            geometry, report = build_fixture(recipe, files)
            self.assertEqual(report['connections']['0']['point_snap_m'],
                             geodesic_distance((x, .0039), (x, .0037)))

    def test_shifted_longitudes_keep_exact_joins_and_reject_gaps(self):
        a, b = -100.10000000000002, -100.1
        self.assertEqual(a + 360, b + 360)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'coasts.json'
            def write_lines(x):
                lines = [[[179, 1], [-110.877, 1.5], [x, 2]], [[b, 2], [-100, 3]]]
                path.write_text(json.dumps({'features': [{'geometry': {
                    'type': 'LineString', 'coordinates': points}} for points in lines]}))
            files = {'data': path}
            start = {'line': 'crossing', 'vertex': 0}
            tip = {'line': 'coast', 'vertex': 0}
            contact = {'intersection': ['coast', 'crossing'], 'near': [b, 2]}
            recipe = dict(lines={key: dict(source='data', geojson_feature=i)
                                 for i, key in enumerate(('crossing', 'coast'))},
                          sections=[{'line': 'crossing'}, {'line': 'coast'}],
                          start=start, end={'line': 'coast', 'vertex': 1}, joins=[{'near': [b, 2]}])
            write_lines(a)
            with self.assertRaisesRegex(ValueError, 'intersection'):
                build_fixture(recipe, files)
            single = dict(recipe, sections=recipe['sections'][:1], joins=[])
            for end in (tip, contact):
                with self.assertRaises(ValueError):
                    build_fixture(dict(single, end=end), files)
            write_lines(b)
            geometry, report = build_fixture(recipe, files)
            self.assertEqual(geometry['coordinates'][1:], [[-110.877, 1.5], [b, 2], [-100, 3]])
            self.assertEqual(report['joins'], [[b, 2]])
            self.assertEqual(section_breaks(geometry, report, {}, {})['after_edges'], [2])
            for end in (tip, contact):
                g, _ = build_fixture(dict(single, end=end), files)
                self.assertEqual(g['coordinates'][-1], [b, 2])

    def test_join_resolves_signed_vertex_before_trimming_in_either_source_order(self):
        a, b = -100.10000000000002, -100.1
        self.assertEqual(a + 360, b + 360)
        coast = [[179, 0], [a, 1], [b, 1], [-98, 2]]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'lines.json'
            selections = {
                'coast': dict(source='data', geojson_feature=0),
                'bank': dict(source='data', geojson_feature=1),
            }
            for line in (coast, coast[::-1]):
                for x in (a, b):
                    path.write_text(json.dumps({'features': [
                        {'geometry': {'type': 'LineString', 'coordinates': points}}
                        for points in (line, [[x, 1], [x, 2]])
                    ]}))
                    for start in (coast[0], coast[-1]):
                        recipe = dict(
                            line_selections=selections,
                            sections=[{'line': 'coast'}, {'line': 'bank'}],
                            start=dict(line='coast', vertex=line.index(start)),
                            end=dict(line='bank', vertex=1), joins=[{'near': [x, 1]}],
                        )
                        with self.subTest(x=x, start=start, order=line[0]):
                            geometry, report = construct_boundary({'data': path}, **recipe)
                            walk = coast if start == coast[0] else coast[::-1]
                            cut = walk.index([x, 1])
                            self.assertEqual(report['joins'], [[x, 1]])
                            self.assertEqual(report['after_edges'], [cut])
                            self.assertEqual(geometry['coordinates'], walk[:cut + 1] + [[x, 2]])

    def test_a_discarded_tail_cannot_break_a_tie_between_two_crossings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'lines.json'
            for tail in ([], [[179.75, 0]]):
                lines = [
                    [[-178, 0], [-179, 0], [-180, 0], *tail],
                    [[-179, 0], [-179.5, 1], [-180, 0], [-179, -1]],
                ]
                path.write_text(json.dumps({'features': [
                    {'geometry': {'type': 'LineString', 'coordinates': line}}
                    for line in lines
                ]}))
                geometry, report = construct_boundary(
                    {'data': path}, line_selections={
                        name: dict(source='data', geojson_feature=i)
                        for i, name in enumerate(('a', 'b'))},
                    start=dict(line='a', vertex=0), end=dict(line='b', vertex=3),
                    sections=[{'line': 'a'}, {'line': 'b'}], joins=[{'near': [-179.5, 0]}],
                )
                self.assertEqual(report['after_edges'], [2])
                self.assertEqual(geometry['coordinates'], [
                    [-178, 0], [-179, 0], [-180, 0], [-179, -1],
                ])

    def test_no_vertex_needs_to_survive_a_float_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            points = [[.1, 0], [179.9, 0], [-179.9, 0], [-.1, 0]]
            for order in (points, points[::-1]):
                vertices = reference_vertices(files, recipe, order)
                geometry, _ = build_fixture(dict(
                    lines=recipe['lines'], sections=[{'line': 'reference'}],
                    joins=[], start=vertices[0], end=vertices[-1]), files)
                self.assertEqual(geometry['coordinates'], order)

    def test_date_line_shift_cannot_collapse_distinct_vertices_inside_a_path(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            points = [[179., 0.], [-100.10000000000002, 1.], [-100.1, 1.], [-98., 2.]]
            vertices = reference_vertices(files, recipe, points)
            for start, end in ((0, 3), (0, 2), (2, 0), (1, 3), (1, 2)):
                with self.subTest(start=start, end=end):
                    geometry, _ = build_fixture(dict(
                        lines=recipe['lines'], sections=[{'line': 'reference'}],
                        joins=[], start=vertices[start], end=vertices[end]), files)
                    expected = points[min(start, end):max(start, end) + 1]
                    self.assertEqual(geometry['coordinates'],
                                     expected if start < end else expected[::-1])

    def test_date_line_split_is_not_a_join_inside_a_shared_stretch(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'lines.json'
            for first, second, join in (
                ([[179, 0], [-179, 0]], [[179.5, 0], [-178.5, 0]], [179.5, 0]),
                ([[179, 0], [180, 0], [-179, 0]], [[179.5, 0], [-178.5, 0]], [180, 0]),
                ([[179, 0], [-179, 0]], [[-180, 0], [-179, 1]], [180, 0]),
            ):
                path.write_text(json.dumps({'features': [{'geometry': {
                    'type': 'LineString', 'coordinates': points}} for points in (first, second)]}))
                geometry, report = construct_boundary(
                    {'data': path}, line_selections={
                        name: dict(source='data', geojson_feature=i)
                        for i, name in enumerate(('a', 'b'))},
                    start=dict(line='a', vertex=0), end=dict(line='b', vertex=1),
                    sections=[{'line': 'a'}, {'line': 'b'}], joins=[{'near': [180, 0]}],
                )
                self.assertEqual(report['joins'], [join])
                self.assertEqual(geometry['coordinates'][1], join)
                self.assertEqual(section_breaks(geometry, report, {}, {})['after_edges'], [1])

    def test_unused_vertices_cannot_invalidate_a_date_line_cut(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            points = [[179, 0], [-179, 1], [-100.10000000000002, 2], [-100.1, 2], [-98, 3]]
            vertices = reference_vertices(files, recipe, points)
            for start, end in ((0, 1), (1, 0)):
                geometry, _ = build_fixture(dict(
                    lines=recipe['lines'], sections=[{'line': 'reference'}],
                    joins=[], start=vertices[start], end=vertices[end]), files)
                self.assertEqual(geometry['coordinates'][0], points[start])
                self.assertEqual(geometry['coordinates'][-1], points[end])

    def test_clipped_geodesic_length_follows_the_saved_bend(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'lines.json'
            path.write_text(json.dumps({'features': [{'geometry': {
                'type': 'LineString', 'coordinates': points}} for points in (
                    [[-60, 60], [60, 60]], [[-30, 5], [-30, 90]])]}))
            end = dict(line='guide', vertex=1)
            geometry, report = construct_boundary(
                {'data': path}, line_selections={
                    name: dict(source='data', geojson_feature=i)
                    for i, name in enumerate(('guide', 'coast'))},
                start=dict(line='coast', vertex=0), end=end,
                sections=[{'line': 'coast'}, {'geodesic': dict(
                    start=dict(line='guide', vertex=0), end=end, max_step_m=4000000)}],
                joins=[{'near': [-30, 62]}],
            )
            first, bend, last = geometry['coordinates'][1:]
            expected = geodesic_distance(first, bend) + geodesic_distance(bend, last)
            self.assertEqual(report['connectors']['1']['length_m'], expected)
            self.assertGreater(expected, geodesic_distance(first, last))

    def test_westbound_geodesic_keeps_its_sample_at_the_date_line(self):
        geometry, report = build_connector(
            [[-179.75, 0.], [179.75, 0.], [-179.8, 0.], [179.8, 0.]], 15000.
        )
        self.assertEqual(geometry['coordinates'], [
            [-179.8, 0.], [-179.875, 0.], [180., 0.], [179.875, 0.], [179.8, 0.],
        ])

        self.assertEqual(report['connectors']['0'], {
            'start': [-179.8, 0.], 'end': [179.8, 0.],
            'length_m': sum(geodesic_distance(a, b) for a, b in zip(
                geometry['coordinates'], geometry['coordinates'][1:])),
        })

    def test_date_line_connector_meets_the_exact_source_vertex_in_both_directions(self):
        # Adding and subtracting 360 turns -100.1 into -100.10000000000002.
        west = [-100.1, 89.99]
        east = [171.4, 89.99]
        adjacent = [[-101., 89.99], west]
        for first, last in ((west, east), (east, west)):
            with self.subTest(first=first):
                geometry, _ = build_connector([first, last], 1000.)
                points = geometry['coordinates']
                self.assertEqual(points[0], first)
                self.assertEqual(points[-1], last)
                merged = line_merge(MultiLineString([adjacent, points]))
                self.assertEqual(merged.geom_type, 'LineString')

    def test_endpoint_on_date_line_uses_the_sign_of_the_adjoining_part(self):
        geometry, _ = build_connector([[-180., 0.], [179.99, 0.]], 5000.)
        self.assertEqual(geometry, {
            'type': 'LineString', 'coordinates': [[180., 0.], [179.99, 0.]],
        })

    def test_date_line_intersection_can_trim_either_source_line(self):
        # Only one of the intersecting lines is used as a section.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'ridges.json'
            ridges = [[[179, 1], [180, 0]], [[-179, -1], [-180, 0]]]
            path.write_text(json.dumps({'features': [{'geometry': {
                'type': 'LineString', 'coordinates': coords,
            }} for coords in ridges]}))
            lines = {name: {'source': 'ridges', 'geojson_feature': i}
                     for i, name in enumerate(('east', 'west'))}
            contact = {'intersection': ['east', 'west'], 'near': [-180, 0]}
            for name, ridge in zip(lines, ridges, strict=True):
                tip = {'line': name, 'vertex': 0}
                for start, end, expected in [(tip, contact, ridge), (contact, tip, ridge[::-1])]:
                    with self.subTest(name=name, start=start):
                        geometry, _ = construct_boundary(
                            {'ridges': path}, line_selections=lines,
                            sections=[{'line': name}], joins=[], start=start, end=end,
                        )
                        self.assertEqual(geometry, {'type': 'LineString', 'coordinates': expected})

    def test_date_line_connector_rejects_native_drainage_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            start, end = reference_vertices(files, recipe, [[179.9, 0.], [-179.9, 0.]])
            connector = {'geodesic': {'start': start, 'end': end, 'max_step_m': 5000.}}
            recipe.update(sections=[connector], joins=[], start=start, end=end)
            with self.assertRaisesRegex(ValueError, 'terrain drainage'):
                build_fixture(recipe, files)

    def test_mixed_sections_cross_the_date_line_at_a_geodesic(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'coasts.json'
            path.write_text(json.dumps({'features': [{'geometry': {
                'type': 'LineString', 'coordinates': coords,
            }} for coords in ([[179, 1], [179.5, 0]], [[-179.5, 0], [-179, 1]])]}))
            start = {'line': 'east', 'vertex': 1}
            end = {'line': 'west', 'vertex': 0}
            geometry, report = construct_boundary(
                {'coasts': path},
                line_selections={name: {'source': 'coasts', 'geojson_feature': n}
                                 for n, name in enumerate(('east', 'west'))},
                sections=[{'line': 'east'}, {'geodesic': {
                    'start': start, 'end': end, 'max_step_m': 150000.,
                }}, {'line': 'west'}],
                joins=[{'near': [179.5, 0]}, {'near': [-179.5, 0]}],
                start={'line': 'east', 'vertex': 0},
                end={'line': 'west', 'vertex': 1},
            )
            self.assertEqual(report['joins'], [[179.5, 0], [-179.5, 0]])
            self.assertEqual(section_breaks(geometry, report, {}, {})['after_edges'], [1, 2])
            self.assertEqual(geometry, {'type': 'LineString', 'coordinates': [
                [179, 1], [179.5, 0], [-179.5, 0], [-179, 1],
            ]})

    def test_intersection_cannot_silently_substitute_a_line_for_a_divide(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            recipe.update(sections=[{'line': 'after'}], joins=[],
                          start={'intersection': ['ridge', 'after'], 'near': [.003, .001]})
            line, _ = build_fixture(recipe, files)
            self.assertEqual(line['coordinates'][0], [.003, .001])
            recipe['lines']['ridge'] = recipe['lines']['before']
            with self.assertRaisesRegex(ValueError, 'names must be distinct.*ridge'):
                build_fixture(recipe, files)

    def test_join_count_checked_before_opening_sources(self):
        with self.assertRaisesRegex(ValueError, 'one geographic join'):
            construct_boundary(
                {}, line_selections={}, sections=[{'line': 'a'}, {'line': 'b'}],
                joins=[], start={'line': 'a', 'vertex': 0}, end={'line': 'b', 'vertex': 1},
            )

    def test_endpoint_from_an_unrelated_line_cannot_bend_the_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            recipe.update(sections=[{'line': 'before'}], joins=[], terrains={})
            reference_vertices(files, recipe, [[.002, 0], [.002, .002]])
            for end in (recipe['end'], {
                'intersection': ['reference', 'after'], 'near': [.002, .001],
            }):
                recipe['end'] = end
                with self.subTest(end=end), self.assertRaisesRegex(ValueError, 'endpoint is not on'):
                    build_fixture(recipe, files)

    def test_boundary_can_start_and_end_on_a_selected_divide(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            recipe['sections'] = [{'divide': 'ridge'}]
            recipe['joins'] = []
            recipe['start'] = {'nearest_divide': 'ridge', 'near': recipe['start']}
            recipe['end'] = {'nearest_divide': 'ridge', 'near': [.003, .001]}
            geometry, _ = build_fixture(recipe, files)
            self.assertEqual(geometry['coordinates'][0], [.003, .005])
            self.assertEqual(geometry['coordinates'][-1], [.003, .001])

    def test_source_intersection_can_locate_a_divide_corner(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            reference_vertices(files, recipe, [[.002, .006], [.002, .004]])
            crossing = {'intersection': ['reference', 'before'], 'near': [.002, .004]}
            recipe.update(
                sections=[{'divide': 'ridge'}], joins=[],
                start={'nearest_divide': 'ridge', 'near': crossing},
                end={'nearest_divide': 'ridge', 'near': [.003, .001]},
            )
            geometry, _ = build_fixture(recipe, files)
            self.assertEqual(geometry['coordinates'][0], [.003, .005])

    def test_divide_endpoints_can_intersect_source_lines_between_corners(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            document = json.loads(files['lines'].read_text())
            for feature, latitude in zip(
                document['features'], (.0045, .0015), strict=True,
            ):
                feature['geometry']['coordinates'] = [
                    [.001, latitude], [.005, latitude],
                ]
            files['lines'].write_text(json.dumps(document))
            recipe.update(
                sections=[{'divide': 'ridge'}], joins=[],
                start={'intersection': ['ridge', 'before'], 'near': [.004, .0046]},
                end={'intersection': ['after', 'ridge'], 'near': [.002, .0016]},
            )

            geometry, _ = build_fixture(recipe, files)

            self.assertEqual(geometry['coordinates'], [
                [.003, .0045], [.003, .004], [.003, .003], [.003, .002], [.003, .0015],
            ])

    def test_local_watershed_partitions_cells_when_it_reaches_the_scope_edges(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            files, recipe = fixtures(directory)
            recipe.update(
                sections=[{'divide': 'ridge'}], joins=[],
                start={'nearest_divide': 'ridge', 'near': [.003, .005]},
                end={'nearest_divide': 'ridge', 'near': [.003, .001]},
            )
            geometry, _ = build_fixture(recipe, files)
            # The global grid contains this local six-column scope near 0°E, 0°N.
            grid = Grid(360_000, 90_000, .001)
            west, east, north, south = 180_000, 180_006, 89_995, 89_999
            query = complete_row(grid.width, np.array([(west, east, 1)]))
            scope = SimpleNamespace(
                grid=grid,
                rule={'id': 'local-watershed', 'unit': 'cell'},
                geographic_scope_spans_for_row=lambda _: [(west, east)],
                geographic_scope_row_range=range(north, south),
                assignment_row_range=range(north, south),
                eligible_cell_runs_for_row=lambda _: query,
            )
            targets = [
                {'entity_id': owner, 'point': {'type': 'Point', 'coordinates': [lon, .0035]}}
                for owner, lon in [(301, .0015), (909, .0045)]
            ]
            boundaries = [{'geometry': geometry}]
            result = divide_area(scope, boundaries, targets, directory / 'locations')
            self.assertEqual(result['counts'], {'301': 12, '909': 12})
            # One extra row allows both sides to connect around the line's end.
            scope.geographic_scope_row_range = scope.assignment_row_range = range(north - 1, south)
            with self.assertRaisesRegex(ValueError, 'conflicting labels 301 and 909 share a face'):
                divide_area(scope, boundaries, targets, directory / 'extended-scope')

    def test_boundary_can_start_at_a_calculated_source_intersection(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            document = json.loads(files['lines'].read_text())
            document['features'].append({'type': 'Feature', 'properties': {}, 'geometry': {
                'type': 'LineString', 'coordinates': [[.001, .004], [.003, .006]]}})
            files['lines'].write_text(json.dumps(document))
            recipe['lines']['crossing'] = {'source': 'lines', 'geojson_feature': 2}
            recipe['start'] = {'intersection': ['before', 'crossing'], 'near': [.002, .005]}
            geometry, _ = build_fixture(recipe, files)
            self.assertEqual(geometry['coordinates'][0], [.002, .005])

    def test_complete_native_divide_and_source_joins(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            geometry, report = build_fixture(recipe, files)
            points = geometry['coordinates']
            self.assertEqual(points[0], [.001, .005])
            self.assertEqual(points[-1], [.005, .001])
            self.assertEqual(report['terrain']['ridge']['domains'][0]['unknown_cells'], 0)
            self.assertEqual(report['joins'], [[.003, .005], [.003, .001]])
            self.assertEqual(build_fixture(recipe, files)[0], geometry)
            self.assertFalse((files['basins'].parent / 'extracted').exists())

    def test_terrains_can_share_drainage_settings_or_select_separate_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            river = Path(directory) / 'river.osm'
            river.write_text('<osm version="0.6"><node id="1" lon=".001" lat=".005"/>'
                             '<node id="2" lon=".001" lat=".001"/>'
                             '<way id="11"><nd ref="1"/><nd ref="2"/>'
                             '<tag k="waterway" v="stream"/></way></osm>')
            files['river'] = river
            local = recipe['drainage']['local']
            local.update(waterways=['river'], waterway_groups={'3': [11]})
            ridge = recipe['terrains']['ridge']
            recipe['drainage']['alternate'] = dict(
                local, groups={'7': [41], '8': [99]}, waterway_groups={'7': [11]},
            )
            recipe['terrains'].update(
                same=dict(ridge), other=dict(ridge, drainage='alternate', interfaces=[[7, 8]]),
            )
            _, report = build_fixture(recipe, files)
            seeds = {name: terrain['domains'][0]['seeds']['seed_cells']
                     for name, terrain in report['terrain'].items()}
            self.assertGreater(seeds['ridge']['3'], 0)
            self.assertEqual(seeds['same'], seeds['ridge'])
            self.assertEqual(seeds['other'], {'7': seeds['ridge']['3']})

    def test_terrain_requires_named_drainage_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            recipe['terrains']['ridge']['drainage'] = 'missing'
            with self.assertRaisesRegex(ValueError, "terrain 'ridge' refers to unknown drainage settings 'missing'"):
                build_fixture(recipe, files)

    def test_native_terrain_can_be_read_directly_from_a_zip_member(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            original, _ = build_fixture(recipe, files)
            archive = Path(directory) / 'terrain.zip'
            with zipfile.ZipFile(archive, 'w') as output:
                output.write(files['dem'], 'nested/dem.tif')
            files['dem'] = archive
            recipe['terrains']['ridge']['primary'] = [{'source': 'dem', 'member': 'nested/dem.tif'}]
            geometry, _ = build_fixture(recipe, files)
            self.assertEqual(geometry, original)
            self.assertFalse((archive.parent / 'extracted').exists())

    def test_explicit_output_area_keeps_the_native_construction_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            original = build_fixture(recipe, files)[0]
            recipe['terrains']['ridge']['domains'] = [
                {'bounds': [0, 0, .006, .006], 'output_bounds': [0, 0, .006, .006]}]
            geometry, report = build_fixture(recipe, files)
            self.assertEqual(geometry, original)
            self.assertEqual(report['terrain']['ridge']['domains'][0]['output_bounds'],
                             [0, 0, .006, .006])

    def test_projected_analysis_bounds_use_geographic_sources_and_joins(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            original = build_fixture(recipe, files)[0]
            bounds = Transformer.from_crs(4326, 3857, always_xy=True).transform_bounds(
                .00001, .00001, .00599, .00599)
            recipe['terrains']['ridge']['domains'] = [
                {'crs': 'EPSG:3857', 'bounds': bounds, 'output_bounds': bounds}]
            geometry, report = build_fixture(recipe, files)
            self.assertEqual(geometry, original)
            self.assertEqual(report['terrain']['ridge']['domains'][0]['bounds_crs'], 'EPSG:3857')

    def test_land_polygons_end_the_divide_at_coastal_outlets(self):
        with tempfile.TemporaryDirectory() as directory:
            files, recipe = fixtures(Path(directory))
            add_coastal_land(files, recipe, directory)
            geometry, report = build_fixture(recipe, files)
            self.assertIn([.003, .005], geometry['coordinates'])
            self.assertEqual(report['terrain']['ridge']['domains'][0]['coast'],
                             {'ocean_cells': 6, 'land_outlet_cells': 6, 'river_basin_conflicts': 0,
                              'source_coverage': {'resolved': [], 'conflicting': [], 'unreferenced': 0}})

    def test_basin_coverage_gap_at_the_shore_does_not_cut_the_continuous_divide(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            files, recipe = fixtures(directory)
            ds = gdal.Open(str(files['dem']), gdal.GA_Update)
            ds.GetRasterBand(1).WriteArray(np.tile([0, 1, 2, 2, 1, 0], (6, 1)) +
                                         np.arange(6)[:, None] * 10)
            ds = None
            write_basin_archive(files['basins'], north=.004)
            add_coastal_land(files, recipe, directory)
            geometry, report = build_fixture(recipe, files)
            self.assertIn([.003, .005], geometry['coordinates'])
            coverage = report['terrain']['ridge']['domains'][0]['coast']['source_coverage']
            self.assertEqual({item['group'] for item in coverage['resolved']}, {3, 100})
            self.assertEqual(coverage['conflicting'], [])


@unittest.skipUnless(
    os.environ.get("WORLDATLAS_TEST_DATABASE_URL"), "requires disposable PostgreSQL"
)
class StorageTests(unittest.TestCase):
    """Check how the importer saves or rejects a complete construction."""

    def setUp(self):
        self.db = psycopg.connect(os.environ["WORLDATLAS_TEST_DATABASE_URL"])
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.files, self.recipe = fixtures(self.directory)
        self.data = {path.name: path.read_bytes() for path in self.files.values()}
        for name, path in self.files.items():
            raw = path.read_bytes()
            insert_source(self.db, '__watershed_' + name, path.name, raw)
        self.store()
        self.client = Mock()
        self.enterContext(patch("boto3.client", return_value=self.client))
        self.client.get_object.side_effect = lambda **kw: {
            "Body": io.BytesIO(self.data[kw["Key"].split("/")[-1]])
        }

    def store(self):
        """Store the current fixture recipe in the disposable database."""
        self.db.execute(
            "INSERT INTO atlas.construction_records(id,method,arguments,basis) "
            "VALUES ('watershed','assembled_boundary',%s,'Test drainage divide') "
            "ON CONFLICT(id) DO UPDATE SET arguments=EXCLUDED.arguments",
            (Jsonb(self.recipe),),
        )

    def build(self):
        """Run the importer using the test files and disposable database.

        Returns:
            The importer report for the saved geometry.
        """
        return run_import(
            lambda: nullcontext(self.db),
            "watershed",
            cache_dir=self.directory,
        )

    def row(self):
        """Read the imported feature from the fixture database.

        Returns:
            A geometry and construction ID pair, or None before the first save.
        """
        return self.db.execute(
            "SELECT geometry,construction_id FROM atlas.source_features"
        ).fetchone()

    def test_review_joins_match_the_exact_saved_line_and_inputs(self):
        report = self.build()
        geometry, breaks = self.db.execute(
            'SELECT geometry, section_breaks FROM atlas.source_features'
        ).fetchone()
        pins = {self.recipe['sources'][alias]: sha256_file(path)
                for alias, path in self.files.items()}
        ends = [geometry['coordinates'].index(join) for join in report['joins']]
        self.assertEqual(len(ends), 2)
        key = hashlib.sha256(
            compact_json_bytes([self.recipe, pins, geometry, ends, {}])
        ).hexdigest()
        self.assertEqual(breaks, dict(after_edges=ends, connector_m={}, sha256=key))

        self.recipe.update(
            sections=[{'line': 'before'}], joins=[], end={'line': 'before', 'vertex': 1}
        )
        self.store()
        self.build()
        single = self.db.execute(
            'SELECT section_breaks FROM atlas.source_features'
        ).fetchone()[0]
        self.assertEqual(single['after_edges'], [])
        self.assertEqual(single['connector_m'], {})
        self.assertNotEqual(single['sha256'], breaks['sha256'])

    def test_published_front_and_bank_rejoin_without_terrain(self):
        # Like Huasteca, follow the same front before and after a river bank.
        raw = json.dumps({"type": "FeatureCollection", "features": [
            {"type": "Feature", "properties": {"name": "front"}, "geometry": {
                "type": "LineString", "coordinates": [[0, 0], [2, 0], [4, 0]],
            }},
            {"type": "Feature", "properties": {"name": "bank"}, "geometry": {
                "type": "Polygon", "coordinates": [[[1, 0], [2, 1], [3, 0], [2, -1], [1, 0]]],
            }},
        ]}).encode()
        self.data["front.geojson"] = raw
        insert_source(self.db, "__front", "front.geojson", raw)
        self.recipe = {
            "feature_id": "test-divide",
            "sources": {"published": "__front"},
            "lines": {
                "front": dict(source="published", id_field="name", source_feature_id="front"),
                "bank": dict(source="published", id_field="name", source_feature_id="bank", exterior=True),
            },
            "sections": [{"line": name} for name in ("front", "bank", "front")],
            "joins": [{"near": [1, 0]}, {"near": [3, 0]}],
            "start": {"line": "front", "vertex": 0},
            "end": {"line": "front", "vertex": 2},
        }
        self.store()
        with patch("worldatlas.source_imports.boundaries.build_boundary.calculate_watersheds") as terrain:
            report = self.build()
        terrain.assert_not_called()
        self.assertEqual(report["terrain"], {})
        self.assertEqual(report["river_checks"], [])
        self.assertEqual(report["joins"], [[1, 0], [3, 0]])
        geometry, breaks = self.db.execute(
            "SELECT geometry, section_breaks FROM atlas.source_features"
        ).fetchone()
        self.assertEqual(geometry["coordinates"], [[0, 0], [1, 0], [2, 1], [3, 0], [4, 0]])
        self.assertEqual(breaks["after_edges"], [1, 3])
        self.assertEqual(breaks["connector_m"], {})

    def vector_recipe(self, lines):
        """Pin a fixture file and select its lines in order."""
        raw = json.dumps({'type': 'FeatureCollection', 'features': [
            {'type': 'Feature', 'properties': {}, 'geometry': {
                'type': 'LineString', 'coordinates': points,
            }} for points in lines.values()
        ]}).encode()
        self.data['edges.geojson'] = raw
        insert_source(self.db, '__watershed_edges', 'edges.geojson', raw)
        first, *rest = lines
        last = next(reversed(lines))
        self.recipe = {
            'feature_id': 'test-divide',
            'sources': {'edges': '__watershed_edges'},
            'lines': {name: {'source': 'edges', 'geojson_feature': i}
                      for i, name in enumerate(lines)},
            'sections': [{'line': name} for name in lines],
            'joins': [{'near': lines[name][0]} for name in rest],
            'start': {'line': first, 'vertex': 0},
            'end': {'line': last, 'vertex': len(lines[last]) - 1},
        }
        return raw

    def test_touching_an_earlier_edge_fails_with_or_without_a_date_line_prefix(self):
        # The endpoint is exactly halfway along the sloping edge.
        points = [[179, -3], [-179, -2], [-120, 0], [-110.4, 2], [-107.4, 2], [-115.2, 1]]
        self.vector_recipe({'line': points})
        for first, last in [(0, 5), (5, 0), (1, 5), (5, 1)]:
            with self.subTest(first=first, last=last):
                self.recipe.update(start=dict(line='line', vertex=first),
                                   end=dict(line='line', vertex=last))
                self.store()
                with self.assertRaisesRegex(ValueError, 'simple'):
                    self.build()
                self.assertIsNone(self.row())

    def test_both_date_line_hints_reject_a_symmetric_ring(self):
        self.vector_recipe({'rim': [
            [180, -1], [100.1, 0], [180, 1], [-100.1, 0], [180, -1],
        ]})
        self.recipe['end']['vertex'] = 2
        for hint in (180, -180):
            self.recipe['sections'][0]['arc_through'] = [hint, 0]
            self.store()
            with self.assertRaisesRegex(ValueError, 'arc_through'):
                self.build()
            self.assertIsNone(self.row())

    def test_arc_hint_at_an_intersection_cannot_pick_a_side_by_rounding(self):
        x = -100.1
        self.vector_recipe({
            'ring': [[179., 0.], [-98., 0.], [-98., 2.], [179., 2.], [179., 0.]],
            'cut': [[x, -1.], [x, 1.]],
        })
        self.recipe.update(
            sections=[dict(line='ring', arc_through=[x, 0])], joins=[],
            start=dict(intersection=['ring', 'cut'], near=[x, 0]),
            end=dict(line='ring', vertex=3),
        )
        self.store()
        with self.assertRaisesRegex(ValueError, 'arc_through'):
            self.build()
        self.assertIsNone(self.row())

        # One representable step away from the cut is already a unique choice.
        for direction, interior in [
            (-180, [[179, 0]]),
            (0, [[-98, 0], [-98, 2]]),
        ]:
            hint = float(np.nextafter(x, direction))
            self.recipe['sections'][0]['arc_through'] = [hint, 0]
            self.store()
            self.build()
            self.assertEqual(self.row()[0]['coordinates'], [[x, 0], *interior, [179, 2]])

    def test_close_intersections_keep_edge_order_after_a_discarded_crossing(self):
        a, b = -100.10000000000002, -100.1
        self.assertEqual(a + 360, b + 360)
        self.vector_recipe({
            'left': [[a, 0.], [a, 2.]],
            'coast': [[179., -1.], [-102., 0.], [-98., 2.]],
            'right': [[b, 0.], [b, 2.]],
        })
        cuts = [[a, (a + 102) / 2], [b, (b + 102) / 2]]
        self.recipe['joins'] = [dict(near=p) for p in cuts]
        self.store()
        report = self.build()
        self.assertEqual(report['joins'], cuts)
        self.assertEqual(report['after_edges'], [1, 2])
        self.assertEqual(self.row()[0]['coordinates'], [[a, 0.], *cuts, [b, 2.]])
        # The same intersections can be endpoints, in either order.
        first = dict(intersection=['coast','left'], near=cuts[0])
        last = dict(intersection=['right','coast'], near=cuts[1])
        for start,end,expected in [(first,last,cuts), (last,first,cuts[::-1])]:
            self.recipe.update(sections=[{'line':'coast'}], joins=[], start=start, end=end)
            self.store()
            self.build()
            self.assertEqual(self.row()[0]['coordinates'], expected)

    def test_breaks_count_only_emitted_edges_when_sources_repeat_vertices(self):
        self.vector_recipe({
            'first': [[179,0], [179,0], [180,1], [180,1]],
            'second': [[-180,1], [-179,2], [-179,2], [-178,3]],
        })
        self.store()
        self.assertEqual(self.build()['after_edges'], [1])
        self.assertEqual(self.row()[0]['coordinates'], [[179,0], [180,1], [-179,2], [-178,3]])

    def test_discarded_date_line_crossing_cannot_change_a_cut_beside_a_bend(self):
        grid = Grid(131072, 54613, 360 / 131072)
        x, h = 180 - 512 * grid.step, 128 * grid.step
        head, bend, end = [x - h, h], [x, 0.], [x + .5, .25]
        bank = [head, bend, [x + .5, -.25]]
        self.vector_recipe({
            'bank': bank,
            'extended': [*bank, [-179., .25]],
            'cap': [[x, -1e-14], end],
        })
        cuts = []
        for name in ('bank', 'extended'):
            self.recipe.update(start={'line': name, 'vertex': 0},
                               sections=[{'line': name}, {'line': 'cap'}],
                               joins=[{'near': bend}])
            self.store()
            self.assertEqual(self.build()['after_edges'], [2])
            saved = self.row()[0]
            self.assertEqual(saved['coordinates'][:2], [head, bend])
            cut = geographic_cuts([saved], grid)
            cuts.append((cut.horizontal, cut.vertical, cut.wrap))
        self.assertEqual(*cuts)

    def test_sloping_date_line_edge_meets_a_source_vertex(self):
        contact = [179.5, .5]
        self.vector_recipe({
            'coast': [[178., 0.], [-179., 1.]],
            'bank': [contact, [179.5, 2.]],
        })
        self.store()
        self.assertEqual(self.build()['joins'], [contact])
        self.assertEqual(self.row()[0]['coordinates'], [[178., 0.], contact, [179.5, 2.]])
        self.recipe.update(sections=[{'line': 'coast'}], joins=[], end=dict(line='bank', vertex=0))
        self.store()
        self.build()
        self.assertEqual(self.row()[0]['coordinates'], [[178., 0.], contact])

    def test_discarded_prefix_cannot_subdivide_a_half_turn_or_move_a_cut(self):
        # Rounding the latitude of a midpoint would move the boundary
        # across a cell centre on this grid.
        grid = Grid(8, 4, 45.)
        points = [[-180., 2.0000000000000018], [0., 56.666666666666664]]
        self.vector_recipe({'coast': [[179., 0.], *points]})
        for start, end, expected in [(1, 2, points), (2, 1, points[::-1])]:
            self.recipe.update(start=dict(line='coast', vertex=start),
                               end=dict(line='coast', vertex=end))
            self.store()
            self.build()
            saved = self.row()[0]
            cuts = geographic_cuts([saved], grid)
            self.assertEqual(cuts.horizontal, {1: {0}})
            self.assertEqual(cuts.vertical, {1: {0}, 0: {1, 2, 3}})
            self.assertEqual(saved['coordinates'], expected)

    def test_half_turn_at_a_join_uses_the_retained_side_in_both_directions(self):
        self.vector_recipe({'front': [[179, 9], [180, 10]], 'bank': [[-180, 10], [0, 10]]})
        expected = [[179, 9], [-180, 10], [0, 10]]
        for direction in (1, -1):
            self.store()
            report = self.build()
            self.assertEqual(report['joins'], [[-180, 10]])
            self.assertEqual(report['after_edges'], [1])
            self.assertEqual(self.row()[0]['coordinates'], expected[::direction])
            self.recipe['sections'].reverse()
            self.recipe['start'], self.recipe['end'] = self.recipe['end'], self.recipe['start']

    def test_import_preserves_the_side_of_a_cell_centre_at_the_date_line(self):
        grid = Grid(131072, 54613, 360 / 131072)
        # The edge hits the last column's centre exactly. A rounded vertex
        # at 180° moves that cell from region 22 to 11.
        points = [[180 - 7 * grid.step, 0.], [-180 + 6 * grid.step, grid.step]]
        self.vector_recipe({'coast': points})
        self.store()
        self.build()
        saved = self.row()[0]
        self.assertEqual(saved, dict(type='LineString', coordinates=points))
        parts = split_grid_line(LineString(points), grid)
        reference = dict(type='MultiLineString', coordinates=[list(p.coords) for p in parts])

        def labels(geometry, directory):
            w = grid.width
            index, owners = divide_regions(
                lambda _: [(0, 5), (w - 6, w)], grid, geographic_cuts([geometry], grid),
                [(11, 0, 32765), (22, 0, 32769)], directory, rows=range(32765, 32770),
            )
            runs = np.fromfile(directory / 'nodes.u32le', dtype='<u4').reshape(-1, 3)
            return {(x, y): owners[node] for y in range(32765, 32770)
                    for start, end, node in runs[index.run_slice(y)] for x in range(start, end)}

        cells = labels(saved, self.directory / 'saved')
        self.assertEqual(cells[131071, 32767], 22)
        self.assertEqual(cells, labels(reference, self.directory / 'reference'))

    def test_section_fingerprint_survives_jsonb_signed_zero_normalization(self):
        raw = self.vector_recipe({
            'before': [[-1., -0.0], [0., 1.]], 'after': [[0., 1.], [-0.0, 2.]],
        })
        self.store()
        self.build()
        geometry, breaks = self.db.execute(
            'SELECT geometry, section_breaks FROM atlas.source_features'
        ).fetchone()
        pins = {'__watershed_edges': hashlib.sha256(raw).hexdigest()}
        saved = compact_json_bytes([self.recipe, pins, geometry, [1], {}])
        self.assertEqual(breaks['sha256'], hashlib.sha256(saved).hexdigest())

    def test_repeat_and_edit_recipe_preserve_geometry_and_sources(self):
        self.build()
        before = self.row()
        self.build()
        self.assertEqual(self.row(), before)
        self.recipe.update(evidence_sources=None)
        self.store()
        self.build()
        self.assertEqual(self.row(), before)
        links = {
            r[0]
            for r in self.db.execute(
                "SELECT source_id FROM atlas.construction_sources"
            )
        }
        self.assertEqual(
            links, set(self.recipe["sources"].values())
        )

    def test_lake_outlet_moves_the_divide_around_water_and_replays(self):
        self.build()
        baseline = self.row()[0]
        river = ('<osm version="0.6"><node id="1" lon=".0015" lat=".003"/>'
                 '<node id="2" lon=".0005" lat=".003"/>'
                 '<way id="11"><nd ref="1"/><nd ref="2"/>'
                 '<tag k="waterway" v="stream"/></way></osm>')
        water = json.dumps({
            'type': 'Feature', 'properties': {'id': 'pond'},
            'geometry': mapping(box(.0015, .0025, .0035, .0035)),
        })
        for name, filename, raw in [('streams', 'streams.osm', river), ('water', 'lake.geojson', water)]:
            source = '__watershed_' + name
            insert_source(self.db, source, filename, raw.encode())
            self.data[filename] = raw.encode()
            self.recipe['sources'][name] = source
        drainage = self.recipe['drainage']['local']
        drainage.update(waterways=['streams'], waterway_groups={'3': [11]})
        self.store()
        self.build()
        self.assertEqual(self.row()[0], baseline)
        drainage['lakes'] = [{'source': 'water', 'id_field': 'id', 'outlets': {'pond': 11}}]
        self.store()
        self.build()
        boundary = self.row()[0]
        self.assertEqual(boundary['coordinates'][1:-1], [
            [.003, .005], [.003, .004], [.004, .004], [.004, .003],
            [.004, .002], [.003, .002], [.003, .001],
        ])
        self.build()
        self.assertEqual(self.row()[0], boundary)
        self.assertEqual(
            {r[0] for r in self.db.execute('SELECT source_id FROM atlas.construction_sources')},
            set(self.recipe['sources'].values()),
        )

    def test_native_polygon_arc_is_imported_from_a_stored_recipe(self):
        self.recipe = {
            'feature_id': 'test-rim',
            'sources': {'basins': self.recipe['sources']['basins']},
            'lines': {'rim': {
                'source': 'basins', 'member': 'basins.shp',
                'id_field': 'BASIN', 'source_feature_id': 41, 'exterior': True,
            }},
            'sections': [{'line': 'rim', 'arc_through': [.003, 0]}],
            'joins': [],
            'start': {'line': 'rim', 'vertex': 1},
            'end': {'line': 'rim', 'vertex': 2},
        }
        self.store()
        self.build()
        self.assertEqual(self.row()[0]['coordinates'], [
            [-.01, -.01], [.003, -.01], [.003, .02], [-.01, .02],
        ])

    def test_geodesic_between_source_vertices_replays_across_the_dateline(self):
        self.vector_recipe({
            'east': [[179.99, 0.], [179.99, 1.]],
            'west': [[-179.99, 0.], [-179.99, 1.]],
        })
        end = {'line': 'west', 'vertex': 0}
        connector = {'start': self.recipe['start'], 'end': end, 'max_step_m': 5000.}
        self.recipe.update(sections=[{'geodesic': connector}], joins=[], end=end)
        self.store()
        report = self.build()
        geometry = self.row()[0]
        self.assertEqual(geometry, {'type': 'LineString', 'coordinates': [
            [179.99, 0.], [-179.99, 0.],
        ]})
        self.assertEqual(report['vertices'], 2)
        connector = report['connectors']['0']
        self.assertEqual(connector['start'], [179.99, 0.])
        self.assertEqual(connector['end'], [-179.99, 0.])
        self.assertAlmostEqual(connector['length_m'], 2226.39, places=2)
        self.build()
        self.assertEqual(self.row()[0], geometry)

    def test_ocean_contour_replays_across_the_dateline(self):
        data = ('#WOA23 one-degree ANNUAL temperature Climatological mean\n'
                '#COMMA SEPARATED LATITUDE, LONGITUDE, AND VALUES AT DEPTHS (M):0,100\n')
        for lat in (-1.5, -.5, .5, 1.5):
            for lon in (178.5, 179.5, -179.5, -178.5):
                data += f'{lat},{lon},20,{7 if lat < 0 else 10}\n'
        raw = gzip.compress(data.encode('ascii'))
        self.data['profiles.csv.gz'] = raw
        insert_source(self.db, '__watershed_profiles', 'profiles.csv.gz', raw)
        self.recipe = {
            'feature_id': 'test-divide',
            'sources': {'ocean': '__watershed_profiles'},
            'lines': {'front': {'woa_contour': {
                'source': 'ocean', 'depth_m': 100, 'level': 8.,
                'near': [180., 0.], 'longitude_origin': 0,
                'smoothing_sigma_cells': 0.25,
            }}},
            'sections': [{'line': 'front'}], 'joins': [],
            'start': {'line': 'front', 'vertex': 0},
            'end': {'line': 'front', 'vertex': 5},
        }
        self.store()
        report = self.build()
        geom = self.row()[0]
        self.assertEqual(geom['type'], 'LineString')
        self.assertEqual(report['vertices'], 6)
        self.assertEqual(len(geom['coordinates']), 6)
        self.assertTrue(any(abs(a[0] - b[0]) > 180 for a, b in
                            zip(geom['coordinates'], geom['coordinates'][1:])))
        self.build()
        self.assertEqual(geom, self.row()[0])

    def test_native_elevation_contour_joins_two_source_lines(self):
        del self.recipe['drainage'], self.recipe['terrains']
        self.recipe['sources'].pop('basins')
        self.recipe['lines']['rim'] = {'contour': {
            'rasters': ['dem'], 'bounds': [0., 0., .006, .006],
            'elevation_m': 1.5, 'near': [.004, .003],
        }}
        self.recipe['sections'][1] = {'line': 'rim'}
        self.recipe['joins'] = [{'near': [.004, .005]}, {'near': [.004, .001]}]
        self.store()
        report = self.build()
        for (longitude, latitude), expected_latitude in zip(
            report['joins'], [.005, .001], strict=True,
        ):
            self.assertAlmostEqual(longitude, .004, places=8)
            self.assertAlmostEqual(latitude, expected_latitude, places=8)
        coordinates = self.row()[0]['coordinates']
        for join in report['joins']:
            self.assertIn(join, coordinates)

    def test_calculation_failure_leaves_geometry_and_links_unchanged(self):
        self.build()
        before = self.row()
        links = self.db.execute(
            "SELECT * FROM atlas.construction_sources ORDER BY source_id"
        ).fetchall()
        self.recipe["joins"] = [{"near": [5, 5]}]
        self.store()
        with self.assertRaises(ValueError):
            self.build()
        self.assertEqual(self.row(), before)
        self.assertEqual(
            self.db.execute(
                "SELECT * FROM atlas.construction_sources ORDER BY source_id"
            ).fetchall(),
            links,
        )
