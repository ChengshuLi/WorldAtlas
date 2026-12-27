"""Check section joins, waypoint routes, longitude grids and finished lines."""

import unittest

import numpy as np
from shapely.geometry import LineString

from worldatlas.geodesy.wgs84 import geodesic, geodesic_distance
from worldatlas.source_imports.boundaries.assembly import (
    assemble_boundary_line,
    choose_intersection_join,
    continuous_longitudes,
    route_line_through_waypoints,
)
from worldatlas.source_imports.watersheds.boundary import (
    Divide,
)


class AssemblyTests(unittest.TestCase):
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
