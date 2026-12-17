# Geographic divisions

## Plan the division

Record the parent entity, completed official build, physical grid and target level. Reuse them across passes. Review changes to the parent footprint separately. Base every division on geography and geology alone. Exclude current and historical ownership, administration, claims and political borders.

Work through three phases. Each can take several passes. Number passes consecutively from 1 across all three.

1. **Granularity exploration.** Use the shared Phase 1 viewer to compare a few plausible subdivisions of the same parent side by side at the same scale. See `WorldAtlas-work/analysis/tools/granularity-review/README.md` for instructions. Color each proposed region’s extent where geographic evidence supports it. Leave uncertain areas gray. A point alone cannot establish an extent.

   Give each option’s child count, [proposed names](#name-the-divisions), defining physical features and tradeoffs. Recommend one. Explain what a coarser split would combine and which finer distinctions belong one level down. Compare the scale with neighboring divisions without imposing a common child count.

2. **Initial division.** Once the child count, names and geographic scope are settled, identify the regions on either side of each boundary and the physical feature separating them. Review each proposed mainland route over shaded relief before the first build. Use the recipe below to build the first complete division.

3. **Refinement.** Check the whole map for interlocking arms, narrow corridors and isolated pockets. Improve boundaries and island anchors, recheck affected water and compare each pass with the previous verified result.

### Name the divisions

Apply these principles in priority order when proposing names. Revisit them when boundaries change.

1. **Match the geography.** Choose a name that describes the area the division actually covers. Check what it includes and leaves out.
2. **Prefer established usage.** Use the conventional geographic name when it fits the extent. Follow established usage for directional terms.
3. **Make each name clear and unambiguous on its own.** Read it in a worldwide list at the same level with the parent hidden. If it could reasonably mean another place, work the location into the name. Use parentheses only as a last resort. When integrating workers’ divisions, Main checks the combined worldwide list at each level for duplicate or ambiguous names.
4. **Keep it short.** Choose the shortest name that meets the first three principles.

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

3. **Compare complete routes.** Before recommending a boundary, look for competing routes in the default sources. Try a longer original arc or the shared edge of basin groups before stitching fragments. Choose the route that best follows the intended physical feature, even when it is longer or more irregular. Use fewer sources and segments to break a tie. Explain the geographic convention through gradual transitions.

4. **Justify each calculated connector.** First look for a continuous route through published geometry, including routes that move the junctions. Never follow an unrelated feature or tune parameters solely to avoid a connector. Keep connectors short and reproducible. For each one, explain why no geographically sound route closes the gap or why the connector fits the intended feature substantially better.

### Default sources

Search Neon by `dataset_id`, then match the source ID and, when specified, the filename inside the archive. In R2, each dataset lives under `sources/<dataset_id>/`. For example, `osm/nominatim` maps to `sources/osm/nominatim/`. Use the cataloged `r2_key` for the exact file. Keep pass numbers and temporary labels out of IDs and filenames.

The local viewer reads this table. Keep job IDs stable. In the three lookup columns, use code spans separated by commas for alternatives. A `*` matches any sequence of characters. A dash means no archive filename check. A match identifies a candidate default. Check the job, edition, coverage and physical feature before accepting it.

| Job ID | Default source | Dataset ID in Neon and R2 | Source ID pattern | Archive filename | Job and selection guidance |
| --- | --- | --- | --- | --- | --- |
| `landform` | [Named Landforms of the World v3](https://www.arcgis.com/home/item.html?id=882f24d8ea3244eaab0bc0050937374a) | `esri/named-landforms-v3` | `esri-named-landforms-v3-*` | — | Follow the published edge of a mountain system, plateau, plain or basin. |
| `submarine-province` | [Hasterok et al. Global Tectonics](https://github.com/dhasterok/global_tectonics/tree/6cdcbf021178e9adf65e7f9c3d77c5497a976bf4), revision `6cdcbf0` | `hasterok/global-tectonics` | `hasterok-global-tectonics-6cdcbf0-original` | `global_gprv.shp`, `plate_boundaries.shp` | Select submarine provinces by `id` and check `prov_name`. Use plate boundaries for plate contacts. Buried geology can differ from visible relief. |
| `igneous-province` | [EarthByte Large Igneous Provinces v2](https://www.earthbyte.org/gplates-2-5-software-and-data-sets/), Johansson et al. (2018) | `hasterok/global-tectonics` | `hasterok-global-tectonics-6cdcbf0-original` | `Johansson_etal_2018_EarthByte_LIPs_v2.shp` | Select large igneous provinces by `NAME` in `polygon_data/`. Check offshore margins against geology and seafloor relief. |
| `submarine-landform` | [IHO–IOC GEBCO Gazetteer of Undersea Feature Names](https://www.gebco.net/data-products/undersea-feature-names) | `gebco/undersea-feature-names` | `*` | — | Find ridges, trenches, plateaus and basins by name or GEBCO ID. Some records contain only a point. Check lines against seafloor relief. |
| `bathymetry` | [GEBCO 2026 Grid](https://www.gebco.net/data-products-gridded-bathymetry-data/gebco2026-grid), 15″ | `gebco/grid-2026` | `gebco-2026-*` | — | Use seafloor depths to check relief or derive a basin divide or depth contour. Justify the chosen feature and settings. Check that the route follows the intended ridge or slope. |
| `fracture-zone` | [Global Seafloor Fabric (GSFML)](https://gsfml.earthbyte.org/SF/index.html), 2015-06-10 | `earthbyte/global-seafloor-fabric` | `earthbyte-gsfml-seafloor-fabric-20150610-a0c0d64b35b9` | `GSFML_SF_FZ_JW.shp`, `GSFML_SF_FZ_KM.shp`, `GSFML_SF_FZ_MC.shp`, `GSFML_SF_FZ_RM.shp` | Trace a seafloor fracture zone by feature `ID`. Check the trace against seafloor relief and use the GEBCO Gazetteer to confirm named features. |
| `ocean-climate` | [NOAA World Ocean Atlas 2023](https://www.ncei.noaa.gov/access/world-ocean-atlas-2023/), 1991–2020, ¼° | `noaa-ncei/world-ocean-atlas-2023` | `noaa-woa23-1991-2020-*-025deg-*` | — | Trace long-term temperature or salinity with `woa_contour`. Justify depth, threshold and smoothing. |
| `drainage-divide` | [HydroBASINS v1 (standard v1c)](https://www.hydrosheds.org/products/hydrobasins) | `hydrosheds/hydrobasins-v1c` | `hydrosheds-hydrobasins-*` | — | Follow shared catchment edges. Match the region and basin level. |
| `river` | [HydroRIVERS v1](https://www.hydrosheds.org/products/hydrorivers) | `hydrosheds/hydrorivers-v10` | `hydrosheds-hydrorivers-*` | — | Follow the natural river centerline. Match the region. |
| `canal` | [OpenStreetMap waterways](https://wiki.openstreetmap.org/wiki/Waterways) | `osm/way-snapshots`, `osm/relation-snapshots` | `osm-*` | — | Follow `waterway=canal` by name, way or relation ID. |
| `terrain-south` | [Copernicus DEM GLO-30](https://dataspace.copernicus.eu/explore-data/data-collections/copernicus-contributing-missions/collections-description/COP-DEM), edition `2023_1` | `copernicus-dem/glo30` | `copernicus-glo30-*` | — | South of 60°N, use terrain for relief checks and contours. Match tile and edition. |
| `terrain-north` | [ArcticDEM 10 m mosaic](https://www.pgc.umn.edu/data/arcticdem/), edition `v4.1` | `pgc/arcticdem` | `arcticdem-mosaic-*` | — | At or north of 60°N, use the 10 m mosaic for relief checks and contours. Fill ArcticDEM gaps with Copernicus GLO-30 `2023_1`. [Terrain settings](../src/worldatlas/source_imports/watersheds/README.md#terrain-and-flow) Match tile, resolution and edition. |
| `coastline` | [OpenStreetMap land polygons](https://osmdata.openstreetmap.de/data/land-polygons.html) | `osm/land-polygons` | `osm-land-polygons-split-4326` | — | Locate the coastline used in the physical grid. |
| `island` | [OpenStreetMap geographic place features](https://wiki.openstreetmap.org/wiki/Tag:place%3Darchipelago) | `osm/nominatim`, `osm/node-snapshots`, `osm/way-snapshots`, `osm/relation-snapshots`, `osm/area-extracts` | `osm-*` | — | Find `place=island`, `place=islet` or `place=archipelago` by geographic name or object ID. |
| `island-region` | [Natural Earth physical labels, 1:10m](https://www.naturalearthdata.com/downloads/10m-physical-vectors/10m-physical-labels/), edition 5.0.0 | `natural-earth/vector-data` | `natural-earth-10m-geographic-labels` | — | Scope a named island region at continental scale by `NE_ID`. |
| `place` | [Natural Earth populated places, 1:10m](https://www.naturalearthdata.com/downloads/10m-cultural-vectors/10m-populated-places/), edition 5.1.2 | `natural-earth/vector-data` | `natural-earth-10m-populated-places` | — | Select a city or town by `ne_id` to label a region or locate a component. |
| `inland-water` | [Overture Maps Water](https://docs.overturemaps.org/schema/reference/base/water/) | `overture/base-water` | `overture-base-water-part-*` | — | Use the parent’s pinned river, lake and reservoir polygons. |
| `sea` | [IHO S-130 Global Dataset](https://iho.int/en/standards-and-specifications), edition 1.0.0 | `iho/global-sea-areas` | `iho-s130-global-sea-areas-1.0.0` | — | Delimit named seas and oceans. |

Propose a new default when a recurring job has a reliable, authoritative source with broad coverage. Show Main where it worked, how it compares with existing defaults, and where its coverage ends.

## Build with production methods

1. **Keep every boundary reproducible.** Replay the division from pinned publisher files through checked-in importers, Neon records and division rules to map cells. Verify that each construction, including its joins, replays from the saved recipe and pinned sources. Local scripts may measure, compare and visualize candidates. Never paste their output into a recipe as `interpreted_geometry` or a figure trace. [Source imports](../src/worldatlas/source_imports/README.md#run-one-construction)

2. **Never place boundary coordinates by hand.** Select source vertices, shared endpoints or actual intersections, or compute the line from raw data with a production method. A coordinate hint may select a junction, arc or route. The importer must derive every boundary coordinate from the source, including each segment’s start and end points. [Boundary selectors](../src/worldatlas/source_imports/watersheds/README.md#construction-settings)

3. **Verify the need for a new capability.** Test existing selectors and other publisher formats first. If they fall short, send WorldAtlas Main a reproducible case, the missing operation and how it would generalize. Continue independent work while it is reviewed.

## Review the map and the cells

1. **Preview complete routes.** Compare alternatives side by side over relief and published feature outlines. Inspect junctions up close, then zoom out to see which features each route keeps together or splits. A ridge crest may separate drainage basins even when the plain ends at the foot of the ridge.

   Use an elevation contour when a consistent height marks the transition. Vary height and smoothing separately. If a small change moves the line to another slope or changes which region contains a landform, use independent evidence to choose between routes.

   Run [`worldatlas-build`](../src/worldatlas/map_build/README.md#use) with `--divide PARENT_ID --reuse-from OFFICIAL_PARENT_RUN`.

2. **Use the shared review tools.** Read `WorldAtlas-work/analysis/tools/disconnected-component-review/README.md` for commands. Use existing checks first. Ask Main to add recurring checks to the shared tools. Keep local scripts for case-specific investigations.
   - **Mainland.** Use `review.py` to find detached pieces on the largest landmass and render the review page. Check connectivity by shared land edges, then through water assigned to the same child. Inspect river crossings, reservoirs and corner contacts. A lower fragment count alone does not justify moving a boundary.
   - **Island anchors.** Use `islands.py --test-anchor FEATURE_ID` when a single unscoped `nearest_land` rule assigns whole components and another eligible reference shore remains. Test all anchors in one run by repeating `--test-anchor`. Reuse previous audit results when changes cannot affect island assignments. For each explicit anchor, check which child would receive the island without its explicit assignment and which other islands depend on its shore. For scoped rules, replay the comparison within each rule’s scope.
   - **Island groups.** Inspect flagged cases with `island_views.py`. Keep islands whole unless a physical boundary justifies a split at this scale. One mapped island can span several grid components. Check satellites against independent evidence of group membership and compare competing shore distances.

3. **Regenerate your review page.** For every completed initial division or refinement pass, save `WorldAtlas-work/analysis/workers/<worker>/<parent_id>/review-<pass>/notes.json` beside the audits. Write `{}` if there are no annotations. Use `labels` for feature names and `segments` for source decisions keyed by feature ID and one-based segment number. Give every exception its job ID and a justification. See `WorldAtlas-work/analysis/tools/division-review/README.md` for the format.

   Run the shared viewer from the WorldAtlas checkout. Replace `RUN` with the completed run directory or its name under `runs/`. The viewer finds the notes automatically from the parent and `pass-<N>` in the run name. Give the previous verified run first if the page does not yet contain it. Keep experimental builds separate.

   ```sh
   work=../WorldAtlas-work
   PYTHONPATH=src "$work/runtime/env/bin/python" "$work/analysis/tools/division-review/build.py" RUN
   ```

   Open `WorldAtlas-work/analysis/workers/<worker>/division-review.html`. For each updated parent, confirm the pass and run in **Build info**. Inspect each applicable rule. Use **Compare** to link the two map views. Open **Checks** to see findings and coverage. A missing audit leaves that check unverified.

4. **Inspect the whole map yourself.** Open the rendered images and visually follow every boundary, including stretches with no warnings. Viewer findings are advisory. Automated checks can miss broad shifts, subtle transitions and complex junctions.

   For parents with land, the viewer compares shared dry edges on the ownership grid with Copernicus GLO-30 elevations. It uses the nearby segment’s job and construction method to interpret the terrain. Check the reported coverage and inspect gaps separately.

   - **Relief.** Look for split or isolated hills and depressions, abrupt climbs or dips, and drift from ridges, valleys or steep slopes.
   - **Shape.** Check whether the surrounding terrain explains narrow extensions, repeated bends, tight turns and straight crossings.

   For mainland boundaries, replace `WORKER` with the worker directory name and `PARENT_ID` with the parent entity ID. The first command follows each route in overlapping views. The second renders every terrain finding at both scales. Confirm the run name and open the PNGs in the printed directory.

   ```sh
   tool=../WorldAtlas-work/analysis/tools/division-review
   node "$tool/terrain.cjs" WORKER PARENT_ID
   node "$tool/terrain.cjs" WORKER PARENT_ID checks
   ```

5. **Inspect each suspect area at two scales.** For every flag and anything suspicious you spot yourself, compare a native-grid close-up with a wider view showing ownership, the source line and relief. To inspect another land location, replace `checks` with `LONGITUDE LATITUDE`. Use **Audit evidence** to see what triggered a flag. Keep a boundary when the intended physical feature explains the crossing.

   Confirm heights and contours with the [default terrain source](#default-sources) for that latitude, including ArcticDEM at or north of 60°N. If a river or shore looks misplaced, use [JRC Global Surface Water Occurrence v1.5](https://global-surface-water.appspot.com/download) to check how often satellites saw open water there. A low reading alone cannot rule out a narrow or vegetated channel.

6. **Fix the cause and rebuild.** Look for the same error elsewhere in the parent. Correct the source line or reference set. Never patch individual cells. Rebuild and compare the same views side by side before and after each fix. Verify the results visually before requesting user review.

7. **Check for regressions.** Compare every build with the official parent. Verify that the children exactly cover the parent, the physical grid is unchanged and ownership outside the parent is preserved. When a previous verified pass exists, also compare every changed cell against it. Count land and water changes separately and investigate changes outside the intended area. Recheck prior findings, new fragments and water affected by changed shores. Require identical assignments for recipe-only simplifications.

## Report and hand off the division

Use `<Parent> · Pass <N>` for the title. Count reviewable passes, not failed trials. Keep the final chat update brief. Include the visual and any open decision in the final reply even if you shared them earlier.

1. **Visual.** In the final reply, give each updated parent a clickable link labeled with its name and pass number. Append `#<parent_id>` to the viewer’s absolute file path.
   - **Granularity exploration.** Link to `granularity-review.html` and include one representative comparison map inline.
   - **Initial division and refinement.** Link to `division-review.html`. Add a close-up when it helps explain a decision.
2. **Changes.** Name the physical feature, the reason for the choice and any important tradeoff. Call out new source exceptions.
3. **Verification.** During exploration, inspect the rendered maps and flag unresolved areas. For completed builds, summarize coverage, connectivity, unresolved findings and missing checks. For refinements, give changed land and water cell counts separately. If the region definitions changed, explain how they correspond before comparing counts.
4. **Next step.** Recommend a correction or finalization. Identify any decision that needs the user.

### What the division viewer should show

1. **Boundaries.** Give each group of consecutive segments with the same source, edition and job a unique map number. Check the line, individual segment lengths, selection settings and joins. Confirm the suggested default against the intended job and edition. Resolve unrated uses and justify every exception against the default on the same reach.
2. **Islands.** Show each explicit anchor, its owner, source and role as a distance reference. Use the anchor tests to explain why it is needed. Summarize automatic assignments by component count.
3. **Water.** Show each named basin, its source and the remaining-water rule where applicable. For water-only parents, review the actual dividing lines or assigned extents.

Keep the details in the viewer. Do not write a separate report.

---

**Hand off to Main.** Complete the build and regression checks, resolve confirmed geographic errors and verify Neon records and source links against the frozen selection. Reviewed warnings may remain when the geography supports the result. Send Main the pass number, parent ID, official base, run path and selection and map checksums. Main runs the same viewer with `--combine`, checks the displayed passes against the handoffs and independently reviews the combined page before integration.
