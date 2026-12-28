"""Test deterministic joining and validation of archived OSM boundary ways."""

import json
import tempfile
import unittest
from pathlib import Path

from worldatlas.source_imports.osm.ways import assemble


class AssemblyTest(unittest.TestCase):
    """Build small way archives independently of the catalog and database."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.paths = []

    def tearDown(self):
        self.temp.cleanup()

    def way(self, way_id, refs, nodes):
        """Append one way archive to the input paths.

        Args:
            way_id: ID of the way in the archive.
            refs: Node IDs in the way's order.
            nodes: Node ID, longitude, and latitude triples to include.
        """
        elements = [{'type': 'node', 'id': n, 'lon': x, 'lat': y} for n, x, y in nodes]
        elements.append({'type': 'way', 'id': way_id, 'nodes': refs})
        path = self.directory / f'{way_id}.json'
        path.write_text(json.dumps({'elements': elements}))
        self.paths.append(path)

    def test_join_and_reverse(self):
        self.way(11, [2, 1], [(1, 0, 0), (2, 1, 1)])
        self.way(12, [2, 3], [(2, 1, 1), (3, 2, 2)])
        self.assertEqual(assemble(self.paths[::-1])['coordinates'], [[0., 0.], [1., 1.], [2., 2.]])
        self.assertEqual(assemble(self.paths[::-1]), assemble(self.paths))

    def test_reject_multiple_ways_in_one_response(self):
        self.way(11, [1, 2], [(1, 0, 0), (2, 1, 1)])
        payload = json.loads(self.paths[0].read_text())
        payload['elements'].append({'type': 'way', 'id': 12, 'nodes': [1, 2]})
        self.paths[0].write_text(json.dumps(payload))
        with self.assertRaisesRegex(ValueError, 'exactly one OSM way'):
            assemble(self.paths)

    def test_reject_empty_way_chain(self):
        with self.assertRaisesRegex(ValueError, 'missing way inputs'):
            assemble([])

    def test_reject_malformed_way(self):
        for way_id, refs in [('11', [1, 2]), (11, [1]), (11, [1, '2'])]:
            with self.subTest(way_id=way_id, refs=refs):
                self.paths.clear()
                self.way(way_id, refs, [(1, 0, 0), (2, 1, 1)])
                with self.assertRaisesRegex(ValueError, 'invalid OSM way'):
                    assemble(self.paths)

    def test_reject_duplicate_way(self):
        self.way(11, [1, 2], [(1, 0, 0), (2, 1, 1)])
        with self.assertRaisesRegex(ValueError, 'duplicate OSM way'):
            assemble(self.paths * 2)

    def test_reject_conflicting_node(self):
        self.way(11, [1, 2], [(1, 0, 0), (2, 1, 1)])
        self.way(12, [2, 3], [(2, 1, 2), (3, 2, 2)])
        with self.assertRaisesRegex(ValueError, 'conflicting'):
            assemble(self.paths)

    def test_reject_branched_chain(self):
        self.way(11, [1, 2], [(1, 0, 0), (2, 1, 1)])
        self.way(12, [2, 3], [(2, 1, 1), (3, 2, 2)])
        self.way(13, [2, 4], [(2, 1, 1), (4, 3, 3)])
        with self.assertRaisesRegex(ValueError, 'unbranched'):
            assemble(self.paths)

    def test_reject_disconnected_cycle(self):
        self.way(11, [1, 2], [(1, 0, 0), (2, 1, 1)])
        self.way(12, [3, 4, 5, 3], [(3, 2, 2), (4, 3, 3), (5, 4, 4)])
        with self.assertRaisesRegex(ValueError, 'one open, unbranched chain'):
            assemble(self.paths)

    def test_reject_closed_chain(self):
        self.way(11, [1, 2, 3, 1], [(1, 0, 0), (2, 1, 0), (3, 0, 1)])
        with self.assertRaisesRegex(ValueError, 'open chain'):
            assemble(self.paths)

    def test_starts_with_the_lower_endpoint_id(self):
        self.way(11, [5, 1, 3], [(5, 0, 0), (1, 1, 1), (3, 2, 2)])
        self.assertEqual(assemble(self.paths)['coordinates'], [[2, 2], [1, 1], [0, 0]])

    def test_reject_missing_node(self):
        self.way(11, [1, 2], [(1, 0, 0)])
        with self.assertRaisesRegex(ValueError, 'missing node'):
            assemble(self.paths)

    def test_reject_invalid_coordinates(self):
        for longitude, latitude in [(float('nan'), 0), (181, 0), (0, 91), (True, 0)]:
            with self.subTest(longitude=longitude, latitude=latitude):
                self.paths.clear()
                self.way(11, [1, 2], [(1, 0, 0), (2, longitude, latitude)])
                with self.assertRaisesRegex(ValueError, 'invalid node coordinates'):
                    assemble(self.paths)

    def test_reject_revisited_node(self):
        self.way(11, [1, 2, 3, 2, 4], [(1, 0, 0), (2, 1, 1), (3, 2, 2), (4, 3, 3)])
        with self.assertRaisesRegex(ValueError, 'self-intersection'):
            assemble(self.paths)

    def test_reject_duplicate_adjacent_coordinates(self):
        self.way(11, [1, 2], [(1, 0, 0), (2, 0, 0)])
        with self.assertRaisesRegex(ValueError, 'duplicate adjacent coordinates'):
            assemble(self.paths)

    def test_reject_geometric_crossing_with_distinct_node_ids(self):
        self.way(11, [1, 2, 3, 4], [(1, 0, 0), (2, 2, 2), (3, 0, 2), (4, 2, 0)])
        with self.assertRaisesRegex(ValueError, 'self-intersection'):
            assemble(self.paths)

    def test_reject_coincident_endpoints_with_distinct_ids(self):
        self.way(11, [1, 2], [(1, 0, 0), (2, 1, 1)])
        self.way(12, [3, 4], [(3, 1, 1), (4, 2, 2)])
        with self.assertRaisesRegex(ValueError, 'distinct OSM endpoints share coordinates'):
            assemble(self.paths)

    def test_date_line_chain_keeps_source_vertices_in_endpoint_order(self):
        # On a flat signed grid the first edge crosses the last one.
        self.way(11, [2, 1], [(1, 179, 0), (2, -179, 2)])
        self.way(12, [4, 3, 2], [(2, -179, 2), (3, -178, 0), (4, -177, 3)])
        expected = [[179, 0], [-179, 2], [-178, 0], [-177, 3]]
        for paths in (self.paths, self.paths[::-1]):
            self.assertEqual(assemble(paths)['coordinates'], expected)

    def test_reject_intersection_across_the_date_line(self):
        self.way(11, [1, 2, 3, 4], [(1, 179, 0), (2, -179, 2), (3, -179.5, 0), (4, -179.5, 2)])
        with self.assertRaisesRegex(ValueError, 'self-intersection'):
            assemble(self.paths)

    def test_date_line_endpoint_order_uses_original_node_ids(self):
        self.way(11, [2, 1], [(1, 180, 0), (2, -179, 1)])
        self.assertEqual(assemble(self.paths)['coordinates'], [[-180, 0], [-179, 1]])

    def test_opposite_date_line_signs_do_not_hide_duplicate_or_closed_ways(self):
        for refs, message in [([1, 4], 'duplicate adjacent'), ([1, 2, 3, 4], 'open chain')]:
            with self.subTest(refs=refs):
                self.paths.clear()
                self.way(11, refs, [(1, 180, 0), (2, 179, 1), (3, -179, 1), (4, -180, 0)])
                with self.assertRaisesRegex(ValueError, message):
                    assemble(self.paths)

    def test_reject_chain_crossing_both_greenwich_and_the_date_line(self):
        self.way(11, [1, 2, 3, 4], [(1, -1, 0), (2, 1, 1), (3, 179, 2), (4, -179, 3)])
        with self.assertRaisesRegex(ValueError, 'Greenwich'):
            assemble(self.paths)


if __name__ == '__main__':
    unittest.main()
