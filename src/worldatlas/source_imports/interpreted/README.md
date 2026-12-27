# Interpreted geometry

[`interpreted_geometry`](geometry.py) reads reviewed GeoJSON points and polygons from a saved recipe and writes them to `atlas.source_features`. A point can label an area or identify connected water through `connected_to`. A polygon can limit where a rule applies. For new work, follow the [geography guide](../../../../docs/geography.md#build-with-production-methods) when choosing source geometry.

## Use

Replay `interpreted_geometry` using the [common import command](../README.md#run-one-construction).

## How it works

List one or more distinct [supporting sources](../README.md#argument-validation) in `source_ids`. The importer takes the coordinates directly from `selections` without reading the cited files. Supply at least one selection, pairing each output `feature_id` with its `geometry` in WGS84 longitude, latitude order.

### Example

The World recipe `ocean-open-water-points` supplies four points. This excerpt shows the Arctic Ocean selection. The `arctic-residual-water` rule uses it as `connected_to` to identify the open water connected to that point.

```json
{
  "source_ids": ["iho-s130-global-sea-areas-1.0.0"],
  "selections": [
    {
      "feature_id": "arctic-open-water-point",
      "geometry": {
        "type": "Point",
        "coordinates": [-138.5461679399547, 80.69445701725995]
      }
    }
  ]
}
```

## Code and tests

[`geometry.py`](geometry.py) defines the typed arguments and saves the selected features through shared storage. [`test_geometry.py`](test_geometry.py) covers exact coordinates, invalid selections, evidence links and imports.

[Run the source-import tests](../README.md#code-and-tests).
