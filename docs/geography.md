# Geographic divisions

## Plan the division

Record the parent entity, completed official build, physical grid and target level. Reuse them across passes. Review changes to the parent footprint separately. Base every division on geography and geology alone. Exclude current and historical ownership, administration, claims and political borders.

Work through three phases. Each can take several passes. Number passes consecutively from 1 across all three.

1. **Granularity exploration.** Compare a few plausible subdivisions side by side on maps of the same parent. Give each option’s child count, short names, defining physical features and tradeoffs. Recommend one. Explain what a coarser split would combine and which finer distinctions belong one level down. Compare the scale with neighboring divisions without imposing a common child count.

2. **Initial division.** Once the child count, names and geographic scope are settled, identify the regions on either side of each boundary and the physical feature separating them. Use the recipe below to build the first complete division.

3. **Refinement.** Check the whole map for interlocking arms, narrow corridors and isolated pockets. Improve boundaries and island anchors, recheck affected water and compare each pass with the previous verified result.

### Subdivision recipe

For a parent with land, use these four [assignment stages](../src/worldatlas/map_build/division/README.md#how-it-works) in order. Skip stages with no eligible cells.

1. **Establish regions and anchor islands.** Select landmasses and anchor islands with `scope_component` points. Use the fewest anchors needed to assign islands and their satellites correctly.
   - **Splitting at least one landmass.** Use `divide_area` with `unit=cell`. Supply boundary lines and a [source-derived label point](../src/worldatlas/source_imports/vector/README.md#vector-selections) for each resulting piece. Include any whole anchor islands in the same rule, with one label point per island.
   - **Assigning whole islands only.** Use `assign_area` to assign anchors directly to their regions, with one rule per region and `unit=component`.

2. **Assign remaining islands with `nearest_land`.** By default, reuse the `scope_component` points for divided land and every explicit island anchor as `distance_reference`. Assigning an island does not automatically make its shore a reference. Exclude an anchor only if the resulting satellite assignments are geographically better. Each remaining island goes to the child with the nearest eligible shore.

3. **Assign named seas with `nearest_basin_water`.** Reuse the World division’s S-130 `scope_area` features wherever the parent has basin water and eligible bordering shores. Only children bordering that basin compete.

4. **Fill remaining water with `nearest_water`.** Let adjacent children share lakes and rivers by nearest eligible shore. Avoid overrides that force a water body into one child.

For a water-only parent, use published child extents with `assign_area` or a supported dividing line with `divide_area`. Check gaps, overlaps and connectivity across the longitude seam.

## Choose and document sources

A **dataset** is a published product. A **source** is one exact file from that product. HydroSHEDS publishes two distinct datasets, HydroBASINS and HydroRIVERS. The Africa level 4 and level 5 ZIPs are [two sources from the same HydroBASINS dataset](../src/worldatlas/source_assets/README.md#datasets-and-sources).

1. **Reuse cataloged data.** Read [the dataset IDs and names](../src/worldatlas/source_assets/README.md#register-a-raw-source) once per division task, then search as needed. Check your branch for an existing feature or recipe. Before downloading from the publisher, [search the file catalog on Neon `main`](../src/worldatlas/source_assets/README.md#find-and-reuse-a-file). Use `worldatlas-register-source --reuse SOURCE_ID` for a matching file. Otherwise, [register the original file](../src/worldatlas/source_assets/README.md#register-a-new-file) before a saved import. Both commands copy the file record to your branch. If no dataset fits, ask Main to register it and sync the registry across active branches.

2. **Prove each exception.** Start with the default source and edition listed in the table below. For each exception, name the default and show why the alternative fits the same stretch substantially better. If the default lacks coverage, document the gap and check the primary source that defines the feature against the physical grid. Limit the exception to the area the evidence supports.

3. **Prefer a continuous boundary.** Compare complete routes before stitching fragments. Among equally sound routes, use the fewest sources and segments. Try a longer original arc or the shared edge of basin groups before joining individual edges. Explain the geographic convention through gradual transitions.

### Default sources

Neon generates each file’s `r2_key` from its dataset ID, checksum and filename. Use the cataloged key. Keep pass numbers and temporary labels out of IDs and filenames.

| Job | Default source | What it gives us | Find in Neon | Find in R2 |
| --- | --- | --- | --- | --- |
| Separate major landform regions | [Named Landforms of the World v3](https://www.arcgis.com/home/item.html?id=882f24d8ea3244eaab0bc0050937374a) | Published edges of mountain systems, plateaus, plains, and basins. | `esri-named-landforms-v3-` prefix. Select the layer and features. | `sources/esri/named-landforms-v3/` |
| Separate major submarine geological provinces | [Hasterok et al. Global Tectonics](https://github.com/dhasterok/global_tectonics/tree/6cdcbf021178e9adf65e7f9c3d77c5497a976bf4), revision `6cdcbf0` | Geological boundaries of ocean basins, ridges, plateaus, and continental margins. Buried boundaries can differ from visible seafloor relief. | `hasterok-global-tectonics-6cdcbf0-original`. Select `global_gprv.shp` by `id` and check `prov_name`. | `sources/hasterok/global-tectonics/` |
| Delineate large igneous provinces | [EarthByte Large Igneous Provinces v2](https://www.earthbyte.org/gplates-2-5-software-and-data-sets/), Johansson et al. (2018) | Published outlines of large volcanic provinces. Check offshore margins against geological evidence and seafloor relief. | In `hasterok-global-tectonics-6cdcbf0-original`, select `polygon_data/Johansson_etal_2018_EarthByte_LIPs_v2.shp` and check `NAME`. | `sources/hasterok/global-tectonics/` |
| Locate and follow named submarine landforms | [IHO–IOC GEBCO Gazetteer of Undersea Feature Names](https://www.gebco.net/data-products/undersea-feature-names) | Names and positions of ridges, trenches, plateaus, and basins. Some records contain only a point. Check any proposed boundary line against seafloor relief. | Search `gebco/undersea-feature-names` by feature name or GEBCO ID. | `sources/gebco/undersea-feature-names/` |
| Separate ocean regions by long-term temperature or salinity | [NOAA World Ocean Atlas 2023](https://www.ncei.noaa.gov/access/world-ocean-atlas-2023/), 1991–2020, ¼° | Long-term averages at standard depths. Use `woa_contour` and justify the depth, threshold, and any smoothing. | Search `noaa-ncei/world-ocean-atlas-2023` by variable and averaging period. Match the grid resolution. | `sources/noaa-ncei/world-ocean-atlas-2023/` |
| Follow a drainage divide | [HydroBASINS v1 (standard v1c)](https://www.hydrosheds.org/products/hydrobasins) | Shared edges between catchments. | `hydrosheds-hydrobasins-` prefix. Match the region and basin level. | `sources/hydrosheds/hydrobasins-v1c/` |
| Follow a natural river channel | [HydroRIVERS v1](https://www.hydrosheds.org/products/hydrorivers) | Mapped river centerlines. | `hydrosheds-hydrorivers-` prefix. Match the region. | `sources/hydrosheds/hydrorivers-v10/` |
| Follow a canal | [OpenStreetMap waterways](https://wiki.openstreetmap.org/wiki/Waterways) | Centerlines tagged `waterway=canal`. | Canal name or OpenStreetMap way or relation ID. | `sources/osm/way-snapshots/`, `sources/osm/relation-snapshots/` |
| Locate a boundary from terrain south of 60°N | [Copernicus DEM GLO-30](https://dataspace.copernicus.eu/explore-data/data-collections/copernicus-contributing-missions/collections-description/COP-DEM), edition `2023_1` | Elevation at about 30 m spacing at the equator for relief checks and contours. | `copernicus-glo30-` prefix. Match tile and edition. | `sources/copernicus-dem/glo30/` |
| Locate a boundary from terrain at or north of 60°N | [ArcticDEM 10 m mosaic](https://www.pgc.umn.edu/data/arcticdem/), edition `v4.1` | Elevation at 10 m spacing for relief checks and contours. Fill ArcticDEM gaps with Copernicus GLO-30 `2023_1`. [Terrain settings](../src/worldatlas/source_imports/watersheds/README.md#terrain-and-flow) | `arcticdem-mosaic-` prefix. Match tile, resolution, and edition. | `sources/pgc/arcticdem/` |
| Locate the physical coastline | [OpenStreetMap land polygons](https://osmdata.openstreetmap.de/data/land-polygons.html) | The land–sea edge used in the physical grid. | `osm-land-polygons-split-4326` | `sources/osm/land-polygons/` |
| Identify a local island or archipelago | [OpenStreetMap geographic place features](https://wiki.openstreetmap.org/wiki/Tag:place%3Darchipelago) | Features tagged `place=island`, `place=islet`, or `place=archipelago`. | Geographic name or OpenStreetMap object ID. | `sources/osm/nominatim/`, `sources/osm/node-snapshots/`, `sources/osm/way-snapshots/`, `sources/osm/relation-snapshots/`, `sources/osm/area-extracts/` |
| Scope a named island region at continental scale | [Natural Earth physical labels, 1:10m](https://www.naturalearthdata.com/downloads/10m-physical-vectors/10m-physical-labels/), edition 5.0.0 | Broad areas for named island chains and regions. | `natural-earth-10m-geographic-labels`. Select the `NE_ID`. | `sources/natural-earth/vector-data/` |
| Locate a known place for a label or component selection | [Natural Earth populated places, 1:10m](https://www.naturalearthdata.com/downloads/10m-cultural-vectors/10m-populated-places/), edition 5.1.2 | Published city and town points for locating the intended region or component. | `natural-earth-10m-populated-places`. Select the `ne_id`. | `sources/natural-earth/vector-data/` |
| Map the extent of inland water | [Overture Maps Water](https://docs.overturemaps.org/schema/reference/base/water/) | River, lake, and reservoir polygons in the physical grid. | `overture-base-water-part-` prefix. Use the parent's pinned shards. | `sources/overture/base-water/` |
| Delimit named seas and oceans | [IHO S-130 Global Dataset](https://iho.int/en/standards-and-specifications), edition 1.0.0 | Published extents of seas and oceans. | `iho-s130-global-sea-areas-1.0.0` | `sources/iho/global-sea-areas/` |

Propose a new default when a recurring job has a reliable, authoritative source with broad coverage. Show Main where it worked, how it compares with existing defaults, and where its coverage ends.

## Build with production methods

1. **Keep every boundary reproducible.** Replay the division from pinned publisher files through checked-in importers, Neon records and division rules to map cells. Verify that each construction, including its joins, replays from the saved recipe and pinned sources. Local scripts may measure, compare and visualize candidates. Never paste their output into a recipe as `interpreted_geometry` or a figure trace. [Source imports](../src/worldatlas/source_imports/README.md#run-one-construction)

2. **Never place boundary coordinates by hand.** Select source vertices, shared endpoints or actual intersections, or compute the line from raw data with a production method. A coordinate hint may select a junction, arc or route. The importer must derive every boundary coordinate from the source, including each segment’s start and end points. [Boundary selectors](../src/worldatlas/source_imports/watersheds/README.md#construction-settings)

3. **Verify the need for a new capability.** Test existing selectors and other publisher formats first. If they fall short, send WorldAtlas Main a reproducible case, the missing operation and how it would generalize. Continue independent work while it is reviewed.

## Review the map and the cells

1. **Preview before building.** Overlay proposed boundaries on terrain across the parent. Inspect junctions and compare alternative routes before running a full build. Run [`worldatlas-build`](../src/worldatlas/map_build/README.md#use) with `--divide PARENT_ID --reuse-from OFFICIAL_PARENT_RUN`.

2. **Use the shared review tools.** Read `WorldAtlas-work/analysis/tools/disconnected-component-review/README.md` in the local workspace for commands. Run the applicable checks before writing additional diagnostics.
   - **Mainland.** Use `review.py` to find detached pieces on the largest landmass and render the review page. Check connectivity by shared land edges, then through water assigned to the same child. Inspect river crossings, reservoirs and corner contacts. A lower fragment count alone does not justify moving a boundary.
   - **Island anchors.** Use `islands.py --test-anchor FEATURE_ID` when a single unscoped `nearest_land` rule assigns whole components and another eligible reference shore remains. Test all anchors in one run by repeating `--test-anchor`. Reuse previous audit results when changes cannot affect island assignments. For each explicit anchor, check which child would receive the island without its explicit assignment and which other islands depend on its shore. For scoped rules, replay the comparison within each rule’s scope.
   - **Island groups.** Inspect flagged cases with `island_views.py`. Keep islands whole unless a physical boundary justifies a split at this scale. One mapped island can span several grid components. Check satellites against independent evidence of group membership and compare competing shore distances.

3. **Visually inspect the rendered maps yourself.** Use your multimodal capabilities to open and examine the images. Generating maps or reading numerical diagnostics alone does not count as visual review. Examine the whole parent, then follow every boundary looking for coarse straight runs, sharp turns and misplaced crossings, including in areas the automated checks missed.

4. **Inspect each suspect area at two scales.** For every flagged or visually suspicious area, open a native-grid close-up and a wider view with ownership colors, the exact source boundary and terrain relief. Compare both sides with the intended physical feature. If a river or shore looks misplaced, use [JRC Global Surface Water Occurrence v1.5](https://global-surface-water.appspot.com/download) to check how often satellites saw open water there. A low reading alone cannot rule out a narrow or vegetated channel. Look for similar issues across the parent.

5. **Fix the cause and rebuild.** Group confirmed errors by cause and correct the source line or reference set. Never patch individual cells. Rebuild and compare the same views side by side before and after each fix. Verify the results visually before requesting user review.

6. **Check for regressions.** Compare every build with the official parent. Verify that the children exactly cover the parent, the physical grid is unchanged and ownership outside the parent is preserved. When a previous verified pass exists, also compare every changed cell against it. Count land and water changes separately and investigate changes outside the intended area. Recheck prior findings, new fragments and water affected by changed shores. Require identical assignments for recipe-only simplifications.

## Report and hand off the division

Title each chat update `<Parent> · Pass <N>` and use the five headings below. Keep explanations to one or two sentences. Write a separate report only if requested.

1. **Visual comparison.** Inspect the maps yourself before showing them in chat. Show the options side by side during exploration and the complete ownership map with numbered boundary groups and explicit island anchors for the initial division. For every refinement, show before and after side by side at the same scale and extent, or say the map is unchanged. Keep ownership colors consistent, overlay terrain and source boundaries, and highlight changes. Add close-ups or wider views as needed.

2. **Changes.** Point to the physical feature on the map and explain why the proposed division fits it better. Note any tradeoff.

3. **Sources.** Use the example tables below for the initial division. During refinement, show only changes or say “Unchanged.” Justify each exception directly below its table.

4. **Verification.** Report parent coverage, connectivity, unresolved issues and any pending checks. For refinements, include land and water cell changes separately.

5. **Next step.** State what you will improve next or recommend finalization. If a decision is needed, give your recommendation.

### Example source tables

These examples use fictional geography and measurements.

#### Mainland boundaries

Use one table per boundary. Group consecutive segments that share a source, edition and job. Give each group a unique map label, continuing the numbering across tables.

**Boundary 1 — Region A / Region B**

| Map label | Segments | Source | Default? | Length |
| --- | --- | --- | --- | ---: |
| 1 | 1–12 | HydroBASINS v1c | Yes | 823 km |
| 2 | 13–18 | Named Landforms v3 | Yes | 412 km |
| 3 | 19–20 | USGS geology | No | 76 km |
| 4 | 21–35 | HydroBASINS v1c | Yes | 1,203 km |
| **Total** | | | | **2,514 km** |

**Exception at 3.** The Named Landforms edge crosses the valley floor. The USGS contact follows the foot of the range for all 76 km and keeps the floodplain together in Region A.

#### Island anchors

List every explicit anchor. Give only the component count for automatic assignments.

| Island | Assigned region | Source | Default? | Why needed |
| --- | --- | --- | --- | --- |
| Island A | Region A | OpenStreetMap | Yes | Without this reference, six satellite islands go to Region B. |
| Island B | Region B | OpenStreetMap | Yes | The island lies on Region B’s volcanic island arc, but `nearest_land` picks Region A. |

`nearest_land` assigned the remaining 312 land components.

#### Water

List every named basin used and state how the remaining water was assigned.

| Named basin | Source | Default? |
| --- | --- | --- |
| Western Sea | IHO S-130 v1.0.0 | Yes |
| Eastern Gulf | IHO S-130 v1.0.0 | Yes |

`nearest_basin_water` assigned both basins. `nearest_water` assigned the remaining water.

---

**Hand off to Main.** Resolve material findings, pass all checks and verify Neon records and source links against the frozen selection. Send Main the pass number, parent ID, official base, run path and selection and map checksums.
