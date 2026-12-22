# Watershed boundaries

The watershed importer uses elevation maps and rivers to find where water drains in different directions. For example, where one cell drains to group 3 and the cell next to it drains to group 7, the edge between them can become part of the boundary. The construction record in Neon names the files, groups, and places to join. The importer reads the verified files from R2 and saves the finished line in Neon.

## Use

Use the shared [project environment](../../../../environment.yml) for Python, GDAL and PostgreSQL. Set `NEON_DATABASE_URL` and configure R2 credentials as described in the [source-import instructions](../README.md). Then run:

```bash
worldatlas-import \
  --recipe CONSTRUCTION_ID \
  --cache-dir /absolute/path/to/worldatlas-work/inputs
```

The command reads `atlas.construction_records` and looks up each source ID in `atlas.source_assets`. It verifies each input file against the cataloged size and SHA-256.

The importer checks the joins and river crossings before saving the finished line to `atlas.source_features` in one transaction. The construction links to the raw inputs through `atlas.construction_sources`. A failed calculation or invalid geometry leaves the existing boundary unchanged. Map building uses the saved line when it divides the rule's scope. The JSON result reports catalog lookup, source verification, construction phases and database-write times. R2 transfer time is reported separately from local file verification.

The current construction IDs are `caucasus-boundary-construction` and `ural-boundary-construction`. Their editable geographic choices and exact source selections are in `atlas.construction_records`.

## How it works

### Construction settings

Set the record's method to `watershed_boundary`. Put the geographic reasoning and supporting measurements in its `basis` column. The construction arguments specify inputs to the calculation and catalog links for supporting evidence.

- `feature_id`: the ID of the editable boundary.
- `sources`: file names used in the recipe, mapped to catalog source IDs.
- `lines`: one selector per named line. Select a vector feature by provider ID, the shared edge of two basin groups, a GeoJSON feature by position, an OSM way or river relation, an elevation contour or a World Ocean Atlas contour.
- `terrains`: primary and secondary elevation sources, height conversion, analysis domains, the name of a drainage definition and the group pairs whose divides are needed.
- `drainage`: named definitions of basin sources, the provider field that identifies each basin, and how to group basins by destination. Each definition can also select waterways, correct their directions, supply known stream destinations and select lakes with verified outlets.
- `sections`: the final ordered source lines, calculated divides, drainage paths or explicit geodesic connectors.
- `joins`: geographic anchors for choosing actual intersections between sections.
- `start` and `end`: the geographic points where the boundary begins and ends. Select coordinates, an OSM node, a named line vertex, an intersection, or a divide corner.

When selecting an OSM river relation, give its relation ID and the member role, such as `main_stream`. The reader joins the ways at shared OSM nodes and starts the coordinate list at the endpoint with the lower node ID. To end the actual boundary at a particular OSM point, use a selector like `{"source": "river", "node": 241464871}`. The boundary assembler puts the selected section in order from its first join to its last join or endpoint.

For a vector feature, use `{"source": "ranges", "id_field": "Name", "source_feature_id": "Main Range"}`. As with [selected vector features](../vector/README.md), use `@fid` for a native feature ID and specify `member` for a dataset inside a ZIP or `layer` for a named layer. The reader uses WGS84 longitude and latitude and drops heights and measures. Use `part` for the zero-based provider component of a multipart feature.

Set `exterior: true` to follow the outside ring of the selected polygon. To follow one hole, set `interior_ring` instead. For example, `"interior_ring": 0` selects the first hole in provider order. The exterior is excluded from that count. For a multipolygon, the ring index applies to the polygon selected by `part`.

Add `"arc_vertices": [2, 4]` to either ring selector to copy vertices 2, 3 and 4 as a line. Indices are zero-based and inclusive. If the first index is higher, the selection wraps through vertex 0. The repeated closing coordinate has no separate index. The importer checks that the extracted arc is a simple open line, even if the original polygon crosses itself elsewhere. Whole-ring selections still require a valid polygon. Use the arc as a normal source line in `sections`.

Use `{"line": "ridge", "vertex": 3}` to select the fourth vertex of a named line or polygon ring before clipping. The name comes from `lines`. The line may supply only the endpoint and have no entry in `sections`.

Use `{"line": "rim", "arc_through": [87.5, 27.2]}` in `sections` to choose which side of a closed line to follow. The line is cut at the section's start and end. The hint selects the arc it is closest to, and the arc keeps its source vertices between those endpoints. Without a hint, the assembler takes the section between the two positions in the provider's stored vertex order.

To follow a published drainage divide across several basins, put the provider IDs for each side in `basin_groups` on a named line selector.

```json
{"divide": {"source": "basins", "member": "basins.shp",
            "id_field": "HYBAS_ID", "basin_groups": [[41, 42], [99]]}}
```

