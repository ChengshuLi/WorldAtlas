# Interpreted geometry

[`interpreted_geometry`](geometry.py) saves reviewed GeoJSON points, lines and polygons exactly as supplied. Prefer [vector selections](../vector/README.md#vector-selections) when the publisher provides machine-readable geometry.

## Use

Run the [common import command](../README.md#run-one-construction) without a cache directory. List at least one supporting source in `source_ids`. Each ID must be unique. The importer links that evidence without downloading it. Include at least one entry in `selections`, pairing each output `feature_id` with a WGS84 `geometry` in longitude, latitude order.

## Figure traces

Use a `LineString` for an approved interpretation of a published figure. Record the figure, page, choice of vertices and any extensions in `basis`. The importer preserves vertex order and adds no intermediate points. Consecutive positions must be distinct and the line must not cross or retrace itself.

For example, these three illustrative positions produce exactly two edges.

```json
{
  "source_ids": ["example-figure"],
  "selections": [
    {
      "feature_id": "example-trace",
      "geometry": {"type": "LineString", "coordinates": [[10, 50], [12, 51], [14, 50]]}
    }
  ]
}
```

Follow the [geography guide](../../../../docs/geography.md#build-with-production-methods) for new boundaries. A figure trace cannot be used to bridge a gap between assembled sections.

## Code and tests

[`test_geometry.py`](test_geometry.py) covers exact vertices, evidence links, invalid selections and edits to referenced lines. [Run the source-import tests](../README.md#code-and-tests).
