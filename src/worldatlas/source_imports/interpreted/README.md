# Interpreted geometry

[`interpreted_geometry`](geometry.py) reads reviewed GeoJSON points and polygons from a saved recipe and writes them to `atlas.source_features`. A point can label an area. A polygon can limit where a rule applies. For new work, follow the [geography guide](../../../../docs/geography.md#build-with-production-methods) when choosing source geometry.

## Use

Replay `interpreted_geometry` using the [common import command](../README.md#run-one-construction).

## How it works

Store the explanation in the construction row's `basis` column. In `arguments`, `source_ids` lists one or more distinct evidence IDs and `selections` pairs each output `feature_id` with its `geometry`. Supply at least one selection. Coordinates are WGS84 longitude first, latitude second. The importer checks evidence IDs against the Neon catalog. It reads the coordinates from the recipe and needs no R2 download.

### Example

This historical example shows the `arguments` for a scope around the Ural River mouth. The polygon limits the rule’s extent. The dividing line is a separate feature.

```json
{
  "source_ids": ["osm-ural-river-relation-214415-full"],
  "selections": [
    {
      "feature_id": "ural-delta-division-scope",
      "geometry": {
        "type": "Polygon",
        "coordinates": [[
          [51.3, 46.8307054],
          [52.2, 46.8307054],
          [52.2, 47.24],
          [51.3, 47.24],
          [51.3, 46.8307054]
        ]]
      }
    }
  ]
}
```

## Code and tests

[`geometry.py`](geometry.py) defines the typed arguments and saves the selected features through shared storage. [`test_geometry.py`](test_geometry.py) covers exact coordinates, invalid selections, evidence links and imports.

[Run the source-import tests](../README.md#code-and-tests).