Each group selects whole polygons from the same vector layer. The importer merges the polygons within each group and takes the line they share. The groups must have no overlapping area and share one continuous, unbranched line. Use that line in `sections` and set its joins the same way as for a line selected by provider ID.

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

List the names of the elevation files from `sources` in `rasters`. The files must share a native grid and cover the WGS84 crop (west, south, east, north). Omit `smoothing_sigma_cells` to use the original heights. When present, it is the standard deviation in native cells of a Gaussian filter applied before tracing. Include terrain around the desired line because the crop limits both smoothing and contour tracing. GDAL traces the requested height, and `near` selects the connected line closest to that point in the raster's coordinate system. Use the named line in `sections` and choose its joins the same way as for a vector line.

For an elevation or depth contour across the date line, give the west and east limits in signed degrees, for example `"bounds": [174, -54, -174, -46]`. This selects 174°E through 180° to 174°W. Supply aligned WGS84 raster coverage on both sides. The importer joins the native columns before smoothing and tracing. Keep `near` and join hints in signed WGS84 coordinates. This applies only to contours. Drainage domains still require increasing bounds.

For WGS84 area rasters with a global grid declared in NetCDF metadata, the reader uses that origin and spacing even for a single tile. It checks both edges of each axis before accepting a rounding difference. Tiles without a declaration must align exactly.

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

Optional `evidence_sources` is a list of catalog source-ID strings supporting geographic review. They are linked to the boundary but are not downloaded during construction. Files read by the calculation belong in `sources`.

Each terrain selects one definition by name. For example, the Ural recipe's `arctic`, `copernicus`, and `spring` terrains all set `"drainage": "ural"`. They use different elevation settings and share the basin and stream choices stored once under `drainage.ural`. A terrain that needs different basin or stream data can select a different definition in the same recipe.

The drainage definition groups source basin values by where they drain. For example, `groups = {"3": [41, 42], "100": [99]}` puts basins 41 and 42 in group 3 and basin 99 in group 100. A terrain using that definition can set `interfaces = [[3, 100]]` to draw the divide between the two groups. The divide between basins 41 and 42 contributes no edges because they are in the same group. When HydroBASINS is selected, `MAIN_BAS` identifies the main basin containing the source polygon, so several polygons can have the same value.

Group IDs are local to the recipe. A stream’s group can come from the basin covering its outlet, or the recipe can name known destinations with `waterway_groups`. For example, if `A → B` reaches a fork at B and the two branches drain to groups 3 and 7, the stretch from A to B belongs to both groups. An unknown destination uses `-1` where the code needs a single label.

When `basins` selects a Shapefile in a ZIP, GDAL opens the selected `.shp` member and reads its companion files inside the archive. The provider attribute named by `basin_attribute` supplies the IDs used in `groups`. Basin lookups for terrain exits and coastal land outlets are batched, with all basin matches retained for each cell.

Terrain readers also open selected ZIP members through GDAL. GeoJSON readers stream selected members through Python's ZIP library.

Before processing terrain, the constructor checks rivers that intersect the analysis areas and follows their downstream connections. Missing coordinates or an unresolved route stop the run with the relevant way and node IDs. This includes a fork with one known branch and one unresolved branch. Correct the raw data or the source-backed destination references and rerun. Unrelated waterways outside the analysis do not block construction.

If source evidence establishes that a mapped way points upstream, list its ID in the drainage definition's `reverse_waterways` and record the supporting measurements and reason in the construction record. The constructor reverses the direction for tracing while preserving the way's coordinates and source ID.

The result includes the river-crossing check, shared sections with their source way IDs, node IDs and destination groups, and unresolved or ambiguous ways within the analysis domains. Counts are for OSM ways, which can each represent only part of a river.

The mapped river can continue out into an estuary after the basin outline ends. If the river runs `A → B → C` and leaves its basin at B, the code starts at C and works back to B. It records that point and the group there. If the first basin it reaches belongs to an unknown group, the route stays unknown.

Pyosmium reads both OSM XML and PBF. ZIP members are unpacked to temporary files for the same streaming reader. For drainage tracing, the reader uses ways tagged `waterway=river` or `waterway=stream`. It merges way versions across all files before loading the referenced node coordinates. This lets a way use points supplied by another file. Shared nodes and way endpoints preserve downstream connections without turning every shape vertex into a separate graph junction. Raster seeding selects intersecting ways without clipping their geometry or downstream relationships. The shared GDAL writer passes all lines in one Arrow batch, and GDAL marks each terrain cell they touch.

### Lakes with a known outlet

A flat lake surface can send a calculated divide through the lake. When one mapped river or stream drains the lake, add `lakes` to the relevant `drainage` definition. Each entry selects one vector layer. Map each lake’s provider ID to the outgoing OSM way ID in `waterways`. For example, lake `A` drains through way `42`.

