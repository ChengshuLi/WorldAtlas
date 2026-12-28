# Selected vector features

Use [`selected_vector_features`](../README.md#run-one-construction) to import published geometry or derive a label point from polygons. The importer saves each result as a [source feature](../../../../database/README.md#schema).

## How it works

After [recipe validation](../README.md#argument-validation), the importer resolves each provider ID to exactly one feature and validates the selected geometry. If any read, lookup or validation fails, the importer saves nothing.

### Vector selections

Supply `source_id`, `id_field` and at least one entry in `selections`. Each selection needs a unique output `feature_id`. For a single feature, put the provider’s ID in `source_feature_id`. Several outputs can select the same feature. Provider attributes stay in the raw file.

| Source | `id_field` | `member` | `layer` |
| --- | --- | --- | --- |
| Standalone Shapefile, GeoJSON or GeoPackage | Provider attribute or `@fid` | Omit | Required for multiple layers |
| ZIP containing a GDAL dataset | Provider attribute or `@fid` | Dataset path inside the ZIP, optional when selecting the only `.shp` | Required for multiple layers |
| GeoParquet (`.parquet`) | Provider column, e.g. `id` for Overture Base Water | Omit | Omit |
| OpenStreetMap nodes (`.osm` or `.pbf`) | `osm_id` | Omit | Omit |
| [IHO S-130 ZIP](#iho-s-130-sea-areas) | `@s130_mrn` | Exact GML path inside the ZIP | Omit |

- **GDAL.** Follow the [identifier guidance](../../../../docs/geography.md#default-sources). For the native feature ID (`@fid`), use an integer or its exact decimal spelling, such as `1` or `"1"`. Use a text attribute for codes with leading zeros. A GeoJSON feature’s numeric ID can differ from its position in the file.
- **Coordinates.** GDAL converts coordinates from the declared coordinate system to WGS84. For GeoJSON already in WGS84, the importer reads the original coordinate values. PostgreSQL normalizes `-0.0` to `0.0` when saving.
- **GeoParquet.** Use a standalone file. The primary geometry column must contain WKB with planar edges in WGS84 longitude and latitude. An omitted coordinate reference system defaults to OGC:CRS84.
- **OpenStreetMap.** Osmium reads tagged and untagged nodes from a standalone file. Use a positive integer ID or its decimal spelling without leading zeros. Use `expected_tags` to require specific key-value pairs, for example `{"feature_id":"kirkenes","source_feature_id":27129690,"expected_tags":{"place":"town"}}`. Other tags are allowed. For polygons use published vector geometry such as Nominatim GeoJSON or OSM land polygons. For ways and river relations see [boundary source lines](../boundaries/README.md#source-lines-and-vertices).

### IHO S-130 sea areas

Use the IHO Maritime Resource Name (MRN) as the provider ID. A single sea area can span multiple linked records.

For example, the Arctic Ocean has MRN `urn:mrn:iho:00AA:01810:173944174678`. The whole area (`M.0012`) and its two linked pieces (`M.0119` and `M.0120`) share this MRN. The reader assembles both pieces before applying any polygon selection. It converts latitude-first coordinates to longitude-first GeoJSON, splits polygons at the date line and preserves holes and polar caps.

### Polygon options

- **Select one part.** Set `polygon_containing` to a WGS84 `[longitude, latitude]` strictly inside exactly one polygon. Points on boundaries or in holes fail the selection.
- **Fill holes.** Polygons retain holes by default. Set `fill_holes` to `true` to keep only the exterior rings. The importer applies `polygon_containing` first if supplied. For a [land scope](../../../../docs/geography.md#choose-the-land-scope) covering a lake and its islands, check that every hole belongs inside the intended extent before filling them. Several imported polygons can form one scope.
- **Label one polygon.** Use `"interior_point": {}` for a Polygon or `"interior_point": {"part": 2}` for the third part of the imported MultiPolygon. Check the part order after assembly, especially for S-130 areas. For `interior_point`, the importer validates only the selected polygon. Omit `fill_holes` and `polygon_containing`. Shapely’s `representative_point()` respects holes. Check which piece contains the point after division.
- **Label a combined area.** Use `interior_point_of` in place of `source_feature_id` with at least two distinct provider IDs from the same layer. The importer takes the union first, then computes one representative point. For example, the open-water reference for the Atlantic Ocean uses the North and South Atlantic S-130 areas together. Check that the result lies in the intended water component.

### Inland island labels

To identify an island enclosed by water polygons, supply `feature_id`, `enclosed_by` (the provider IDs on this layer) and `land_containing` (a longitude and latitude strictly inside the island). Include all surrounding arms and any lakes within the island. The importer combines the water polygons, finds the enclosed land containing the hint and calculates its interior point. Moving the hint within that land preserves the result. Hints in water, on a bank or in a gap open to the exterior fail.

Verify the point on the physical grid. A source shoreline can be more detailed than the grid. Check which piece the point labels after the cut. A [distance reference](../../map_build/division/README.md#land-selectors) is a separate use of the point.

## Code and tests

[`features.py`](features.py) defines the selections, reads GDAL layers and derives labels. [`osm_nodes.py`](osm_nodes.py) reads selected nodes for both vector features and boundary endpoints. [`geoparquet.py`](geoparquet.py) checks spatial metadata and reads geometries only from row groups containing requested IDs.

[`test_features.py`](test_features.py) checks selection, archive handling, coordinate conversion, and malformed geometry. [`test_s130.py`](test_s130.py) covers the [S-130 reader](s130.py) and command-line import. The [shared storage tests](../shared/test_storage.py) check transactional saves and preserved relationships in disposable PostgreSQL.

[Run the source-import tests](../README.md#code-and-tests).
