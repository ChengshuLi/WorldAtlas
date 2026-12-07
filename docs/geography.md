# Geographic divisions

## Define the division

Record the official parent build, physical land and water grid, and target level. Reuse those inputs across candidates. Review parent footprint changes separately.

Define coherent mainland regions at the scale of the division. Before choosing a source, name the regions on each side and the physical feature that separates them. Use drainage divides where they separate those regions. Base the division solely on geography and geology, independent of current or historical political ownership, administration, claims, and borders.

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

Prefer the simplest construction that faithfully represents the geographic feature. Ground every segment and join in geographic evidence.

1. **Reuse cataloged data.** Check Neon for a suitable feature or recipe, then check `atlas.source_assets` for the raw file. If the pin is on another branch, register it on yours and reuse the R2 object or cached copy. Download from the publisher and register the file if the catalog lacks it. [Raw source registration](../src/worldatlas/source_assets/README.md#register-a-raw-source)

2. **Start with the default source and edition.** Compare any alternative against the default on the same stretch or area. Use a different source or edition only when strong primary evidence shows a material gain in accuracy or authority, or supports filling a documented coverage gap. Limit the exception to the area the evidence supports and flag inconclusive stretches. For a geological or biogeographic separator with no global equivalent, use the study that defines it and check the trace on the physical grid.

3. **Use as few sources and segments as the geography allows.** Look for one continuous boundary at the right scale. Compare complete alternatives before mixing sources or retaining part of an inherited line. Join at real intersections or shared endpoints. Explain the choice of line through any gradual transition.

4. **Record where the line came from.** Number each stretch and classify it as original publisher geometry, geometry calculated by production code, or hand-placed geometry. Include lines sketched over terrain in the hand-placed total. Report each type's length and share, state the denominator, and verify that every join replays.

For island groups, use the geographic source to identify members and the physical coastline to select whole islands. Independently verify that fringe members are included and nearby nonmembers are excluded.

## Build with production methods

Use checked-in importers and division rules for every calculation that determines coordinates or cell ownership. Another worker must be able to reproduce the geometry and assignments from pinned raw files and saved Neon records. Use local scripts to inspect and compare results.

1. **Maximize source-backed geometry.** Use original publisher geometry or calculations from pinned raw sources for as much of each boundary segment as possible. Save the source IDs, selections, clips, and joins in the import recipe. Use a label point derived from a published polygon when it falls inside the intended piece of the division. [Source imports](../src/worldatlas/source_imports/README.md#run-one-construction) · [Vector selections](../src/worldatlas/source_imports/vector/README.md#vector-selections)

2. **Place boundary coordinates by hand only when necessary.** Reserve manual drawing for required stretches that available sources and reproducible calculations cannot supply. Choose hand-entered coordinates directly from the evidence, cite it, and explain each choice.

   Use `interpreted_geometry` for hand-selected label points, points that select connected land or water, and scope polygons. For a trace from a published figure, record the figure and page and use `geodesic_trace` to join the selected points. [Points and scope polygons](../src/worldatlas/source_imports/interpreted/README.md) · [Traces from source figures](../src/worldatlas/source_imports/traces/README.md)

If production methods cannot express an operation, show what you tried and where else the capability would apply. Ask WorldAtlas Main to implement it before using it in a candidate.

## Subdivision recipe

Keep this order and use the steps that fit the parent. [Division rules](../src/worldatlas/map_build/division/README.md)

1. **Import mainland boundaries.** Build the shared lines and save label points for the child regions.
2. **Split the mainland.** Use `divide_area` with those lines and label points.
3. **Assign key islands first (optional).** Use `assign_area` for whole islands that need a different owner than `nearest_land` would choose or whose shores should guide nearby island assignments. Show which assignments change and why.
4. **Assign the remaining islands.** Use `nearest_land` to give each whole island to the child with the closest eligible reference shore. Use `distance_reference` points to select the islands from step 3 whose shores should guide the search.
5. **Assign existing named sea basins first.** For a land-bearing subdivision, reuse the S-130 `scope_area` features linked to the World division’s `nearest_basin_water` rules. Add a basin rule wherever an existing basin covers eligible water. Only children with shores in the basin participate.
6. **Assign the remaining water.** Use `nearest_water` for water still unassigned after the basin rules.

A landlocked province can use `divide_area` along a ridge and assign an enclosed lake explicitly if needed. An archipelago can use a few reference islands and `nearest_land`. A water-only parent with published child extents can use `assign_area` directly.

Add `--divide PARENT_ID --reuse-from OFFICIAL_PARENT_RUN` to the standard `worldatlas-build` command. Use the parent entity ID and the path to its completed official run. [Build command and options](../src/worldatlas/map_build/README.md#use)

## Review the map and the cells

Focus review cycles on mainland boundaries and explicit island assignments. Recheck water when land ownership changes because the shore owners can change too.

- **Review the whole division and difficult stretches.** Preview the whole division before a full build. On the finished grid, overlay the exact source lines and relief to inspect both sides of difficult stretches. Compare alternatives on the same grid and explain the choice.
- **Diagnose detached pieces before editing.** Check dry-land connectivity at native resolution. Distinguish islands, river-separated floodplains, reservoir edges, and grid-corner contacts from actual boundary errors. Fix boundary errors in the line used by `divide_area`, then rebuild.
- **Compare exact cells.** Verify full parent coverage, unchanged ownership outside the parent, and whole-island assignments. Compare with the previous candidate and report land and water changes separately. Check that every changed cell is in an expected area, especially at source switches and difficult joins.

## Division review checklist

Lead with the numbered boundary map and decisions to review. Include the candidate ID, parent entity ID and build, and paths to the completed run and frozen input selection.

1. **Raw evidence.** List source IDs, providers, editions, and checksums. Identify the exact files, features, raster bounds, or figures and pages. Say what the evidence supports. Record exceptions and open questions.
2. **Construction.** Give the construction ID, importer, and exact arguments. Explain selections, joins, and coordinate conversions that affect the result.
3. **Saved features.** List each Neon feature ID, geometry type, and purpose.
4. **Assignment.** In build order, list each rule's operation, physical class, unit, `unassigned_only` setting, feature IDs and roles, target IDs, and other settings that affect its claims. Note dependencies on earlier rules.
5. **Results.** Give cell counts by child and physical class. Link the preview, grid comparison, and component checks. Report coverage and any conflicts.
