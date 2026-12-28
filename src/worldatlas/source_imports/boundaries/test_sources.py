"""Test reading the points and lines named in a recipe from small source files."""

import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import osmium
from osgeo import ogr, osr
from shapely.geometry import LineString, MultiPolygon, Point, box, mapping

from worldatlas.source_imports.boundaries.boundary_import import calculate_boundary
from worldatlas.source_imports.boundaries.sources import (
    SourceLine,
    Sources,
    _select_vector_line,
    _shared_basin_edge,
)
from worldatlas.source_imports.vector.features import read_provider_geometries


def line_feature(points):
    """Create a GeoJSON line with the original coordinates, including malformed ones."""
    return {'type': 'Feature', 'properties': {},
            'geometry': {'type': 'LineString', 'coordinates': points}}


def line_collection(*lines):
    """Return a GeoJSON collection with one feature per input line."""
    return {'type': 'FeatureCollection', 'features': [line_feature(line) for line in lines]}


def read_line(sources: Sources, selection: SourceLine) -> LineString:
    """Read one line through the recipe's normal source loader."""
    return sources.read_source_lines({'line': selection})['line']


class SourceGeometryTests(unittest.TestCase):
    """Exercise GeoJSON, ZIP member, and OSM node and line selections."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_geojson_native_id_is_independent_of_feature_position(self):
        path = self.root / 'source.geojson'
        first, second = [[0, 0], [1, 1]], [[2, 0], [3, 1]]
        document = line_collection(first, second)
        document['features'][0]['id'] = 27
        document['features'][1]['id'] = 0
        path.write_text(json.dumps(document))
        sources = Sources({'provider': path})
        selection = dict(source='provider', id_field='@fid', source_feature_id=0)
        lines = sources.read_source_lines({
            'second': selection, 'first': dict(selection, source_feature_id=27),
            'same': dict(selection, source_feature_id='0'),
        })
        self.assertEqual(list(lines['second'].coords), [(2., 0.), (3., 1.)])
        self.assertEqual(list(lines['first'].coords), [(0., 0.), (1., 1.)])
        self.assertEqual(lines['same'], lines['second'])
        with self.assertRaisesRegex(ValueError, 'feature is missing'):
            read_line(sources, dict(selection, source_feature_id=1))

    def test_relation_order_is_reconstructed_from_its_selected_source_members(self):
        path = self.root / 'river.osm'
        # The relation lists the ways out of order, and both start at node 2.
        # The source line still follows 1 → 2 → 3.
        path.write_text('<osm version="0.6"><node id="1" lon="0" lat="0"/>'
                        '<node id="2" lon="1" lat="1"/><node id="3" lon="2" lat="0"/>'
                        '<way id="20"><nd ref="2"/><nd ref="3"/></way>'
                        '<way id="10"><nd ref="2"/><nd ref="1"/></way>'
                        '<relation id="30"><member type="way" ref="20" role="main_stream"/>'
                        '<member type="way" ref="10" role="main_stream"/></relation></osm>')
        sources = Sources({'river': path})
        line = read_line(sources, dict(source='river', relation='30', role='main_stream'))
        self.assertEqual(list(line.coords), [(0., 0.), (1., 1.), (2., 0.)])

    def test_missing_osm_node_and_relation_identify_the_requested_feature(self):
        path = self.root / 'river.osm'
        path.write_text('<osm version="0.6"><node id="1" lon="0" lat="0"/></osm>')
        sources = Sources({'river': path})
        with self.assertRaisesRegex(ValueError, 'selected OSM node 42 is missing'):
            sources.resolve_recipe_point(dict(source='river', node=42), {})
        with self.assertRaisesRegex(ValueError, 'selected OSM relation 30 is missing'):
            read_line(sources, dict(source='river', relation=30, role='main_stream'))

    def test_missing_way_is_identified_directly_and_in_a_river_relation(self):
        path = self.root / 'river.osm'
        path.write_text(
            '<osm version="0.6"><relation id="30">'
            '<member type="way" ref="20" role="main_stream"/></relation></osm>'
        )
        sources = Sources({'river': path})
        for selector in (dict(way=20), dict(relation=30, role='main_stream')):
            with self.subTest(selector=selector), self.assertRaisesRegex(
                ValueError, 'selected OSM way 20 is missing'
            ):
                read_line(sources, dict(source='river', **selector))

    def test_relation_rejects_incomplete_selected_ways(self):
        path = self.root / 'river.osm'
        for refs in ('<nd ref="2"/>', '<nd ref="2"/><nd ref="3"/>'):
            with self.subTest(refs=refs):
                path.write_text(
                    '<osm version="0.6"><node id="1" lon="0" lat="0"/>'
                    '<node id="2" lon="1" lat="1"/>'
                    '<way id="10"><nd ref="1"/><nd ref="2"/></way>'
                    f'<way id="20">{refs}</way>'
                    '<relation id="30"><member type="way" ref="10" role="main_stream"/>'
                    '<member type="way" ref="20" role="main_stream"/></relation></osm>'
                )
                sources = Sources({'river': path})
                with self.assertRaisesRegex(ValueError, 'missing nodes'):
                    read_line(sources, dict(source='river', relation=30, role='main_stream'))

    def test_selected_geojson_archive_member_is_read_without_extraction(self):
        archive = self.root / 'provider.zip'
        document = json.dumps(line_collection([[0, 0], [1, 1]]))
        with zipfile.ZipFile(archive, 'w') as output:
            output.writestr('nested/source.geojson', document)
            output.writestr('../source.geojson', document)
        sources = Sources({'provider': archive})
        selection = {'source': 'provider', 'id_field': '@fid', 'source_feature_id': 0, 'member': 'nested/source.geojson'}
        self.assertEqual(list(read_line(sources, selection).coords), [(0., 0.), (1., 1.)])
        with self.assertRaisesRegex(ValueError, 'invalid source archive member'):
            read_line(sources, dict(selection, member='../source.geojson'))
        self.assertEqual(list(self.root.iterdir()), [archive])

    def test_boundary_endpoints_read_vertices_from_a_section_and_a_reference_ring(self):
        path = self.root / 'published.geojson'
        geometries = [
            {'type': 'LineString', 'coordinates': [[0, 0], [1, 0], [2, 0], [3, 0]]},
            {'type': 'Polygon', 'coordinates': [[[2.5, 0], [3, 1], [2, 1], [2.5, 0]]]},
        ]
        path.write_text(json.dumps({'type': 'FeatureCollection', 'features': [
            {'type': 'Feature', 'properties': {}, 'geometry': geometry}
            for geometry in geometries
        ]}))
        geometry, _ = calculate_boundary(
            {'provider': path},
            line_selections={
                'ridge': {'source': 'provider', 'id_field': '@fid', 'source_feature_id': 0},
                'reference': {'source': 'provider', 'id_field': '@fid',
                              'source_feature_id': 1, 'exterior': True},
            },
            sections=[{'line': 'ridge'}],
            joins=[],
            start={'line': 'ridge', 'vertex': 1},
            end={'line': 'reference', 'vertex': 0},
        )
        self.assertEqual(geometry['coordinates'], [[1., 0.], [2., 0.], [2.5, 0.]])

    def test_line_vertex_rejects_missing_lines_and_invalid_indices(self):
        sources = Sources({})
        lines = {'ridge': LineString([(0, 0), (1, 1)])}
        for point, message in [
            ({'line': 'unknown', 'vertex': 0}, "unknown line 'unknown'"),
            ({'line': 'ridge', 'vertex': -1}, 'vertex -1 is out of range'),
            ({'line': 'ridge', 'vertex': 2}, 'vertex 2 is out of range'),
        ]:
            with self.subTest(point=point), self.assertRaisesRegex(ValueError, message):
                sources.resolve_recipe_point(point, lines)

    def test_a_published_osm_way_can_cross_the_date_line_outside_drainage(self):
        path = self.root / 'stream.osm'
        path.write_text(
            '<osm version="0.6"><node id="1" lon="179" lat="0"/>'
            '<node id="2" lon="-179" lat="1"/><way id="10">'
            '<nd ref="1"/><nd ref="2"/><tag k="waterway" v="stream"/></way></osm>')
        line = read_line(Sources({'provider': path}), {'source': 'provider', 'way': 10})
        self.assertEqual(list(line.coords), [(179., 0.), (-179., 1.)])

    def test_network_reads_the_selected_pbf_or_xml_member_of_an_archive(self):
        archive = self.root / 'provider.zip'
        pbf = self.root / 'way.osm.pbf'
        with osmium.SimpleWriter(str(pbf)) as writer:
            writer.add_node(osmium.osm.mutable.Node(id=1, location=(0., 0.)))
            writer.add_node(osmium.osm.mutable.Node(id=2, location=(1., 1.)))
            writer.add_way(osmium.osm.mutable.Way(id=10, nodes=[1, 2], tags={'waterway': 'stream'}))
        with zipfile.ZipFile(archive, 'w') as output:
            output.write(pbf, 'nested/way.osm.pbf')
            output.writestr('nested/way.osm', '<osm version="0.6"><node id="1" lon="0" lat="0"/>'
                            '<node id="2" lon="1" lat="1"/><way id="10"><nd ref="1"/><nd ref="2"/>'
                            '<tag k="waterway" v="stream"/></way></osm>')
            output.writestr('unused.osm', 'not an OSM document')
        sources = Sources({'provider': archive})
        for member in ('nested/way.osm.pbf', 'nested/way.osm'):
            with self.subTest(member=member):
                network = sources.read_osm_network([{'source': 'provider', 'member': member}], rivers_and_streams_only=True)
                self.assertEqual(list(network.way_line(10).coords), [(0., 0.), (1., 1.)])
        self.assertFalse((self.root / 'extracted').exists())

    def test_unused_shapefile_line_selection_is_not_silently_accepted(self):
        sources = Sources({})
        with self.assertRaisesRegex(ValueError, 'unsupported source line selection'):
            read_line(sources, {'source': 'unused', 'feature_field': 'ID', 'feature': 42})

    def test_native_archive_line_can_be_trimmed_at_an_actual_intersection(self):
        shapefile = self.root / 'ranges.shp'
        dataset = ogr.GetDriverByName('ESRI Shapefile').CreateDataSource(str(shapefile))
        crs = osr.SpatialReference()
        crs.ImportFromEPSG(4326)
        layer = dataset.CreateLayer('ranges', crs, ogr.wkbLineString25D)
        layer.CreateField(ogr.FieldDefn('Name', ogr.OFTString))
        feature = ogr.Feature(layer.GetLayerDefn())
        feature['Name'] = 'provider ridge'
        feature.SetGeometry(ogr.CreateGeometryFromWkt(
            'LINESTRING Z (0 0 150, 1.0000000000000002 0 200, 2 0 250)'
        ))
        self.assertEqual(layer.CreateFeature(feature), 0)
        dataset = None
        archive = self.root / 'provider.zip'
        with zipfile.ZipFile(archive, 'w') as output:
            for member in self.root.glob('ranges.*'):
                output.write(member, 'native/' + member.name)
        other = self.root / 'river.geojson'
        other.write_text(json.dumps(line_collection([[1.5, -1], [1.5, 1]])))

        geometry, report = calculate_boundary(
            {'provider': archive, 'river': other},
            line_selections={
                'ridge': {
                    'source': 'provider', 'member': 'native/ranges.shp',
                    'layer': 'ranges', 'id_field': 'Name',
                    'source_feature_id': 'provider ridge',
                },
                'river': {'source': 'river', 'id_field': '@fid', 'source_feature_id': 0},
            },
            sections=[{'line': 'ridge'}, {'line': 'river'}],
            joins=[{'near': (1.4, 0.1)}],
            start={'line': 'ridge', 'vertex': 0},
            end={'line': 'river', 'vertex': 1},
        )
        self.assertEqual(geometry['coordinates'], [
            [0., 0.], [1.0000000000000002, 0.], [1.5, 0.], [1.5, 1.],
        ])
        self.assertEqual(report['joins'], [[1.5, 0.]])

    def test_vector_selector_drops_geojson_height_without_rounding_longitude(self):
        path = self.root / 'provider.geojson'
        longitude = 94.61875000000003
        for crs_name in (None, 'urn:ogc:def:crs:OGC:1.3:CRS84'):
            with self.subTest(crs=crs_name):
                geometry = {
                    'type': 'LineString',
                    'coordinates': [[longitude, 50., 150], [95., 51., 200]],
                }
                if crs_name:
                    geometry['crs'] = {'type': 'name', 'properties': {'name': crs_name}}
                path.write_text(json.dumps(geometry))
                line = read_line(Sources({'provider': path}), {
                    'source': 'provider', 'id_field': '@fid', 'source_feature_id': 0,
                })
                self.assertEqual(list(line.coords), [(longitude, 50.), (95., 51.)])

    def test_vector_selector_requires_an_explicit_multipart_exterior(self):
        path = self.root / 'provider.geojson'
        ring = [[1, 1], [3, 1], [3, 3], [1, 3], [1, 1]]
        polygon = [ring, [[1.25, 1.25], [1.5, 1.25], [1.5, 1.5], [1.25, 1.25]]]
        geometries = {
            'area': {'type': 'MultiPolygon', 'coordinates': [
                [[[5, 5], [6, 5], [6, 6], [5, 5]]], polygon]},
            'lines': {'type': 'MultiLineString', 'coordinates': [
                [[0, 0], [1, 0]], [[4, 4], [5, 5]]]},
            'spot': {'type': 'Point', 'coordinates': [0, 0]},
        }
        path.write_text(json.dumps({'type': 'FeatureCollection', 'features': [
            {'type': 'Feature', 'properties': {'id': name}, 'geometry': geometry}
            for name, geometry in geometries.items()
        ]}))
        sources = Sources({'provider': path, 'same_file': path})
        selection = {'source': 'provider', 'id_field': 'id', 'source_feature_id': 'area'}
        with patch(
            'worldatlas.source_imports.boundaries.sources.read_provider_geometries',
            wraps=read_provider_geometries,
        ) as read:
            lines = sources.read_source_lines({
                'outside': dict(selection, exterior=True, part=1),
                'line': dict(selection, source='same_file', source_feature_id='lines', part=1),
            })
        read.assert_called_once()
        self.assertEqual(list(lines['outside'].coords), [tuple(point) for point in ring])
        self.assertEqual(list(lines['line'].coords), [(4., 4.), (5., 5.)])
        for update, message in [
            ({'exterior': True}, 'zero-based vector part'),
            ({'exterior': True, 'part': 2}, 'zero-based vector part'),
            ({'part': 1}, 'set exterior'),
            ({'source_feature_id': 'lines', 'part': 0, 'exterior': True}, 'requires a polygon'),
            ({'source_feature_id': 'spot', 'part': 0}, 'multipart vector feature'),
            ({'source_feature_id': 'spot'}, 'select a vector line'),
        ]:
            with self.subTest(update=update), self.assertRaisesRegex(ValueError, message):
                read_line(sources, dict(selection, **update))

    def test_boundary_recipe_selects_an_arc_of_a_vector_polygon(self):
        path = self.root / 'area.geojson'
        path.write_text(json.dumps({'type': 'Polygon', 'coordinates': [
            [[0, 0], [1, 0], [2, 0], [2, 2], [1, 2], [0, 2], [0, 0]]
        ]}))
        geometry, _ = calculate_boundary(
            {'provider': path},
            line_selections={'rim': {
                'source': 'provider', 'id_field': '@fid',
                'source_feature_id': 0, 'exterior': True,
            }},
            sections=[{'line': 'rim', 'arc_through': (0., 1.)}],
            joins=[],
            start={'line': 'rim', 'vertex': 1},
            end={'line': 'rim', 'vertex': 4},
        )
        self.assertEqual(geometry['coordinates'], [[1., 0.], [0., 0.], [0., 2.], [1., 2.]])

    def test_boundary_joins_published_arc_from_a_self_intersecting_polygon(self):
        path = self.root / 'provider.geojson'
        ring = [[0, 0], [4, 0], [4, 4], [0, 4], [4, 1], [0, 1], [0, 0]]
        geometries = {
            'polygon': {'type': 'Polygon', 'coordinates': [ring]},
            'entry': {'type': 'LineString', 'coordinates': [[-1, 0], [0, 0]]},
            'exit': {'type': 'LineString', 'coordinates': [[4, 4], [5, 4]]},
        }
        path.write_text(json.dumps({'type': 'FeatureCollection', 'features': [
            {'type': 'Feature', 'properties': {'id': name}, 'geometry': geometry}
            for name, geometry in geometries.items()
        ]}))
        lines = {
            name: {'source': 'provider', 'id_field': 'id', 'source_feature_id': name}
            for name in geometries
        }
        lines['polygon']['exterior'] = True
        with self.assertRaisesRegex(ValueError, 'expected valid geometry'):
            read_line(Sources({'provider': path}), lines['polygon'])
        lines['polygon']['arc_vertices'] = (0, 2)
        geometry, report = calculate_boundary(
            {'provider': path},
            line_selections=lines,
            sections=[{'line': 'entry'}, {'line': 'polygon'}, {'line': 'exit'}],
            joins=[{'near': (0., 0.)}, {'near': (4., 4.)}],
            start={'line': 'entry', 'vertex': 0},
            end={'line': 'exit', 'vertex': 1},
        )
        self.assertEqual(report['joins'], [[0., 0.], [4., 4.]])
        self.assertEqual(geometry['coordinates'], [[-1, 0], *ring[:3], [5, 4]])
        with self.assertRaisesRegex(ValueError, 'simple open line'):
            read_line(Sources({'provider': path}), dict(lines['polygon'], arc_vertices=(1, 4)))

    def test_published_arc_wraps_through_vertex_zero_of_a_selected_hole(self):
        path = self.root / 'provider.geojson'
        path.write_text(json.dumps({'type': 'MultiPolygon', 'coordinates': [
            [[[20, 20], [21, 20], [21, 21], [20, 20]]],
            [
                [[0, 0], [8, 8], [0, 8], [8, 0], [0, 0]],
                [[1, 1], [2, 1], [2, 2], [1, 2], [1, 1]],
            ],
        ]}))
        selection = {
            'source': 'provider', 'id_field': '@fid', 'source_feature_id': 0,
            'part': 1, 'interior_ring': 0, 'arc_vertices': (3, 1),
        }
        sources = Sources({'provider': path})
        self.assertEqual(list(read_line(sources, selection).coords), [(1, 2), (1, 1), (2, 1)])
        for index in (-1, 1):
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, 'zero-based interior_ring'):
                read_line(sources, dict(selection, interior_ring=index))

    def test_published_arc_requires_a_ring_and_distinct_vertex_indices(self):
        ring = [[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]
        polygon = {'type': 'Polygon', 'coordinates': [ring]}
        selection = {'source': 'provider', 'id_field': '@fid', 'source_feature_id': 0}
        with self.assertRaisesRegex(ValueError, 'requires exterior or interior_ring'):
            _select_vector_line(polygon, dict(selection, arc_vertices=(0, 2)))
        selection['exterior'] = True
        for indices in ((0, 0), (-1, 2), (0, 4)):
            with self.subTest(indices=indices), self.assertRaisesRegex(ValueError, 'distinct zero-based'):
                _select_vector_line(polygon, dict(selection, arc_vertices=indices))
        for rings in ([], [ring[:3]], [ring[:-1]]):
            with self.subTest(rings=rings), self.assertRaisesRegex(ValueError, 'closed polygon ring'):
                _select_vector_line(dict(polygon, coordinates=rings), dict(selection, arc_vertices=(0, 2)))
        with self.assertRaisesRegex(ValueError, 'requires a polygon part'):
            _select_vector_line({'type': 'LineString', 'coordinates': ring}, dict(selection, arc_vertices=(0, 2)))
        ring_with_loop = [*ring[:2], ring[2], ring[0], ring[3], ring[0]]
        with self.assertRaisesRegex(ValueError, 'simple open line'):
            _select_vector_line(dict(polygon, coordinates=[ring_with_loop]), dict(selection, arc_vertices=(0, 3)))

    def test_polygon_arc_and_ring_are_checked_on_their_continuous_grid(self):
        # In signed degrees the first edge would cross the third one.
        ring = [[179, 0], [-179, 2], [-178, 2], [-178, 0], [-177, 0],
                [-177, 3], [179, 3], [179, 0]]
        polygon = dict(type='Polygon', coordinates=[ring])
        for vertices in (None, (0, 3)):
            selection = dict(exterior=True)
            if vertices:
                selection['arc_vertices'] = vertices
            line = _select_vector_line(polygon, selection)
            self.assertEqual(list(map(list, line.coords)), ring[:4] if vertices else ring)

    def test_date_line_polygon_keeps_its_hole_in_the_provider_order(self):
        shell = [[178, 0], [-178, 0], [-178, 4], [178, 4], [178, 0]]
        hole = [[-179, 1], [179, 1], [179, 3], [-179, 3], [-179, 1]]
        for ring in (hole, hole[::-1]):
            selected = _select_vector_line(
                dict(type='Polygon', coordinates=[shell, ring]), dict(interior_ring=0))
            self.assertEqual(list(map(list, selected.coords)), ring)

    def test_basin_groups_meet_on_the_date_line_and_never_at_greenwich(self):
        path = self.root / 'basins.geojson'
        rings = [
            [[179, 0], [180, 0], [180, 1], [179, 1], [179, 0]],
            [[-180, 0], [-179, 0], [-179, 1], [-180, 1], [-180, 0]],
            [[179, 0], [-179, 0], [-179, 1], [179, 1], [179, 0]],
            [[-1, 1], [1, 1], [1, 2], [-1, 2], [-1, 1]],
            [[179, 1], [-179, 1], [-179, 2], [179, 2], [179, 1]],
            [[179, 1], [-180, 1], [-180, 2], [179, 2], [179, 1]],
        ]
        path.write_text(json.dumps(dict(type='FeatureCollection', features=[
            dict(type='Feature', properties={'key': i},
                 geometry=dict(type='Polygon', coordinates=[ring]))
            for i, ring in enumerate(rings)
        ])))
        def boundary(a, b):
            selector = dict(source='data', id_field='key', basin_groups=[[a], [b]])
            return calculate_boundary(
                {'data': path}, line_selections={'edge': selector},
                sections=[{'line': 'edge'}], joins=[],
                start=dict(line='edge', vertex=0), end=dict(line='edge', vertex=1)
            )[0]['coordinates']
        for a, b in [(0, 1), (1, 0)]:
            self.assertEqual(sorted((abs(x), y) for x, y in boundary(a,b)), [(180,0), (180,1)])
        for a,b in [(2,4), (4,2)]:
            self.assertEqual(sorted(boundary(a,b)), [[-179,1],[179,1]])
        # Both basins stay on the eastern side. The provider spells the
        # same endpoint as +180 and -180 in the two rings.
        for a, b in [(0, 5), (5, 0)]:
            self.assertEqual(sorted(boundary(a, b)), [[179, 1], [180, 1]])
        for a,b in [(2,3), (3,2)]:
            with self.assertRaisesRegex(ValueError, 'Greenwich'):
                boundary(a,b)

    def test_basin_inside_a_multipart_basin_hole_shares_only_its_bank(self):
        detached = [[170, 1], [171, 1], [171, 2], [170, 1]]
        shell = [[178, 0], [-178, 0], [-178, 4], [178, 4], [178, 0]]
        hole = [[-179, 1], [179, 1], [179, 3], [-179, 3], [-179, 1]]
        bank = [[179.5, 1], [-179.5, 1]]
        inside = bank + [[-179.5, 2], [179.5, 2], bank[0]]
        shapes = {
            '0': dict(type='MultiPolygon', coordinates=[[detached], [shell, hole]]),
            '1': dict(type='Polygon', coordinates=[inside]),
        }
        for groups in (([0], [1]), ([1], [0])):
            line = _shared_basin_edge(shapes, groups)
            self.assertIn(list(map(list, line.coords)), [bank, bank[::-1]])

    def test_polygon_alignment_must_not_round_a_vertex_onto_another(self):
        ring = [[179., 0.], [-10.1, 0.], [-10.1, 1.], [179., 1.], [179., 0.]]
        line = _select_vector_line(dict(type='Polygon', coordinates=[ring]), dict(exterior=True))
        self.assertEqual(list(map(list, line.coords)), ring)

        # Neither side of Greenwich can shift without losing a digit.
        ring = [[10.1, 0], [179, 0], [-10.1, 0], [-10.1, 1], [179, 1], [10.1, 1], [10.1, 0]]
        for order in (ring, ring[::-1]):
            line = _select_vector_line(dict(type='Polygon', coordinates=[order]), dict(exterior=True))
            self.assertEqual(list(map(list, line.coords)), order)

    def test_wide_basins_keep_only_the_original_shared_vertices(self):
        # The detached part introduces longitudes inside the shared span.
        # Its temporary subdivisions must not appear in the result.
        common = [[.1, 0.], [180., 2.], [-.1, 4.]]
        lower = common + [[-.1, 1.], [180., -1.], [.1, -1.], common[0]]
        upper = common + [[-.1, 5.], [180., 5.], [.1, 3.], common[0]]
        for order in (1, -1):
            detached = [[1, 6], [2, 6], [2, 7], [1, 7], [1, 6]]
            shapes = {
                '0': dict(type='MultiPolygon', coordinates=[[lower[::order]], [detached]]),
                '1': dict(type='Polygon', coordinates=[upper[::order]]),
            }
            for groups in (([0], [1]), ([1], [0])):
                line = _shared_basin_edge(shapes, groups)
                self.assertIn(list(map(list, line.coords)), [common, common[::-1]])

    def test_boundary_joins_the_shared_edge_of_two_basin_groups(self):
        path = self.root / 'basins.geojson'
        shapes = {
            1: box(0, 0, 1, 1),
            2: box(0, 1, 1, 2),
            3: MultiPolygon([box(1, 0, 2, 2), box(4, 4, 5, 5)]),
            4: LineString([(0, .25), (2, .25)]),
            5: LineString([(0, 1.75), (2, 1.75)]),
        }
        path.write_text(json.dumps({'type': 'FeatureCollection', 'features': [
            {'type': 'Feature', 'properties': {'id': feature_id}, 'geometry': mapping(geometry)}
            for feature_id, geometry in shapes.items()
        ]}))
        with patch(
            'worldatlas.source_imports.boundaries.sources.read_provider_geometries',
            wraps=read_provider_geometries,
        ) as read:
            geometry, report = calculate_boundary(
                {'provider': path},
                line_selections={
                    'edge': {'source': 'provider', 'id_field': 'id',
                             'basin_groups': ([2, '1'], [3])},
                    'entry': {'source': 'provider', 'id_field': 'id', 'source_feature_id': 4},
                    'exit': {'source': 'provider', 'id_field': 'id', 'source_feature_id': 5},
                },
                sections=[{'line': 'edge'}, {'line': 'exit'}],
                joins=[{'near': (1., 1.7)}],
                start={'intersection': ('entry', 'edge'), 'near': (1., .2)},
                end={'line': 'exit', 'vertex': 1},
            )
        read.assert_called_once()
        self.assertEqual(report['joins'], [[1., 1.75]])
        self.assertEqual(geometry['coordinates'], [[1., .25], [1., 1.], [1., 1.75], [2., 1.75]])

    def test_shared_basin_edge_rejects_nonpolygon_inputs_and_ambiguous_contacts(self):
        path = self.root / 'basins.geojson'
        shapes = {
            1: box(0, 0, 1, 3),
            2: box(1, 0, 2, 1),
            3: box(1, 2, 2, 3),
            4: Point(1, 1),
            5: box(1, 3, 2, 4),
            6: box(.5, 0, 2, 1),
        }
        path.write_text(json.dumps({'type': 'FeatureCollection', 'features': [
            {'type': 'Feature', 'properties': {'id': feature_id}, 'geometry': mapping(geometry)}
            for feature_id, geometry in shapes.items()
        ]}))
        sources = Sources({'provider': path})
        for group, message in [
            ([2, 3], 'one continuous'),
            ([4], 'require Polygon'),
            ([5], 'one continuous'),
            ([6], 'must not overlap'),
        ]:
            with self.subTest(group=group), self.assertRaisesRegex(ValueError, message):
                read_line(sources, {'source': 'provider', 'id_field': 'id',
                                    'basin_groups': ([1], group)})

    def test_boundary_recipe_trims_the_selected_interior_ring(self):
        path = self.root / 'water.geojson'
        path.write_text(json.dumps({'type': 'MultiPolygon', 'coordinates': [
            [[[9, 0], [10, 0], [10, 1], [9, 1], [9, 0]]],
            [
                [[0, 0], [8, 0], [8, 8], [0, 8], [0, 0]],
                [[1, 1], [2, 1], [2, 2], [1, 2], [1, 1]],
                [[4, 2], [5, 2], [6, 2], [6, 4], [5, 4], [4, 4], [4, 2]],
            ],
        ]}))
        selection = {'source': 'provider', 'id_field': '@fid', 'source_feature_id': 0,
                     'part': 1, 'interior_ring': 1}
        geometry, _ = calculate_boundary(
            {'provider': path},
            line_selections={'shore': selection},
            sections=[{'line': 'shore', 'arc_through': (4., 3.)}],
            joins=[],
            start={'line': 'shore', 'vertex': 1},
            end={'line': 'shore', 'vertex': 4},
        )
        self.assertEqual(geometry['coordinates'], [[5., 2.], [4., 2.], [4., 4.], [5., 4.]])
        first_ring = read_line(Sources({'provider': path}), dict(selection, interior_ring=0))
        self.assertEqual(list(first_ring.coords), [(1., 1.), (2., 1.), (2., 2.), (1., 2.), (1., 1.)])

    def test_interior_ring_selector_rejects_invalid_indices_and_conflicts(self):
        path = self.root / 'provider.geojson'
        geometry = {'type': 'Polygon', 'coordinates': [
            [[0, 0], [4, 0], [4, 4], [0, 4], [0, 0]],
            [[1, 1], [2, 1], [2, 2], [1, 2], [1, 1]],
        ]}
        sources = Sources({'provider': path})
        selection = {'source': 'provider', 'id_field': '@fid', 'source_feature_id': 0}
        path.write_text(json.dumps(geometry))
        for update, error in [
            ({'interior_ring': -1}, 'zero-based interior_ring'),
            ({'interior_ring': 1}, 'zero-based interior_ring'),
            ({'interior_ring': 0, 'exterior': True}, 'either exterior or interior_ring'),
        ]:
            with self.subTest(update=update), self.assertRaisesRegex(ValueError, error):
                read_line(sources, dict(selection, **update))
        path.write_text(json.dumps({'type': 'LineString', 'coordinates': [[0, 0], [1, 1]]}))
        with self.assertRaisesRegex(ValueError, 'requires a polygon part'):
            read_line(sources, dict(selection, interior_ring=0))

    def test_vector_selector_validates_only_the_selected_polygon_part(self):
        path = self.root / 'provider.geojson'
        self_crossing = [[0, 0], [2, 2], [0, 2], [2, 0], [0, 0]]
        valid_ring = [[4, 4], [6, 4], [6, 6], [4, 4]]
        path.write_text(json.dumps({
            'type': 'MultiPolygon', 'coordinates': [[self_crossing], [valid_ring]],
        }))
        sources = Sources({'provider': path})
        selector = {
            'source': 'provider', 'id_field': '@fid', 'source_feature_id': 0,
            'exterior': True,
        }
        selected = read_line(sources, dict(selector, part=1))
        self.assertEqual(list(selected.coords), [tuple(point) for point in valid_ring])
        with self.assertRaisesRegex(ValueError, 'expected valid geometry'):
            read_line(sources, dict(selector, part=0))

    def test_invalid_line_coordinates_are_rejected(self):
        path = self.root / 'invalid.geojson'
        selection = dict(source='provider', id_field='@fid', source_feature_id=0)
        for points in ([[0, 0], [0, 100]], [[0, 0]]):
            path.write_text(json.dumps(line_collection(points)))
            with self.subTest(points=points), self.assertRaises(ValueError):
                read_line(Sources({'provider': path}), selection)

    def test_standalone_vector_source_alias_resolves_to_the_local_path(self):
        path = self.root / 'basins.shp'
        path.touch()
        self.assertEqual(Path(Sources({'basins': path}).resolve_vector_path('basins')), path.resolve())

    def test_relation_selection_ignores_other_roles_and_rejects_a_separate_loop(self):
        path = self.root / 'river.osm'
        nodes = ''.join(f'<node id="{node}" lon="{node}" lat="0"/>' for node in range(1, 6))
        ways = ('<way id="10"><nd ref="1"/><nd ref="2"/></way>'
                '<way id="20"><nd ref="3"/><nd ref="4"/><nd ref="5"/><nd ref="3"/></way>')
        path.write_text(f'<osm version="0.6">{nodes}{ways}'
                        '<relation id="30"><member type="way" ref="10" role="main_stream"/>'
                        '<member type="way" ref="20" role="side_stream"/></relation>'
                        '<relation id="40"><member type="way" ref="10" role="main_stream"/>'
                        '<member type="way" ref="20" role="main_stream"/></relation></osm>')
        sources = Sources({'river': path})
        self.assertEqual(sources.resolve_recipe_point({'source': 'river', 'node': 1}, {}), (1., 0.))
        self.assertEqual(list(read_line(sources, {'source': 'river', 'way': 10}).coords),
                         [(1., 0.), (2., 0.)])
        selection = {'source': 'river', 'relation': 30, 'role': 'main_stream'}
        self.assertEqual(sources.join_river_relation_ways(selection), [(1., 0.), (2., 0.)])
        with self.assertRaisesRegex(ValueError, 'unbranched chain'):
            sources.join_river_relation_ways(dict(selection, role='side_stream'))
        with self.assertRaisesRegex(ValueError, 'disconnected or closed'):
            sources.join_river_relation_ways(dict(selection, relation=40))

    def test_invalid_node_id_fails_before_reading_a_boundary_source(self):
        for name in ('river.osm', 'river.pbf', 'river.zip'):
            sources = Sources({'river': self.root / name})
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'positive'):
                sources.resolve_recipe_point({'source': 'river', 'node': '07'}, {})

    def test_pbf_point_selection_includes_isolated_nodes_without_loading_ways(self):
        path = self.root / 'provider.osm.pbf'
        with osmium.SimpleWriter(str(path)) as writer:
            writer.add_node(osmium.osm.mutable.Node(id=42, location=(44., 43.), version=2))
            writer.add_node(osmium.osm.mutable.Node(id=99, location=(45., 44.), version=1))
            writer.add_node(osmium.osm.mutable.Node(id=101, location=(45., 91.), version=1))
        # Keep the provider's suffix even when it is uppercase.
        path = path.rename(path.with_suffix('.PBF'))
        sources = Sources({'provider': path})
        specification = {'source': 'provider', 'node': 42}
        self.assertEqual(sources.resolve_recipe_point(specification, {}), (44., 43.))
        self.assertEqual(sources.resolve_recipe_point(specification, {}), (44., 43.))
        self.assertEqual(sources.networks, {})
        with self.assertRaisesRegex(ValueError, 'missing'):
            sources.resolve_recipe_point({'source': 'provider', 'node': 100}, {})
        with self.assertRaisesRegex(ValueError, 'invalid OSM node coordinates'):
            sources.resolve_recipe_point({'source': 'provider', 'node': 101}, {})

    def test_network_cache_keeps_reviewed_directions_separate(self):
        path = self.root / 'rivers.osm'
        path.write_text('<osm version="0.6"><node id="1" lon="0" lat="0"/>'
                        '<node id="2" lon="1" lat="1"/>'
                        '<way id="10"><nd ref="1"/><nd ref="2"/>'
                        '<tag k="waterway" v="river"/></way></osm>')
        sources = Sources({'rivers': path})
        normal = sources.read_osm_network(['rivers'], rivers_and_streams_only=True)
        reverse = sources.read_osm_network(['rivers'], rivers_and_streams_only=True, reverse=['10'])
        self.assertEqual(normal.ways['10'].nodes, ('1', '2'))
        self.assertEqual(reverse.ways['10'].nodes, ('2', '1'))
        self.assertIs(normal, sources.read_osm_network(['rivers'], rivers_and_streams_only=True))


if __name__ == '__main__':
    unittest.main()
