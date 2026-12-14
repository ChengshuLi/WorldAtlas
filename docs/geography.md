# Geographic divisions

## Define the division

Record the parent entity, completed official build, physical grid and target level. Reuse them across passes. Review changes to the parent footprint separately. Base every division on geography and geology alone. Exclude current and historical ownership, administration, claims and political borders.

Work through three phases. Each can take several passes. Number passes consecutively from 1 across all three.

1. **Granularity exploration.** Compare a few plausible subdivisions side by side on maps of the same parent. Give each option’s child count, short names, defining physical features and tradeoffs. Recommend one. Explain what a coarser split would combine and which finer distinctions belong one level down. Compare the scale with neighboring divisions without imposing a common child count.

2. **Initial division.** Once the child count, names and geographic scope are settled, follow the [subdivision recipe](#subdivision-recipe). For each boundary, name the regions on either side and the physical feature separating them. Use a drainage divide only where the divide itself separates the regions. For a parent with land, establish boundaries and the fewest necessary island anchors, then use `nearest_land` for the remaining islands. Apply `nearest_basin_water` to eligible S-130 basins before using `nearest_water` for the rest.

3. **Refinement.** Check the whole map for interlocking arms, narrow corridors and isolated pockets. Improve boundaries and island anchors, recheck affected water and compare each pass with the previous verified result.

## Default sources

The R2 prefixes below are in the `worldatlas` bucket. Use the Neon record's `r2_bucket` and `r2_key` for the exact object.

| Job | Default source | What it gives us | Find in Neon | Find in R2 |
| --- | --- | --- | --- | --- |
| Separate major landform regions | [Named Landforms of the World v3](https://www.arcgis.com/home/item.html?id=882f24d8ea3244eaab0bc0050937374a) | Published edges of mountain systems, plateaus, plains, and basins. | `esri-named-landforms-v3-` prefix. Select the layer and features. | `sources/esri/named-landforms-v3-landforms/`, `sources/esri/named-landforms-v3-provinces/`, `sources/esri/named-landforms-v3-atlas-asia/` |
| Follow a drainage divide | [HydroBASINS v1 (standard v1c)](https://www.hydrosheds.org/products/hydrobasins) | Shared edges between catchments. | `hydrosheds-hydrobasins-` prefix. Match the region and basin level. | `sources/hydrosheds/hydrobasins/`, `sources/hydrosheds/hydrobasins-v1c/` |
| Follow a natural river channel | [HydroRIVERS v1](https://www.hydrosheds.org/products/hydrorivers) | Mapped river centerlines. | `hydrosheds-hydrorivers-` prefix. Match the region. | `sources/hydrosheds/hydrorivers-v10/` |
| Follow a canal | [OpenStreetMap waterways](https://wiki.openstreetmap.org/wiki/Waterways) | Centerlines tagged `waterway=canal`. | Canal name or OpenStreetMap way or relation ID. | `sources/osm/way-snapshots/` |
| Locate a boundary from terrain south of 60°N | [Copernicus DEM GLO-30](https://dataspace.copernicus.eu/explore-data/data-collections/copernicus-contributing-missions/collections-description/COP-DEM), edition `2023_1` | Elevation at about 30 m spacing at the equator for relief checks and contours. | `copernicus-glo30-` prefix. Match tile and edition. | `sources/copernicus-dem/glo30/` |
| Locate a boundary from terrain at or north of 60°N | [ArcticDEM 10 m mosaic](https://www.pgc.umn.edu/data/arcticdem/), edition `v4.1` | Elevation at 10 m spacing for relief checks and contours. Fill ArcticDEM gaps with Copernicus GLO-30 `2023_1`. [Terrain settings](../src/worldatlas/source_imports/watersheds/README.md#terrain-and-flow) | `arcticdem-mosaic-` prefix. Match tile, resolution, and edition. | `sources/pgc/arcticdem/` |
| Locate the physical coastline | [OpenStreetMap land polygons](https://osmdata.openstreetmap.de/data/land-polygons.html) | The land–sea edge used in the physical grid. | `osm-land-polygons-split-4326` | `sources/osm/land-polygons/` |
| Identify a local island or archipelago | [OpenStreetMap geographic place features](https://wiki.openstreetmap.org/wiki/Tag:place%3Darchipelago) | Features tagged `place=island`, `place=islet`, or `place=archipelago`. | Geographic name or OpenStreetMap object ID. | `sources/osm/relation-snapshots/`, `sources/osm/area-extracts/`, `sources/osm/nominatim/`, `sources/openstreetmap/nominatim/` |
| Scope a named island region at continental scale | [Natural Earth physical labels, 1:10m](https://www.naturalearthdata.com/downloads/10m-physical-vectors/10m-physical-labels/), edition 5.0.0 | Broad areas for named island chains and regions. | `natural-earth-10m-geographic-labels`. Select the `NE_ID`. | `sources/natural-earth/vector-data/` |
| Locate a known place for a label or component selection | [Natural Earth populated places, 1:10m](https://www.naturalearthdata.com/downloads/10m-cultural-vectors/10m-populated-places/), edition 5.1.2 | Published city and town points for locating the intended region or component. | `natural-earth-10m-populated-places`. Select the `ne_id`. | `sources/natural-earth/vector-data/` |
| Map the extent of inland water | [Overture Maps Water](https://docs.overturemaps.org/schema/reference/base/water/) | River, lake, and reservoir polygons in the physical grid. | `overture-base-water-part-` prefix. Use the parent's pinned shards. | `sources/overture/base-water/` |
| Delimit named seas and oceans | [IHO S-130 Global Dataset](https://iho.int/en/standards-and-specifications), edition 1.0.0 | Published extents of seas and oceans. | `iho-s130-global-sea-areas` | `sources/iho/global-sea-areas/` |

## Choose and document the source

1. **Reuse cataloged data.** Look for an existing Neon feature or recipe, then check `atlas.source_assets` for the pinned file. If it exists on another branch, register the same ID and R2 object on yours. [Register a new raw source](../src/worldatlas/source_assets/README.md#register-a-raw-source) only if needed.

2. **Prove each exception.** Start with the default source and edition. For each exception, name the default and show why the alternative fits the same stretch substantially better. If the default lacks coverage, document the gap and check the primary source that defines the feature against the physical grid. Limit the exception to the area the evidence supports.

3. **Prefer a continuous boundary.** Compare complete routes before stitching fragments. Among equally sound routes, use the fewest sources and segments. Try a longer original arc or the shared edge of basin groups before joining individual edges. Explain the geographic convention through gradual transitions.

## Build with production methods

1. **Keep every boundary reproducible.** Replay the division from pinned publisher files through checked-in importers, Neon records and division rules to map cells. Local scripts may measure, compare and visualize candidates. Never paste their output into a recipe as `interpreted_geometry` or a figure trace.

2. **Never place boundary coordinates by hand.** Select source vertices, shared endpoints or actual intersections, or compute the line from raw data with a production method. A coordinate hint may select a junction, arc or route. The importer must determine the actual coordinates, including both ends. [Boundary selectors](../src/worldatlas/source_imports/watersheds/README.md#construction-settings)

3. **Record provenance as you go.** For each segment, record the job, source ID, edition, selectors, clips and joins. Mark each source as **Default** or **Exception** for [that job](#default-sources). Distinguish original geometry from calculated lines, including connectors. Record lengths and shares with the denominator. Replay each join. [Source imports](../src/worldatlas/source_imports/README.md#run-one-construction)

4. **Verify the need for a new capability.** Test existing selectors and other publisher formats first. If they fall short, send WorldAtlas Main a reproducible case, the missing operation and how it would generalize. Continue independent work while it is reviewed.

## Subdivision recipe

For a parent with land, use these four [assignment stages](../src/worldatlas/map_build/division/README.md#how-it-works) in order. Skip stages with no eligible cells.

1. **Establish regions and anchor islands.** Use `scope_component` points to select the landmasses to divide and the fewest major islands needed to guide subsequent island assignments.
   - **Splitting at least one landmass.** Use `divide_area` with `unit=cell`. Supply boundary lines and a [source-derived label point](../src/worldatlas/source_imports/vector/README.md#vector-selections) for each resulting piece. Include any whole anchor islands in the same rule, with one label point per island.
   - **Assigning whole islands only.** Use `assign_area` to assign anchors directly to their regions, with one rule per region and `unit=component`.

2. **Assign remaining islands with `nearest_land`.** Reuse the points selecting the divided land and anchors as `distance_reference`. Each remaining island goes to the child with the nearest eligible shore. Only shores assigned before this stage can guide satellites. Test each anchor by removing it and checking which islands change, even if the anchor itself keeps the same owner.

3. **Assign named seas with `nearest_basin_water`.** Reuse the World division’s S-130 `scope_area` features wherever the parent has basin water and eligible bordering shores. Only children bordering that basin compete.

4. **Fill remaining water with `nearest_water`.** Let adjacent children share lakes and rivers by nearest eligible shore. Avoid overrides that force a water body into one child.

For a water-only parent, use published child extents with `assign_area` or a supported dividing line with `divide_area`. Check gaps, overlaps and connectivity across the longitude seam.

## Review the map and the cells

1. **Build the candidate.** Run [`worldatlas-build`](../src/worldatlas/map_build/README.md#use) with `--divide PARENT_ID --reuse-from OFFICIAL_PARENT_RUN`.

2. **Use the shared review tools.** Read `WorldAtlas-work/analysis/tools/disconnected-component-review/README.md` in the local workspace for commands. Run the applicable checks before writing additional diagnostics.
   - **Mainland.** Use `review.py` to find detached pieces on the largest landmass and render the review page. Check connectivity by shared land edges, then through water assigned to the same child. Inspect river crossings, reservoirs and corner contacts. A lower fragment count alone does not justify moving a boundary.
   - **Islands.** Use `islands.py` to flag suspicious assignments and test anchor removal. Run `island_views.py` to render close-ups and wider terrain views. Keep islands whole unless a physical boundary justifies a split at this scale. One mapped island can span several grid components. Check satellites against independent evidence of group membership and compare competing shore distances.

3. **Visually inspect the rendered maps yourself.** Use your multimodal capabilities to open and examine the images. Generating maps or reading numerical diagnostics alone does not count as visual review. Examine the whole parent, then follow every boundary looking for coarse straight runs, sharp turns and misplaced crossings, including in areas the automated checks missed.

4. **Inspect each suspect area at two scales.** For every flagged or visually suspicious area, open a native-grid close-up and a wider view with ownership colors, the exact source boundary and terrain relief. Compare both sides with the intended physical feature. For each reported issue, check the whole parent for similar cases.

5. **Fix the cause and rebuild.** Group confirmed errors by cause and correct the source line or reference set. Never patch individual cells. Rebuild and compare the same views side by side before and after each fix. Verify the results visually before requesting user review.

6. **Check for regressions.** Verify exact parent coverage, unchanged physical cells and unchanged ownership outside the parent. Compare every changed cell with the previous verified pass. Count land and water changes separately and investigate changes outside the intended area. Recheck prior findings, new fragments and water affected by changed shores. Require identical assignments for recipe-only simplifications.

## Report and hand off the division

Title each chat update `<Parent> · Pass <N>` and use the five headings below. Keep explanations to one or two sentences. Write a separate report only if requested.

1. **Visual comparison.** Inspect the maps yourself before showing them in chat. Show the options side by side during exploration and the complete ownership map with numbered boundary groups and explicit island anchors for the initial division. For every refinement, show before and after side by side at the same scale and extent, or say the map is unchanged. Keep ownership colors consistent, overlay terrain and source boundaries, and highlight changes. Add close-ups or wider views as needed.

2. **Changes.** Point to the physical feature on the map and explain why the proposed division fits it better. Note any tradeoff.

3. **Sources.** Show the full [source tables](#example-source-tables) for the initial division. During refinement, show only changes or say “Unchanged.” Indicate whether each source is the default for its job and justify each exception directly below its table.
   - **Boundaries.** Within each boundary, group consecutive segments that share a source, edition and job. Number the groups consecutively across the division. Match each map number to one row with the segment range, source, edition, status and total length in km. Start a new group when a source resumes after a gap.
   - **Island anchors.** List every explicit anchor island, its assigned child, source, status and why it is needed. For `nearest_land`, give only the number of components assigned automatically.
   - **Water.** List each named basin, its source and status, then state how the remaining water was assigned.

4. **Verification.** Give separate land and water cell changes, connectivity results, regressions and unresolved issues. Say which checks have yet to run.

5. **Next step.** State what you will improve next or recommend finalization. If a decision is needed, give your recommendation.

**Hand off to Main.** Resolve material findings, pass all checks and verify Neon records and source links against the frozen selection. Send Main the pass number, parent ID, official base, run path and selection and map checksums.

### Example source tables

These examples use fictional geography and measurements. Repeat the table for each boundary, continuing the map labels across tables.

#### Mainland boundaries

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

| Island | Assigned region | Source | Default? | Why needed |
| --- | --- | --- | --- | --- |
| Island A | Region A | OpenStreetMap | Yes | Without this reference, six satellite islands go to Region B. |
| Island B | Region B | OpenStreetMap | Yes | The island lies on Region B’s volcanic island arc, but `nearest_land` picks Region A. |

`nearest_land` assigned the remaining 312 land components.

#### Water

| Named basin | Source | Default? |
| --- | --- | --- |
| Western Sea | IHO S-130 v1.0.0 | Yes |
| Eastern Gulf | IHO S-130 v1.0.0 | Yes |

`nearest_basin_water` assigned both basins. `nearest_water` assigned the remaining water.
