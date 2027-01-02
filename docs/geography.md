# Geographic divisions

## Plan the division

Base every division on geography and geology alone. Exclude current and historical ownership, administration, claims and political borders.

### Who owns what

- **Main** coordinates work across parents, maintains shared tools and independently reviews and integrates the results. At the start of a level, Main supplies the approved base build, physical grid, parent IDs and target level. Integration can renumber children, so Main checks each worker branch against the approved hierarchy.
- **Each worker** owns the geography inside its assigned parent through handoff. Choose sources, edit the rules on your branch, build the map, inspect it and correct errors. Keep the approved parent and physical grid fixed. Resolve routine choices yourself and keep progress in your chat. Bring issues that require shared changes to Main and continue unaffected work.
- **The user** [approves the integrated map](data-strategy.md#research-cell-review-publication-and-rivers) before publication or use as the base for the next level.

The instructions below address the worker unless they name Main. Run branch and catalog commands through `WorldAtlas-work/analysis/tools/run-worker.py` using the [assigned connections](../database/README.md#geography-worker-access).

### Work in three phases

Number reviewable passes consecutively from 1 across all three phases, including after a base or importer change. Trials and visual rerenders do not advance the pass number.

1. **Granularity exploration.** For each assigned parent, [identify what separates its children](#choose-what-separates-the-children). Decide which waters belong with adjacent land and which [merit children of their own](#when-water-becomes-its-own-division). Use the shared Phase 1 viewer to compare a few plausible subdivisions side by side at the same scale. See `WorldAtlas-work/analysis/tools/granularity-review/README.md` for instructions. Color each proposed extent where geographic evidence supports it. Leave uncertain areas gray. A point alone cannot establish an extent.

   Give each option’s child count, [proposed names](#name-the-divisions), defining physical features and tradeoffs. Recommend one. Explain what a coarser split would combine and which distinctions belong one level down. Challenge any large remainder that groups unrelated features. Test whether the hardest proposed boundary has a credible source before committing to the split.

   Main compares proposals across parents using a representative division at the same level. Aim for comparable geographic distinctions without imposing a common child count.

2. **Initial division.** Once the child count, names and broad extents are settled, follow the [subdivision recipe](#subdivision-recipe) to assign land and water.

   Main tests integration with the first completed parent at each new level and resolves any shared tooling issues early.

3. **Refinement.** [Review the complete division](#review-the-map-and-the-cells), correct geographic errors and simplify the rules. If a better physical explanation changes which children belong together, revisit the proposal before refining more segments. Main follows progress in the worker chats. When attempts stall, Main independently compares the alternatives and identifies the next test or decision. You apply any correction and review the result in your next pass.

### Choose what separates the children

Decide which physical features belong together before choosing a dataset, threshold or assignment rule. Look ahead [one level](data-strategy.md#geographic-hierarchy). If a proposed boundary cuts through a coherent smaller unit, explain the split or revise the proposal. If the approved parent already cuts it, raise that decision with Main.

**Land.** Match the boundary to the feature at this scale. A drainage divide separates catchments. A range front separates mountains from a plain. A river channel separates banks. For example, draining toward the same river does not establish that two plains belong together. Check the terrain and the extent of each plain.

**Coastal and inland water.** When sharing water between adjacent land areas, start with proximity to eligible shores. Check enclosing banks, headlands, islands and passages. If proximity cuts a sheltered bay off from its shores, compare keeping it together. Opposite shores can share a basin even when the seabed suggests a different split. Exclude cultural and economic ties from boundary decisions.

**Open ocean.** Within the established parent, compare options in this priority order. If a lower priority better explains the division at this scale, say where and why.

1. **Seafloor geography.** Start with basin floors, ridges, rises, trenches, plateaus and shelves. Compare relief with geological provinces. Decide whether the boundary follows a crest, a slope or a geological contact. For example, the Mid-Atlantic Ridge separates basin systems on its two sides.
2. **Physical oceanography.** Where the seafloor gives little separation, look for persistent fronts, currents or water masses. Check whether a temperature or salinity contrast persists at nearby depths.
3. **Marine biogeography.** Use published ecological provinces where the distribution of marine life gives the stronger geographic division. Check the coverage of shelf and open-ocean classifications at their meeting points.

These priorities guide the choice of feature. The [default sources](#default-sources) identify where to obtain it. For example, Sarma et al. (2013, §2.1 and Figure 1) give the geographic basis for dividing the Indian Ocean at 18°S. The Indian Ocean Tuna Commission grid supplies the exact line.

### When water becomes its own division

Under the six land continents, **Area is the highest rank for a water-only child**. At each level, decide whether the water belongs with adjacent land, joins a larger water unit or merits a child of its own. A name or published outline alone cannot settle that choice.

Rivers remain part of adjacent geographic divisions at every level. Do not create separate water-only children for river channels.

1. **Identify the whole feature.** Compare the water in the parent with the relevant [source outlines](#default-sources). Look beyond those outlines for connected waters, including estuaries and broad river reaches. Consider unnamed lakes and reservoirs too. Trace inlets to where they open and look for barriers between pools. Account for overlapping waters only once.

2. **Find where each part belongs.** Check both sides of parent boundaries. A small share can belong with its shore, as the western shallows of Lake Athabasca do with the Peace–Athabasca Delta. A continuous shelf or passage can also unite parts of different named seas. If a different parent boundary better fits the geography, show Main the alternatives and affected cells. Main obtains user approval and coordinates the [upstream change](#after-an-upstream-change) first.

3. **Choose the rank.** Compare the whole body with similar waters worldwide, then judge each proposed unit by what it actually contains. A Location can represent one local feature. A Province groups distinct local waters. An Area brings together systems that warrant their own Provinces. Compare units of the same rank and explain any unusually large or small extent.

   For a Province or Area, describe the likely subdivisions and what separates them. Count only distinctions within the proposed unit. For example, the Caspian’s major basins cross several parents, so they cannot justify an Area on each shore.

4. **Check consistency across parents.** When several portions of one body merit separate units, each must rank below the geographic scale of the whole. Main checks that the proposed units use the same rank unless the user approves an exception. A fringe absorbed into a neighboring unit has no separate rank.

### Name the divisions

Apply these principles in priority order when proposing names. Revisit them when boundaries change.

1. **Match the geography.** Choose a name that describes the area the division actually covers. Check what it includes and leaves out.
2. **Prefer established usage.** Use the conventional geographic name and directional terms when they fit the extent.
3. **Make each name clear and unambiguous on its own.** Read it with the parent hidden. If it could reasonably mean another place, work the location into the name. Use parentheses only as a last resort. Main checks existing and proposed names together in a worldwide list at the same level during exploration and rechecks additions and renames at integration.
4. **Keep it short.** Choose the shortest name that meets the first three principles.

### Subdivision recipe

Follow the [Neon naming conventions](../database/README.md#naming-geography-records) when creating recipes, features, rules and targets.

For a parent with land, use these four stages in order. Skip stages with no eligible cells. Set `unassigned_only=true` on `nearest_land` and `nearest_water` so they fill only gaps left by earlier stages. See the [build guide](../src/worldatlas/map_build/README.md#inside-one-parent-division) for execution order and the additional water rules used for World.

1. **Establish child boundaries, water extents and anchor islands.** Keep an anchor only when it materially improves the assignment of the island itself or its satellites.
   - **Assigning water explicitly.** Use `assign_area` with a published `scope_area` to give a whole body of water to one child, whether mixed or water-only. To split a specific basin, use `divide_area` with its `scope_area`, a boundary and labels. Without a scope the rule covers all water in the parent. Set `physical_class=water`, `unit=cell` and `unassigned_only=false` so the rule runs before shore assignments and leaves island land untouched. For a sea, set `marine_only=true` to exclude inland water beneath the outline. Resolve conflicting claims within a step at their source.
   - **Preserving earlier water assignments.** In finer divisions, establish explicit water extents before sharing water by shore. Only the [four World ocean assignments](data-strategy.md#water-rules) deliberately follow shore assignments. To protect an explicit river, lagoon or channel, refine the broader sea’s scope or use `unassigned_only=true` on the sea rule when the parent has no `nearest_basin_water` or `nearest_coastal_water` rules. Both run before a water fill and can change which cells `connected_to` reaches even when the polygons do not overlap.
   - **Dividing a landmass.** [Choose the land scope](#choose-the-land-scope) and use `divide_area` with `unit=cell`. Give each resulting piece containing selected land a [source-derived label point](../src/worldatlas/source_imports/vector/README.md#vector-selections). For each whole coastal anchor, select the island in the same rule and label it. A label alone does not select land.
   - **Separating island groups.** When a documented boundary separates groups of whole islands, use `divide_area` with `unit=component`. Check [how the rule assigns islands crossed by the boundary](../src/worldatlas/map_build/division/README.md#boundary-cuts-and-assignments). Set `unassigned_only=true` to preserve earlier mainland and anchor assignments. Use a [boundary envelope](../src/worldatlas/map_build/division/README.md#boundary-envelopes) only when the line’s own extent covers the intended islands. Compare with `nearest_land` and inspect islands along all four edges. Never extend a line just to enlarge its scope.
   - **Assigning anchors without a boundary.** Group the anchors by child and use one `assign_area` rule per child with `unit=component`. Use `scope_landmass` to include the whole island within its coastline.

2. **Assign remaining islands with `nearest_land`.** For each dry component, [find the nearest eligible shore](../src/worldatlas/map_build/land/README.md#how-it-works) using the whole component. Only its unassigned cells go to that shore’s owner. Explicitly reuse mainland and anchor scope points as [distance references](../src/worldatlas/map_build/division/README.md#land-selectors). Omit a reference only if comparing both outcomes shows that its exclusion improves satellite assignments.

3. **Share unassigned water in named seas with `nearest_basin_water`.** For each World basin with unassigned water and eligible bordering shores in the parent, reuse its S-130 `scope_area` in a separate rule with `unassigned_only=true`. Only children bordering the basin compete. The search includes [all their eligible shores](../src/worldatlas/map_build/water/README.md#which-cells-and-shores-each-rule-uses), even those outside the basin.

4. **Fill remaining water with `nearest_water`.** Build with the [default water search](../src/worldatlas/map_build/water/README.md#remaining-water) first. Review what it added to each child, including mixed children. Watch for sea water extending behind spits, into lagoons or up rivers. If the banks should decide a whole gap, select shore priority, rebuild and check the result. If the sea should stop partway through, establish the supported geographic limit earlier.

For a water-only parent, use published child extents with `assign_area` or a supported dividing line with `divide_area`. If both are needed, explain which waters the line alone cannot divide correctly. Check gaps, overlaps and connectivity across 180°.

### Choose the land scope

For each [landmass and its dry components](../src/worldatlas/map_build/physical/README.md#physical-connectivity) within the parent, start at priority 1. Move down only when geographic evidence rules out the higher priorities. One rule can use different scopes for different landmasses.

- **Priority 1 — `scope_landmass` (default).** Apply the boundary to all dry land on the landmass, including inland islands. If the [boundary cut](../src/worldatlas/map_build/division/README.md#boundary-cuts-and-assignments) splits an island that belongs on one side, check the banks and channels and correct any routing error before changing scope.
- **Priority 2 — `scope_component` + `nearest_land`.** If the boundary should apply only to the mainland, select the mainland dry components and let the nearest eligible shore determine island ownership.
- **Priority 3 — `scope_component` + `scope_area` + `nearest_land`.** If proximity misassigns islands in specific lakes or river reaches, add source polygons for those waters to the same mainland `divide_area` rule. Use as few polygons as possible. Leave other islands to `nearest_land`. Check for holes and partial coverage. Use the [exterior ring](../src/worldatlas/source_imports/vector/README.md#vector-selections) when the whole lake extent is intended.

If none fits, revisit the boundary and its sources. Do not preassign inland islands with `assign_area` before a mainland cut.

## Choose and document sources

1. **Choose and cite sources.** Start with the [default dataset and edition](#default-sources) for the job. Check your branch for an existing feature or recipe. Before a saved import, [register or reuse each file](../src/worldatlas/source_assets/README.md#register-a-raw-source) and cite the returned ID. A local file alone cannot support a handoff. If the dataset is missing, ask Main to [register it and synchronize the branches](../src/worldatlas/source_assets/README.md#add-a-dataset).

2. **Compare complete routes.** Try a continuous source arc or a shared edge of basin groups before stitching short segments. Group repeated problems by cause and test a replacement across the affected stretches. Compare alternatives at the same scale. Prefer fewer sources and segments for equally good geography. Explain where you draw the line through a gradual transition.

3. **Prove each source exception.** Test the exception and the strongest applicable default against independent evidence for the feature at this scale. Check the origin of that evidence. Two products can agree because both reuse the same survey. A finer survey can reveal a real error, but a closer fit to its line alone cannot justify an exception.

   Keep the default if the evidence is inconclusive. If it lacks coverage, document the gap and check the alternative against the physical grid. Limit the exception to the stretch it improves. In the viewer, record the default tested, what it misses and the substantial geographic improvement.

4. **Reject geodesic connectors by default.** A gap between chosen endpoints, fewer segments or faster builds cannot justify a connector. Try other junctions, published sources and supported calculations. Never follow an unrelated feature or tune parameters solely to avoid a connector.

   A rare exception requires Main’s explicit approval. Map the proposed connector, its source-derived endpoints, its length and the strongest alternative. Main must independently verify that no geographically sound continuous route exists and that physical evidence supports the short, reproducible crossing. If either conclusion is uncertain, reject it.

### Default sources

Match the [dataset and source IDs](../src/worldatlas/source_assets/README.md#datasets-and-sources) and, when specified, the filename inside the archive.

For a [vector selection](../src/worldatlas/source_imports/vector/README.md#vector-selections), verify that the chosen ID matches exactly one feature in the layer. If a Shapefile lacks a unique attribute, use `@fid` for the native feature ID and recheck it when the file changes.

The viewer uses the three lookup columns to suggest defaults. Verify the job, edition, coverage and physical feature. If an expected default fails to match, compare the saved source ID and checksum with the [shared catalog](../src/worldatlas/source_assets/README.md#find-and-reuse-a-file). Check the selected layer and each file’s role in the recipe. Correct mistakes in your selection or notes. Send errors in shared catalog records or viewer logic to Main. A shared publisher alone cannot establish a match.

Main maintains this table, keeps job IDs stable and separates alternative code spans with commas. A `*` matches any sequence of characters. A dash skips the archive filename check.

| Job ID | Default source | Dataset ID in Neon and R2 | Source ID pattern | Archive filename | Job and selection guidance |
| --- | --- | --- | --- | --- | --- |
| `landform` | [Named Landforms of the World v3](https://www.arcgis.com/home/item.html?id=882f24d8ea3244eaab0bc0050937374a) | `esri/named-landforms-v3` | `esri-named-landforms-v3-*` | — | Follow the published edge of a broad mountain system, plateau, plain or basin. |
| `mountain-range` | [GMBA Mountain Inventory v2 Standard](https://www.earthenv.org/mountains) | `gmba/mountain-inventory-v2` | `gmba-mountain-inventory-v2-standard-3d67de8143be`, `gmba-v2-standard-basic` | `GMBA_Inventory_v2.0_standard.shp`, `GMBA_Inventory_v2.0_standard_basic.shp` | Follow the outer edge of a specific named range or subrange. Select by `GMBA_V2_ID`, check the name and parent range, and compare the edge with relief. Prefer the full Standard file. Basic contains the same outlines for the smallest units. |
| `submarine-province` | [Hasterok et al. Global Tectonics](https://github.com/dhasterok/global_tectonics/tree/6cdcbf021178e9adf65e7f9c3d77c5497a976bf4), revision `6cdcbf0` | `hasterok/global-tectonics` | `hasterok-global-tectonics-6cdcbf0-original` | `global_gprv.shp`, `plate_boundaries.shp` | Use `id` for provinces and `feature_id` for plate contacts when unique. Check the province name in `prov_name`. Buried geology can differ from visible relief. |
| `igneous-province` | [EarthByte Large Igneous Provinces v2](https://www.earthbyte.org/gplates-2-5-software-and-data-sets/), Johansson et al. (2018) | `hasterok/global-tectonics` | `hasterok-global-tectonics-6cdcbf0-original` | `Johansson_etal_2018_EarthByte_LIPs_v2.shp` | Select each feature by `FEATURE_ID` in `polygon_data/`. Many features share a `NAME`. Check offshore margins against geology and seafloor relief. |
| `submarine-landform` | [IHO–IOC GEBCO Gazetteer of Undersea Feature Names](https://www.gebco.net/data-products/undersea-feature-names) | `gebco/undersea-feature-names` | `*` | — | Find ridges, trenches, plateaus and basins by name or GEBCO ID. Some records contain only a point. Check lines against seafloor relief. |
| `bathymetry` | [GEBCO 2026 Grid](https://www.gebco.net/data-products-gridded-bathymetry-data/gebco2026-grid), 15″ | `gebco/grid-2026` | `gebco-2026-*` | — | Use seafloor depths to check relief or derive a basin divide or depth contour. Justify the chosen feature and settings. Check that the route follows the intended ridge or slope. |
| `fracture-zone` | [Global Seafloor Fabric (GSFML)](https://gsfml.earthbyte.org/SF/index.html), 2015-06-10 | `earthbyte/global-seafloor-fabric` | `earthbyte-gsfml-seafloor-fabric-20150610-a0c0d64b35b9` | `GSFML_SF_FZ_JW.shp`, `GSFML_SF_FZ_KM.shp`, `GSFML_SF_FZ_MC.shp`, `GSFML_SF_FZ_RM.shp` | Select a fracture zone by `ID` when unique in the chosen layer. Check the trace against seafloor relief and use the GEBCO Gazetteer to confirm named features. |
| `ocean-climate` | [NOAA World Ocean Atlas 2023](https://www.ncei.noaa.gov/access/world-ocean-atlas-2023/), 1991–2020, ¼° | `noaa-ncei/world-ocean-atlas-2023` | `noaa-woa23-1991-2020-*-025deg-*` | — | Trace long-term temperature or salinity with `woa_contour`. Justify depth, threshold and smoothing. |
| `drainage-divide` | [HydroBASINS v1 (standard v1c)](https://www.hydrosheds.org/products/hydrobasins) | `hydrosheds/hydrobasins-v1c` | `hydrosheds-hydrobasins-*` | — | Follow shared catchment edges. Match the region and basin level. |
| `river` | [OpenStreetMap waterways](https://wiki.openstreetmap.org/wiki/Relation:waterway) | `osm/relation-snapshots`, `osm/way-snapshots`, `osm/waterways` | `osm-*` | — | Follow the natural river centerline. Prefer a waterway relation’s `main_stream` members or use connected river ways. Check the channel at forks, islands and reservoirs against mapped water and imagery. |
| `canal` | [OpenStreetMap waterways](https://wiki.openstreetmap.org/wiki/Waterways) | `osm/way-snapshots`, `osm/relation-snapshots` | `osm-*` | — | Check the canal name and `waterway=canal` tag. Select connected ways by ID or relation members by relation ID and role. |
| `terrain-south` | [Copernicus DEM GLO-30](https://dataspace.copernicus.eu/explore-data/data-collections/copernicus-contributing-missions/collections-description/COP-DEM), edition `2023_1` | `copernicus-dem/glo30` | `copernicus-glo30-*` | — | South of 60°N, use GLO-30 for relief checks, contours, flow paths and drainage divides. Match tile and edition. |
| `terrain-north` | [ArcticDEM 10 m mosaic](https://www.pgc.umn.edu/data/arcticdem/), edition `v4.1` | `pgc/arcticdem` | `arcticdem-mosaic-*` | — | At or north of 60°N, use the 10 m mosaic for relief checks, contours, flow paths and drainage divides. For flow paths and divides, [fill gaps with Copernicus GLO-30 `2023_1`](../src/worldatlas/source_imports/watersheds/README.md#terrain-and-flow). Match tile, resolution and edition. |
| `coastline` | [OpenStreetMap land polygons](https://osmdata.openstreetmap.de/data/land-polygons.html) | `osm/land-polygons` | `osm-land-polygons-split-4326` | — | Locate the physical coastline or derive an island anchor with `interior_point`. If it falls in water or on the wrong land component, try a mapped island feature. Justify any use of a raw coastline node as an exception. |
| `island` | [OpenStreetMap geographic place features](https://wiki.openstreetmap.org/wiki/Tag:place%3Darchipelago) | `osm/nominatim`, `osm/node-snapshots`, `osm/way-snapshots`, `osm/relation-snapshots`, `osm/area-extracts` | `osm-*` | — | For an anchor, select the island itself (`place=island`, `place=islet` or its physical `coastline`), even when it contains a named settlement. Use `place=archipelago` to identify a group. |
| `island-region` | [OpenStreetMap island groups](https://wiki.openstreetmap.org/wiki/Tag:place%3Darchipelago) | `osm/nominatim`, `osm/relation-snapshots`, `osm/area-extracts` | `osm-*` | — | Use a geographic group outline only if it covers the intended islands and excludes neighboring groups. Where coverage is incomplete, use individual island anchors and `nearest_land`. |
| `place` | [OpenStreetMap settlements](https://wiki.openstreetmap.org/wiki/Key:place) | `osm/node-snapshots`, `osm/area-extracts` | `osm-*` | — | Select a named settlement node by ID and `place` tag to label a mainland region or select a mainland component. Check that the point falls on the intended land component and side of the boundary. |
| `inland-water` | [Overture Maps Water](https://docs.overturemaps.org/schema/reference/base/water/) | `overture/base-water` | `overture-base-water-part-*` | — | Use the parent’s pinned river, lake and reservoir polygons. When an inland island lacks a mapped island feature, derive its [label point from the enclosing water](../src/worldatlas/source_imports/vector/README.md#inland-island-labels). |
| `sea` | [IHO S-130 Global Dataset](https://iho.int/en/standards-and-specifications), edition 1.0.0 | `iho/global-sea-areas` | `iho-s130-global-sea-areas-1.0.0` | — | Delimit named seas and oceans. |

Propose a new default when a recurring job has a reliable, authoritative source with broad coverage. Show Main where it worked, how it compares with existing defaults, and where its coverage ends.

## Build with production methods

1. **Keep every boundary reproducible.** Verify that the [checked-in importers](../src/worldatlas/source_imports/README.md#run-one-construction) reproduce each construction and its joins from pinned publisher files and recipes saved in Neon. Local scripts may measure, compare and visualize candidates. Never paste their output into a recipe as `interpreted_geometry`. For an approved [figure trace](../src/worldatlas/source_imports/interpreted/README.md#figure-traces), verify the control points against the published figure.

2. **Derive endpoints from sources.** For constructed lines, use [boundary selectors](../src/worldatlas/source_imports/boundaries/README.md#construction-settings) or calculate the line from raw data. Never place coordinates by hand. Hints only select a junction, arc or route. The importer must derive every coordinate, including each segment’s endpoints. Follow adjoining sources to their actual intersection. For a [landmass cut](../src/worldatlas/map_build/division/README.md#boundary-cuts-and-assignments), check contact with the coastline polygon even if the last cell looks wet.

3. **Identify shared blockers.** If a documented operation fails, send Main the smallest failing recipe, source IDs, expected result and observed failure. Main handles [schema and validator upgrades](../database/README.md#editing-and-replay) and shared code. Before proposing a new capability, test existing selectors and publisher formats and explain where else the operation would apply.

4. **Preview difficult boundaries.** Before the first full build, overlay proposed lines, labels and ownership on relief and mapped water. Check both sides at junctions, outlets and islands. Include adjoining lines when checking continuity across 180°.

5. **Build when the map can settle the question.** Group related corrections into one [parent build](../src/worldatlas/map_build/README.md#use) with `--divide PARENT_ID --reuse-from OFFICIAL_PARENT_RUN`. Name it `<division>-pass-<N>`. Reuse the completed build for review.

   When boundaries, anchors and water rules interact, test them together locally before running more isolated trials. For example, a candidate build can show which islands would change hands while a proposed source exception is still under review. If an explicit build hold prevents that test, flag the conflict immediately with the preview, the decision at stake and the smallest test that would settle it.

## Review the map and the cells

1. **Build the review page.** Put `notes.json` in the review folder for this pass under `WorldAtlas-work/analysis/workers/`. Use `{}` when there are no annotations. Run `WorldAtlas-work/analysis/tools/division-review/build.py` on the completed build. This runs the applicable checks automatically. See the viewer’s `README.md` for the folder layout, command and coverage.

2. **Review methods and coverage.** Open `WorldAtlas-work/analysis/workers/<worker>/division-review.html` and confirm the run in **Build info**. Under **Checks**, review **Methods** for departures from the recipe, source choices, connectors and opportunities to simplify. Use **Inspect rule** to see which cells the rule claimed. Resolve incomplete checks or identify exactly what remains unverified. Ask Main to add recurring checks to the shared viewer.

3. **Inspect the whole map yourself.** Open **Checks → Map** and follow every boundary, including stretches with no warnings. Look for interlocking arms, narrow corridors and isolated pockets. For mainland routes, use `terrain.cjs` as described under **Mainland terrain review** in the viewer’s README to inspect overlapping views along the line. Treat flags and user-reported cells as leads. Decide from the geography whether each needs correction.

   - **Recipe choices.** Compare each departure with the simplest applicable recipe. Test each additional `scope_area` for inland islands by omitting it in turn. Check the affected banks, islands and nearby water. Keep the scope only if the boundary gives a geographically better result than proximity.
   - **Mainland connectivity.** Look for detached pieces and narrow links. Check shared land edges, river crossings and paths through water assigned to the same child.
   - **Terrain.** Follow the ridge, valley or plain through its full extent on relief, then check ownership. A plausible line can cut a continuous ridge in two or leave an entire mountain on the wrong side without triggering a warning. Check gaps in Copernicus coverage and confirm elevations with the [default source](#default-sources) for that latitude.
   - **Island anchors.** Verify that each point selects the intended island. Check which child would receive it automatically and which satellites depend on its shore. When several rules apply, review the island and satellite results for each search separately.
   - **Island ownership.** Inspect split dry components, closer competing shores and larger islands left out of the distance search. Decide which group the island belongs to before testing anchors. Check the main island and its satellites together, including across a channel. An entire cluster can have the wrong owner. Keep each island whole unless geography justifies a split at this scale.
   - **Water boundaries.** Inspect disconnected pieces, narrow passages and extensions, including across 180°. Where outlines overlap or leave gaps, compare both sides with the shoreline and source features at native resolution. For example, subtracting the mapped outline of Ungava Bay from Hudson Strait can leave the strait with isolated inlets that open only into the bay. For water-only parents, use ocean shading for regional context.

4. **Inspect each suspect area at two scales.** For every flag and anything suspicious you spot yourself, compare a native-grid close-up with a wider view showing ownership, the source line and relief. Keep the assignment when the geography explains it. If a river or shore looks misplaced, check [JRC Global Surface Water Occurrence v1.5](https://global-surface-water.appspot.com/download). A low reading alone cannot rule out a narrow or vegetated channel.

5. **Fix the cause and rebuild.** Check whether a detached piece or other problem already exists in the parent. Find the first rule that produces the wrong assignment. Look for the same error elsewhere in the parent. Compare the affected location and nearby features before and after each fix. Never patch individual cells.

   - **Narrow channels.** Check who owns each bank and any intervening islands. The nearest [eligible shore cell centre](../src/worldatlas/map_build/water/README.md#which-cells-and-shores-each-rule-uses) can lie across the channel from the nearest point on the shoreline. If that explains a `nearest_water` result and land ownership is correct, keep the land boundary.
   - **Calculated routes.** For contours, vary the level and smoothing separately and check unstable routes against independent evidence. Keep a well-supported line when changing it would only improve connectivity statistics.

6. **Check for regressions.** Use the build and viewer results to verify exact parent coverage, unchanged ownership outside the parent and an unchanged physical grid. Compare with the previous verified pass when available. Before a migration or a series of refinements, keep the last accepted build and its [reused files](../src/worldatlas/map_build/README.md#reuse-and-cleanup) available through review. Use `--compare-to EARLIER_BUILD` to check the cumulative effect. Confirm the baseline shown in the viewer.

   - **Child names.** Integration can renumber children, so the viewer matches them by exact name. If the sets of names differ, it shows the maps without change totals. Compare the maps visually and establish which children correspond before counting changes.
   - **Changed cells.** Use **Compare** to review each change group. Cells entering or leaving the parent show **Outside parent** on one side. Trace those changes to the ancestor division that changed the parent’s extent. Within the parent, check new fragments and water affected by changed shores. For an equivalent rewrite, verify identical assignments. For a geographic correction, judge both maps against the intended feature. When an approved decision specifies cells, compare the exact changes and their destinations. Investigate every missing, extra or misdirected cell even if totals match.
   - **Changed methods.** Compare the changed rules and source decisions with the baseline even when no cells moved. Check which exceptions, connectors, scopes and exclusions from the distance search appeared or disappeared. An unchanged total can hide a new exception.

7. **Decide when to stop.** Before another trial, check the alternatives already tested and identify which result would change the decision. Reuse the earlier comparison unless the inputs or evidence have changed. If trials repeat the same failure, reconsider the defining feature or try a different source. Where two routes differ only within the uncertainty of the sources, prefer the simpler supported route. Fix confirmed errors before recommending finalization.

## Report and hand off the division

Use `<Parent> · Pass <N>` for the title. Keep the final chat update brief and include any open decision, even if you shared it earlier.

1. **Visual.** In the final reply, give each updated parent a clickable link labeled with its name and pass number. Append `#<parent_id>` to the viewer’s absolute file path.
   - **Granularity exploration.** Link to `granularity-review.html` and include one representative comparison map inline.
   - **Initial division and refinement.** Link to `division-review.html`. Add a close-up when it helps explain a decision.
2. **Changes.** Name the physical feature and any important tradeoff. For a disputed choice, point to the comparison and say why the preferred route won over the strongest alternative. Explain any new departure from the recipe, source exception or calculated connector. Distinguish rules, boundaries, segments and distinct source files. Keep the same unit and geographic scope across passes.
3. **Verification.** During exploration, inspect the rendered maps and flag unresolved areas. For completed builds, summarize coverage, connectivity, unresolved findings and missing checks. For refinements, name the comparison pass and give changed land and water cell counts separately. If [child names differ](#review-the-map-and-the-cells) and exact counts are unavailable, report what the visual comparison showed. Explain any changes to child definitions.
4. **Next step.** Distinguish a preview, a reviewed build and a verified handoff. Recommend a correction or finalization and state who owns any remaining work. Group related decisions that need the user and show the competing maps. Describe the best result tested without claiming it is the only possible solution.

### What the division viewer should show

1. **Boundaries.** Use the viewer’s numbered groups to inspect consecutive segments with the same sources, job and exception status. Check selection settings, joins and individual and group lengths. Lengths cover the full imported line, including any extension outside the parent. Count standalone [figure traces](../src/worldatlas/source_imports/interpreted/README.md#figure-traces) separately from connectors between segments.
2. **Islands.** Show each explicit anchor, its owner, source and role as a distance reference. Use the anchor tests to explain why it is needed. Summarize automatic assignments by component count.
3. **Water.** Show each independent water child’s extent or dividing lines, each named basin, their sources and any remaining-water rule. Review both land and water checks where applicable.

Confirm suggested defaults, resolve unrated uses and record each source exception’s justification in the viewer. Do not write a separate report.

---

### Hand off the verified pass

1. **The worker submits the verified pass.** Incorporate accepted corrections into a numbered build and its viewer. Read back the parent’s division from the worker branch and compare it with the completed run’s [frozen selection](../src/worldatlas/map_build/inputs/README.md#how-it-works), including children, map bindings, rules, features, constructions, citations and source files. For integration, write the receipt described under **Hand off one parent** in `WorldAtlas-work/README.md`. Post the parent ID, pass number, official base, run path and [selection and map checksums](../src/worldatlas/map_build/README.md#check-a-handoff) in the worker chat.
2. **Main reviews the worker builds.** Use `--combine` for the same level and base. Match the displayed parents and passes to the expected handoffs. Independently inspect shared edges, previously reported locations and stretches the worker did not flag. Challenge remaining exceptions against the strongest alternatives. Return geographic corrections to the responsible worker for a revised pass.
3. **Main integrates the verified passes.** Verify [source records against the shared catalog](../database/README.md#geography-worker-access) and resolve conflicts across branches. Check the combined map against each handoff after translating worker IDs. Review the [integrated candidate](../src/worldatlas/map_releases/README.md#stage-a-preview) before presenting it to the user for approval.

### After an upstream change

Main identifies the affected parents and coordinates the update in hierarchy order. Main handles World → Continent and supplies workers with the updated base for each level. When an importer calculation changes, the owner of each affected division [reruns the relevant imports](../src/worldatlas/source_imports/README.md#run-one-construction) even if the recipe text is unchanged. Workers rebuild and review their assigned divisions, separating inherited changes from changes within each parent.
