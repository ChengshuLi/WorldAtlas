# Geographic divisions

## Define the division

Record the official parent build, the physical land and water grid, and the target subdivision level. Reuse those pins across candidates. Review any change to the parent footprint separately.

Start with coherent mainland regions at the scale of the division. For each shared boundary, name the two physical regions and the feature that separates them before looking for a line. Base the choice entirely on physical geography and geology, independent of current or historical political ownership, administration, claims, and borders.

Use drainage divides where they separate the intended regions. Do not group detailed catchments by outlet to define the regions themselves.

## Default sources

| Job | Default source | What it gives us |
| --- | --- | --- |
| Separate major landform regions | [Named Landforms of the World v3](https://www.arcgis.com/home/item.html?id=882f24d8ea3244eaab0bc0050937374a) | Published boundaries of named mountain systems, plateaus, plains, and basins. Check that the chosen line follows the intended transition on the terrain. |
| Follow a drainage divide | [HydroBASINS v1 (standard v1c)](https://www.hydrosheds.org/products/hydrobasins) | Shared edges of catchments that drain in different directions. Use the basin level that fits the boundary. |
| Follow a river channel | [HydroRIVERS v1](https://www.hydrosheds.org/products/hydrorivers) | The mapped river centerline where the channel itself defines the boundary. |
| Locate a boundary from terrain | [Copernicus DEM GLO-30](https://dataspace.copernicus.eu/explore-data/data-collections/copernicus-contributing-missions/collections-description/COP-DEM), edition `2023_1` | Elevation samples about 30 m apart at the equator for checking relief or tracing a reproducible contour. |
| Locate the physical coastline | [OpenStreetMap land polygons](https://osmdata.openstreetmap.de/data/land-polygons.html) | The land–sea edge from the same pinned split WGS 84 polygons used to build the physical grid. |
| Map the extent of inland water | [Overture Maps Water](https://docs.overturemaps.org/schema/reference/base/water/) | Polygons for rivers, lakes, reservoirs, and other inland water in the physical grid. |
| Delimit named seas and oceans | [IHO S-130 Global Dataset](https://iho.int/en/standards-and-specifications), edition 1.0.0 | Published extents for assigning water cells to named seas and oceans. |

## Choose and document the source

Use one default source per job. Check Neon for an existing feature or construction that fits. If you need a new feature, reuse the pinned publisher files in R2. Register the original publisher file through the existing source workflow if it is missing. Replay with the editions and checksums pinned by the build. [Register a raw source](src/worldatlas/source_assets/README.md#register-a-raw-source) · [Source imports](src/worldatlas/source_imports/README.md)

Try a long, continuous arc from the default at the appropriate layer or resolution before adding segments or sources. Join at actual intersections or shared source endpoints. Where the landscape changes gradually, document the geographic convention used to choose the line.

An exception needs a comparison on the same reach. Show where the strongest applicable default falls short, and use primary evidence to demonstrate that the alternative locates the intended feature materially better. Limit the exception to that reach. If the evidence is inconclusive, flag the reach for review.

Number reaches as you work. Record clipped publisher geometry, geometry calculated by a production method, and hand-placed geometry separately. A line sketched over terrain belongs in the hand-placed category. Report lengths and shares using an explicit denominator, such as total boundary length on parent land, and verify that every contact replays.

## Build with production methods

Every division must replay from pinned publisher files through importers and division rules checked into GitHub, with the same Neon features and map-cell assignments. Geography workers configure existing methods and can use local scripts to measure, compare, and visualize results. Never use `interpreted_geometry` to load a polygon or line produced by a one-off processor.

If existing production methods cannot express the required operation, show what you tried and why it falls short. Explain the reusable capability with examples beyond the current location and ask the WorldAtlas Main orchestrator chat to implement it before using it in a candidate.

Use `divide_area` for mainland seams. Keep true islands whole and let `nearest_land` assign ordinary islands. Use `assign_area` for the few whole reference islands that geography requires placing explicitly. For each explicit assignment, show what the general rule would do and why the island belongs elsewhere. [Division rules](src/worldatlas/map_build/division/README.md)

## Review the map and the cells

- **Review at two scales.** Preview the whole division and both sides of each seam before committing to imports or a full build. After building, inspect ambiguous reaches with the exact source line, terrain relief, and actual ownership grid. Show plausible alternatives on the same map and grid, and explain why you chose one. A successful build verifies that the rules ran. Geographic review checks what they produced.
- **Diagnose every detached piece before editing.** Map it on the native grid and check dry-land connectivity. Distinguish true islands, river-separated floodplains, reservoir edges, grid-corner contacts, and fragments caused by the boundary itself. The two banks of a floodplain can belong to the same region. Fix genuine boundary errors upstream in the line used by `divide_area` and rebuild. Keep the assembled grid free of ownership patches.
- **Compare exact cell assignments.** Verify complete coverage of the frozen parent footprint, unchanged ownership outside it, and whole-island assignment. Compare each candidate with its predecessor, report land and water changes separately, and check that all changed cells fall in the expected areas. Retest source switches and difficult junctions at native scale.

## Hand off the evidence

Lead with the decisions that need review. Include a numbered boundary map, a short exception register with unresolved uncertainties, and a ledger with the pinned source versions and checksums, provider feature IDs or raster bounds, exact importer arguments and joins, saved Neon feature IDs, and division rule settings. Link the completed build path, exact cell comparison, and component checks so another worker can replay and verify the result. [Division review checklist and Pacific example](src/worldatlas/map_build/division/README.md#review-a-division)
