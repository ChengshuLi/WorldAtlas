# Geographic divisions

## Plan the division

Base every division on geography and geology alone. Exclude current and historical ownership, administration, claims and political borders.

Record the parent entity, target level, official base build and physical grid. Use the same base and grid across passes. Run worker commands through `WorldAtlas-work/analysis/tools/run-worker.py` to access the [assigned Neon branch and shared catalog](../database/README.md#geography-worker-access).

Work through three phases. Number reviewable passes consecutively from 1 across all three. Leave failed trials unnumbered.

1. **Granularity exploration.** Use the shared Phase 1 viewer to compare a few plausible subdivisions of the same parent side by side at the same scale. See `WorldAtlas-work/analysis/tools/granularity-review/README.md` for instructions. Color each proposed region’s extent where geographic evidence supports it. Leave uncertain areas gray. A point alone cannot establish an extent.

   Give each option’s child count, [proposed names](#name-the-divisions), defining physical features and tradeoffs. Recommend one. Explain what a coarser split would combine and which finer distinctions belong one level down. Compare the scale with neighboring divisions without imposing a common child count.

2. **Initial division.** Once the child count, names and broad extents are settled, identify the physical features separating neighboring regions. Follow the [subdivision recipe](#subdivision-recipe) to assign land and water.

3. **Refinement.** Check the whole map for interlocking arms, narrow corridors and isolated pockets. Improve boundaries and island anchors, recheck affected water and compare each pass with the previous verified result.

### Name the divisions

Apply these principles in priority order when proposing names. Revisit them when boundaries change.

1. **Match the geography.** Choose a name that describes the area the division actually covers. Check what it includes and leaves out.
2. **Prefer established usage.** Use the conventional geographic name and directional terms when they fit the extent.
3. **Make each name clear and unambiguous on its own.** Read it in a worldwide list at the same level with the parent hidden. If it could reasonably mean another place, work the location into the name. Use parentheses only as a last resort. When integrating workers’ divisions, Main checks the combined worldwide list at each level for duplicate or ambiguous names.
4. **Keep it short.** Choose the shortest name that meets the first three principles.

### Subdivision recipe

For a parent with land, use these four stages in order. Skip stages with no eligible cells. Set `unassigned_only=true` on `nearest_land` and `nearest_water` so they fill only gaps left by earlier stages. See the [build guide](../src/worldatlas/map_build/README.md#inside-one-parent-division) for execution order and the additional water rules used for World.

1. **Establish regions and anchor islands.** Keep an anchor only when it materially improves the assignment of the island itself or its satellites.
   - **Dividing a landmass.** [Choose the land scope](#choose-the-land-scope) and use `divide_area` with `unit=cell`. Give each resulting piece containing selected land a [source-derived label point](../src/worldatlas/source_imports/vector/README.md#vector-selections). For each whole coastal anchor, select the island in the same rule and label it. A label alone does not select land.
   - **Assigning whole islands only.** Group the anchors by child and use one `assign_area` rule per child with `unit=component`. Use `scope_landmass` to include the whole island within its coastline.

2. **Assign remaining islands with `nearest_land`.** Each remaining dry component goes to the child with the nearest eligible shore, measured between [map cell centers](../src/worldatlas/map_build/land/README.md#how-it-works). Explicitly reuse mainland and anchor scope points as [distance references](../src/worldatlas/map_build/division/README.md#how-it-works). Omit a reference only if comparing both outcomes shows that its exclusion improves satellite assignments.

3. **Assign named seas with `nearest_basin_water`.** For each World basin with water and eligible bordering shores in the parent, reuse its S-130 `scope_area` in a separate rule. Only children bordering the basin compete. The search includes [all their eligible shores](../src/worldatlas/map_build/water/README.md#which-cells-and-shores-each-rule-uses), even those outside the basin.

4. **Fill remaining water with `nearest_water`.** Let adjacent children share lakes and rivers by nearest eligible shore. Avoid overrides that force a water body into one child.

For a water-only parent, use published child extents with `assign_area` or a supported dividing line with `divide_area`. If both are needed, explain which waters the line alone cannot divide correctly. Check gaps, overlaps and connectivity across 180°.

### Choose the land scope

The builder determines [connectivity](../src/worldatlas/map_build/physical/README.md#physical-connectivity) from source polygons within the parent. A landmass is a connected area before subtracting inland water. A dry component is a connected piece left after subtraction.

With either `scope_landmass` or `scope_component`, `divide_area` cuts the landmass, so the boundary can cross inland water. The scope determines which dry land receives the result. Choose the first option that fits each landmass. A single rule can combine selections for different landmasses.

1. **Default to `scope_landmass`.** Apply the boundary to all dry land on the selected landmass within the parent, including inland islands.
2. **Use `scope_component` when islands should follow the nearest shore.** Select each connected piece of dry mainland that should receive the result. Leave intervening islands to `nearest_land`.
3. **Add `scope_area` when only some islands should follow the boundary.** Keep the mainland `scope_component` points. In the same `divide_area` rule, add the fewest [source polygons](../src/worldatlas/map_build/division/README.md#how-it-works) that cover the intended islands in specific lakes or river reaches. Check for holes and partial coverage. Leave other islands to `nearest_land`.

Selectors add to the scope, so a smaller polygon cannot narrow a `scope_landmass` selection. If a line splits an island that belongs on one side, check the banks and channels and correct any routing error first. Do not preassign inland islands with `assign_area` before a mainland cut.

## Choose and document sources

A **dataset** is a published product. A **source** is one exact file from that product. For example, the Africa level 4 and level 5 ZIPs are [two sources from the same HydroBASINS dataset](../src/worldatlas/source_assets/README.md#datasets-and-sources).

1. **Choose the dataset.** Start with the [default source and edition](#default-sources) for the job. Read [the dataset IDs and names](../src/worldatlas/source_assets/README.md#register-a-raw-source) once per division task, then search as needed. Check your branch for an existing feature or recipe. If no registered dataset fits, [ask Main to add one](../src/worldatlas/source_assets/README.md#add-a-dataset) and sync the registry across active branches.

2. **Reuse or register each file.** Before downloading from the publisher, [search the file catalog on Neon `main`](../src/worldatlas/source_assets/README.md#find-and-reuse-a-file). Use `worldatlas-register-source --reuse SOURCE_ID` for a matching file. Otherwise, [register the original file](../src/worldatlas/source_assets/README.md#register-a-new-file) before a saved import. Both commands copy the record to your branch. Cite the returned source ID.

3. **Compare complete routes.** Try a longer original arc or the shared edge of basin groups before stitching fragments. Choose the route that best follows the intended physical feature, even when it is longer or more irregular. Use fewer sources and segments to break a tie. Explain where you draw the line through a gradual transition.

4. **Prove each source exception.** Name the default and show why the alternative fits the same feature substantially better. For a boundary, compare the strongest available default route on the same stretch. If the default lacks coverage, document the gap and check the defining source against the physical grid. Limit the exception to the area the evidence supports.

5. **Justify each calculated connector.** Look for a continuous route through published geometry, including routes that move the junctions. Never follow an unrelated feature or tune parameters solely to avoid a connector. Keep connectors short and reproducible. Explain why no geographically sound route closes the gap or why the connector fits the intended feature substantially better.

### Default sources

Search Neon by `dataset_id`, then match the source ID and, when specified, the filename inside the archive. In R2, each dataset lives under `sources/<dataset_id>/`. For example, `osm/nominatim` maps to `sources/osm/nominatim/`. Use the cataloged `r2_key` for the exact file. Keep pass numbers and temporary labels out of IDs and filenames.

For a [vector selection](../src/worldatlas/source_imports/vector/README.md#vector-selections), verify that the chosen ID matches exactly one feature in the layer. If a Shapefile lacks a unique attribute, use `@fid` for the native feature ID and recheck it when the file changes.

The viewer uses the three lookup columns to suggest defaults. Verify the job, edition, coverage and physical feature. When editing the table, keep job IDs stable and separate alternative code spans with commas. A `*` matches any sequence of characters. A dash skips the archive filename check.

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

1. **Keep every boundary reproducible.** Verify that the [checked-in importers](../src/worldatlas/source_imports/README.md#run-one-construction) reproduce each construction and its joins from pinned publisher files and recipes saved in Neon. Local scripts may measure, compare and visualize candidates. Never paste their output into a recipe as `interpreted_geometry` or a figure trace.

2. **Never place boundary coordinates by hand.** Use [boundary selectors](../src/worldatlas/source_imports/watersheds/README.md#construction-settings) for source vertices, shared endpoints or actual intersections, or compute the line from raw data. A coordinate hint may select a junction, arc or route. The importer must derive every coordinate, including each segment’s start and end points.

3. **Verify the need for a new capability.** Test existing selectors and other publisher formats first. If they fall short, send WorldAtlas Main a reproducible case, the missing operation and how it would generalize. Continue independent work while it is reviewed.

4. **Preview and build the division.** Check proposed boundaries against relief and mapped water before the first full build. For the worker viewer, [build one parent](../src/worldatlas/map_build/README.md#use) with `--divide PARENT_ID --reuse-from OFFICIAL_PARENT_RUN`. Name the run `<division>-pass-<N>` so the review tools can identify the pass. The builder reuses matching outputs and recomputes changed ancestor rules.

## Review the map and the cells

1. **Run mainland and island audits where applicable.** Follow `WorldAtlas-work/analysis/tools/disconnected-component-review/README.md`. Give each tool the completed run. It finds the worker, parent and pass, saves the results and prints the review folder. Ask Main to add recurring checks to the shared tools.

2. **Regenerate the review page for each pass.** Give the viewer the same run. Follow `WorldAtlas-work/analysis/tools/division-review/README.md` for commands, check details and limitations. Include `notes.json` in the review folder even when there are no annotations. Keep experiments separate. The viewer loads matching audits and runs the applicable terrain, water and previously reviewed location checks automatically.

   Open `WorldAtlas-work/analysis/workers/<worker>/division-review.html`. Confirm the pass and run in **Build info** and inspect each rule. Open **Checks** for findings and coverage. A missing audit leaves that check unverified.

3. **Inspect the whole map yourself.** Open the rendered images and follow every boundary, including stretches with no warnings. Viewer findings are advisory. Check each applicable item.

   - **Recipe choices.** Compare each rule flagged in the viewer’s terminal summary with the simplest applicable recipe. Test each additional `scope_area` for inland islands by omitting it in turn. Check the affected banks, islands and nearby water. Keep the scope only if the boundary gives a geographically better result than proximity.
   - **Mainland connectivity.** Look for detached pieces and narrow links. Check shared land edges, river crossings and paths through water assigned to the same region.
   - **Terrain.** Compare the line with the intended ridge, valley, slope or landform. Check gaps in Copernicus coverage and confirm elevations with the [default source](#default-sources) for that latitude.
   - **Island anchors.** Verify that each point selects the intended island. Check which region would receive it automatically and which satellites depend on its shore. For scoped rules, replay each scope separately.
   - **Island groups.** Check which group each island belongs to, even when all its cells have one owner. Compare distances to competing shores. A narrow land bridge can connect pieces that look separate on the grid. Keep an island whole unless geography justifies a split at this scale.
   - **Water-only parents.** Check disconnected pieces, narrow passages and extensions against seafloor relief and source boundaries, including across 180°.
   - **Previously reviewed locations.** Compare changed assignments with the evidence behind the original decision.

4. **Inspect each suspect area at two scales.** For every flag and anything suspicious you spot yourself, compare a native-grid close-up with a wider view showing ownership, the source line and relief. Keep the assignment when the geography explains it. If a river or shore looks misplaced, check [JRC Global Surface Water Occurrence v1.5](https://global-surface-water.appspot.com/download). A low reading alone cannot rule out a narrow or vegetated channel.

5. **Fix the cause and rebuild.** Look for the same error elsewhere in the parent. Compare complete alternatives before rebuilding. For contours, vary height and smoothing separately and check unstable routes against independent evidence. Correct the source line, scope or reference set. Never patch individual cells. Compare the same views before and after each fix. Fewer warnings or fewer changed cells alone do not establish geographic improvement.

6. **Check for regressions.** Verify that the division covers the current parent exactly, leaves ownership outside it unchanged and preserves the physical grid. Compare with the previous verified pass when available. Confirm the baseline in the viewer or select it with `--compare-to EARLIER_BUILD`.

   - **Child names.** Integration can renumber children, so the viewer matches them by exact name. If the names differ, it shows the maps without change totals. Establish which children correspond before counting changes.
   - **Changed cells.** Use **Compare** to review each change. Cells entering or leaving the parent show **Outside parent** on one side. Trace those changes to the ancestor division that changed the parent’s extent. Within the parent, check new fragments and water affected by changed shores. A recipe-only simplification preserves every assignment. When cells change, justify the geographic result.

## Report and hand off the division

Use `<Parent> · Pass <N>` for the title. Keep the final chat update brief and include any open decision, even if you shared it earlier.

1. **Visual.** In the final reply, give each updated parent a clickable link labeled with its name and pass number. Append `#<parent_id>` to the viewer’s absolute file path.
   - **Granularity exploration.** Link to `granularity-review.html` and include one representative comparison map inline.
   - **Initial division and refinement.** Link to `division-review.html`. Add a close-up when it helps explain a decision.
2. **Changes.** Name the physical feature, the reason for the choice and any important tradeoff. Explain new departures from the recipe, source exceptions and calculated connectors.
3. **Verification.** During exploration, inspect the rendered maps and flag unresolved areas. For completed builds, summarize coverage, connectivity, unresolved findings and missing checks. For refinements, name the comparison pass and give changed land and water cell counts separately. Explain any changes to region definitions.
4. **Next step.** Recommend a correction or finalization. Identify any decision that needs the user.

### What the division viewer should show

1. **Boundaries.** Use the viewer’s numbered groups to inspect consecutive segments with the same sources, job and exception status. Check selection settings, joins and individual and group lengths. Lengths cover the full imported line, including any extension outside the parent. Count standalone [figure traces](../src/worldatlas/source_imports/traces/README.md) separately from connectors between segments.
2. **Islands.** Show each explicit anchor, its owner, source and role as a distance reference. Use the anchor tests to explain why it is needed. Summarize automatic assignments by component count.
3. **Water.** Show each named basin, its source and the remaining-water rule where applicable. For water-only parents, review the actual dividing lines or assigned extents.

Confirm suggested defaults, resolve unrated uses and record each source exception’s justification in the viewer. Do not write a separate report.

---

**Hand off to Main.** Resolve confirmed geographic errors. Reviewed warnings may remain when the geography supports the result. Read back the parent’s division from the worker branch and compare it with the completed run’s `input-selection.json`, including children, map bindings, rules, features, constructions, citations and source files. Post the parent ID, pass number, official base, run path and checksums for the selection and map in the worker chat.

Main combines worker pages for the same level and base with `--combine`, checks the displayed passes against the handoffs and independently reviews the combined page. Before integration, Main verifies the [source records against the shared catalog](../database/README.md#geography-worker-access).
