"""Test how cell edges and mapped lines become one connected boundary."""

import unittest

import numpy as np
from shapely.geometry import LineString

from worldatlas.geodesy.wgs84 import geodesic, geodesic_distance
from worldatlas.source_imports.watersheds.boundary import (
    Divide,
    Join,
    assemble_boundary_line,
    cell_containing_point,
    choose_intersection_join,
    connect_divide_to_stream_head,
    continuous_longitudes,
    route_line_through_waypoints,
)
from worldatlas.source_imports.watersheds.terrain import TerrainGrid


class BoundaryTests(unittest.TestCase):
    """Check that joins and routes preserve the selected source geometry."""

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

    def test_waypoint_connections_keep_endpoints_and_declared_points(self):
        line = LineString([(i * .001, 0.) for i in range(10)])
        points = [(.002, .0002), (.006, -.0002)]
        result, receipts = route_line_through_waypoints(line, points, 20.)
        coordinates = list(result.coords)
        self.assertEqual(coordinates[0], line.coords[0])
        self.assertEqual(coordinates[-1], line.coords[-1])
        self.assertLess(coordinates.index(points[0]), coordinates.index(points[1]))
        self.assertIn((.004, 0.), coordinates)
        self.assertEqual(len(receipts), 2)
        self.assertTrue(result.is_simple)

    def test_a_waypoint_already_at_a_divide_vertex_keeps_the_line_unchanged(self):
        line = LineString([(0., 0.), (.001, 0.), (.002, 0.)])
        result, receipts = route_line_through_waypoints(line, [(.001, 0.)], 20.)
        self.assertEqual(list(result.coords), list(line.coords))
        self.assertEqual(receipts[0]['length_m'], 0.)

    def test_overlapping_waypoint_connections_keep_both_points_in_order(self):
        line = LineString([(i * .001, 0.) for i in range(6)])
        points = [(.0022, .0001), (.0028, .0002)]
        result, receipts = route_line_through_waypoints(line, points, 20.)
        coordinates = list(result.coords)
        self.assertLess(coordinates.index(points[0]), coordinates.index(points[1]))
        self.assertEqual(len(receipts), 1)
        self.assertTrue(result.is_simple)

    def test_attachments_expand_to_enclose_crossings_of_the_source_route(self):
        line = LineString([(0., 0.), (.004, 0.), (.004, .004), (0., .004),
                           (0., .002), (.003, .002), (.003, .001), (.001, .001)])
        point = (.002, -.0001)
        result, receipts = route_line_through_waypoints(line, [point], 20.)
        self.assertTrue(result.is_simple)
        self.assertIn(point, result.coords)
        self.assertEqual(receipts[0]['start'], [0., 0.])
        self.assertEqual(result.coords[-1], line.coords[-1])

    def test_out_of_order_or_invalid_waypoints_are_reported(self):
        line = LineString([(i * .001, 0.) for i in range(6)])
        with self.assertRaisesRegex(ValueError, 'ordered divide'):
            route_line_through_waypoints(line, [(.004, .0001), (.001, .0001)], 20.)
        with self.assertRaisesRegex(ValueError, 'finite WGS84'):
            route_line_through_waypoints(line, [(0., 91.)], 20.)
        with self.assertRaisesRegex(ValueError, 'positive geodesic'):
            route_line_through_waypoints(line, [(.002, .0001)], 0.)

    def test_waypoint_cannot_double_back_beyond_a_fixed_boundary_endpoint(self):
        line = LineString([(0., 0.), (.001, 0.), (.002, 0.)])
        with self.assertRaisesRegex(ValueError, 'simple ordered line'):
            route_line_through_waypoints(line, [(.004, 0.)], 20.)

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
        first = choose_intersection_join(graph, LineString([(0., -.01), (0., .01)]), (0., 0.))
        last = choose_intersection_join(graph, LineString([(.02, -.01), (.02, .02)]), (.02, 0.))
        route = graph.shortest_divide_path(first, last)
        self.assertEqual(list(route.coords), [(0., 0.), (.01, 0.), (.02, 0.)])

    def test_divide_intersection_keeps_the_edges_on_both_graphs(self):
        horizontal = self.graph()
        vertical = Divide()
        west_edge, east_edge = ((0, 0), (1, 0)), ((0, 1), (1, 1))
        vertical.coordinates = {(0, 0): (.005, -.01), (1, 0): (.005, .02),
                                (0, 1): (.015, -.01), (1, 1): (.015, .02)}
        vertical.edges = {west_edge, east_edge}
        join = choose_intersection_join(horizontal, vertical, (.015, 0.))
        self.assertEqual(join.point, (.015, 0.))
        self.assertEqual(join.edges, {horizontal: ((0, 1), (0, 2)), vertical: east_edge})

    def test_two_fractional_joins_on_the_same_reversed_edge(self):
        graph = Divide()
        graph.coordinates = {(0, 0): (.01, 0.), (0, 1): (0., 0.)}
        graph.edges = {((0, 0), (0, 1))}
        first = choose_intersection_join(graph, LineString([(.007, -.01), (.007, .01)]), (.007, 0.))
        last = choose_intersection_join(graph, LineString([(.002, -.01), (.002, .01)]), (.002, 0.))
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
        outside_wgs84 = TerrainGrid(grid.elevation, (0., .01, 0., 92., 0., -.01), grid.crs)
        with self.assertRaisesRegex(ValueError, 'invalid divide coordinates'):
            Divide().add_catchment_edges(outside_wgs84, labels, [(3, 7)])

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
        joins = [choose_intersection_join(before, graph, (0., 0.)), choose_intersection_join(graph, after, (.02, 0.))]
        geometry, _ = assemble_boundary_line([before, graph, after], joins, (-.01, -.01), (.03, .01))
        self.assertEqual(geometry['coordinates'][0], [-.01, -.01])
        self.assertEqual(geometry['coordinates'][-1], [.03, .01])
        self.assertEqual(geometry['coordinates'].count([0., 0.]), 1)
        self.assertTrue(LineString(geometry['coordinates']).is_simple)

    def test_repeated_source_coordinates_do_not_create_zero_length_output_segments(self):
        source = LineString([(0., 0.), (.01, 0.), (.01, 0.), (.02, .01)])
        geometry, _ = assemble_boundary_line([source], [], (0., 0.), (.02, .01))
        self.assertEqual(geometry['coordinates'], [[0., 0.], [.01, 0.], [.02, .01]])
        self.assertTrue(LineString(geometry['coordinates']).equals(source))

    def test_source_line_can_be_cut_at_an_actual_interior_endpoint(self):
        source = LineString([(0., 0.), (.01, 0.), (.02, 0.)])
        geometry, followed = assemble_boundary_line(
            [source], [], (.005, 0.), (.015, 0.), source_sections={0})
        self.assertEqual(geometry['coordinates'], [[.005, 0.], [.01, 0.], [.015, 0.]])
        self.assertEqual([list(line.coords) for line in followed], [[(.005, 0.), (.01, 0.), (.015, 0.)]])

    def test_closed_source_arc_is_selected_by_position_and_keeps_endpoint_order(self):
        ring = LineString([(0, 0), (2, 0), (2, 2), (0, 2), (0, 0)])
        start, end = (1., 0.), (1., 2.)
        for first, last, through, expected in (
            (start, end, (2., 1.), [start, (2., 0.), (2., 2.), end]),
            (end, start, (0., 1.), [end, (0., 2.), (0., 0.), start]),
            ((0., 0.), end, (0., 1.), [(0., 0.), (0., 2.), end]),
        ):
            with self.subTest(first=first, last=last, through=through):
                geometry, _ = assemble_boundary_line([ring], [], first, last, arc_points={0: through})
                self.assertEqual(geometry['coordinates'], [list(point) for point in expected])
        for line, last, through in (
            (LineString([(0., 0.), (2., 2.)]), end, (0., 1.)),
            (ring, start, (0., 1.)),
            (ring, end, start),
        ):
            with self.subTest(last=last, through=through), self.assertRaisesRegex(ValueError, 'arc_through'):
                assemble_boundary_line([line], [], start, last, arc_points={0: through})

    def test_half_turns_keep_the_source_direction_on_both_grids(self):
        just_over = float(np.nextafter(90., np.inf))
        for a, b, crosses in (
            (90., -90., False),
            (90., 270., True),
            (90., -just_over, True),
            (just_over, -90., True),
            (0., 180., False),
            (0., -180., False),
        ):
            for start, end in (((a, 0.), (b, 2.)), ((b, 2.), (a, 0.))):
                with self.subTest(start=start, end=end):
                    lines, origin = continuous_longitudes([LineString([start, end])])
                    result, _ = assemble_boundary_line(
                        lines, [], start, end, longitude_origin=origin,
                    )
                    if crosses:
                        self.assertEqual(result['type'], 'MultiLineString')
                        left, right = result['coordinates']
                        self.assertEqual(abs(left[-1][0]), 180)
                        self.assertEqual(right[0], [-left[-1][0], left[-1][1]])
                    else:
                        self.assertEqual(result['coordinates'], [list(start), list(end)])

    def test_opposite_seam_signs_meet_only_at_the_same_latitude(self):
        left = LineString([(179, 0), (180, 1)])
        right = LineString([(-180, 1), (-179, 2)])
        (a, b), origin = continuous_longitudes([left, right])
        join = choose_intersection_join(a, b, (-180, 1))
        result, _ = assemble_boundary_line(
            [a, b], [join], (179, 0), (-179, 2), longitude_origin=origin,
        )
        self.assertEqual(result['coordinates'], [
            [[179, 0], [180, 1]], [[-180, 1], [-179, 2]],
        ])
        offset = LineString([(-180, 1.001), (-179, 2)])
        (a, b), _ = continuous_longitudes([left, offset])
        with self.assertRaisesRegex(ValueError, 'no source-supported intersection'):
            choose_intersection_join(a, b, (180, 1))

    def test_greenwich_join_uses_the_same_meridian_for_both_sources(self):
        west = LineString([(359, 0), (360, 1)])
        east = LineString([(0, 1), (1, 2)])
        (a, b), origin = continuous_longitudes([west, east])
        join = choose_intersection_join(a, b, (0, 1))
        result, _ = assemble_boundary_line(
            [a, b], [join], (-1, 0), (1, 2), longitude_origin=origin,
        )
        self.assertEqual(result, {'type': 'LineString', 'coordinates': [[-1, 0], [0, 1], [1, 2]]})
        offset = LineString([(0, 1.001), (1, 2)])
        (a, b), _ = continuous_longitudes([west, offset])
        with self.assertRaisesRegex(ValueError, 'no source-supported intersection'):
            choose_intersection_join(a, b, (0, 1))

    def test_cross_date_line_then_follow_greenwich_in_either_direction(self):
        for sign in (1, -1):
            # The line reaches Greenwich from the west or the east.
            points = [(179 * sign, 0), (-179 * sign, 2), (-90 * sign, 3), (0, 4), (0, 5)]
            expected = [
                [[179 * sign, 0], [180 * sign, 1]],
                [[-180 * sign, 1], [-179 * sign, 2], [-90 * sign, 3], [0, 4], [0, 5]],
            ]
            for coords in (points, [(x % 360, y) for x, y in points]):
                lines, origin = continuous_longitudes([LineString(coords)])
                for first, last, parts in [(points[0], points[-1], expected),
                                           (points[-1], points[0], [p[::-1] for p in expected[::-1]])]:
                    result, _ = assemble_boundary_line(lines, [], first, last, longitude_origin=origin)
                    self.assertEqual(result, {'type': 'MultiLineString', 'coordinates': parts})

    def test_ring_hint_uses_the_nearby_copy_of_the_meridian(self):
        ring = LineString([(178, 0), (179, 0), (179, 1), (178, 1), (178, 0)])
        for hint in (-180, 180):
            result, _ = assemble_boundary_line(
                [ring], [], (178.5, 0), (178.5, 1), arc_points={0: (hint, .5)},
            )
            self.assertEqual(result['coordinates'], [[178.5, 0], [179, 0], [179, 1], [178.5, 1]])

    def test_ring_hint_on_the_western_side_selects_the_intended_arc(self):
        ring = LineString([(179, 0), (-179, 0), (-179, 1), (179, 1), (179, 0)])
        lines, origin = continuous_longitudes([ring])
        result, _ = assemble_boundary_line(
            lines, [], (179, 0), (179, 1), arc_points={0: (-179, .5)},
            longitude_origin=origin,
        )
        self.assertEqual(result['coordinates'], [
            [[179, 0], [180, 0]], [[-180, 0], [-179, 0], [-179, 1], [-180, 1]],
            [[180, 1], [179, 1]],
        ])

    def test_shift_cannot_invent_an_intersection_or_move_a_native_grid(self):
        line = LineString([(179, 0), (-179, 1)])
        with self.assertRaisesRegex(ValueError, 'Greenwich'):
            continuous_longitudes([line, LineString([(-1, 1), (1, 1)])])
        with self.assertRaisesRegex(ValueError, 'native terrain'):
            continuous_longitudes([line, Divide()])

    def test_invalid_latitude_and_uncut_longitude_discontinuity_are_rejected(self):
        for points in [[(0., 91.), (1., 89.)], [(179., 0.), (-179., 1.)]]:
            with self.subTest(points=points), self.assertRaisesRegex(ValueError, 'WGS84 line'):
                assemble_boundary_line([LineString(points)], [], points[0], points[-1])

    def test_explicit_geodesic_connector_has_no_old_length_requirement(self):
        for endpoint in [(44.0001, 43.), (44.1, 43.)]:
            points = geodesic((44., 43.), endpoint, 20.)
            self.assertEqual(points[0], (44., 43.))
            self.assertEqual(points[-1], endpoint)
            self.assertTrue(all(geodesic_distance(a, b) <= 20.000001 for a, b in zip(points, points[1:])))

    def test_missing_source_intersection_is_reported(self):
        with self.assertRaisesRegex(ValueError, 'no source-supported intersection'):
            choose_intersection_join(LineString([(0, 0), (1, 0)]), LineString([(0, 1), (1, 1)]), (.5, .5))

    def test_multiple_intersections_include_the_ends_of_shared_stretches(self):
        first = LineString([(0, 0), (4, 0)])
        second = LineString([(0, 1), (1, -1), (2, 0), (3, 0), (4, 1)])
        self.assertEqual(choose_intersection_join(first, second, (.5, 0.)).point, (.5, 0.))
        self.assertEqual(choose_intersection_join(first, second, (3., 0.)).point, (3., 0.))

    def test_assembly_rejects_missing_and_coincident_joins(self):
        line = LineString([(0., 0.), (.01, 0.)])
        with self.assertRaisesRegex(ValueError, 'one join is required'):
            assemble_boundary_line([line, line], [], (0., 0.), (.01, 0.))
        with self.assertRaisesRegex(ValueError, 'coincident or invalid joins'):
            assemble_boundary_line([line], [], (.005, 0.), (.005, 0.))

    def test_assembly_routes_through_waypoints_without_a_receipt_mapping(self):
        line = LineString([(0., 0.), (.02, 0.)])
        point = [.01, .001]
        geometry, _ = assemble_boundary_line([line], [], (0., 0.), (.02, 0.),
                                             waypoints={0: {'points': [point], 'max_step_m': 40.}})
        self.assertIn(point, geometry['coordinates'])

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
        join = choose_intersection_join(divide, curve, point)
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
