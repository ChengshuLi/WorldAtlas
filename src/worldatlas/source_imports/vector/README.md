# Selected vector features

Use [`selected_vector_features`](../README.md#run-one-construction) to import geometries from Shapefile, GeoJSON, GeoPackage, GeoParquet or raw OpenStreetMap nodes, or to derive a point inside a source polygon. The importer saves each result as a [source feature](../../../../database/README.md#schema).

## How it works

Beyond [recipe validation](../README.md#argument-validation), the importer checks that selected features exist and rejects invalid geometry, such as self-intersecting polygons.

### Vector selections

Supply `source_id`, `id_field` and at least one entry in `selections`. Set `id_field` to the identifying attribute, or to `@fid` for GDAL’s native feature ID. For GeoJSON, a numeric feature ID can differ from the feature’s position in the file. Follow the [source selection guidance](../../../../docs/geography.md#default-sources) when choosing an identifier. A single-record selection supplies the ID to look up in `source_feature_id` and the ID to save in `feature_id`. Each output `feature_id` must be unique within the recipe. Several outputs can select the same provider feature. Provider attributes stay in the raw file.

- For a ZIP, set `member` to the dataset path inside the archive. You can omit it when the archive contains exactly one `.shp` file. Set `layer` when the selected dataset contains multiple layers.
- For GeoParquet, use a standalone `.parquet` file and a provider ID column such as `id` in Overture Base Water. The reader rejects `@fid`, `member` and `layer` for this format. The primary geometry column must contain WKB with planar edges in WGS84 longitude and latitude. An omitted CRS uses GeoParquet's default OGC:CRS84.
- For OpenStreetMap nodes, use a standalone `.osm` (XML) or `.pbf` file with `id_field: "osm_id"`. Omit `layer` and `member`. Osmium reads tagged and untagged nodes by ID. A selection can require exact tags, for example `{"feature_id":"kirkenes","source_feature_id":27129690,"expected_tags":{"place":"town"}}`. For polygons use published vector geometry such as Nominatim GeoJSON or OSM land polygons. For ways and river relations see [boundary source lines](../boundaries/README.md#source-lines-and-vertices).
- PyArrow opens `.parquet` files and GDAL opens the remaining vector formats. A read error stops the import before any features are saved.
- GDAL converts coordinates from the source's declared coordinate system to WGS84. For GeoJSON already in WGS84, the importer reads the original coordinate values. PostgreSQL normalizes `-0.0` to `0.0` when saving.
- Each provider ID must match exactly one record in the selected layer.
- Set `polygon_containing: [longitude, latitude]` to select one part using a WGS84 point in longitude, latitude order after coordinate conversion. The point must be strictly inside exactly one polygon. Points on boundaries or in holes fail the selection.

Polygons retain holes by default (`fill_holes: false`). Set `fill_holes: true` to keep only the exterior rings. If the selection also uses `polygon_containing`, the importer picks the part first. For a [land scope](../../../../docs/geography.md#choose-the-land-scope) covering a lake and its islands, check that every hole belongs inside the intended extent before filling them. Several imported polygons can form one scope.

For a label point, set `"interior_point": {}` on a Polygon selection. For a MultiPolygon, use `"interior_point": {"part": 2}` to choose the third part in the provider's order. The importer validates the selected part and saves a point inside it using Shapely's `representative_point()`. The calculation respects holes, so leave out `fill_holes` and `polygon_containing` for these selections. Check that the point falls in the intended piece after the division boundaries are applied.

### Inland island labels

To identify an island enclosed by water polygons, supply `feature_id`, `enclosed_by` (the provider IDs on this layer) and `land_containing` (a longitude and latitude strictly inside the island). Include all surrounding arms and any lakes within the island. The importer combines the water polygons, finds the enclosed land containing the hint and calculates its interior point. Moving the hint within that land preserves the result. Hints in water, on a bank or in a gap open to the exterior fail.

Verify the point on the physical grid. A source shoreline can be more detailed than the grid. Check which piece the point labels after the cut. A [distance reference](../../map_build/division/README.md#land-selectors) is a separate use of the point.

## Code and tests

[`features.py`](features.py) defines the selections, reads GDAL layers and derives labels. [`osm_nodes.py`](osm_nodes.py) reads selected nodes for both vector features and boundary endpoints. [`geoparquet.py`](geoparquet.py) checks spatial metadata and reads geometries only from row groups containing requested IDs.

[`test_features.py`](test_features.py) checks selection, archive handling, coordinate conversion, and malformed geometry. The [shared storage tests](../shared/test_storage.py) check transactional saves and preserved relationships in disposable PostgreSQL.

[Run the source-import tests](../README.md#code-and-tests).
