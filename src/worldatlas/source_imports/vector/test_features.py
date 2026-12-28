"""Test vector selection, geometry checks, and CRS conversion."""

import json
from math import nextafter
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import pyarrow as pa
import pyarrow.parquet as pq
from osgeo import ogr, osr
from pyproj import CRS
from shapely.geometry import MultiPolygon, Point, Polygon, box

from worldatlas.geodesy.geojson import validate_geometry
from worldatlas.source_imports.shared.sources import gdal_dataset_path
from worldatlas.source_imports.vector.features import read_features, read_provider_geometries


class VectorTests(unittest.TestCase):
    """Exercise GDAL selection and conversion with small local datasets."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "features.geojson"
        self.recipe = {
            "id_field": "provider_id",
            "selections": [{"feature_id": "selected", "source_feature_id": "a"}],
        }
        self.write()

    def test_raw_nodes_require_a_unique_live_record_and_matching_tags(self):
        path = self.path.with_suffix(".osm")
        node = '<node id="7" lon="20" lat="10"><tag k="place" v="town"/></node>'
        selection = dict(feature_id="town", source_feature_id=7,
                         expected_tags={"place": "town"})
        recipe = dict(id_field="osm_id", selections=[selection])
        upper = path.with_suffix(".OSM")
        upper.write_text('<osm version="0.6">' + node + '</osm>')
        self.assertEqual(read_features(upper, **recipe), [
            dict(feature_id="town", geometry=dict(type="Point", coordinates=[20, 10]))
        ])
        for contents, error in [
            (node + node, "duplicate"),
            ('<node id="7" visible="false"/>', "deleted"),
            ("", "missing"),
            (node.replace('v="town"', 'v="city"'), "different tags"),
        ]:
            path.write_text('<osm version="0.6">' + contents + '</osm>')
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                read_features(path, **recipe)
        for change in [dict(id_field="@fid"), dict(layer="points"), dict(member="file.osm")]:
            with self.assertRaisesRegex(ValueError, "standalone"):
                read_features(path, **(recipe | change))
        with self.assertRaisesRegex(ValueError, "expected_tags"):
            read_features(self.path, id_field="provider_id",
                          selections=[dict(selection, source_feature_id="a")])

    def test_invalid_osm_node_ids_fail_before_opening_the_file(self):
        path = self.path.with_suffix(".osm")
        for key in (-1, 0, "07", "+7", "7\n", "7_0"):
            selection = dict(feature_id="town", source_feature_id=key)
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "positive"):
                read_features(path, id_field="osm_id", selections=[selection])

    def write(self, ids=("a", "b")):
        """Write the default GeoJSON selection fixture.

        Args:
            ids: Provider IDs for the features in file order.
        """
        self.path.write_text(
            json.dumps(
                {
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "properties": {"provider_id": ident, "name": "First"},
                            "geometry": {"type": "Point", "coordinates": [20 + i, 10]},
                        }
                        for i, ident in enumerate(ids)
                    ],
                }
            )
        )

    def write_point_shapefile(self, source_crs=None):
        """Create a one-point Shapefile with its companion files.

        Args:
            source_crs: Optional GDAL coordinate reference for the layer.

        Returns:
            Path to the .shp member.
        """
        path = self.path.with_name("points.shp")
        source = ogr.GetDriverByName("ESRI Shapefile").CreateDataSource(str(path))
        layer = source.CreateLayer("points", source_crs, ogr.wkbPoint)
        feature = ogr.Feature(layer.GetLayerDefn())
        point = ogr.Geometry(ogr.wkbPoint)
        point.AddPoint_2D(20, 10)
        feature.SetGeometry(point)
        self.assertEqual(layer.CreateFeature(feature), 0)
        source = None
        return path

    def test_selects_point_by_provider_id(self):
        rows = read_features(self.path, **self.recipe)
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0]["geometry"], {"type": "Point", "coordinates": [20, 10]}
        )

    def write_geoparquet(self, ids, geometries, column_settings=None):
        """Save a WKB fixture with one row group per provider record."""
        path = self.path.with_suffix(".parquet")
        metadata = {
            "version": "1.1.0",
            "primary_column": "outline",
            "columns": {"outline": {"encoding": "WKB"} | (column_settings or {})},
        }
        table = pa.table({
            "provider_id": ids,
            "outline": [shape.wkb if shape is not None else None for shape in geometries],
        }).replace_schema_metadata({b"geo": json.dumps(metadata).encode()})
        pq.write_table(table, path, row_group_size=1)
        return path

    def test_geoparquet_keeps_original_polygon_and_selects_by_id(self):
        polygon = Polygon([(20.12345678901234, 10), (21, 10), (21, 11), (20, 11)])
        path = self.write_geoparquet(["other", None, "a"], [None, None, polygon])
        rows = read_features(path, **self.recipe)
        self.assertEqual(rows[0]["feature_id"], "selected")
        self.assertEqual(validate_geometry(rows[0]["geometry"]).wkb, polygon.wkb)

    def test_geoparquet_horizontal_selection_supports_integer_ids_and_declared_wgs84(self):
        path = self.write_geoparquet(
            [42], [Point(20, 10, 7)], {"crs": CRS.from_epsg(4326).to_json_dict()}
        )
        self.assertEqual(
            read_provider_geometries(
                path, id_field="provider_id", source_feature_ids=[42], horizontal_only=True
            ),
            {"42": {"type": "Point", "coordinates": (20, 10)}},
        )

    def test_geoparquet_rejects_invalid_metadata_and_matches(self):
        point = Point(20, 10)
        for ids, geometries, settings, message in (
            (["a"], [point], {"encoding": "point"}, "WKB"),
            (["a"], [point], {"edges": "spherical"}, "planar edges"),
            (["a"], [point], {"crs": None}, "WGS84"),
            (["a"], [point], {"crs": CRS.from_epsg(3857).to_json_dict()}, "WGS84"),
            (["b"], [point], {}, "feature is missing"),
            (["a", "a"], [point, point], {}, "duplicated"),
            (["a"], [None], {}, "has no geometry"),
        ):
            with self.subTest(message=message, settings=settings):
                path = self.write_geoparquet(ids, geometries, settings)
                with self.assertRaisesRegex(ValueError, message):
                    read_features(path, **self.recipe)

    def test_geoparquet_requires_an_attribute_and_no_archive_or_layer(self):
        path = self.write_geoparquet(["a"], [Point(20, 10)])
        with self.assertRaisesRegex(ValueError, "ID field is missing"):
            read_features(path, **(self.recipe | {"id_field": "absent"}))
        for options in ({"id_field": "@fid"}, {"member": "a"}, {"layer": "a"}):
            with self.subTest(options=options):
                with self.assertRaisesRegex(ValueError, "requires a provider ID column"):
                    read_features(path, **(self.recipe | options))

    def test_parquet_without_geo_metadata_is_rejected(self):
        path = self.path.with_suffix(".parquet")
        pq.write_table(pa.table({"provider_id": ["a"]}), path)
        with self.assertRaisesRegex(ValueError, "primary WKB geometry column"):
            read_features(path, **self.recipe)

    def test_mislabeled_geoparquet_names_reader_and_path(self):
        path = self.path.with_suffix(".parquet")
        path.write_bytes(self.path.read_bytes())
        with self.assertRaisesRegex(ValueError, "cannot be opened by PyArrow") as error:
            read_features(path, **self.recipe)
        self.assertIn(str(path), str(error.exception))

    def test_null_attribute_never_matches_a_text_identifier(self):
        self.recipe["selections"][0]["source_feature_id"] = "None"
        self.write((None, "other"))
        with self.assertRaisesRegex(ValueError, "missing"):
            read_features(self.path, **self.recipe)
        self.write((None, "None"))
        row, = read_features(self.path, **self.recipe)
        self.assertEqual(row["geometry"]["coordinates"], [21, 10])

    def test_missing_and_duplicate_provider_ids(self):
        self.write(("b",))
        with self.assertRaisesRegex(ValueError, "missing"):
            read_features(self.path, **self.recipe)
        self.write(("a", "a"))
        with self.assertRaisesRegex(ValueError, "duplicated"):
            read_features(self.path, **self.recipe)

    def test_missing_id_field_or_native_feature(self):
        cases = (
            (dict(id_field="absent"), "selected provider ID field is missing"),
            (
                dict(id_field="@fid", selections=[dict(feature_id="label", source_feature_id=999)]),
                "selected provider feature is missing",
            ),
        )
        for options, message in cases:
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, message):
                read_features(self.path, **dict(self.recipe, **options))

    def test_unrecognized_vector_file_is_rejected(self):
        path = self.path.with_suffix(".txt")
        path.write_text("This is not a vector dataset.")
        with self.assertRaisesRegex(ValueError, "cannot be opened by GDAL"):
            read_features(path, **self.recipe)

    def test_selected_record_requires_geometry(self):
        document = json.loads(self.path.read_text())
        document["features"][0]["geometry"] = None
        self.path.write_text(json.dumps(document))
        with self.assertRaisesRegex(ValueError, "source feature has no geometry"):
            read_features(self.path, **self.recipe)

    def test_provider_geometry_can_backfill_distinct_existing_feature_ids(self):
        self.recipe["selections"].append(
            {"feature_id": "existing-alias", "source_feature_id": "a"}
        )
        result = read_features(self.path, **self.recipe)
        self.assertEqual(
            [r["feature_id"] for r in result], ["selected", "existing-alias"]
        )
        self.assertEqual(result[0]["geometry"], result[1]["geometry"])
        self.recipe["selections"][1]["feature_id"] = "selected"
        with self.assertRaisesRegex(ValueError, "unique"):
            read_features(self.path, **self.recipe)

    def test_geojson_preserves_provider_numbers_and_integer_feature_ids(self):
        geometry = {"type": "Point", "coordinates": [-180, 1e-24]}
        self.path.write_text(
            json.dumps(
                {
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "id": 42,
                            "properties": {},
                            "geometry": geometry,
                        }
                    ],
                }
            )
        )
        recipe = dict(
            id_field="@fid",
            selections=[dict(feature_id="point", source_feature_id="42")],
        )
        self.assertEqual(read_features(self.path, **recipe)[0]["geometry"], geometry)

    def test_geojson_preserves_small_coordinates_and_signed_zero(self):
        geometry = {"type": "Point", "coordinates": [-0.0, 1e-24]}
        self.path.write_text(
            json.dumps(
                {
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "properties": {"provider_id": "a", "name": "First"},
                            "geometry": geometry,
                        }
                    ],
                }
            )
        )
        result = read_features(self.path, **self.recipe)[0]["geometry"]
        self.assertEqual(json.dumps(result), json.dumps(geometry))

    def test_native_ids_select_correct_geometry_when_only_some_features_have_ids(self):
        first = {"type": "Point", "coordinates": [10, 20]}
        second = {"type": "Point", "coordinates": [30, 40]}
        self.path.write_text(json.dumps({
            "type": "FeatureCollection",
            "features": [
                {"type": "Feature", "id": 1, "properties": {}, "geometry": first},
                {"type": "Feature", "properties": {}, "geometry": second},
            ],
        }))
        result = read_features(
            self.path,
            id_field="@fid",
            selections=[
                dict(feature_id="first", source_feature_id=1),
                dict(feature_id="second", source_feature_id=2),
            ],
        )
        self.assertEqual([item["geometry"] for item in result], [first, second])

    def test_geojson_can_store_a_geometry_without_a_feature_wrapper(self):
        geometry = {"type": "Point", "coordinates": [-0.0, 1e-24]}
        self.path.write_text(json.dumps(geometry))
        zipped = self.path.with_suffix(".zip")
        member = "nested/point.geojson"
        with ZipFile(zipped, "w") as archive:
            archive.write(self.path, member)
        for path, selected_member in ((self.path, None), (zipped, member)):
            with self.subTest(path=path):
                result = read_features(
                    path,
                    member=selected_member,
                    id_field="@fid",
                    selections=[dict(feature_id="point", source_feature_id=0)],
                )
                self.assertEqual(json.dumps(result[0]["geometry"]), json.dumps(geometry))

    def test_polygon_part_selection_preserves_original_rings_not_the_largest_part(self):
        small = [
            [[0, 0], [3, 0], [3, 3], [0, 3], [0, 0]],
            [[1, 1], [1, 2], [2, 2], [2, 1], [1, 1]],
        ]
        large = [[[10, 0], [20, 0], [20, 10], [10, 10], [10, 0]]]
        document = dict(
            type="FeatureCollection",
            features=[
                dict(
                    type="Feature",
                    properties=dict(provider_id="a"),
                    geometry=dict(type="MultiPolygon", coordinates=[large, small]),
                )
            ],
        )
        original = json.dumps(document)
        self.path.write_text(original)
        selection = self.recipe["selections"][0]
        selection["fill_holes"] = True
        result = read_features(self.path, **self.recipe)[0]["geometry"]
        expected_multi = dict(type="MultiPolygon", coordinates=[large, [small[0]]])
        self.assertTrue(validate_geometry(result).equals(validate_geometry(expected_multi)))
        del selection["fill_holes"]
        selection["polygon_containing"] = [0.5, 0.5]
        result = read_features(self.path, **self.recipe)[0]["geometry"]
        self.assertEqual(result, dict(type="Polygon", coordinates=small))
        selection["fill_holes"] = False
        result = read_features(self.path, **self.recipe)[0]["geometry"]
        self.assertEqual(result, dict(type="Polygon", coordinates=small))
        selection["fill_holes"] = True
        result = read_features(self.path, **self.recipe)[0]["geometry"]
        expected = dict(type="Polygon", coordinates=[small[0]])
        self.assertTrue(validate_geometry(result).equals(validate_geometry(expected)))
        self.assertEqual(self.path.read_text(), original)
        document["features"][0]["geometry"] = dict(type="Polygon", coordinates=small)
        self.path.write_text(json.dumps(document))
        result = read_features(self.path, **self.recipe)[0]["geometry"]
        self.assertTrue(validate_geometry(result).equals(validate_geometry(expected)))
        document["features"][0]["geometry"] = dict(type="MultiPolygon", coordinates=[large, small])
        self.path.write_text(original)
        for point in ([1.5, 1.5], [0, 0.5], [30, 30]):
            selection["polygon_containing"] = point
            with (
                self.subTest(point=point),
                self.assertRaisesRegex(ValueError, "strictly inside"),
            ):
                read_features(self.path, **self.recipe)

    def test_fill_holes_requires_polygon_geometry(self):
        self.recipe["selections"][0]["fill_holes"] = True
        with self.assertRaisesRegex(ValueError, "fill_holes requires a polygon source"):
            read_features(self.path, **self.recipe)

    def test_interior_point_of_combined_polygons(self):
        path = self.write_geoparquet(
            ["north", "south"],
            [MultiPolygon([box(0, 0, 6, 8), box(20, 0, 23, 2)]), box(6, 0, 12, 8)],
        )
        selection = dict(feature_id="combined", interior_point_of=["north", "south"])
        expected = [{"feature_id": "combined", "geometry": {"type": "Point", "coordinates": [6, 4]}}]
        self.assertEqual(read_features(path, id_field="provider_id", selections=[selection]), expected)
        selection["interior_point_of"].reverse()
        self.assertEqual(read_features(path, id_field="provider_id", selections=[selection]), expected)
        selection["interior_point_of"] = ["north", "north"]
        with self.assertRaisesRegex(ValueError, "distinct"):
            read_features(path, id_field="provider_id", selections=[selection])

    def test_native_ids_cannot_alias_one_polygon_but_text_ids_remain_distinct(self):
        features = [
            dict(type="Feature", id=i, properties={"code": code},
                 geometry=box(i, 0, i + 1, 1).__geo_interface__)
            for i, code in enumerate(("1", "01"), start=1)
        ]
        self.path.write_text(json.dumps(dict(type="FeatureCollection", features=features)))

        def label(field, ids):
            selection = dict(feature_id="combined", interior_point_of=ids)
            return read_features(self.path, id_field=field, selections=[selection])[0]["geometry"]

        with self.assertRaisesRegex(ValueError, "distinct"):
            label("@fid", [1, "1"])
        for alias in ("01", "+1", "0_1", "-0", "-01", "1\n"):
            with self.subTest(alias=alias), self.assertRaisesRegex(ValueError, "@fid"):
                label("@fid", [1, alias])
        expected = {"type": "Point", "coordinates": [2, 0.5]}
        self.assertEqual(label("@fid", [1, "2"]), expected)
        self.assertEqual(label("code", ["1", "01"]), expected)

    def test_land_between_water_features(self):
        water = box(0, 0, 12, 12).difference(box(2, 2, 10, 10))
        path = self.write_geoparquet(
            ["left", "right", "lake", "other"],
            [
                water.intersection(box(0, 0, 6, 12)),
                water.intersection(box(6, 0, 12, 12)),
                box(4, 4, 8, 8),
                box(16, 5, 17, 6),
            ],
        )
        selection = dict(
            feature_id="island",
            enclosed_by=["left", "right", "lake", "other"],
            land_containing=[9, 5],
        )
        result = read_features(path, id_field="provider_id", selections=[selection])
        self.assertEqual(
            result[0]["geometry"], {"type": "Point", "coordinates": [3, 6]}
        )
        selection["land_containing"] = [3.5, 7]
        selection["enclosed_by"].reverse()
        self.assertEqual(
            read_features(path, id_field="provider_id", selections=[selection]), result
        )
        for hint in ([2, 5], [6, 6], [1, 1], [13, 13]):
            selection["land_containing"] = hint
            with (
                self.subTest(hint=hint),
                self.assertRaisesRegex(ValueError, "enclosed land"),
            ):
                read_features(path, id_field="provider_id", selections=[selection])
        selection.update(enclosed_by=["left"], land_containing=[3, 3])
        with self.assertRaisesRegex(ValueError, "enclosed land"):
            read_features(path, id_field="provider_id", selections=[selection])

    def test_island_in_a_lake_and_a_channel_open_to_the_exterior(self):
        outer = box(0, 0, 12, 12).difference(box(1, 1, 11, 11))
        lake = box(3, 3, 9, 9).difference(box(4, 4, 6, 6))
        gap = box(0, 4, 2, 4.00001)
        path = self.write_geoparquet(
            ["water", "open"], [MultiPolygon([outer, lake]), outer.difference(gap)]
        )
        selection = dict(
            feature_id="island", enclosed_by=["water"], land_containing=[4.5, 5]
        )
        result = read_features(path, id_field="provider_id", selections=[selection])
        self.assertEqual(result[0]["geometry"]["coordinates"], [5, 5])
        selection.update(enclosed_by=["open"])
        with self.assertRaisesRegex(ValueError, "enclosed land"):
            read_features(path, id_field="provider_id", selections=[selection])

    def test_select_one_of_two_enclosed_islands(self):
        water = box(0, 0, 10, 10).difference(
            MultiPolygon([box(1, 1, 4, 4), box(5, 1, 9, 4)])
        )
        path = self.write_geoparquet(["a"], [water])
        selection = dict(feature_id="island", enclosed_by=["a"], land_containing=[8, 2])
        result = read_features(path, id_field="provider_id", selections=[selection])
        self.assertEqual(result[0]["geometry"]["coordinates"], [7, 2.5])
        with self.assertRaisesRegex(ValueError, "requires polygon"):
            read_features(self.path, id_field="provider_id", selections=[selection])

    def test_interior_point_selects_valid_part_and_respects_holes(self):
        polygon = Polygon(box(0, 0, 10, 10).exterior.coords, [
            box(1, 1, 4, 9).exterior.coords,
        ])
        multipart = MultiPolygon([box(20, 20, 25, 25), box(22, 22, 23, 23), polygon])
        self.assertFalse(multipart.is_valid)
        selection = self.recipe["selections"][0]
        for source, options in ((polygon, {}), (multipart, {"part": 2})):
            with self.subTest(options=options):
                selection["interior_point"] = options
                path = self.write_geoparquet(["a"], [source])
                geometry = read_features(path, **self.recipe)[0]["geometry"]
                self.assertEqual(geometry, {"type": "Point", "coordinates": [7.0, 5.0]})

    def test_interior_point_rejects_invalid_polygon_selections(self):
        polygon = box(0, 0, 10, 10)
        invalid_polygon = Polygon([(20, 20), (22, 22), (20, 22), (22, 20)])
        multipart = MultiPolygon([polygon, invalid_polygon])
        selection = self.recipe["selections"][0]
        for source, options, message in (
            (multipart, {}, "zero-based vector part"),
            (multipart, {"part": 2}, "zero-based vector part"),
            (multipart, {"part": 1}, "valid geometry"),
            (polygon, {"part": 0}, "multipart vector feature"),
            (Point(0, 0), {}, "requires a polygon"),
            (box(1, 0, nextafter(1, 2), 1), {}, "strictly inside"),
        ):
            with self.subTest(options=options, message=message):
                selection["interior_point"] = options
                path = self.write_geoparquet(["a"], [source])
                with self.assertRaisesRegex(ValueError, message):
                    read_features(path, **self.recipe)

    def test_interior_point_requires_the_original_polygon(self):
        selection = self.recipe["selections"][0]
        selection["interior_point"] = {}
        for name, value in (("polygon_containing", [1, 1]), ("fill_holes", True)):
            with self.subTest(option=name):
                selection[name] = value
                with self.assertRaisesRegex(ValueError, "cannot be combined"):
                    read_features(self.path, **self.recipe)
                del selection[name]

    def test_polygon_selection_point_uses_wgs84_after_source_conversion(self):
        document = dict(
            type="FeatureCollection",
            crs={"type": "name", "properties": {"name": "EPSG:3857"}},
            features=[
                dict(
                    type="Feature",
                    properties=dict(provider_id="a"),
                    geometry=dict(
                        type="MultiPolygon",
                        coordinates=[
                            [
                                [
                                    [1000, 1000],
                                    [2000, 1000],
                                    [2000, 2000],
                                    [1000, 2000],
                                    [1000, 1000],
                                ]
                            ],
                            [
                                [
                                    [3000, 1000],
                                    [4000, 1000],
                                    [4000, 2000],
                                    [3000, 2000],
                                    [3000, 1000],
                                ]
                            ],
                        ],
                    ),
                )
            ],
        )
        self.path.write_text(json.dumps(document))
        self.recipe["selections"][0]["polygon_containing"] = [0.012, 0.012]
        result = validate_geometry(read_features(self.path, **self.recipe)[0]["geometry"])
        self.assertEqual(result.geom_type, "Polygon")
        self.assertAlmostEqual(result.bounds[0], 0.00898315284)
        self.assertAlmostEqual(result.bounds[2], 0.01796630568)
        self.write()
        with self.assertRaisesRegex(ValueError, "needs polygon geometry"):
            read_features(self.path, **self.recipe)

    def test_projected_geojson_is_converted_instead_of_retaining_source_coordinates(
        self,
    ):
        self.path.write_text(
            json.dumps(
                {
                    "type": "FeatureCollection",
                    "crs": {"type": "name", "properties": {"name": "EPSG:3857"}},
                    "features": [
                        {
                            "type": "Feature",
                            "properties": {"provider_id": "a", "name": "First"},
                            "geometry": {
                                "type": "Point",
                                "coordinates": [1113194.9079327357, 0],
                            },
                        }
                    ],
                }
            )
        )
        geometry = read_features(self.path, **self.recipe)[0]["geometry"]
        self.assertAlmostEqual(geometry["coordinates"][0], 10.0)
        self.assertAlmostEqual(geometry["coordinates"][1], 0.0)

    def test_projected_source_is_converted_with_xy_axis_order(self):
        path = self.path.with_suffix(".gpkg")
        source = ogr.GetDriverByName("GPKG").CreateDataSource(str(path))
        crs = osr.SpatialReference()
        crs.ImportFromEPSG(3857)
        layer = source.CreateLayer("points", crs, ogr.wkbPoint)
        layer.CreateField(ogr.FieldDefn("provider_id", ogr.OFTString))
        feature = ogr.Feature(layer.GetLayerDefn())
        feature.SetFID(-2)
        feature.SetField("provider_id", "a")
        geometry = ogr.Geometry(ogr.wkbPoint)
        geometry.AddPoint_2D(1113194.9079327357, 0)
        feature.SetGeometry(geometry)
        layer.CreateFeature(feature)
        source.CreateLayer("other_points", crs, ogr.wkbPoint)
        source = None
        with self.assertRaisesRegex(ValueError, "select one source vector layer"):
            read_features(path, **self.recipe)
        with self.assertRaisesRegex(ValueError, "selected vector layer is missing"):
            read_features(path, layer="absent", **self.recipe)
        result = read_features(path, layer="points", **self.recipe)[0]
        # GeoPackage allows negative native feature IDs.
        self.assertEqual(read_features(
            path, layer="points", id_field="@fid",
            selections=[dict(feature_id="selected", source_feature_id=-2)],
        ), [result])
        self.assertAlmostEqual(result["geometry"]["coordinates"][0], 10)
        self.assertAlmostEqual(result["geometry"]["coordinates"][1], 0)

    def test_shapefile_requires_a_coordinate_reference(self):
        path = self.write_point_shapefile()
        with self.assertRaisesRegex(ValueError, "vector source has no coordinate reference"):
            read_features(
                path,
                id_field="@fid",
                selections=[dict(feature_id="point", source_feature_id=0)],
            )

    def test_rejects_a_local_grid_without_a_wgs84_conversion(self):
        reference = osr.SpatialReference()
        reference.SetLocalCS("Site grid")
        reference.SetLinearUnits("metre", 1)
        path = self.write_point_shapefile(reference)
        for use_exceptions in (False, True):
            with (
                self.subTest(use_exceptions=use_exceptions),
                osr.ExceptionMgr(useExceptions=use_exceptions),
                self.assertRaisesRegex(ValueError, "coordinate reference cannot be converted to WGS84"),
            ):
                read_features(
                    path,
                    id_field="@fid",
                    selections=[dict(feature_id="point", source_feature_id=0)],
                )

    def test_fails_if_gdal_cannot_initialize_wgs84(self):
        with (
            patch.object(osr.SpatialReference, "SetFromUserInput", return_value=1),
            self.assertRaisesRegex(ValueError, "unsupported output coordinate reference"),
        ):
            read_features(self.path, **self.recipe)

    def test_rejects_a_point_outside_its_source_projection(self):
        document = json.loads(self.path.read_text())
        document["crs"] = dict(type="name", properties={"name": "EPSG:32631"})
        document["features"][0]["geometry"]["coordinates"] = [1e12, 0]
        self.path.write_text(json.dumps(document))
        with self.assertRaisesRegex(ValueError, "source geometry coordinate conversion failed"):
            read_features(self.path, **self.recipe)

    def test_archive_member_selection(self):
        path = self.path.with_suffix(".zip")
        with ZipFile(path, "w") as archive:
            archive.write(self.path, "nested/source.geojson")
        self.recipe["member"] = "nested/source.geojson"
        self.assertEqual(
            read_features(path, **self.recipe)[0]["geometry"]["coordinates"], [20, 10]
        )
        with self.assertRaisesRegex(ValueError, "missing"):
            gdal_dataset_path(path, "missing")
        for member in ("../source.geojson", "/source.geojson"):
            with self.subTest(member=member), self.assertRaisesRegex(ValueError, "invalid source archive member"):
                gdal_dataset_path(path, member)
        with self.assertRaisesRegex(ValueError, "non-archive"):
            gdal_dataset_path(self.path, "member")
        # Cached archives may carry the provider's arbitrary file extension.
        opaque = path.with_suffix(".download")
        path.rename(opaque)
        self.assertEqual(
            read_features(opaque, **self.recipe)[0]["geometry"]["coordinates"], [20, 10]
        )

    def test_zip_with_one_shapefile_can_select_it_automatically(self):
        reference = osr.SpatialReference()
        reference.ImportFromEPSG(4326)
        shapefile = self.write_point_shapefile(reference)
        path = self.path.with_suffix(".zip")
        members = list(shapefile.parent.glob(f"{shapefile.stem}.*"))
        with ZipFile(path, "w") as archive:
            for member in members:
                archive.write(member, f"nested/{member.name}")
        result = read_features(
            path,
            id_field="@fid",
            selections=[dict(feature_id="point", source_feature_id=0)],
        )
        self.assertEqual(result[0]["geometry"], dict(type="Point", coordinates=[20, 10]))

        with ZipFile(path, "a") as archive:
            for member in members:
                archive.write(member, f"other/{member.name}")
        with self.assertRaisesRegex(ValueError, "select one vector dataset archive member"):
            gdal_dataset_path(path)
