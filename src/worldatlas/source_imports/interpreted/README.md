# Interpreted geometry

[`interpreted_geometry`](geometry.py) reads reviewed GeoJSON points and polygons from a saved recipe and writes them to `atlas.source_features`. A point can label an area. A polygon can limit where a rule applies. For new work, follow the [geography guide](../../../../docs/geography.md#build-with-production-methods) when choosing source geometry.

## Use

Replay `interpreted_geometry` using the [common import command](../README.md#run-one-construction).

## How it works

List one or more distinct evidence IDs in `source_ids`. Provide at least one entry in `selections`, pairing each output `feature_id` with its `geometry` in WGS84 longitude, latitude order. Replay uses these saved coordinates. [How Neon validates the sources](../README.md#argument-validation)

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
