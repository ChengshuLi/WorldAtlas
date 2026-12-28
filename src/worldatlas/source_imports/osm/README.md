# OpenStreetMap imports

Import points and polygons from archived OpenStreetMap objects, or join archived ways into one boundary line.

## Use

Use the [common import command](../README.md#run-one-construction) to replay a saved recipe. Choose the method by the file you have and the geometry you need.

| Input | Output | Method |
| --- | --- | --- |
| OSM extract with nodes, ways or relations | Point or area | [`selected_osm_features`](#points-and-polygons) |
| Individual OSM way responses in JSON | One open line | [`osm_way_chain`](#boundary-lines) |
| River relation members, a clipped way or a route joined to other sources | Boundary line | [`assembled_boundary`](../boundaries/README.md#construction-settings) |
| Nominatim GeoJSON | Selected provider geometry | [`selected_vector_features`](../vector/README.md#vector-selections) |

## How it works

### Points and polygons

[`features.py`](features.py) contains `selected_osm_features`. It returns a `Point` for an OSM node and a `MultiPolygon` for a closed way or polygon relation. The importer rejects rings that cross the date line because Osmium can misidentify holes before WorldAtlas receives the polygon.

Supply the extract’s `source_id` and a list of `selections`. Each selection identifies an output `feature_id`, provider `source_feature_id`, and `object_type` (`node`, `way` or `relation`). Select each object at most once per recipe. The raw-file checksum pins the extract. Optional `expected_tags` verify provider tags.

For an area, select a closed way or a relation tagged `type=multipolygon` or `type=boundary`. The extract must include the ways and nodes that form the outline. The importer accepts only `outer` and `inner` ways and `label` nodes as relation members. Osmium ignores label nodes and identifies holes from ring geometry. An `inner` ring outside the other rings can therefore become a separate polygon.

### Boundary lines

Use `osm_way_chain` to join individual archived `/api/0.6/way/{id}/full.json` responses. Each file contains one OSM way and its nodes and has its own record in `atlas.source_assets`. List the way files in `way_source_ids`.

```json
{
  "way_source_ids": ["first-archived-way", "second-archived-way"],
  "feature_id": "boundary-id"
}
```

The order of `way_source_ids` has no effect. [`ways.py`](ways.py) checks that joins identify the same OSM nodes, then uses Shapely to merge the ways into one open, continuous, unbranched line. The output starts at the endpoint with the lower OSM node ID. The importer checks for self-intersections on a continuous longitude grid. Both `osm_way_chain` and `assembled_boundary` support [date-line crossings](../boundaries/README.md#crossing-the-date-line).

The import result reports the saved feature ID and vertex count.

Use `evidence_source_ids` to cite additional sources that explain the selection.

## Code and tests

[`test_features.py`](test_features.py) covers selected points, closed ways, multipolygons with holes, source identity, invalid geometry, and saving a selected relation with its source link. [`test_ways.py`](test_ways.py) checks chain assembly, direction, and invalid geometry. [`test_way_import.py`](test_way_import.py) checks cache reuse, recipe edits, source links, and preservation of existing geometry on failed imports.

[Run the source-import tests](../README.md#code-and-tests).

The OSM import tests use local fixtures and a fake R2 client.
