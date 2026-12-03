# Geographic divisions

## Define the division

Record the official parent build, its physical land and water grid, and the target level. Reuse the same inputs across candidates. Review changes to the parent footprint separately.

Define coherent mainland regions at the scale of the division. For each shared boundary, name the neighboring regions and the physical feature that separates them before choosing a source. Base those choices on geography and geology alone, independent of current or historical political ownership, administration, claims, and borders. Choose the regions first, then use drainage divides where they separate those regions.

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
| Scope a named island region at continental scale | [Natural Earth physical labels, 1:50m](https://www.naturalearthdata.com/downloads/50m-physical-vectors/50m-physical-labels/), edition 5.0.0 | Broad areas for named island chains and regions. | `natural-earth-50m-geographic-labels`. Select the `NE_ID`. | `sources/natural-earth/vector-data/` |
| Map the extent of inland water | [Overture Maps Water](https://docs.overturemaps.org/schema/reference/base/water/) | River, lake, and reservoir polygons in the physical grid. | `overture-base-water-part-` prefix. Use the parent's pinned shards. | `sources/overture/base-water/` |
| Delimit named seas and oceans | [IHO S-130 Global Dataset](https://iho.int/en/standards-and-specifications), edition 1.0.0 | Published extents of seas and oceans. | `iho-s130-global-sea-areas` | `sources/iho/global-sea-areas/` |

## Choose and document the source

Prefer the simplest construction that faithfully represents the geographic feature. Ground every segment and join in geographic evidence.

1. **Reuse cataloged data.** Look in Neon for a feature or recipe that fits, then look for the raw file in `atlas.source_assets`. If another branch already has the pin, register that pin on your branch and reuse the R2 object or cached copy. Download from the publisher and register the file if the catalog lacks it. [Raw source registration](../src/worldatlas/source_assets/README.md#register-a-raw-source)

2. **Use as few sources and segments as the geography allows.** Look for a single continuous boundary at the appropriate scale. Compare complete alternatives before mixing sources or keeping part of an inherited line. Join segments at real intersections or shared endpoints. Explain how you chose the line through any gradual transition. For island groups, use the named source to identify members and the physical coastline to select whole islands. Verify fringe islands independently and check that nearby nonmembers stay outside the scope.

3. **Use the strongest source for the feature.** Start with the default source and edition for the job. Compare any proposed exception on the same boundary stretch or area. Require strong primary evidence that the alternative is materially more accurate or authoritative for the feature, or that it fills a documented coverage gap. Limit the exception to the area the evidence supports and flag inconclusive reaches for review. For an established geological or biogeographic separator without a global equivalent, use the study that defines it and check the trace on the physical grid.

4. **Record where the line came from.** Number each reach and distinguish original publisher geometry, geometry calculated by production code, and coordinates placed by hand. Count a line sketched over terrain as hand-placed. Report the lengths and shares of each type, state the denominator, and verify that every join replays.

## Build with production methods

Use existing importers and division rules for every calculation that determines a division's coordinates or cell assignments. Another worker must be able to reproduce both from pinned source files and saved Neon recipes using the checked-in code. Use local scripts for review tasks such as measuring differences and visualizing results.

1. **Preserve original geometry and derive features reproducibly.** Take as much of each boundary segment as possible from original publisher geometry or from calculations that a checked-in importer can reproduce from pinned raw sources. Save the source IDs and the choices needed to reproduce the result, such as which pieces to select, where to clip them, and which intersections to use as joins. [Source imports](../src/worldatlas/source_imports/README.md#run-one-construction)

2. **Place boundary coordinates by hand only when necessary.** Reserve manual drawing for required stretches that supported sources and reproducible calculations cannot supply. Use these recipes only for coordinates you select directly from the evidence. Cite the source and explain how you chose the coordinates.

   `interpreted_geometry` stores a label point, a point that selects connected land or water, or a scope polygon. When tracing a boundary from a published figure, record the figure and page, and use `geodesic_trace` to join the points you selected. [Points and scope polygons](../src/worldatlas/source_imports/interpreted/README.md) · [Traces from source figures](../src/worldatlas/source_imports/traces/README.md)

If the existing importers or division rules cannot express an operation, show what you tried and explain how the capability would apply elsewhere. Ask WorldAtlas Main to implement it before using it in a candidate.

## Subdivision recipe

Keep this order and use the steps that fit the parent. [Division rules](../src/worldatlas/map_build/division/README.md)

1. **Import the mainland boundaries.** Build the shared lines and save label points that identify the child regions.
2. **Split the mainland.** Run `divide_area` on the parent's mainland using those lines and label points.
3. **Assign key islands first (optional).** Use `assign_area` for a whole island when geography calls for a different owner than the default would choose, or when the island needs an owner early so its shores can guide nearby islands. Show which assignments the explicit rule affects and explain the geographic reason.
4. **Assign the remaining islands.** Use `nearest_land` to assign each whole island to the child with the closest eligible reference shore. Select any islands from step 3 that should guide nearby assignments as `distance_reference` points.
5. **Add a named-basin rule (rare exception).** If the nearest shore belongs to a child that does not border the basin and the assignment is geographically wrong, use `nearest_basin_water` with a documented basin extent. It limits the search to the shores of children that border the basin.
6. **Assign the remaining water.** Use `nearest_water` as the default water rule for a subdivision with eligible shores.

A landlocked province can use `divide_area` along a ridge and assign an enclosed lake explicitly if needed. An archipelago can use a few reference islands and `nearest_land`. A water-only parent with published child extents can use `assign_area` directly.

Focus most review cycles on the mainland boundary lines in step 1 and the explicit island assignments in step 3. Recheck water whenever the land assignments change because the water rules use the resulting shore owners.

When subdividing an existing parent, run `worldatlas-build` with `--divide PARENT_ID --reuse-from OFFICIAL_PARENT_RUN`. Use the parent entity ID and the completed run directory recorded for this division. [Build command and options](../src/worldatlas/map_build/README.md#use)

## Review the map and the cells

- **Review the whole division, then zoom in on difficult boundaries.** Preview the regions and their shared boundaries before a full build. Overlay the exact source line and relief on the finished grid to check both sides of each difficult stretch. Compare plausible alternatives on the same grid and explain the choice.
- **Diagnose detached pieces before editing.** Check dry-land connectivity at native resolution. Look for true islands, river-separated floodplains, reservoir edges, and grid-corner contacts. A river can separate two pieces of the same region. Fix boundary errors in the line used by `divide_area`, then rebuild.
- **Compare exact cell assignments.** Verify full parent coverage, unchanged ownership outside the parent, and whole-island assignments. Compare with the previous candidate and report land and water changes separately. Check every changed cell is in an expected area, especially at source switches and difficult joins.

## Division review checklist

Lead with the numbered boundary map and the decisions to review. Give the candidate and parent IDs, the parent build, and the paths to the completed run and its frozen input selection.

1. **Raw evidence.** Give the source IDs, providers, editions, and checksums. Identify the exact files, features, raster bounds, or figures and pages used. Explain what they support and record exceptions and open questions.
2. **Construction.** Give the construction ID, importer, and exact arguments. Explain the selections, joins, and coordinate conversions that affect the result.
3. **Saved features.** Give each Neon feature ID, geometry type, and purpose.
4. **Assignment.** List rules in build order. Give each rule's operation, physical class, unit, `unassigned_only` setting, feature IDs and roles, target IDs, and other settings that affect its claims. Note any dependencies on earlier rules.
5. **Results.** Give cell counts by child and physical class. Link the grid comparison and component checks, including coverage and any conflicts. Point out where to inspect the preview.
