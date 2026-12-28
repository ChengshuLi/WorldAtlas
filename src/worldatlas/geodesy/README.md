# Geographic coordinates and geometry

Source imports and map builds share these helpers for checking shapes, measuring distances, and passing geometry to GDAL.

## Use

Pass geographic coordinates in degrees, longitude first, in WorldAtlas code and GeoJSON. Follow the source format when reading or writing external data. The map viewer displays and copies latitude first.

Use `validate_geometry()` to read a WGS84 GeoJSON shape. Use the geodesic helpers to measure distances or sample a path on the Earth's surface. Use `geometry_layer()` when GDAL needs a batch of shapes as a layer. [Source imports](../source_imports/README.md) · [Map build](../map_build/README.md)

## How it works

### Validate GeoJSON

The position `[-122.4, 37.8]` is near San Francisco. The validator checks the supported point, line, and polygon formats, including their multipart forms, coordinate ranges, and closed polygon rings. It returns a Shapely geometry after checking its validity. For example, a self-crossing polygon ring fails validation. [GeoJSON validator](geojson.py)

### Work with distances and paths

`longitude_in_range(longitude, origin)` converts a longitude to the grid starting at −180° or 0°. It preserves values already in range, including both ends. For example, −170° becomes 190° on the grid starting at 0°. For a connected line crossing the date line, use the [boundary assembler](../source_imports/watersheds/README.md#crossing-the-date-line) to align sections before joining them.

The WGS84 distance functions return metres. `geodesic_distance()` takes two `(longitude, latitude)` pairs. `geodesic_distances(lon1, lat1, lon2, lat2)` measures many pairs at once. For example, give it 100 starting points and one destination to get 100 distances. Both raise `ValueError` if a pair of coordinates gives a non-finite distance. `geodesic()` returns points along a shortest path, including both endpoints, with the requested maximum spacing in metres.

`ecef_points(longitudes, latitudes)` converts degrees to Earth-centred, Earth-fixed (ECEF) coordinates. Each row gives one point’s X, Y and Z in metres. The straight line between two points is no longer than the path along Earth’s surface. [Land](../map_build/land/README.md#how-it-works) and [water](../map_build/water/README.md#how-one-check-can-assign-many-cells) searches use this lower bound to rule out distant shores. [WGS84 helpers](wgs84.py)

### Pass shapes to GDAL

`geometry_layer()` takes an Arrow array with one shape per element. Each shape is stored as bytes in a standard format called Well-Known Binary (WKB). Each shape becomes a feature in a temporary in-memory layer. Keep the returned dataset alive while using its layer. Watershed imports use this for river lines. Map builds use the same writer for polygon masks. [GDAL layer helper](ogr.py)

## Code and tests

| File | Responsibility |
| --- | --- |
| [`geojson.py`](geojson.py) | Check geographic coordinate arrays and return valid Shapely shapes. |
| [`wgs84.py`](wgs84.py) | Measure distances, sample paths, and prepare coordinates for spatial searches. |
| [`ogr.py`](ogr.py) | Load batches of encoded shapes into GDAL. `PolygonStrips` selects the polygon edges needed for each strip of map rows. |

Run `python .github/scripts/run_tests.py --suite geodesy` from the repository root. The tests cover geometry validity, distances and coordinate array shapes. The map-building and source-import suites also exercise the GDAL layer helper. [Project test setup](../../../README.md#python-checks)
