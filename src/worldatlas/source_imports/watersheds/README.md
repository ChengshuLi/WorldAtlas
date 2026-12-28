# Calculate watershed sections

[Boundary recipes](../boundaries/README.md#construction-settings) use `terrains` and `drainage` to calculate divides and stream-head paths. The assembler can combine those sections with published lines in the same recipe. A route made entirely of published lines can omit both settings.

## How it works

### Drainage groups and waterways

Each terrain selects a named `drainage` definition. Terrains can use different elevation sources while sharing one set of basin and stream choices.

The drainage definition groups source basin values by where they drain. For example, `groups = {"3": [41, 42], "100": [99]}` puts basins 41 and 42 in group 3 and basin 99 in group 100. A terrain using that definition can set `interfaces = [[3, 100]]` to draw the divide between the two groups. The divide between basins 41 and 42 contributes no edges because they are in the same group. When HydroBASINS is selected, `MAIN_BAS` identifies the main basin containing the source polygon, so several polygons can have the same value.

Group IDs are local to the recipe. A stream’s group can come from the basin covering its outlet, or the recipe can name known destinations with `waterway_groups`. For example, if `A → B` reaches a fork at B and the two branches drain to groups 3 and 7, the stretch from A to B belongs to both groups. An unknown destination uses `-1` where the code needs a single label.

GDAL reads selected basin and terrain files directly from ZIP archives. When `basins` selects a `.shp` member, GDAL also reads its companion files from the archive. The provider attribute named by `basin_attribute` supplies the IDs used in `groups`. Basin lookups for terrain exits and coastal land outlets are batched, with all basin matches retained for each cell.

Before processing terrain, the constructor checks rivers that intersect the analysis areas and follows their downstream connections. Missing coordinates or an unresolved route stop the run with the relevant way and node IDs. This includes a fork with one known branch and one unresolved branch. Check source coverage, supply any missing published reaches or correct the source-backed destination references, then rerun. Unrelated waterways outside the analysis do not block construction.

If source evidence establishes that a mapped way points upstream, list its ID in the drainage definition's `reverse_waterways` and record the supporting measurements and reason in the construction record. The constructor reverses the direction for tracing while preserving the way's coordinates and source ID.

The result includes the river-crossing check, shared sections with their source way IDs, node IDs and destination groups, and unresolved or ambiguous ways within the analysis domains. Counts are for OSM ways, which can each represent only part of a river.

The mapped river can continue out into an estuary after the basin outline ends. If the river runs `A → B → C` and leaves its basin at B, the code starts at C and works back to B. It records that point and the group there. If the first basin it reaches belongs to an unknown group, the route stays unknown.

Pyosmium reads both OSM XML and PBF. ZIP members are unpacked to temporary files for the same streaming reader. For drainage tracing, the reader uses ways tagged `waterway=river` or `waterway=stream`. It merges way versions across all files before loading the referenced node coordinates. This lets a way use points supplied by another file. Shared nodes and way endpoints preserve downstream connections without turning every shape vertex into a separate graph junction. Raster seeding selects intersecting ways without clipping their geometry or downstream relationships. The shared GDAL writer passes all lines in one Arrow batch, and GDAL marks each terrain cell they touch.

### Lakes with a known outlet

A flat lake surface can send a calculated divide through the lake. When the lake has a verified downstream destination, add `lakes` to the relevant `drainage` definition. Each entry selects one polygon layer. Follow the [vector selection guide](../vector/README.md#vector-selections) for `id_field`, `member` and `layer`. Map each lake’s provider ID to the outgoing OSM way ID in `waterways`. For example, lake `A` drains through way `42`.

```json
{
  "lakes": [
    {"source": "water", "id_field": "id", "outlets": {"A": 42}}
  ]
}
```

Check the shoreline, inflows and downstream course before selecting a lake. Include all relevant waterways in the source files. The named way must leave the polygon. It may start at the shore or pass through the lake. Every mapped reach touching the lake must drain to the same group, including any other outlets. Leave a lake out if its outlets lead to different groups or the drainage is uncertain.

Terrain flow stops when it reaches the lake and inherits the outlet’s drainage group. The stream and lake masks use the same native grid. Island interiors remain terrain. This changes the calculated divide only. Map water ownership still follows the division rules.

### Terrain and flow

Choose the [default terrain source](../../../../docs/geography.md#default-sources) for the latitude and job. Record the exact catalog files and coverage in the construction.

Keep the primary grid's native cell alignment and valid heights. Fill missing cells only from the selected secondary source, bilinearly aligned to that grid. Add the cataloged height-reference offset before combining different height systems. Reject any remaining missing or non-finite elevations.

When filling ArcticDEM gaps with Copernicus GLO-30, set `height_offset` to the recipe alias for `nga-egm2008-2.5-minute-geoid`. This converts Copernicus heights from EGM2008 to ArcticDEM's WGS 84 ellipsoid reference. [ArcticDEM height reference](https://www.pgc.umn.edu/guides/stereo-derived-elevation-models/pgc-dem-products-arcticdem-rema-and-earthdem/)

Flow looks at the eight neighboring cells and chooses the steepest drop per metre. For example, a 2 m drop over 10 m is steeper than a 3 m drop over 20 m. On an axis-aligned WGS84 grid, the native longitude step gives each row one east–west distance and equal distances to both diagonals in the next row. Subtracting rounded longitudes could make equally steep slopes appear different. Exact ties keep the first neighbor in row order, from west to east within a row. For projected or rotated grids, the importer transforms each cell center to WGS84 before measuring distances. A cell at a crop edge can still drain inward. Where flow stops at the edge, a basin outline can supply the destination.

If the floor of a pit is at 3 m and water can first spill out at 5 m, the code uses 5 m for that cell in a working copy. On flat ground it follows the route it found out of the pit. Use `closed_sinks` to name places where water really stops inland, with a point and group ID for each. The point selects a grid cell and can be a source selector or a longitude and latitude pair, as in `{"point": [-25, -15], "group": 1}`. The builder applies a sink to the crops covering it and raises an error if none do. Canals and drains are available as explicit source lines for a boundary. Flow tracing uses ways tagged as rivers or streams.

For coastal terrain, `coastal_land` selects the land polygon layer, optionally by ZIP member. Use coastline-based coverage that includes islands and leaves inland water on the land side. The importer tests native terrain cell centers against those polygons and stops drainage at ocean cells and adjoining land outlets. A center on the coastline belongs to land. Mapped river destinations take precedence over basin identities at land outlets. If the basin coverage ends inland, follow the outlet's incoming flow back to the first mapped river or source-covered cells. Use their destination only when the references agree.

Check the chosen boundary against larger terrain domains when sources or construction settings change. Once that comparison passes, reuse the validated domains. An ordinary run does not perform an automatic crop-expansion search.

Each item in a terrain's `domains` is an object with `bounds` in `[west, south, east, north]` order, such as `{"bounds": [37.2, 44.5, 38.1, 45.1]}`. An optional `output_bounds` rectangle limits which edges the crop contributes. Both rectangles use WGS84 unless the domain sets `crs`. Use adjoining output areas and overlapping context to keep calculation-edge artifacts out of the assembled graph. Larger-crop validation expands the context while retaining those output areas and the native grid. Projected bounds avoid changing the extent through a round trip to longitude and latitude. Source lookups and final coordinates still use WGS84.

### Drainage near the date line

Keep drainage bounds in increasing order. The terrain edges retained by `output_bounds` and the finished route must fit between −180° and +180°. Check the full native cells along the crop edge. A projected cell can extend beyond the requested bounds and include points, streams and lake areas on both sides of 180°.

A divide ending at +180° can join a line at −180° at the same latitude. The importer keeps shared OSM nodes together and draws a stream along the date line only once on the local grid. If the required drainage path crosses the date line, the importer cannot trace it on this grid. Crossings outside the analysis area and its downstream connections do not block the calculation.

A [published boundary line](../boundaries/README.md#crossing-the-date-line) can cross 180° beyond the selected join, even when used only to locate a divide endpoint.

### Routing a terrain divide

The importer constructs the complete interface between selected drainage groups. [Boundary assembly](../boundaries/README.md#endpoints) locates each join on the original grid edges. SciPy finds the shortest connected route between the selected intersections using WGS84 edge lengths. The search includes branches and loops. Disconnected joins fail the construction. For shared drainage, both outer catchment edges remain possible routes. A catchment with identical destinations on both sides contributes no interior divide. The declared joins select the route without forcing the upstream area into one group. Repeated consecutive source coordinates appear once in the final line.

### River crossings

When the recipe includes a drainage network, the constructor checks the complete line against its mapped rivers before saving. A stream that touches the line and turns back to the same side passes. A stream that follows a calculated stretch and leaves on the opposite side counts as a crossing. If the recipe deliberately uses the river as the boundary, water can join and leave along that shared stretch. Direct crossings still count there.

For a fork confirmed by geographic evidence, list its OSM node ID in the corresponding divide section, for example `{"divide": "ridge", "reviewed_forks": [123]}`. Explain the evidence in the recipe’s `basis`. The drainage network must show two outgoing branches reaching the two groups separated by that divide.

- **Divide through the fork.** The incoming flow must approach from one side and the two outgoing branches must leave on opposite sides.
- **Divide along a terrain cell edge.** The importer leaves the divide unchanged and permits one branch to cross it at the cell edge only when all three conditions hold.
  1. The fork lies strictly inside a native terrain cell away from the crop edge. Only one incoming and two outgoing stream segments touch the cell, with no additional bends or channels.
  2. The cell drains to exactly the two selected groups. Each outgoing branch crosses directly into a neighboring cell draining only to its own group.
  3. Of the two edges where the branches exit, the selected divide section follows exactly one in full.

The report lists accepted forks under `shared_drainage_contacts`. Other crossings still fail, even along the same waterway.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`calculation.py`](calculation.py) | Calculate the requested terrain sections and check the finished route against rivers. |
| [`boundary.py`](boundary.py) | Find connected routes along native divide edges and drainage paths to stream heads. |
| [`terrain.py`](terrain.py) | Read just the needed rows and columns of a height map and fill gaps from another map. |
| [`coastline.py`](coastline.py) | Find ocean cells on the terrain grid from land polygons. |
| [`drainage.py`](drainage.py) | Pick which neighboring cell water flows to and follow it to a known destination. |
| [`lakes.py`](lakes.py) | Verify mapped lake outlets and mark their drainage destinations on the terrain. |
| [`waterways.py`](waterways.py) | Read OSM rivers and streams and trace where they drain. |
| [`basins.py`](basins.py) | Use basin outlines to tell where water goes when it leaves a terrain crop or reaches the shore. |

The [source-import tests](../README.md#code-and-tests) cover terrain coverage, stream networks, drainage, divide routing and [boundary assembly](../boundaries/README.md#code-and-tests).
