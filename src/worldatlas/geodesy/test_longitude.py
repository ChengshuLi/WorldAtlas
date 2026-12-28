"""Check longitude conversion, polygon alignment and date-line crossings."""

import math
import unittest
from fractions import Fraction

from shapely.geometry import Polygon, box

from worldatlas.geodesy.longitude import (
    align_polygon_to_signed_grid,
    hint_longitudes_for_crop,
    line_envelope,
    overlapping_grid_shifts,
    split_at_dateline,
    wrap_longitude,
)


class LongitudeTests(unittest.TestCase):
    def test_envelope_follows_the_path_in_both_directions(self):
        west = math.nextafter(180, 0)
        for points, expected in (
            (
                [(west, 0), (-179, 2), (179, 1)],
                box(179, 0, 180, 2).union(box(-180, 0, -179, 2)),
            ),
            ([(west, 0), (-179, 2)], box(west, 0, 180, 2).union(box(-180, 0, -179, 2))),
            ([(180, 0), (-179, 1)], box(-180, 0, -179, 1)),
            ([(-180, 0), (179, 1)], box(179, 0, 180, 1)),
            ([(-170, 0), (0, 1), (170, 2)], box(-170, 0, 170, 2)),
            ([(0, 0), (120, 1), (-120, 2), (0, 3)], box(-180, 0, 180, 3)),
        ):
            for path in (points, points[::-1]):
                with self.subTest(path=path):
                    self.assertTrue(line_envelope(path).equals(expected))

    def test_envelope_requires_a_nonempty_area(self):
        for points in ([(1, 0), (1, 2)], [(0, 2), (1, 2)], [(180, 0), (-180, 1)]):
            with self.assertRaisesRegex(ValueError, "must span"):
                line_envelope(points)

    def test_longitude_conversion_preserves_points_already_in_range(self):
        self.assertEqual(wrap_longitude(-170, 0), 190)
        self.assertEqual(wrap_longitude(190, -180), -170)
        for lon in (-180, 1e-15, 180):
            self.assertEqual(wrap_longitude(lon, -180), lon)

    def test_wrapping_an_exact_join_preserves_its_fraction(self):
        x = Fraction(1, 3)
        self.assertEqual(wrap_longitude(180 + x, -180), -180 + x)
        self.assertEqual(wrap_longitude(-180 + x, 0), 180 + x)

    def test_overlapping_shifts_include_both_grid_edges_and_skip_outside_copies(self):
        for origin in (-180, 0):
            for west, east, expected in (
                (-20, -1, [360]),
                (-1, 1, [0, 360]),
                (0, 0, [0, 360]),
                (1, 359, [0]),
                (360, 360, [0, -360]),
                (359, 361, [0, -360]),
                (361, 380, [-360]),
                (0, 360, [0, 360, -360]),
            ):
                with self.subTest(origin=origin, west=west, east=east):
                    shifts = overlapping_grid_shifts(origin + west, origin + east, origin)
                    self.assertEqual(list(shifts), expected)

    def test_shifts_preserve_exact_contacts_beyond_one_turn(self):
        for x, expected in (
            (math.nextafter(540, 0), [-360]),
            (540, [-360, -720]),
            (math.nextafter(540, math.inf), [-720]),
        ):
            self.assertEqual(list(overlapping_grid_shifts(x, x)), expected)
            self.assertCountEqual(list(overlapping_grid_shifts(-x, -x)), [-s for s in expected])
        self.assertEqual(list(overlapping_grid_shifts(math.nan, math.nan)), [])

    def test_projected_extent_keeps_the_nearest_longitude_copies(self):
        for x in (180.0, -180.0):
            self.assertEqual(
                hint_longitudes_for_crop((x, 1.0), -180, 180), [-180.0, 180.0]
            )
            self.assertEqual(hint_longitudes_for_crop((x, 1.0), 178, -178), [180.0])
            self.assertEqual(hint_longitudes_for_crop((x, 1.0), -191, -174), [-180.0])
        self.assertEqual(hint_longitudes_for_crop((-170, 0), 184, 200), [190.0])

    def test_full_width_outlines_keep_both_edges_with_or_without_extra_vertices(self):
        band = box(-180, 80, 180, 90)
        for polygon in (band, band.segmentize(100)):
            self.assertTrue(
                next(align_polygon_to_signed_grid(polygon)).equals_exact(polygon, 0)
            )

    def test_each_copy_keeps_the_original_vertices_of_its_local_island(self):
        west = box(-100.2, 0, -100.1, 1)
        east = box(100.1, 0, 100.2, 1)
        lake = Polygon(box(-95, -1, 95, 2).exterior, [west.exterior, east.exterior])
        copies = list(align_polygon_to_signed_grid(lake))
        self.assertEqual(len(copies), 2)
        for index, island in enumerate((west, east)):
            (local,) = (p for p in copies if Polygon(p.exterior).covers(island))
            self.assertTrue(local.interiors[index].equals_exact(island.exterior, 0))

    def test_signed_date_line_crossings_preserve_original_vertices(self):
        west = -179.12345678901234
        self.assertEqual(
            split_at_dateline(
                [(179, 0), (-179, 2), (west, 3), (-180, 4), (180, 5), (179, 6)]
            ),
            [
                [[179, 0], [180, 1]],
                [[-180, 1], [-179, 2], [west, 3], [-180, 4], [-180, 5]],
                [[180, 5], [179, 6]],
            ],
        )
        self.assertEqual(
            split_at_dateline([(180, 1), (-179, 2)]), [[[-180, 1], [-179, 2]]]
        )
