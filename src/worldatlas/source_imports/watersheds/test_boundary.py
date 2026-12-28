"""Test how cell edges and mapped lines become one connected boundary."""

import unittest

import numpy as np
from shapely.geometry import LineString

from worldatlas.source_imports.boundaries.assembly import (
    Join,
    Section,
    assemble_boundary_line,
    section_join,
)
from worldatlas.source_imports.watersheds.boundary import (
    Divide,
    cell_containing_point,
    connect_divide_to_stream_head,
)
from worldatlas.source_imports.watersheds.terrain import TerrainGrid


class BoundaryTests(unittest.TestCase):
    """Check that joins and routes preserve the selected source geometry."""

    def test_date_line_has_one_containing_cell_on_a_half_open_grid(self):
        west = TerrainGrid(np.zeros((2, 3)), (-180., 1., 0., 1., 0., -1.), 'EPSG:4326')
        east = TerrainGrid(np.zeros((2, 3)), (177., 1., 0., 1., 0., -1.), 'EPSG:4326')
        projected = TerrainGrid(np.zeros((2, 3)), (-20038000., 1000., 0., 500., 0., -1000.), 'EPSG:3857')
        for longitude in (-180., 180.):
            self.assertEqual(cell_containing_point(west, (longitude, .5)), (0, 0))
            self.assertEqual(cell_containing_point(projected, (longitude, 0.)), (0, 0))
            self.assertIsNone(cell_containing_point(east, (longitude, .5), required=False))
        adjacent = (float(np.nextafter(180., 0.)), .5)
        self.assertEqual(cell_containing_point(east, adjacent), (0, 2))
        self.assertIsNone(cell_containing_point(west, adjacent, required=False))

    def test_a_shared_catchment_has_no_invented_divide_inside_it(self):
        grid = TerrainGrid(np.zeros((3, 3)), (0., .01, 0., .03, 0., -.01), 'EPSG:4326')
        graph = Divide()
        graph.add_catchment_edges(grid, {3: np.ones((3, 3), dtype=bool),
                              100: np.ones((3, 3), dtype=bool)}, [(3, 100)])
        self.assertEqual(graph.edges, set())

    def test_shared_catchment_edges_remain_possible_boundary_routes(self):
        grid = TerrainGrid(np.zeros((3, 3)), (0., .01, 0., .03, 0., -.01), 'EPSG:4326')
        # The middle column drains to both groups. Either side of it can
        # supply an edge for the finished boundary.
        first = np.tile([True, True, False], (3, 1))
        second = np.tile([False, True, True], (3, 1))
        graph = Divide()
        graph.add_catchment_edges(grid, {3: first, 100: second}, [(3, 100)])
        self.assertEqual({a[1] for a, b in graph.edges} | {b[1] for a, b in graph.edges}, {1, 2})
        self.assertTrue(all(a[1] == b[1] for a, b in graph.edges))

    def test_a_third_destination_does_not_invent_an_interface_for_an_unchanged_pair(self):
        grid = TerrainGrid(np.zeros((3, 3)), (0., .01, 0., .03, 0., -.01), 'EPSG:4326')
        graph = Divide()
        graph.add_catchment_edges(grid, {3: np.ones((3, 3), dtype=bool),
                              100: np.ones((3, 3), dtype=bool),
                              900: np.tile([False, False, True], (3, 1))}, [(3, 100)])
        self.assertEqual(graph.edges, set())

    def graph(self):
        """Build a small divide with both a straight route and a detour.

        Returns:
            Cell edges that go straight across the top or loop down one row.
        """
        graph = Divide()
        graph.coordinates = {(0, 0): (0., 0.), (0, 1): (.01, 0.),
                             (0, 2): (.02, 0.), (1, 1): (.01, .01),
                             (1, 2): (.02, .01)}
        graph.edges = {((0, 0), (0, 1)), ((0, 1), (0, 2)),
                       ((0, 1), (1, 1)), ((1, 1), (1, 2)), ((0, 2), (1, 2))}
        return graph

    def test_connected_pieces_and_loop_are_routed_between_actual_joins(self):
        graph = self.graph()
        divide = Section(graph)
        before = Section(LineString([(0., -.01), (0., .01)]))
        after = Section(LineString([(.02, -.01), (.02, .02)]))
        first = section_join(divide, before, (0., 0.))
        last = section_join(divide, after, (.02, 0.))
        route = graph.shortest_divide_path(first, last)
        self.assertEqual(list(route.coords), [(0., 0.), (.01, 0.), (.02, 0.)])

    def test_divide_intersection_keeps_the_edges_on_both_graphs(self):
        horizontal = self.graph()
        vertical = Divide()
        west_edge, east_edge = ((0, 0), (1, 0)), ((0, 1), (1, 1))
        vertical.coordinates = {(0, 0): (.005, -.01), (1, 0): (.005, .02),
                                (0, 1): (.015, -.01), (1, 1): (.015, .02)}
        vertical.edges = {west_edge, east_edge}
        join = section_join(Section(horizontal), Section(vertical), (.015, 0.))
        self.assertEqual(join.point, (.015, 0.))
        self.assertEqual(join.edges, {horizontal: ((0, 1), (0, 2)), vertical: east_edge})

    def test_two_fractional_joins_on_the_same_reversed_edge(self):
        graph = Divide()
        graph.coordinates = {(0, 0): (.01, 0.), (0, 1): (0., 0.)}
        graph.edges = {((0, 0), (0, 1))}
        divide = Section(graph)
        before = Section(LineString([(.007, -.01), (.007, .01)]))
        after = Section(LineString([(.002, -.01), (.002, .01)]))
        first = section_join(divide, before, (.007, 0.))
        last = section_join(divide, after, (.002, 0.))
        self.assertEqual(list(graph.shortest_divide_path(first, last).coords), [(.007, 0.), (.002, 0.)])

    def test_disconnected_divide_is_not_joined_with_an_invented_segment(self):
        graph = self.graph()
        graph.coordinates[(3, 0)], graph.coordinates[(3, 1)] = (.03, 0.), (.04, 0.)
        graph.edges.add(((3, 0), (3, 1)))
        first = Join((0., 0.), {graph: ((0, 0), (0, 1))})
        last = Join((.04, 0.), {graph: ((3, 0), (3, 1))})
        with self.assertRaisesRegex(ValueError, 'disconnected'):
            graph.shortest_divide_path(first, last)

    def test_connector_selection_uses_native_vertices_without_coordinate_rounding(self):
        graph = self.graph()
        join = graph.join_at_nearest_corner((.01001, .00999))
        self.assertEqual(join.point, graph.coordinates[(1, 1)])
        self.assertIn((1, 1), join.edges[graph])

    def test_divide_requires_matching_labels_distinct_groups_and_valid_bounds(self):
        grid = TerrainGrid(np.zeros((1, 2)), (0., .01, 0., .03, 0., -.01), 'EPSG:4326')
        labels = {3: np.array([[True, False]]), 7: np.array([[False, True]])}
        for memberships, groups, bounds, error in (
            ({3: np.ones((2, 2), dtype=bool)}, [(3, 7)], None, 'labels and terrain grid'),
            (labels, [(3, 3)], None, 'distinct known drainage groups'),
            (labels, [(3, 7)], [1, 0, 0, 1], 'output bounds require a finite'),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                Divide().add_catchment_edges(grid, memberships, groups, bounds)
        divide = Divide()
        divide.add_catchment_edges(grid, labels, [(3, 7)])
        shifted = TerrainGrid(grid.elevation, (.01, .01, 0., .03, 0., -.01), grid.crs)
        with self.assertRaisesRegex(ValueError, 'share one native grid'):
            divide.add_catchment_edges(shifted, labels, [(3, 7)])
        for west, north in ((0., 92.), (180., .03)):
            outside = TerrainGrid(grid.elevation, (west, .01, 0., north, 0., -.01), grid.crs)
            with self.assertRaisesRegex(ValueError, 'invalid divide coordinates'):
                Divide().add_catchment_edges(outside, labels, [(3, 7)])

    def test_divide_rejects_unusable_joins_and_anchors(self):
        graph = self.graph()
        first_edge = ((0, 0), (0, 1))
        first = Join((0., 0.), {graph: first_edge})
        for last, error in (
            (first, 'joins coincide'),
            (Join((.01, 0.)), 'does not identify a divide edge'),
            (Join((.02, 0.), {graph: first_edge}), 'outside its divide edge'),
            (Join((.005, 91.), {graph: first_edge}), 'invalid WGS84 coordinates'),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                graph.shortest_divide_path(first, last)
        with self.assertRaisesRegex(ValueError, 'selected divide is empty'):
            Divide().join_at_nearest_corner((0., 0.))
        with self.assertRaisesRegex(ValueError, 'invalid WGS84 coordinates'):
            graph.join_at_nearest_corner((0., 91.))

    def test_native_overlapping_domains_share_the_same_grid_edges(self):
        origin = (0., .01, 0., .03, 0., -.01)
        first = TerrainGrid(np.zeros((2, 2)), origin, 'EPSG:4326', native_origin=origin)
        second = TerrainGrid(np.zeros((2, 2)), (0., .01, 0., .02, 0., -.01),
                      'EPSG:4326', native_origin=origin, window_offset=(1, 0))
        graph = Divide()
        for grid in (first, second):
            graph.add_catchment_edges(grid, {group: np.tile([group == 1, group == 3], (2, 1)) for group in (1, 3)}, [(1, 3)])
        self.assertEqual(len(graph.edges), 3)
        self.assertEqual(len(graph.coordinates), 4)

    def test_unknown_is_not_used_as_an_opposing_basin(self):
        grid = TerrainGrid(np.zeros((2, 2)), (0., .01, 0., .03, 0., -.01), 'EPSG:4326')
        graph = Divide()
        graph.add_catchment_edges(grid, {1: np.tile([True, False], (2, 1))}, [(1, 3)])
        self.assertEqual(graph.edges, set())

    def test_context_cells_influence_flow_but_do_not_add_overlapping_output_edges(self):
        grid = TerrainGrid(np.zeros((4, 2)), (0., .01, 0., .04, 0., -.01), 'EPSG:4326')
        labels = np.tile([1, 3], (4, 1))
        graph = Divide()
        graph.add_catchment_edges(grid, {group: labels == group for group in (1, 3)}, [(1, 3)], output_bounds=[0., .01, .02, .03])
        self.assertEqual(len(graph.edges), 2)
        np.testing.assert_allclose(sorted(graph.coordinates.values()),
                                   [(.01, .01), (.01, .02), (.01, .03)])

    def test_projected_output_areas_partition_one_connected_native_divide(self):
        grid = TerrainGrid(np.zeros((4, 2)), (2249900., 2., 0., 900100., 0., -2.), 'EPSG:3413')
        labels = np.tile([1, 3], (4, 1))
        complete, partitioned = Divide(), Divide()
        complete.add_catchment_edges(grid, {group: labels == group for group in (1, 3)}, [(1, 3)])
        for bounds in ([2249900, 900092, 2249904, 900096],
                       [2249900, 900096, 2249904, 900100]):
            partitioned.add_catchment_edges(grid, {group: labels == group for group in (1, 3)}, [(1, 3)], bounds, bounds_crs=3413)
        self.assertEqual(partitioned.edges, complete.edges)
        self.assertEqual(partitioned.coordinates, complete.coordinates)
        route = partitioned.shortest_divide_path(partitioned.join_at_nearest_corner(complete.coordinates[(0, 1)]),
                                  partitioned.join_at_nearest_corner(complete.coordinates[(4, 1)]))
        self.assertTrue(route.is_simple)

    def test_final_assembly_preserves_endpoints_and_has_shared_joins(self):
        graph = self.graph()
        before = LineString([(-.01, -.01), (0., 0.), (0., .01)])
        after = LineString([(.02, -.01), (.02, 0.), (.03, .01)])
        sections = [Section(before), Section(graph), Section(after)]
        joins = [
            section_join(sections[0], sections[1], (0., 0.)),
            section_join(sections[1], sections[2], (.02, 0.)),
        ]
        geometry = assemble_boundary_line(
            sections, joins,
            Join((-.01, -.01)), Join((.03, .01)),
        ).geometry
        self.assertEqual(geometry['coordinates'][0], [-.01, -.01])
        self.assertEqual(geometry['coordinates'][-1], [.03, .01])
        self.assertEqual(geometry['coordinates'].count([0., 0.]), 1)
        self.assertTrue(LineString(geometry['coordinates']).is_simple)

    def test_point_on_a_tile_seam_belongs_to_the_east_and_south_cell(self):
        step = 1 / 3600
        origin = (32 - step / 2, step, 0, 4 + step / 2, 0, -step)
        x, y = 33 - step / 2, 3 + step / 2
        grid = TerrainGrid(np.zeros((2, 2)), (x - step, step, 0, y + step, 0, -step),
                           'EPSG:4326', native_origin=origin, window_offset=(3599, 3599))
        self.assertEqual(grid.cell_coordinates(1, 1, center=False), (x, y))
        self.assertEqual(cell_containing_point(grid, (x, y)), (1, 1))
        self.assertEqual(cell_containing_point(grid, (np.nextafter(x, -np.inf), y)), (1, 0))
        self.assertEqual(cell_containing_point(grid, (x, np.nextafter(y, np.inf))), (0, 1))

    def test_required_stream_head_must_be_inside_its_grid_and_group(self):
        grid = TerrainGrid(np.zeros((1, 2)), (0., .01, 0., .01, 0., -.01), 'EPSG:4326')
        with self.assertRaisesRegex(ValueError, 'outside the terrain domain'):
            cell_containing_point(grid, (.1, 0.))
        with self.assertRaisesRegex(ValueError, 'not assigned to its declared drainage group'):
            connect_divide_to_stream_head(grid, np.array([[-1, -1]]), np.array([[1, 2]]),
                                          (.005, .005), 2, [1], 20.)

    def test_upstream_cells_of_another_group_are_not_stream_head_candidates(self):
        grid = TerrainGrid(np.zeros((1, 3)), (0., .01, 0., .01, 0., -.01), 'EPSG:4326')
        curve, report = connect_divide_to_stream_head(grid, np.array([[1, -1, 1]]), np.array([[1, 2, 3]]),
                                                      (.015, .005), 2, [1], 20.)
        self.assertEqual(report['interface_cells'], [[0, 1], [0, 0]])
        self.assertEqual(tuple(curve.coords[-1]), (.015, .005))

    def test_stream_head_route_cannot_leave_and_reenter_its_group(self):
        grid = TerrainGrid(np.zeros((2, 4)), (0.0, 0.01, 0.0, 0.02, 0.0, -0.01), 'EPSG:4326')
        groups = np.array([[1, 2, 3, 2], [1, 2, 2, 2]])
        flow = np.array([[-1, 2, 3, -1], [-1, 6, 7, 3]])
        line, report = connect_divide_to_stream_head(
            grid, flow, groups, (0.035, 0.015), 2, [1], 100.0
        )
        self.assertEqual(report['interface_cells'], [[1, 1], [1, 0]])
        self.assertNotIn(grid.cell_coordinates(0, 2), line.coords)

    def test_stream_head_connection_is_built_directly_from_flow_and_exact_source_point(self):
        grid = TerrainGrid(np.zeros((3, 3)), (44., .001, 0., 43., 0., -.001), 'EPSG:4326')
        labels = np.array([[1, 2, 2], [1, 2, 2], [1, 2, 2]])
        flow = np.full((3, 3), -1)
        flow.ravel()[[1, 4, 7]] = [4, 7, 8]
        point = (44.00251, 42.99751)
        curve, report = connect_divide_to_stream_head(grid, flow, labels, point, 2, [1], .5)
        self.assertEqual(tuple(curve.coords[-1]), point)
        self.assertEqual(report['flow_cells'], 2)
        self.assertGreater(report['point_snap_m'], 0)
        divide = Divide()
        divide.add_catchment_edges(grid, {group: labels == group for group in (1, 2)}, [(1, 2)])
        join = section_join(Section(divide), Section(curve), point)
        self.assertAlmostEqual(join.point[0], 44.001)

    def test_head_connection_does_not_guess_a_route_when_no_upstream_divide_exists(self):
        grid = TerrainGrid(np.zeros((3, 3)), (44., .001, 0., 43., 0., -.001), 'EPSG:4326')
        labels = np.full((3, 3), 2)
        with self.assertRaisesRegex(ValueError, 'no source-backed divide'):
            connect_divide_to_stream_head(grid, np.full((3, 3), -1), labels, (44.0015, 42.9985), 2, [1], 1.)

    def test_source_point_cell_need_not_be_traversed_by_raster_flow(self):
        grid = TerrainGrid(np.zeros((3, 3)), (44., .001, 0., 43., 0., -.001), 'EPSG:4326')
        labels = np.array([[1, 2, 2], [1, 2, 2], [1, 2, 2]])
        flow = np.full((3, 3), -1)
        flow.ravel()[[1, 4]] = [4, 7]
        point = (44.0025, 42.9975)
        curve, receipt = connect_divide_to_stream_head(grid, flow, labels, point, 2, [1], 1.)
        self.assertEqual(tuple(curve.coords[-1]), point)
        self.assertGreater(receipt['point_snap_m'], 0)
        self.assertEqual(receipt['flow_cells'], 1)


if __name__ == '__main__':
    unittest.main()
