# Geographic divisions

## Define the division

Record the official parent build, the physical land and water grid, and the target subdivision level. Reuse those pins across candidates. Review any change to the parent footprint separately.

Start with coherent mainland regions at the scale of the division. For each shared boundary, name the two physical regions and the feature that separates them before looking for a line. Base the choice entirely on physical geography and geology, independent of current or historical political ownership, administration, claims, and borders.

Use drainage divides where they separate the intended regions. Do not group detailed catchments by outlet to define the regions themselves.

## Default sources

The R2 prefixes below are in the `worldatlas` bucket. Use the Neon record's `r2_bucket` and `r2_key` for the exact object.

| Job | Default source | What it gives us | Find in Neon | Find in R2 |
| --- | --- | --- | --- | --- |
| Separate major landform regions | [Named Landforms of the World v3](https://www.arcgis.com/home/item.html?id=882f24d8ea3244eaab0bc0050937374a) | Published boundaries of named mountain systems, plateaus, plains, and basins. Check that the chosen line follows the intended transition on the terrain. | IDs starting with `esri-named-landforms-v3-`. Select the layer and features for the reach. | `sources/esri/named-landforms-v3-landforms/`, `sources/esri/named-landforms-v3-provinces/`, `sources/esri/named-landforms-v3-atlas-asia/` |
| Follow a drainage divide | [HydroBASINS v1 (standard v1c)](https://www.hydrosheds.org/products/hydrobasins) | Shared edges of catchments that drain in different directions. Use the basin level that fits the boundary. | IDs starting with `hydrosheds-hydrobasins-`, with the region and basin level in the ID. | `sources/hydrosheds/hydrobasins/`, `sources/hydrosheds/hydrobasins-v1c/` |
| Follow a natural river channel | [HydroRIVERS v1](https://www.hydrosheds.org/products/hydrorivers) | The mapped centerline where the natural channel defines the boundary. | IDs starting with `hydrosheds-hydrorivers-`. Match the region. | `sources/hydrosheds/hydrorivers-v10/` |
| Follow a canal | [OpenStreetMap waterways](https://wiki.openstreetmap.org/wiki/Waterways) | The mapped `waterway=canal` centerline where the canal defines the boundary. | Search by the canal's name or OpenStreetMap way or relation ID. | `sources/osm/way-snapshots/` |
| Locate a boundary from terrain south of 60°N | [Copernicus DEM GLO-30](https://dataspace.copernicus.eu/explore-data/data-collections/copernicus-contributing-missions/collections-description/COP-DEM), edition `2023_1` | Elevation samples about 30 m apart at the equator for checking relief or tracing a reproducible contour. | IDs starting with `copernicus-glo30-`. Match the tile coordinates and verify the edition. | `sources/copernicus-dem/glo30/` |
| Locate a boundary from terrain at or north of 60°N | [ArcticDEM 10 m mosaic](https://www.pgc.umn.edu/data/arcticdem/), edition `v4.1` | Finer elevation data for checking relief and tracing terrain boundaries. Fill missing elevations with Copernicus GLO-30 `2023_1`. | IDs starting with `arcticdem-mosaic-`. Match the tile, resolution, and edition. | `sources/pgc/arcticdem/` |
| Locate the physical coastline | [OpenStreetMap land polygons](https://osmdata.openstreetmap.de/data/land-polygons.html) | The land–sea edge from the same pinned split WGS 84 polygons used to build the physical grid. | `osm-land-polygons-split-4326`. | `sources/osm/land-polygons/` |
| Identify a local island or archipelago | [OpenStreetMap geographic place features](https://wiki.openstreetmap.org/wiki/Tag:place%3Darchipelago) | Named `place=island`, `place=islet`, or `place=archipelago` features. Verify island members against the physical coastline. | Search by geographic name or OpenStreetMap object ID. | `sources/osm/relation-snapshots/`, `sources/osm/area-extracts/`, `sources/osm/nominatim/`, `sources/openstreetmap/nominatim/` |
| Scope a named island region at continental scale | [Natural Earth physical labels, 1:50m](https://www.naturalearthdata.com/downloads/50m-physical-vectors/50m-physical-labels/), edition 5.0.0 | Broad geographic label areas for named island chains and regions. Check the actual land components selected and verify fringe membership independently. | `natural-earth-50m-geographic-labels`. Select the `NE_ID`. | `sources/natural-earth/vector-data/` |
| Map the extent of inland water | [Overture Maps Water](https://docs.overturemaps.org/schema/reference/base/water/) | Polygons for rivers, lakes, reservoirs, and other inland water in the physical grid. | IDs starting with `overture-base-water-part-`. Use the shards pinned by the parent build. | `sources/overture/base-water/` |
| Delimit named seas and oceans | [IHO S-130 Global Dataset](https://iho.int/en/standards-and-specifications), edition 1.0.0 | Published extents for assigning water cells to named seas and oceans. | `iho-s130-global-sea-areas`. | `sources/iho/global-sea-areas/` |

## Choose and document the source

Use one default source per job. Check Neon for an existing feature or construction that fits. If you need a new feature, look up the raw file in `atlas.source_assets` on your working branch. Reuse the local cache or fetch the pinned file using the catalog's R2 bucket and key. If another branch already catalogs the file, reuse that pin and R2 object on your branch. Download from the publisher and register the file when it is missing from the catalog. Replay with the editions and checksums pinned by the build. [Register a raw source](../src/worldatlas/source_assets/README.md#register-a-raw-source) · [Source imports](../src/worldatlas/source_imports/README.md)

For ArcticDEM gap filling, align Copernicus GLO-30 to the ArcticDEM grid and convert its EGM2008 heights to the WGS 84 ellipsoid using `nga-egm2008-geoid-2.5-minute`. Fill only missing elevations and preserve valid ArcticDEM samples. [Watershed terrain settings](../src/worldatlas/source_imports/watersheds/README.md) · [ArcticDEM height reference](https://www.pgc.umn.edu/guides/stereo-derived-elevation-models/pgc-dem-products-arcticdem-rema-and-earthdem/)

Try to trace the whole shared boundary from one geographic source. Start with the default at the appropriate layer or resolution, and compare complete alternatives if it falls short. When replacing a flawed boundary, recheck the full route against the intended physical feature before retaining any part of the inherited line. If the feature changes along the route or the evidence requires multiple sources, join them at actual intersections or shared source endpoints. Where the landscape changes gradually, document the geographic convention used to choose the line.

Using a different source or edition in place of the listed default for the same job is a source exception. Compare both sources on the same stretch of boundary or the same geographic area. Use primary evidence to show that the alternative locates the intended feature materially better, or document the gap if the default has no coverage there and show what supports the replacement. Limit the exception to the area the evidence supports. If the evidence is inconclusive, flag the area for review.

Use named island features to establish identity and geographic membership. Use the physical coastline to select whole land components. Where a group scope controls the assignment, check that it includes the geographic members and excludes adjacent islands in other groups. For a published geological or biogeographic separator without a global equivalent, use the original study that defines the separator and check its trace against the physical grid.

Number reaches as you work. Record clipped publisher geometry, geometry calculated by a production method, and hand-placed geometry separately. A line sketched over terrain belongs in the hand-placed category. Report lengths and shares, state the denominator, and verify that every contact replays.

## Build with production methods

Another worker must be able to start with the pinned source files and saved Neon recipes, run the checked-in code, and reproduce the same features and map-cell assignments.

1. **Build source-derived features with an importer.** Save the source IDs and the choices the importer needs, such as which pieces to select, where to clip them, and which intersections to use as joins. Keep one-off scripts and the geometry they generate in the review workspace. [Source imports](../src/worldatlas/source_imports/README.md#run-one-construction)

2. **Document coordinates chosen by hand.** Use these recipes only for coordinates you select directly from the evidence. Cite the source and explain how you chose the coordinates. A one-off script's output is computed geometry even if you paste it into a recipe by hand. Have a checked-in importer reproduce the calculation from pinned inputs.

   `interpreted_geometry` stores a label point, a point that selects connected land or water, or a scope polygon. When tracing a boundary from a published figure, record the figure and page, and use `geodesic_trace` to join the points you selected. [Points and scope polygons](../src/worldatlas/source_imports/interpreted/README.md) · [Traces from source figures](../src/worldatlas/source_imports/traces/README.md)

3. **Assign the cells with division rules.** Use `divide_area` for mainland seams. Keep true islands whole and let `nearest_land` assign ordinary islands. Use `assign_area` for the few reference islands that need an explicit assignment. Show what `nearest_land` would do and give the geographic reason for each override. [Division rules](../src/worldatlas/map_build/division/README.md)

   When subdividing an existing parent, run `worldatlas-build` with `--divide PARENT_ID --reuse-from OFFICIAL_PARENT_RUN`. Use the parent entity ID and the completed run directory you recorded for this division. [Build command and options](../src/worldatlas/map_build/README.md#use)

If the existing importers or division rules cannot express an operation, show what you tried and explain how the capability would apply elsewhere. Ask WorldAtlas Main to implement it before using it in a candidate.

## Review the map and the cells

- **Review the whole division, then zoom in on difficult boundaries.** Preview the regions together and inspect both sides of each shared boundary before a full build. After building, overlay the exact source line and terrain on the ownership grid to check which side the cells were assigned to. Show plausible alternatives on the same map and grid, and explain why you chose one.
- **Diagnose every detached piece before editing.** Map it on the native grid and check dry-land connectivity. Distinguish true islands, river-separated floodplains, reservoir edges, grid-corner contacts, and fragments caused by the boundary itself. The two banks of a floodplain can belong to the same region. Fix genuine boundary errors upstream in the line used by `divide_area` and rebuild. Keep the assembled grid free of ownership patches.
- **Compare exact cell assignments.** Verify complete coverage of the frozen parent footprint, unchanged ownership outside it, and whole-island assignment. Compare each candidate with its predecessor, report land and water changes separately, and check that all changed cells fall in the expected areas. Retest source switches and difficult junctions at native scale.

## Division review checklist

Start with the numbered boundary map and the decisions that need review. Give the candidate and parent IDs, the build that defined the parent footprint, and the path to the completed build and its frozen input selection.

1. **Raw evidence.** Give the source IDs, providers, editions, and checksums. Point to the exact files, provider features, raster bounds, pages, or figures used. Explain what each supports and record exceptions and open questions.
2. **Construction.** Give each Neon construction ID, importer method, and exact arguments. Explain selected parts, joins, and coordinate conversions that affect the result.
3. **Saved features.** Give the Neon feature IDs and geometry types. Explain what each geometry represents and how the rules use it.
4. **Assignment.** List rules in build order. For each rule, give its operation, physical class, unit, `unassigned_only` setting, feature IDs and roles, target IDs, and other settings that affect the result. Explain what it claims and which earlier assignments it depends on.
5. **Results.** Give cell counts by child and physical class. Link the exact cell comparisons and component checks, including coverage and any conflicts. Point out the specific places to inspect in the preview.