```json
{
  "lakes": [
    {"source": "water", "id_field": "id", "outlets": {"A": 42}}
  ]
}
```

Check the shoreline, inflows and downstream course before selecting a lake. Include all relevant waterways in the source files. The importer checks that the named way leaves the polygon, that no other mapped stream leaves it and that all touching reaches agree on one destination. A way may start at the shore or pass through the lake. Leave lakes with uncertain or multiple outlets out of this selection.

Terrain flow stops when it reaches the lake and inherits the outlet’s drainage group. The stream and lake masks use the same native grid. Island interiors remain terrain. This changes the calculated divide only. Map water ownership still follows the division rules.

### Terrain and flow

Use the provider's 10 m ArcticDEM mosaics where available and Copernicus GLO-30 elsewhere. Copernicus also fills missing ArcticDEM heights after height conversion. Construction records select exact catalog assets and coverage.

Keep the primary grid's native cell alignment and valid heights. Fill missing cells only from the selected secondary source, bilinearly aligned to that grid. Add the cataloged height-reference offset before combining different height systems. Reject any remaining missing or non-finite elevations.

When filling ArcticDEM gaps with Copernicus GLO-30, set `height_offset` to the recipe alias for `nga-egm2008-2.5-minute-geoid`. This converts Copernicus heights from EGM2008 to ArcticDEM's WGS 84 ellipsoid reference. [ArcticDEM height reference](https://www.pgc.umn.edu/guides/stereo-derived-elevation-models/pgc-dem-products-arcticdem-rema-and-earthdem/)

Flow looks at the eight neighboring cells and chooses the steepest drop per metre. For example, a 2 m drop over 10 m is steeper than a 3 m drop over 20 m. Distances are measured on WGS84 and calculated for several sets of rows in parallel. A cell at a crop edge can still drain inward. Where flow stops at the edge, a basin outline can supply the destination.

If the floor of a pit is at 3 m and water can first spill out at 5 m, the code uses 5 m for that cell in a working copy. On flat ground it follows the route it found out of the pit. Use `closed_sinks` to name places where water really stops inland, with a point and group ID for each. The builder applies a sink to the crops covering it and raises an error if none do. Canals and drains are available as explicit source lines for a boundary. Flow tracing uses ways tagged as rivers or streams.

For coastal terrain, `coastal_land` selects the land polygon layer, optionally by ZIP member. Use coastline-based coverage that includes islands and leaves inland water on the land side. The Ural recipe uses the same OpenStreetMap land polygons as the physical map. The importer tests native terrain cell centers against those polygons and stops drainage at ocean cells and adjoining land outlets. A center on the coastline belongs to land. Mapped river destinations take precedence over basin identities at land outlets. If the basin coverage ends inland, follow the outlet's incoming flow back to the first mapped river or source-covered cells. Use their destination only when the references agree.

Check the chosen boundary against larger terrain domains when sources or construction settings change. Once that comparison passes, reuse the validated domains. An ordinary run does not perform an automatic crop-expansion search.

Each item in a terrain's `domains` is an object with `bounds` in `[west, south, east, north]` order, such as `{"bounds": [37.2, 44.5, 38.1, 45.1]}`. An optional `output_bounds` rectangle limits which edges the crop contributes. Both rectangles use WGS84 unless the domain sets `crs`. Use adjoining output areas and overlapping context to keep calculation-edge artifacts out of the assembled graph. Larger-crop validation expands the context while retaining those output areas and the native grid. Projected bounds avoid changing the extent through a round trip to longitude and latitude. Source lookups and final coordinates still use WGS84.

### Boundary assembly

Construct the complete interface between selected drainage groups. Shapely finds intersections in batches and retains the original grid-edge IDs. SciPy finds the shortest connected route between the selected intersections using WGS84 edge lengths. The search includes branches and loops. Disconnected joins fail the construction. For shared drainage, both outer catchment edges remain possible routes. A catchment with identical destinations on both sides contributes no interior divide. The declared joins select the route without forcing the upstream area into one group. Repeated consecutive source coordinates appear once in the final line.

A stream-head connection follows a real drainage path and adds a geodesic to the exact selected source point. The result includes the connector length. The source point need not fall in the cell traversed by raster drainage. Explicit connectors are construction choices, assembled with the other sections in one pass. This also supports a selected mapped junction where streams assigned to different groups meet. List its source node in a divide section's ordered `via` points and set `max_step_m` for the geodesic connections. Attachments are derived from the current ordered divide, extending the replaced interval to enclose connector crossings of that divide. Nearby overlapping connections retain their declared point order. Source endpoints and coordinates outside the replaced intervals stay unchanged. The result includes the calculated attachments and lengths. The constructor recalculates the attachments on each run.

