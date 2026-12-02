# Geographic divisions

Use one default source per geographic job. Decide what physical feature should define each boundary segment, then use the default for that job. Base divisions on physical geography and geology, independent of present or past political ownership.

## Default sources

| Job | Default source | What it gives us |
| --- | --- | --- |
| Separate major landforms | [Named Landforms of the World v3](https://www.arcgis.com/home/item.html?id=882f24d8ea3244eaab0bc0050937374a) | Published edges of mountain systems, plateaus, plains, and basins. |
| Follow a drainage divide | [HydroBASINS v1 (standard v1c)](https://www.hydrosheds.org/products/hydrobasins) | Shared edges of catchments that drain in different directions. Use the basin level that fits the boundary. |
| Follow a river channel | [HydroRIVERS v1](https://www.hydrosheds.org/products/hydrorivers) | The mapped river centerline where the channel itself defines the boundary. |
| Locate a boundary from terrain | [Copernicus DEM GLO-30](https://dataspace.copernicus.eu/explore-data/data-collections/copernicus-contributing-missions/collections-description/COP-DEM), edition `2023_1` | Elevation samples about 30 m apart at the equator for checking relief or tracing a reproducible contour. |
| Locate the physical coastline | [OpenStreetMap land polygons](https://osmdata.openstreetmap.de/data/land-polygons.html) | The land–sea edge from the same pinned split WGS 84 polygons used to build the physical grid. |
| Map the extent of inland water | [Overture Maps Water](https://docs.overturemaps.org/schema/reference/base/water/) | Polygons for rivers, lakes, reservoirs, and other inland water in the physical grid. |
| Delimit named seas and oceans | [IHO S-130 Global Dataset](https://iho.int/en/standards-and-specifications), edition 1.0.0 | Published extents for assigning water cells to named seas and oceans. |

## Reuse pinned data

Check Neon first for an existing feature or construction that fits the job. If you need a new feature, check the source catalog and reuse the pinned publisher files in R2. When the required file is missing, register the original publisher file through the existing source workflow. Reuse the edition pinned for the build when replaying it. [Source catalog](src/worldatlas/source_assets/README.md) · [Source imports](src/worldatlas/source_imports/README.md)

In the division handoff, record the dataset edition and asset IDs, the exact source features or raster area used, the construction arguments, the saved feature IDs, and the rule settings. Include a map of the boundary and the verified cell assignments. [Division rules](src/worldatlas/map_build/division/README.md)

## Exceptions

Use a different source only when the default cannot represent the intended physical feature at the division's scale and the alternative can. Before adopting an exception, show the exact reach, the strongest applicable layer or resolution of the default, and the specific gap it leaves. Compare both sources on the same map and identify the publisher evidence that supports the alternative.

Limit an exception to the affected reach. Record the original source pin, how it joins the neighboring reaches, and which cell assignments change where a comparison is possible. Bring the comparison to the shared division review. If the evidence is inconclusive, report the uncertainty and keep the reach open for review.
