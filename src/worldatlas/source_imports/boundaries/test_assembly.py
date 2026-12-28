"""Check section joins, longitude grids and finished lines."""

import unittest
from fractions import Fraction
from unittest.mock import patch

import numpy as np
from shapely.geometry import LineString
from shapely.strtree import STRtree

from worldatlas.geodesy.longitude import split_at_dateline
from worldatlas.geodesy.wgs84 import geodesic_distance, sample_geodesic
from worldatlas.source_imports.boundaries.assembly import (
    Join,
    ResolvedSection,
    select_intersection,
    trim_and_join,
)
from worldatlas.source_imports.watersheds.boundary import Divide


class AssemblyTests(unittest.TestCase):
    def test_contact_keeps_its_edge_when_rounding_places_it_beside_a_vertex(self):
        # The crossing is just past the bend. Its longitude rounds back to
        # the bend, so the rounded point is closer to the preceding edge.
        for sign in (-1, 1):
            x = sign * 178.59375
            head = (x - sign * .3515625, .3515625)
            bend = (x, 0.)
            end = (x + sign * .5, .25)
            cap = LineString([(x, -1e-14), end])
            for suffix in ([], [(-sign * 179., .25)], [(-sign * 180., .25)]):
                vertices = [head, bend, (end[0], -.25), *suffix]
                for order in (1, -1):
                    bank = LineString(vertices[::order])
                    parts = [ResolvedSection(bank), ResolvedSection(cap)]
                    join = select_intersection(*parts, bend)
                    self.assertEqual(join.point[0], x)
                    self.assertLess(join.point[1], 0)
                    # The same selection can end the route or join two sections.
                    cut = trim_and_join(parts[:1], [Join(head), join])
                    expected = [list(head), list(bend), list(join.point)]
                    self.assertEqual(cut.geometry['coordinates'], expected)
                    for step in (1, -1):
                        a, b = [Join(head), Join(end)][::step]
                        line = trim_and_join(parts[::step], [a, join, b])
                        self.assertEqual(line.geometry['coordinates'], (expected + [list(end)])[::step])
                        self.assertEqual(line.after_edges, [2 if step == 1 else 1])

    def test_divides_meet_in_the_middle_of_opposite_date_line_edges(self):
        first, second = Divide(), Divide()
        first.coordinates = {(0, 0): (180., 0.), (1, 0): (180., 2.)}
        second.coordinates = {(0, 0): (-180., 1.), (1, 0): (-180., 3.)}
        first.edges = second.edges = {((0, 0), (1, 0))}
        for step in (1, -1):
            sections = [ResolvedSection(first), ResolvedSection(second)][::step]
            start, end = [first.join_at_nearest_corner((180., 0.)),
                          second.join_at_nearest_corner((-180., 3.))][::step]
            for y in (1., 2.):
                join = select_intersection(*sections, (180., y))
                line = trim_and_join(sections, [start, join, end], for_drainage=True)
                self.assertEqual(line.geometry['coordinates'], [[-180., 0.], [-180., y], [-180., 3.]][::step])
                self.assertEqual(line.after_edges, [1])

    def test_empty_divide_has_no_contact_in_either_order(self):
        graph = Divide()
        graph.coordinates = {(0, 0): (0., 0.), (1, 0): (0., 1.)}
        graph.edges = {((0, 0), (1, 0))}
        for order in (1, -1):
            with self.assertRaisesRegex(ValueError, 'no source-supported intersection'):
                select_intersection(*[ResolvedSection(Divide()), ResolvedSection(graph)][::order], (0., 0.))

    def test_repeated_source_coordinates_do_not_create_zero_length_output_segments(self):
        source = LineString([(0., 0.), (.01, 0.), (.01, 0.), (.02, .01)])
        geometry = trim_and_join(
            [ResolvedSection(source)], [Join((0., 0.)), Join((.02, .01))],
        ).geometry
        self.assertEqual(geometry['coordinates'], [[0., 0.], [.01, 0.], [.02, .01]])
        self.assertTrue(LineString(geometry['coordinates']).equals(source))

    def test_source_line_can_be_cut_at_an_actual_interior_endpoint(self):
        source = LineString([(0., 0.), (.01, 0.), (.02, 0.)])
        args = ([ResolvedSection(source, source='ridge')], [Join((.005, 0.)), Join((.015, 0.))])
        plain = trim_and_join(*args)
        self.assertEqual(plain.followed_sources, [])
        assembled = trim_and_join(*args, for_drainage=True)
        self.assertEqual(assembled.geometry, plain.geometry)
        self.assertEqual(assembled.geometry['coordinates'], [[.005, 0.], [.01, 0.], [.015, 0.]])
        self.assertEqual([list(line.coords) for line in assembled.followed_sources], [[(.005, 0.), (.01, 0.), (.015, 0.)]])

    def test_crossing_on_either_side_of_a_vertex_keeps_the_short_edge(self):
        path = [(-150, 0), (1, 0), (2, 0)]
        for x, start in (
            (float(np.nextafter(1., 2.)), -150), (float(np.nextafter(1., 0.)), 2),
        ):
            b = LineString([(x, -1), (x, 1)])
            for points in (path, path[::-1]):
                a = LineString(points)
                sections = [ResolvedSection(a), ResolvedSection(b)]
                join = select_intersection(*sections, (1, 0))
                first = Join((start, 0), vertex=points.index((start, 0)))
                result = trim_and_join(
                    sections, [first, join, Join((x, 1))],
                )
                self.assertEqual(
                    result.geometry['coordinates'], [[start, 0], [1, 0], [x, 0], [x, 1]],
                )

    def test_two_close_cuts_on_the_same_edge_keep_their_order(self):
        x = float(np.nextafter(1., 0.))
        y = float(np.nextafter(x, 0.))
        for start, end in (((-150, 0), (1, 0)), ((1, 0), (-150, 0))):
            result = trim_and_join(
                [ResolvedSection(LineString([start, end]))], [Join((x, 0)), Join((y, 0))],
            )
            self.assertEqual(result.geometry['coordinates'], [[x, 0], [y, 0]])

    def test_closed_source_arc_is_selected_by_position_and_keeps_endpoint_order(self):
        ring = LineString([(0, 0), (2, 0), (2, 2), (0, 2), (0, 0)])
        start, end = (1., 0.), (1., 2.)
        for first, last, through, expected in (
            (start, end, (2., 1.), [start, (2., 0.), (2., 2.), end]),
            (start, end, (3., -1.), [start, (2., 0.), (2., 2.), end]),
            (end, start, (0., 1.), [end, (0., 2.), (0., 0.), start]),
            ((0., 0.), end, (0., 1.), [(0., 0.), (0., 2.), end]),
        ):
            with self.subTest(first=first, last=last, through=through):
                geometry = trim_and_join(
                    [ResolvedSection(ring, arc_through=through)], [Join(first), Join(last)],
                ).geometry
                self.assertEqual(geometry['coordinates'], [list(point) for point in expected])
        for line, last, through in (
            (LineString([(0., 0.), (2., 2.)]), end, (0., 1.)),
            (ring, start, (0., 1.)),
            (ring, end, start),
            (ring, end, (1., 1.)),  # Equally close to both arcs.
        ):
            with self.subTest(last=last, through=through), self.assertRaisesRegex(ValueError, 'arc_through'):
                trim_and_join(
                    [ResolvedSection(line, arc_through=through)], [Join(start), Join(last)],
                )

    def test_half_turns_keep_the_source_direction_on_both_grids(self):
        just_over = float(np.nextafter(90., np.inf))
        for a, b, crosses in (
            (90., -90., False),
            (90., 270., True),
            (90., -just_over, True),
            (89.99999999999999, -90.00000000000003, True),
            (just_over, -90., True),
            (0., 180., False),
            (0., -180., False),
        ):
            for start, end in (((a, 0.), (b, 2.)), ((b, 2.), (a, 0.))):
                with self.subTest(start=start, end=end):
                    sections = [ResolvedSection(LineString([start, end]))]
                    result = trim_and_join(
                        sections, [Join(start), Join(end)],
                    ).geometry
                    self.assertEqual(result['type'], 'LineString')
                    points = result['coordinates']
                    self.assertEqual(len(points), 3 if b == 270 else 2)
                    self.assertEqual(len(split_at_dateline(points)), 2 if crosses else 1)
                    self.assertEqual(split_at_dateline(points), split_at_dateline([start, end]))

    def test_retained_vertices_are_independent_of_the_discarded_side(self):
        # Check both sides of the seam and the nearest representable
        # longitudes to a half-turn. The prefix selects the working grid.
        for x in (-180., np.nextafter(-180., 0.), np.nextafter(0., -1.), 0.):
            retained = [(-180., 1.), (-180., 2.), (float(x), 3.)]
            for prefix in ([], [(179., 0.)], [(-179., 0.)]):
                points = prefix + retained
                section = ResolvedSection(LineString(points))
                first = Join(retained[0], vertex=len(prefix))
                last = Join(retained[-1], vertex=len(points) - 1)
                for a, b, step in [(first, last, 1), (last, first, -1)]:
                    result = trim_and_join([section], [a, b])
                    self.assertEqual(result.geometry['coordinates'], list(map(list, retained[::step])))

    def test_overlapping_boxes_stream_one_query_edge_at_a_time(self):
        # Parallel diagonals have overlapping boxes but the two paths
        # only touch at their common endpoint.
        i = np.arange(159)
        side = (i % 4 == 1) | (i % 4 == 2)
        xy = np.column_stack((np.where(side, -160., 50.) + i / 256,
                              np.where(side, 60., -60.) - i / 256))
        left, right = ResolvedSection(LineString(xy[:80])), ResolvedSection(LineString(xy[79:]))
        self.assertEqual([left.origin, right.origin], [0, 0])
        query = STRtree.query

        def one_edge(tree, edge):
            self.assertIsInstance(edge, LineString)
            return query(tree, edge)

        with patch.object(STRtree, 'query', one_edge):
            join = select_intersection(left, right, xy[79])
        self.assertEqual(join.point, tuple(xy[79]))
        self.assertEqual([p.vertex for _, p in join.positions], [79, 0])

    def test_sloping_edge_uses_exact_contacts_before_any_display_split(self):
        crossing = [(178., 0.), (-179., 1.)]
        for sign in (-1, 1):
            for order in (crossing, crossing[::-1]):
                a = LineString([(sign * x, y) for x, y in order])
                point = (sign * 179.5, .5)
                b = LineString([point, (point[0], 2.)])
                for left, right in ((a, b), (b, a)):
                    self.assertEqual(select_intersection(ResolvedSection(left), ResolvedSection(right), point).point, point)
                gap = LineString([(point[0], np.nextafter(.5, 1.)), (point[0], 2.)])
                with self.assertRaisesRegex(ValueError, 'no source-supported'):
                    select_intersection(ResolvedSection(a), ResolvedSection(gap), point)

    def test_independent_grids_preserve_exact_intersections_in_both_directions(self):
        # At latitude 0 the two sources are a units apart. At latitude 1
        # they are b units apart in the opposite order. They meet at a/(a+b).
        rng = np.random.default_rng(55)
        for _ in range(32):
            x, y = sorted(map(int, rng.choice(128, size=2, replace=False)))
            v, u = sorted(map(int, rng.choice(128, size=2, replace=False)))
            a, b = y - x, u - v
            latitude = Fraction(a, a + b)
            longitude = 176 + (x + (u - x) * latitude) / 16
            contact = (longitude, latitude)
            first = [(176 + x / 16, 0), (176 + u / 16, 1)]
            second = [(176 + y / 16, 0), (176 + v / 16, 1)]
            signed = [(lon if lon <= 180 else lon - 360, lat) for lon, lat in second]
            route = [first[0], contact, second[1]]
            west = all(lon >= 180 for lon, _ in route)
            expected = [[float(lon - 360 if west or lon > 180 else lon), float(lat)]
                        for lon, lat in route]
            for step in (1, -1):
                sections = [ResolvedSection(LineString(first)), ResolvedSection(LineString(signed))][::step]
                join = select_intersection(*sections, (180, 0))
                cuts = [Join(first[0]), join, Join(signed[-1])]
                result = trim_and_join(sections, cuts[::step])
                self.assertEqual(result.after_edges, [1])
                self.assertEqual(result.geometry['coordinates'], expected[::step])

    def test_sloping_edges_with_overlapping_bounds_can_miss(self):
        a = LineString([(178., 0.), (-179., 1.)])
        for b in (
            [(178., .25), (-179., 1.25)],
            [(178., .25), (-179., 1.5)],
            [(178., -.25), (179., .25)],
        ):
            with self.assertRaisesRegex(ValueError, 'no source-supported'):
                select_intersection(ResolvedSection(a), ResolvedSection(LineString(b)), (180., .5))

    def test_fixed_terrain_and_published_line_share_the_same_meridian(self):
        for side in (-180., 180.):
            corner = (side, 1.)
            interior = (side * .99, 1.)
            divide = Divide()
            divide.coordinates = {(0, 0): interior, (0, 1): corner}
            divide.edges = {((0, 0), (0, 1))}
            for source in (side, -side):
                bank = LineString([(source, 1.), (source, 2.)])
                # A named endpoint intersection uses the same alignment as a join.
                contact = select_intersection(ResolvedSection(bank), ResolvedSection(divide), (-side, 1.))
                self.assertEqual(contact.point, corner)
                self.assertEqual(contact.edges[divide], ((0, 0), (0, 1)))
                for step in (1, -1):
                    with self.subTest(side=side, source=source, step=step):
                        sections = [ResolvedSection(divide), ResolvedSection(bank)][::step]
                        join = select_intersection(*sections, corner)
                        cuts = [divide.join_at_nearest_corner(interior), join,
                                Join((source, 2.), vertex=1)]
                        result = trim_and_join(sections, cuts[::step])
                        self.assertEqual(result.after_edges, [1])
                        self.assertEqual(result.geometry['coordinates'],
                                         [list(interior), list(corner), [side, 2.]][::step])
            # A one-step gap in latitude must remain a gap.
            gap = LineString([(-side, np.nextafter(1., 2.)), (-side, 2.)])
            with self.assertRaisesRegex(ValueError, 'no source-supported'):
                select_intersection(ResolvedSection(divide), ResolvedSection(gap), corner)

    def test_native_divide_uses_only_the_retained_side_of_a_crossing(self):
        for sign in (-1, 1):
            start, bottom = (179 * sign, 1), (179 * sign, -1)
            crossing, end = (179 * sign, 0), (178 * sign, 0)
            divide = Divide()
            edge = ((0, 0), (1, 0))
            divide.coordinates = dict(zip(edge, [start, bottom], strict=True))
            divide.edges = {edge}
            for extra in (False, True):
                if extra:
                    divide.coordinates.update({(3, 0): (-180 * sign, 4), (3, 1): (-179 * sign, 4)})
                    divide.edges.add(((3, 0), (3, 1)))
                for tail in ([], [(-179 * sign, 0)]):
                    bank = LineString([end, (180 * sign, 0), *tail])
                    for step in (1, -1):
                        with self.subTest(sign=sign, extra=extra, tail=tail, step=step):
                            sections = [ResolvedSection(divide), ResolvedSection(bank, source='bank')][::step]
                            join = select_intersection(*sections, crossing)
                            self.assertEqual(join.edges, {divide: edge})
                            first = divide.join_at_nearest_corner(start)
                            cuts = [first, join, Join(end, vertex=0)]
                            result = trim_and_join(
                                sections, cuts[::step], for_drainage=True,
                            )
                            self.assertEqual(result.geometry['coordinates'],
                                             list(map(list, [start, crossing, end][::step])))
                            self.assertEqual(result.after_edges, [1])
                            self.assertEqual(list(result.followed_sources[0].coords),
                                             [crossing, end][::step])
                            if tail:
                                cuts = [first, join, Join(tail[0], vertex=2)]
                                with self.assertRaisesRegex(ValueError, 'terrain drainage'):
                                    trim_and_join(sections, cuts[::step], for_drainage=True)

    def test_only_retained_edges_must_share_one_grid(self):
        # Neither line fits the other's grid. Their common stretch is signed.
        a = [(179, 0), (-179, 1), (-30, 2)]
        b = [(-30, 2), (-10, 3), (10, 4)]
        for step in (1, -1):
            sections = [ResolvedSection(LineString(a)), ResolvedSection(LineString(b))][::step]
            join = select_intersection(*sections, (-30, 2))
            cuts = [Join(a[1]), join, Join(b[1])]
            result = trim_and_join(sections, cuts[::step])
            self.assertEqual(result.geometry['coordinates'], [[-179, 1], [-30, 2], [-10, 3]][::step])
            self.assertEqual(result.after_edges, [1])
            cuts = [Join(a[0]), join, Join(b[-1])]
            with self.assertRaisesRegex(ValueError, 'Greenwich'):
                trim_and_join(sections, cuts[::step])

    def test_section_boundaries_preserve_the_direction_of_a_half_turn(self):
        for sign in (1, -1):
            for step in (1, -1):
                first = [(sign * 179, 0), (sign * 180, 1)]
                last = [(-sign * 180, 1), (0, 2)]
                sections = [ResolvedSection(LineString(first)), ResolvedSection(LineString(last))][::step]
                join = select_intersection(*sections, (180, 1))
                cuts = [Join(first[0]), join, Join(last[1])]
                result = trim_and_join(sections, cuts[::step])
                self.assertEqual(result.geometry['coordinates'],
                                 [[sign * 179, 0], [-sign * 180, 1], [0, 2]][::step])
                self.assertEqual(result.after_edges, [1])

    def test_opposite_seam_signs_meet_only_at_the_same_latitude(self):
        left = LineString([(179, 0), (180, 1)])
        right = LineString([(-180, 1), (-179, 2)])
        a, b = ResolvedSection(left), ResolvedSection(right)
        join = select_intersection(a, b, (-180, 1))
        result = trim_and_join(
            [a, b], [Join((179, 0)), join, Join((-179, 2))],
        ).geometry
        self.assertEqual(result['coordinates'], [
            [179, 0], [180, 1], [-179, 2],
        ])
        offset = LineString([(-180, 1.001), (-179, 2)])
        with self.assertRaisesRegex(ValueError, 'no source-supported intersection'):
            select_intersection(ResolvedSection(left), ResolvedSection(offset), (180, 1))

    def test_greenwich_join_uses_the_same_meridian_for_both_sources(self):
        west = LineString([(359, 0), (360, 1)])
        east = LineString([(0, 1), (1, 2)])
        a, b = ResolvedSection(west), ResolvedSection(east)
        join = select_intersection(a, b, (0, 1))
        result = trim_and_join(
            [a, b], [Join((-1, 0)), join, Join((1, 2))],
        ).geometry
        self.assertEqual(result, {'type': 'LineString', 'coordinates': [[-1, 0], [0, 1], [1, 2]]})
        offset = LineString([(0, 1.001), (1, 2)])
        with self.assertRaisesRegex(ValueError, 'no source-supported intersection'):
            select_intersection(ResolvedSection(west), ResolvedSection(offset), (0, 1))

    def test_cross_date_line_then_follow_greenwich_in_either_direction(self):
        for sign in (1, -1):
            # The line reaches Greenwich from the west or the east.
            points = [(179 * sign, 0), (-179 * sign, 2), (-90 * sign, 3), (0, 4), (0, 5)]
            expected = list(map(list, points))
            for coords in (points, [(x % 360, y) for x, y in points]):
                sections = [ResolvedSection(LineString(coords))]
                for first, last, parts in [(points[0], points[-1], expected),
                                           (points[-1], points[0], expected[::-1])]:
                    result = trim_and_join(
                        sections, [Join(first), Join(last)],
                    ).geometry
                    self.assertEqual(result, {'type': 'LineString', 'coordinates': parts})

    def test_greenwich_contact_and_crossing_have_the_same_rule_on_both_sides(self):
        tiny = 1e-15
        self.assertEqual(360 - tiny, 360.)
        for sign in (-1, 1):
            path = [(179 * sign, 0), (-179 * sign, 1), (-60 * sign, 2)]
            for x in (0., -sign * tiny, sign * tiny):
                points = [*path, (x, 3)]
                for order in (points, points[::-1]):
                    if x == sign * tiny:
                        with self.assertRaisesRegex(ValueError, 'Greenwich'):
                            ResolvedSection(LineString(order))
                    else:
                        sections = [ResolvedSection(LineString(order))]
                        line = trim_and_join(
                            sections, [Join(order[0]), Join(order[-1])],
                        )
                        self.assertEqual(line.geometry['coordinates'], list(map(list, order)))

    def test_ring_selection_is_independent_of_meridian_and_source_direction(self):
        for sign in (-1, 1):
            near, far, mid = 179 * sign, 177 * sign, 178 * sign
            points = [(far, 0), (near, 0), (near, 2), (far, 2), (far, 0)]
            for hint in (-180, -179.9, 179.9, 180):
                for path in (points, points[::-1]):
                    with self.subTest(side=sign, hint=hint, path=path):
                        result = trim_and_join(
                            [ResolvedSection(LineString(path), arc_through=(hint, 1))], [Join((mid, 0)), Join((mid, 2))],
                        ).geometry
                        self.assertEqual(result['coordinates'], [
                            [mid, 0], [near, 0], [near, 2], [mid, 2],
                        ])

    def test_ring_touches_date_line_and_both_cuts_use_the_opposite_sign(self):
        for side in (-1, 1):
            seam, inland = 180 * side, 179 * side
            ring = [(seam, 0), (inland, 0), (inland, 2), (seam, 2), (seam, 0)]
            section = ResolvedSection(LineString(ring), arc_through=(inland, 1))
            line = trim_and_join(
                [section], [Join((-seam, 0)), Join((-seam, 2))],
            )
            self.assertEqual(line.geometry['coordinates'], list(map(list, ring[:-1])))

    def test_sloping_ring_ties_are_independent_of_grid_and_traversal(self):
        # Reflection about 180 degrees makes the distances identical. Switching
        # the hint by one representable step must then select the nearer side.
        rng = np.random.default_rng(55)
        for _ in range(12):
            # The binary fraction survives conversion to either longitude grid.
            x = float(rng.integers(91 * 1024, 179 * 1024)) / 1024
            bottom, y, top = sorted(map(float, rng.uniform(-70, 70, 3)))
            hint_y = float(rng.uniform(bottom, top))
            first, last = (180., bottom), (180., top)
            for west in (-x, 360 - x):
                path = [first, (x, y), last, (west, y), first]
                for ring in (path, path[::-1]):
                    for sign in (-1, 1):
                        start, end = (first, last) if sign == 1 else (last, first)
                        seam = sign * 180.
                        section = ResolvedSection(LineString(ring), arc_through=(seam, hint_y))
                        args = ([section], [Join(start), Join(end)])
                        with self.assertRaisesRegex(ValueError, 'unique arc'):
                            trim_and_join(*args)
                        section.arc_through = (float(np.nextafter(seam, 0.)), hint_y)
                        line = trim_and_join(*args)
                        self.assertEqual(line.geometry['coordinates'],
                                         [[seam, start[1]], [sign * x, y], [seam, end[1]]])

    def test_shifted_validation_preserves_a_near_miss_and_rejects_a_crossing(self):
        for sign in (-1, 1):
            for direction, simple in [(0., True), (-180., False)]:
                end = float(np.nextafter(-115.2, direction))
                points = [(179, -3), (-179, -2), (-120, 0), (-110.4, 2),
                          (-107.4, 2), (end, 1)]
                path = [(sign * x, y) for x, y in points]
                for coords in (path, path[::-1]):
                    sections = [ResolvedSection(LineString(coords))]
                    args = (sections, [Join(coords[0]), Join(coords[-1])])
                    if simple:
                        result = trim_and_join(*args)
                        self.assertEqual(result.geometry['coordinates'], list(map(list, coords)))
                    else:
                        with self.assertRaisesRegex(ValueError, 'simple'):
                            trim_and_join(*args)

    def test_ring_hint_on_the_western_side_selects_the_intended_arc(self):
        west = -110.877
        ring = LineString([(179, 0), (west, 0), (west, 1), (179, 1), (179, 0)])
        sections = [ResolvedSection(ring, arc_through=(west, .5))]
        result = trim_and_join(
            sections, [Join((179, 0)), Join((179, 1))],
        ).geometry
        self.assertEqual(result['coordinates'], [
            [179, 0], [west, 0], [west, 1], [179, 1],
        ])

    def test_crossing_cannot_invent_a_greenwich_intersection(self):
        line = LineString([(179, 0), (-179, 1)])
        with self.assertRaisesRegex(ValueError, 'no source-supported'):
            select_intersection(ResolvedSection(line), ResolvedSection(LineString([(-1, 1), (1, 1)])), (0, 1))
        with self.assertRaisesRegex(ValueError, 'no source-supported intersection'):
            select_intersection(ResolvedSection(line), ResolvedSection(Divide()), (180, 0))

    def test_invalid_latitude_and_uncut_longitude_discontinuity_are_rejected(self):
        for points in [[(0., 91.), (1., 89.)], [(179., 0.), (-179., 1.)]]:
            with self.subTest(points=points), self.assertRaisesRegex(ValueError, 'WGS84 line'):
                trim_and_join(
                    [ResolvedSection(LineString(points))], [Join(points[0]), Join(points[-1])], for_drainage=True,
                )

    def test_explicit_geodesic_connector_has_no_old_length_requirement(self):
        for endpoint in [(44.0001, 43.), (44.1, 43.)]:
            points = sample_geodesic((44., 43.), endpoint, 20.)
            self.assertEqual(points[0], (44., 43.))
            self.assertEqual(points[-1], endpoint)
            self.assertTrue(all(geodesic_distance(a, b) <= 20.000001 for a, b in zip(points, points[1:])))

    def test_missing_source_intersection_is_reported(self):
        first = ResolvedSection(LineString([(0, 0), (1, 0)]))
        second = ResolvedSection(LineString([(0, 1), (1, 1)]))
        with self.assertRaisesRegex(ValueError, 'no source-supported intersection'):
            select_intersection(first, second, (.5, .5))

    def test_multiple_intersections_include_the_ends_of_shared_stretches(self):
        first = ResolvedSection(LineString([(0, 0), (4, 0)]))
        second = ResolvedSection(LineString([(0, 1), (1, -1), (2, 0), (3, 0), (4, 1)]))
        self.assertEqual(select_intersection(first, second, (.5, 0.)).point, (.5, 0.))
        self.assertEqual(select_intersection(first, second, (3., 0.)).point, (3., 0.))

    def test_join_hint_can_select_an_interior_vertex_from_either_source(self):
        a = ResolvedSection(LineString([(0, 0), (2, 0), (4, 0)]))
        b = ResolvedSection(LineString([(1, 0), (3, 0), (5, 0)]))
        for x in (1, 2, 3, 4):
            self.assertEqual(select_intersection(a, b, (x + .1, 0)).point, (x, 0))

    def test_distinct_source_indices_cannot_form_a_zero_length_section(self):
        path = LineString([(0,0),(0,0),(1,0)])
        with self.assertRaisesRegex(ValueError, 'coincident'):
            trim_and_join(
                [ResolvedSection(path)], [Join((0,0),vertex=0), Join((0,0),vertex=1)])

    def test_assembly_rejects_coincident_joins(self):
        line = LineString([(0., 0.), (.01, 0.)])
        same = Join((.005, 0.))
        with self.assertRaisesRegex(ValueError, 'coincident or invalid joins'):
            trim_and_join([ResolvedSection(line)], [same, same])