Before saving, the constructor checks the complete line against the mapped rivers. A stream that touches the line and turns back to the same side passes. A stream that follows a calculated stretch and leaves on the opposite side counts as a crossing. If the recipe deliberately uses the river as the boundary, water can join and leave along that shared stretch. Direct crossings still count there. A mapped fork named in a divide section’s `via` can pass when its branches lead to the two groups being separated, one on each side. Explain why the fork was selected in the recipe’s `basis`. The result lists the approved contacts under `shared_drainage_contacts`.

Where source grids have different native resolutions, a connector endpoint can select the nearest divide corner to a geographic anchor: `{"nearest_divide": "TERRAIN_NAME", "near": {"point": [longitude, latitude]}}`. The constructor measures the connector and retains both native grids. The same `nearest_divide` selection can start or end a boundary directly on a divide; its grid-edge identity is retained for routing.

To end a terrain divide where it meets another line, use an endpoint such as `{"intersection": ["ridge", "coast"], "near": [40.1, 61.9]}`. The names can refer to source lines or calculated terrain divides. The importer uses the exact crossing nearest the hint, even between two grid corners. A line used only to locate the endpoint can stay out of `sections`.

An explicit point endpoint cuts its source line at the nearest position and retains the exact chosen endpoint coordinate. Use a geodesic section for a deliberate connection between separated source sections.

### Crossing the date line

Keep each continuous feature in one section. For example, to follow an ocean contour from a published ridge across 180° to a depth contour, select the ocean contour with `longitude_origin: 0`. Use its two intersections as `start` and `end`. The ridge and depth contour can keep their original longitudes.

The constructor aligns source lines and geodesic connectors before intersecting and trimming them. At the same latitude, 0° and 360° identify the same point, as do −180° and +180°. A real gap still needs a justified connector. The constructor splits the finished line only where it crosses 180°, saving ordered GeoJSON parts with equal latitudes at +180° and −180°.

Touching or following a meridian is fine. If a construction crosses both Greenwich and the date line, use a shorter source selection. Native drainage divides and flow paths require the signed terrain grid.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`build_boundary.py`](build_boundary.py) | Read settings, call the functions, and save the result. |
| [`contours.py`](contours.py) | Read ocean profiles and trace contours on ocean and elevation grids. |
| [`terrain.py`](terrain.py) | Read just the needed rows and columns of a height map and fill gaps from another map. |
| [`coastline.py`](coastline.py) | Find ocean cells on the terrain grid from land polygons. |
| [`drainage.py`](drainage.py) | Pick which neighboring cell water flows to and follow it to a known destination. |
| [`lakes.py`](lakes.py) | Verify mapped lake outlets and mark their drainage destinations on the terrain. |
| [`waterways.py`](waterways.py) | Read OSM rivers and streams and trace where they drain. |
| [`basins.py`](basins.py) | Use basin outlines to tell where water goes when it leaves a terrain crop or reaches the shore. |
| [`sources.py`](sources.py) | Select source lines and points and resolve the files needed by each reader. |
| [`boundary.py`](boundary.py) | Choose a connected route along cell edges and join it to the other boundary sections. |
| [`worldatlas.source_assets`](../../source_assets/README.md) | Look up catalog IDs and verify input files. |
| [`../shared/storage.py`](../shared/storage.py) | Validate and save geometry with its construction reference. |

Start with `watershed_boundary()` in `build_boundary.py` to follow the work in code. It reads the files, prepares the terrain, works out where water goes, and joins the boundary sections. Its typed arguments describe the construction fields that Neon checks.

Each test file covers a distinct responsibility:

| File | What it verifies |
| --- | --- |
| `test_contours.py` | Elevation and ocean contours, missing samples, smoothing, intersections and date-line crossings. |
| `test_terrain.py` | Native cell alignment, missing heights, secondary data and height conversion. |
| `test_drainage.py` | Flow directions, flat terrain, distances, known/shared/unknown destinations and cycles. |
| `test_lakes.py` | Outlet direction, ambiguous drainage, island holes and conflicting destinations. |
| `test_waterways.py` | OSM versions and connections, missing routes, river seeds and the crossing check. |
| `test_basins.py` | Basin identities, source coverage and coastal outlet classification. |
| `test_sources.py` | Exact source-feature selection, archive access and river-relation order. |
| `test_boundary.py` | Connected routes, joins, geographic connections and final geometry. |
| `test_build_boundary.py` | The steps working together, shared and distinct drainage definitions, early failures, database writes and rollback. |

Follow the [database test setup](../../../../database/README.md#tests) to make PostgreSQL and `pg_jsonschema` available. Then run all source-import tests:

```bash
python .github/scripts/run_tests.py --suite source_imports
```

The runner creates a disposable database for the SQL, source-link and rollback tests.
