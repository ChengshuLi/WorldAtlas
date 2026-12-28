# Assemble a boundary

Use one `assembled_boundary` recipe for a route made of published lines, contours, terrain divides, flow paths or any combination of these sections. Run it with the [common import command](../README.md#run-one-construction).

## Use

List the sections in traversal order. For example, the Huasteca boundary follows a published mountain front, switches to a river bank, then returns to the front. It uses the following sections and two join hints.

```json
[{"line": "front"}, {"line": "bank"}, {"line": "front"}]
```

For a route that follows a coast, a drainage divide and a river, name the divide in the middle section and supply its [terrain and drainage settings](../watersheds/README.md). The importer calculates the divide before resolving the two joins.

```json
[{"line": "coast"}, {"divide": "ridge"}, {"line": "river"}]
```

The assembler trims each section at its selected endpoints, checks the finished line and saves the [section measurements](../../../../database/README.md#source-features) alongside the geometry. Review uses those measurements directly from the frozen selection.

## How it works

### Construction settings

Set the record's method to `assembled_boundary`. Put the geographic reasoning and supporting measurements in its `basis` column. The construction arguments specify inputs to the calculation and catalog links for supporting evidence.

| Argument | What to supply |
| --- | --- |
| `feature_id` | Output ID in `atlas.source_features`. |
| `sources` | Local aliases mapped to catalog IDs for files the calculation reads. |
| `lines` | Named selectors for provider features, grouped basin edges, GeoJSON features by position, OSM ways or relations, or contours. |
| `sections` | Ordered lines, terrain divides, flow paths or [approved geodesic connectors](#connectors). All named lines use the same section and join settings, including grouped basin edges and contours. |
| `joins` | One `{"near": [longitude, latitude]}` hint for each adjacent pair of sections. Use `[]` for one section. |
| `start`, `end` | Select an [endpoint](#endpoints) from a source vertex, OSM node, intersection or divide corner. |
| `terrains` (optional) | Elevation files, height conversion, crop domains, drainage definition and pairs of groups to separate. |
| `drainage` (optional) | Basin layer, ID field and destination groups, with optional streams, flow corrections, known destinations and lake outlets. |
| `evidence_sources` (optional) | List of catalog IDs cited for review. The calculation does not download these files. |

A join hint selects the nearest crossing. Equal distances are resolved in longitude then latitude order, treating both signs of 180° as −180° for comparison. Where two lines overlap, the ends of the overlap and every source vertex along it are candidates. A hint cannot bridge a gap. Follow the [geographic construction rules](../../../../docs/geography.md#build-with-production-methods) for new routes.

### Source lines and vertices

When selecting an OSM river relation, give its relation ID and the member role, such as `main_stream`. The reader joins the ways at shared OSM nodes and starts the coordinate list at the endpoint with the lower node ID. To end the actual boundary at a particular OSM point, use a selector like `{"source": "river", "node": 241464871}`. The boundary assembler puts the selected section in order from its first join to its last join or endpoint.

For a vector feature, use `{"source": "ranges", "id_field": "Name", "source_feature_id": "Main Range"}`. Follow the [vector selection rules](../vector/README.md#vector-selections) for `id_field`, `member` and `layer`. The reader uses WGS84 longitude and latitude and drops heights and measures. Use `part` for the zero-based provider component of a multipart feature.

Set `exterior: true` to follow the outside ring of the selected polygon. To follow one hole, set `interior_ring` instead. For example, `"interior_ring": 0` selects the first hole in provider order. The exterior is excluded from that count. For a multipolygon, the ring index applies to the polygon selected by `part`.

Add `"arc_vertices": [2, 4]` to either ring selector to copy vertices 2, 3 and 4 as a line. Indices are zero-based and inclusive. If the first index is higher, the selection wraps through vertex 0. The repeated closing coordinate has no separate index. The importer checks that the extracted arc is a simple open line, even if the original polygon crosses itself elsewhere. Whole-ring selections still require a valid polygon. Use the arc as a normal source line in `sections`.

Use `{"line": "ridge", "vertex": 3}` to select the fourth vertex of a named line or polygon ring before clipping. The name comes from `lines`. The line may supply only the endpoint and have no entry in `sections`.

Use `{"line": "rim", "arc_through": [87.5, 27.2]}` in `sections` to choose which side of a closed line to follow. The line is cut at the section's start and end. The assembler compares the two arcs between those cuts and keeps the closer arc with its original vertices. A hint at a cut belongs to both arcs and cannot choose between them. Without a hint, the assembler follows the provider's stored positions. On a square A–B–C–D–A, selecting vertices 3 and 4 follows D–A. Selecting 3 and 0 follows D–C–B–A.

To follow a published drainage divide across several basins, put the provider IDs for each side in `basin_groups` on a named line selector.

```json
{"divide": {"source": "basins", "member": "basins.shp",
            "id_field": "HYBAS_ID", "basin_groups": [[41, 42], [99]]}}
```

Each group selects whole polygons from the same vector layer. The importer merges the polygons within each group and takes the line they share. The groups must have no overlapping area and share one continuous, unbranched line.

### Elevation and depth contours

To trace a DEM contour, add a named selector to `lines`.

```json
{"rim": {"contour": {
  "rasters": ["dem"],
  "bounds": [71.22, 33.85, 72.81, 34.60],
  "elevation_m": 550,
  "near": [71.7, 34.3],
  "smoothing_sigma_cells": 3.24
}}}
```

List the names of the elevation files from `sources` in `rasters`. The files must share a native grid and cover the WGS84 crop (west, south, east, north). Omit `smoothing_sigma_cells` to use the original heights. When present, it is the standard deviation in native cells of a Gaussian filter applied before tracing. Include terrain around the desired line because the crop limits both smoothing and contour tracing. GDAL traces the requested height, and `near` selects the connected line closest to that point in the raster's coordinate system.

For an elevation or depth contour across the date line, give the west and east limits in signed degrees, for example `"bounds": [174, -54, -174, -46]`. This selects 174°E through 180° to 174°W. Supply aligned WGS84 raster coverage on both sides. The importer joins the native columns before smoothing and tracing. Keep `near` and join hints in signed WGS84 coordinates. This applies only to contours. Drainage domains still require increasing bounds.

For WGS84 area rasters with a global grid declared in NetCDF metadata, the reader uses that origin and spacing even for a single tile. It checks both edges of each axis before accepting a rounding difference. Tiles without a declaration must align exactly.

### Ocean climate contours

To trace an ocean contour, point a source alias at an original [World Ocean Atlas 2023](https://www.ncei.noaa.gov/access/world-ocean-atlas-2023/) one-degree or quarter-degree profile CSV.gz. This example selects the 8 °C line at 100 m depth from a temperature file.

```json
{"front": {"woa_contour": {
  "source": "temperature",
  "depth_m": 100,
  "level": 8,
  "near": [180, 43],
  "longitude_origin": 0,
  "smoothing_sigma_cells": 6
}}}
```

`depth_m` must match a published column. `level` uses the file's units. Omitting smoothing preserves missing samples. With smoothing, the Gaussian filter wraps in longitude and normalizes by the weight of valid samples. It bridges gaps only where that weight exceeds 10%. Inspect crossings near islands and coasts.

Set `longitude_origin` to `-180` for a standard world grid or `0` to trace an ocean contour continuously across the date line. This setting controls the source raster. Keep coordinate hints in standard WGS84. Recheck vertex indices if the grid, depth, level or smoothing changes.

### Boundary assembly

#### Endpoints

To end a terrain divide where it meets another line, use an endpoint such as `{"intersection": ["ridge", "coast"], "near": [40.1, 61.9]}`. Source lines and calculated terrain divides share one set of names. Give each a distinct name. The importer uses the exact crossing nearest the hint, even between two grid corners. A line used only to locate the endpoint can stay out of `sections`.

Use `nearest_divide` to start or end at the divide corner nearest a coordinate hint or source point, for example `{"nearest_divide": "TERRAIN_NAME", "near": {"line": "ridge", "vertex": 3}}`. The importer retains the corner’s grid-edge identity for routing.

A coordinate hint can choose a corner or crossing. The selected geometry supplies the endpoint. For a crossing, name the section being trimmed in `intersection`. A node or vertex selected from another source must lie on the section. The assembler rejects gaps instead of moving the section to meet an unrelated endpoint.

#### Connectors

New geodesic connectors require [explicit approval from Main](../../../../docs/geography.md#choose-and-document-sources). The importer supports three ways to connect sections.

- **Explicit geodesic.** A `geodesic` section joins two selected endpoints. For grids with different resolutions, `nearest_divide` can select a corner on each native grid. The constructor measures the connector and retains both grids.
- **Stream head.** A `flow` section follows the drainage path and adds a geodesic to the selected source point. The point can lie outside the cell traversed by the flow. The result includes the connector length.
- **Mapped junction.** To pass through a fork where streams drain to different groups, list its source node in a divide section’s ordered `via` points. Set `max_step_m` for the geodesic connections.

Connector lengths sum the WGS84 distances along the retained edges before any display split. For example, if a flow section ends before the connecting geodesic begins, its saved connector length is zero.

For `via` points, the constructor recalculates and reports the attachment points and lengths on each run. It extends the replaced interval to include any crossings of the divide by the connectors. Overlapping connections preserve the declared point order. Source endpoints and coordinates outside the replaced intervals stay unchanged.

### Crossing the date line

Keep each continuous feature in one section. For example, to follow an ocean contour from a published ridge across 180° to a depth contour, select the ocean contour with `longitude_origin: 0`. Use its two intersections as `start` and `end`. The ridge and depth contour can keep their original longitudes.

The [shared longitude helpers](../../geodesy/README.md#work-with-distances-and-paths) keep the original vertices and record whole turns separately. Each source line gets its own continuous grid. Only the retained sections must fit together on one grid. Basin overlays recover shared vertices by looking them up in the source. A crossing that was trimmed away cannot determine the sign of a retained endpoint on 180°. A route entirely on the date line uses −180° on either input grid.

For `arc_through` and contour `near` hints, the closest path must be unique. The importer compares distances in the grid’s native units. Geographic grids use neighboring copies of the hint. For a projected crop near 180° W, the importer can project a hint at 179.9° E as −180.1° so it stays beside the crop. A world grid can have candidates on both sides. Bounding boxes narrow the search. Exact squared distances to the remaining segments decide which path wins, including ties on sloping edges.

For every join, a spatial index finds pairs of edges that might meet. The importer checks those pairs using the original coordinates and integer offsets. Each contact retains its position on both source edges. This prevents a rounded intersection near a bend from moving the cut to the wrong side of the bend. After trimming, the assembler chooses one sign for each shared meridian, removes duplicate vertices and counts the remaining edges. Those counts supply the reported joins and the saved `after_edges`.

The result is one signed `LineString`. For example, the edge from `[178, 0]` to `[-179, 1]` stays intact. Rounding its latitude at 180° to a stored vertex could change which cells it crosses. The map builder handles the crossing on its target grid. The review viewer measures each section before splitting it for display. For example, 180° to 360° becomes −180° to 0° with no extra vertex. Only a half-turn whose direction cannot be expressed by either sign needs a midpoint, as in 90° to 270°.

Touching or following a meridian is fine. If an individual source or the retained route crosses both Greenwich and the date line, use a shorter selection.

For drainage, both the terrain edges retained by `output_bounds` and the finished route must fit the signed grid (−180° to +180°). The importer checks each edge before finding joins because a full projected grid cell can extend beyond the requested crop. A divide ending at +180° can meet a line recorded at −180° at the same latitude. A disconnected crop at the opposite edge cannot force the choice of sign. A published line can cross the date line beyond the selected join, including when it only locates a divide endpoint.

The full native cells of a terrain crop determine its reach. A cell that straddles 180° includes points, streams and lake areas on both sides. The importer places each whole feature on the crop’s longitude grid before projecting it into pixels. A crop that only touches 180° includes contacts recorded at either sign of 180°. OSM stream segments that meet on the date line share one sign for each shared node. A river ending there from 179° uses +180°, even if the source says −180°. When a stream follows the date line, the importer draws that stretch once on the local terrain grid. Adding an upstream way outside the grid cannot move the stretch to the opposite edge. A river that continues across the date line cannot supply a route on the signed drainage grid. Distant crossings outside the analysis and its drainage connections do not block the import. Selecting a published OSM line as a boundary still uses its original coordinates.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`build_boundary.py`](build_boundary.py) | Run the recipe, request any terrain sections, measure the joins and save the result. |
| [`recipe.py`](recipe.py) | Define section, endpoint and join choices. |
| [`sources.py`](sources.py) | Resolve files, select published lines and locate source points. |
| [`contours.py`](contours.py) | Trace elevation and ocean contours. |
| [`proximity.py`](proximity.py) | Select the nearest arc or connected contour. |
| [`assembly.py`](assembly.py) | Align longitudes, resolve intersections, trim and validate the finished line. |
| [`sections.py`](sections.py) | Define and fingerprint section measurements for review. |

The [source-import tests](../README.md#code-and-tests) cover published routes, mixed and terrain-only recipes, connectors, date-line crossings, source selection and database writes.
