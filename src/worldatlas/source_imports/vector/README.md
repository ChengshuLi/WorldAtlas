# Selected vector features

Import geometries from Shapefile, GeoJSON, GeoPackage, or GeoParquet, or derive a point inside a source polygon. The importer saves each feature in `atlas.source_features` with its `id`, `geometry`, and `construction_id`. Geometry uses WGS84 `[longitude, latitude]` in degrees. Map building reads the stored geometry to check spatial relationships against the current grid.

## Use

Run the `selected_vector_features` method with the common import command.

```bash
worldatlas-import --recipe CONSTRUCTION_ID \
  --cache-dir /absolute/path/to/worldatlas-work/inputs
```

## How it works

Raw files are pinned by their cataloged size and checksum. Neon checks the [recipe's argument names and types](../README.md#argument-validation) and the structure of stored coordinates. The importer checks that selected features exist and rejects invalid geometry, such as self-intersecting polygons.

### Vector selections

The construction arguments contain `source_id`, `id_field`, and `selections`. Set `id_field` to the name of the source attribute that identifies features, or use `@fid` for the native feature ID reported by GDAL. A single-record selection supplies the ID to look up in `source_feature_id` and the ID to save in `feature_id`. Different output IDs can select the same provider feature. Provider attributes stay in the raw file.

- For a ZIP, set `member` to the dataset path inside the archive. You can omit it when the archive contains exactly one `.shp` file. Set `layer` when the selected dataset contains multiple layers.
- For GeoParquet, use the standalone `.parquet` file and the provider's ID column, such as `id` in Overture Base Water. The primary geometry column must contain WKB with planar edges in WGS84 longitude and latitude. An omitted CRS uses GeoParquet's default OGC:CRS84.
- PyArrow opens `.parquet` files and GDAL opens the other vector formats. A read error stops the import before any features are saved.
- GDAL converts coordinates from the source's declared coordinate system to WGS84. For GeoJSON already in WGS84, the importer reads the original coordinate values. PostgreSQL normalizes `-0.0` to `0.0` when saving.
- Each provider ID must match exactly one record in the selected layer.
- Set `polygon_containing: [longitude, latitude]` to select one part using a point in the stored coordinate system. The point must be strictly inside exactly one polygon. Points on boundaries or in holes fail the selection.

Polygons retain holes by default (`fill_holes: false`). Set `fill_holes: true` to keep only the exterior rings. If the selection also uses `polygon_containing`, the importer picks the part first. For a [land scope](../../../../docs/geography.md#choose-the-land-scope) covering a lake and its islands, check that every hole belongs inside the intended extent before filling them. Several imported polygons can form one scope.

For a label point, set `"interior_point": {}` on a Polygon selection. For a MultiPolygon, use `"interior_point": {"part": 2}` to choose the third part in the provider's order. The importer validates the selected part and saves a point inside it using Shapely's `representative_point()`. The calculation respects holes, so leave out `fill_holes` and `polygon_containing` for these selections. Check that the point falls in the intended piece after the division boundaries are applied.

### Inland island labels

To identify an island enclosed by water polygons, supply `feature_id`, `enclosed_by` (the provider IDs on this layer) and `land_containing` (a longitude and latitude strictly inside the island). Include all surrounding arms and any lakes within the island. The importer combines the water polygons, finds the enclosed land containing the hint and calculates its interior point. Moving the hint within that land preserves the result. Hints in water, on a bank or in a gap open to the exterior fail.

Verify the point on the physical grid. A source shoreline can be more detailed than the grid. Check which piece the point labels after the cut. A [distance reference](../../map_build/division/README.md#how-it-works) is a separate use of the point.

## Code and tests

[`features.py`](features.py) contains the typed constructor and vector reader. The shared source workflow verifies inputs and saves the results in one transaction.

[`test_features.py`](test_features.py) checks selection, archive handling, coordinate conversion, and malformed geometry. The [shared storage tests](../shared/test_storage.py) check transactional saves and preserved relationships in disposable PostgreSQL.

Run from the repository root after the [database test setup](../../../../database/README.md#tests).

```bash
python .github/scripts/run_tests.py --suite source_imports
```
