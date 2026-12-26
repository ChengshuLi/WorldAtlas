# Divide a geographic parent

Read the parent's children and rules from the frozen input selection. Prepare its physical components and geographic scopes, evaluate independent claims, and reject disagreeing ownership. The same operations apply to any parent.

## Use

Run the [map builder](../README.md#use). It calls this engine for each selected parent. Edit the [geographic rules in Neon](../../../../database/README.md#schema) to change the scope, targets or geometry of a division.

Follow the [geographic boundary policy](../../../../docs/geography.md#plan-the-division) when choosing how to divide a parent.

### Review a division

Follow the [reporting and handoff instructions](../../../../docs/geography.md#report-and-hand-off-the-division).

#### Pacific Ocean worked example (v8.6)

In v8.6, the Pacific Ocean parent (entity `8`) had the same water cells and S-130 scope geometries as the saved pilot. The table shows the pilot's child counts for that footprint.

The raw source `iho-s130-global-sea-areas-1.0.0` is the IHO S-130 Global Dataset ZIP, Edition 1.0.0, July 2026. The construction `s130-ocean-features-construction` uses method `s130_areas`. It takes that `source_id`, `gml_member` set to `S-130/DATASET_FILES/01AA/13001AA_GLOBAL01.gml`, and `selections` pairing the following source area IDs with Neon feature IDs. The importer assembles their linked surfaces and saves two GeoJSON `MultiPolygon` features, split at the longitude seam. [S-130 importer](../../source_imports/iho/README.md)

| Source area ID | Neon feature used as `scope_area` | Rule | Target | Water cells |
| --- | --- | --- | --- | ---: |
| `urn:mrn:iho:00AA:01810:113969139775` | `iho-north-pacific-ocean` | `pacific-pilot-north` | North Pacific Ocean (`17`) | 778,678,159 |
| `urn:mrn:iho:00AA:01810:059531097551` | `iho-south-pacific-ocean` | `pacific-pilot-south` | South Pacific Ocean (`18`) | 980,576,324 |

Both rules use `assign_area`, `physical_class=water`, `unit=cell`, and `unassigned_only=false`. Each explicitly claims Pacific water cells whose centres its polygon covers. Both run in the same step. Their two outputs cover all 1,759,254,483 parent cells without gaps or overlaps. Review the departures from the equator near Galápagos and the northern Gilbert Islands, including the disconnected South Pacific pocket near the Gilbert Islands.

## How it works

| Operation | Calculation |
| --- | --- |
| `assign_area` | Give eligible scope cells or components to one child. |
| `divide_area` | Split along the imported `boundary_line` features; imported label points identify child owners. |
| `nearest_land` | Assign each remaining whole component by its minimum WGS84 distance to selected reference shores. |
| `nearest_coastal_water` | Assign water within the rule's `coastal_band_metres` distance to its nearest eligible physical shore. With no eligible shores, leave all water available to subsequent rules. |
| `nearest_basin_water` | Discover bordering owners from the full basin, then assign its water by their nearest shores. |
| `nearest_water` | Assign eligible water using all assigned physical shores. |

A rule selects the union of its `scope_area` polygons and point selections within the parent. Without selectors, it uses the entire parent. `physical_class` selects eligible output cells. `unassigned_only` filters them against the group's immutable input ownership snapshot. These filters never shorten reference sets, change component majority denominators or redefine the supplied dividing lines.

Land points select connected polygons. For `divide_area`, [choose the scope per point](../../../../docs/geography.md#choose-the-land-scope). The geographic default is `scope_landmass`. The rule must specify the role explicitly.

| Selection | Scope | Reference for `nearest_land` |
| --- | --- | --- |
| Whole landmass before subtracting inland water | `scope_landmass` | `reference_landmass` |
| One piece of dry land after subtracting inland water | `scope_component` | `reference_component` |

For a child division, intersect the [physical polygons](../physical/README.md#physical-connectivity) with the parent's entire footprint, including its water cells. Rejoin the pieces inside that footprint. A path leaving the parent cannot connect two pieces. Each resulting ID is local to this scope. Only eligible dry cells can receive land assignments. Water components still use shared map cell edges.

For land `divide_area` rules with a `scope_landmass` or `scope_component` point, cut the landmass inside the parent. The boundary can continue across inland water. Test map cell centres against the cut polygons in geographic coordinates to avoid rounding a nearby line onto a centre during pixel conversion. The selectors determine which dry cells receive the result. For example, selecting just the dry mainland can leave a river island for `nearest_land`.

An inland island can share a cut polygon with the mainland. A second label cannot give part of that polygon a different owner. For an [independent inland anchor](../../../../docs/geography.md#subdivision-recipe), explicitly assign the dry component with `assign_area` before the mainland cut. Setting `unassigned_only=true` on `divide_area` preserves the island's owner without changing the cut. Reuse the island point as a `reference_component` in `nearest_land` to let its shore attract satellites.

Both `unit=cell` and `unit=component` use the same cut. The unit determines whether to assign each cell individually or use a majority vote for each whole component. With only `scope_area` polygons or no scope selectors, the builder cuts the specified area or the entire parent on the grid.

For `nearest_land`, a reference shore includes land cells that share an edge with water or with a different dry component in the parent. This includes both banks of a channel too narrow to contain a water cell centre. A change of owner on continuous land does not create a shore. Water rules use only edges facing water cells.

A lone line endpoint on land can reach the sea within its own map cell if the cell centre lies offshore and the segment to it crosses the coastline exactly once. Longer gaps require a source-backed boundary extension. The reference roles separately determine which assigned shores can attract other islands.

GDAL determines which cell centres a `scope_area` polygon covers. With `unit=component`, an area polygon covering 51 out of 100 island cells selects the whole island. With `unit=cell`, the rule can select individual cells within it.

`divide_area` uses the stored dividing lines and label points to assign the pieces. With `unit=component`, count the cells labelled for each child across all pieces. Give the whole component to the child with more than half of its cells. For example, a child with two pieces of three cells each wins a ten-cell island. When a line passes exactly through a cell centre, use the side immediately south. If the boundary continues due south, use the west side. This convention uses exact coordinates and gives the same assignment when a line is reversed. The geometry also keeps pieces together when a thin connecting strip contains no cell centres. A missing label or an eligible cell left without an assignment stops the division.

Distance rules share physical shore positions and search indexes. A named-basin rule reads two results from one pass through the scope. It uses all the water in the basin to find bordering owners, then assigns the cells that passed the ownership and connectivity filters. With one eligible owner, it assigns those cells directly.

The builder works with stretches of consecutive cells and skips rows outside the rule's scope. When an area selects a whole component, it keeps the full extent of that component.

Optional `connected_to` links retain cells connected to any of the linked points. Components are built over the parent, physical class and ownership snapshot before area selectors narrow the query. The same snapshot's component index is shared across rules. Invalid references stop the calculation; an empty eligible query needs no reference. [How connected components work](../core/README.md#connected-components)

The four World ocean rules link to explicit reference points and use S-130 polygons to determine ownership within those components. Remaining pockets reach the final `nearest_water` rule. Strictly smaller computed distances win, including tiny differences. In an exact tie, the lower entity ID wins. A coastal cutoff includes its exact threshold. Conservative search margins never change those decisions.

Coastal and basin claims run independently against the same ownership snapshot, sharing shore positions and indexes. Their overlapping claims must agree.

With `--reuse-from`, the builder can reuse a whole group when its rules, settings, and starting ownership grid match. Each group also records the input checksum and output files for each rule. If one rule changes, the builder can use the unchanged rules’ saved claims, run the changed rule, and merge all claims again. The merge verifies those files and checks that claims agree. A later group can still be reused if the changed group produces the same ownership grid.

Each division reads its parent’s cells from the immediate ancestor’s saved result. For example, a province division reads the province cells from its area’s result. It can reuse its previous output if those cells, the physical grid, and the inputs to its rules still match. A change outside the province can leave its result reusable.

The parent’s receipt records `reused: true` when the build took the whole division from `--reuse-from`. Resuming a build keeps the value it originally saved. When the build borrows a whole division, the group and rule receipts inside it still describe how that division was produced in the earlier build.

Ownership reports record the first and last occupied rows for each child. When preparing a province’s membership mask, the builder reads only its row range and writes the exact cells it owns. When the ancestor’s saved grid has the same checksums, the builder reuses the saved membership mask. All parents share one empty starting grid. The clipped physical grid is created only if a rule asks for it.

Per-parent layers save the row range from their first occupied row through their last. This applies to membership masks, clipped physical grids, rule claims, merged ownership results, and connected components. Temporary face grids and owner-labelled shore runs also use a compact row index. Readers use the first saved row to translate global row numbers. Outside the range, ordinary layers read as zero and sparse runs are empty. The whole-map inputs and final assembled output retain their full coverage.

Rule scratch files hold face data or shore search indexes until the rule returns. Normal interruption removes scratch files. Resume clears any scratch left by a forced stop when it retries the task. A parent's `temporary/` directory holds grids shared by rules and the checkpoints that let resume reuse them. When the parent edge crosses only open water in a tile, the builder reuses the physical tile without reading inland water. It checks the original land polygons so a bridge narrower than a map cell still triggers clipping. Only clipped tiles need temporary copies. Each rule reuses those tiles and the shared physical tiles, recalculating only where its own lines or polygons intervene. A single rule can use the available division workers for independent tiles. Concurrent parents or rules process their tiles serially. The builder deletes `temporary/` once it saves that parent's `result.json`. Rule claims and merged ownership grids remain available for reuse.

Each parent saves its full receipt in `division/parent-{ID}/result.json`. The division report lists the parent IDs and the final ownership directory.

Each division checks that only its direct children claim cells and that they cover exactly its parent’s cells. After the divisions finish, one checkpoint assembles those verified results into a complete ownership grid. It reads local results a block of rows at a time, lines up the runs once per row, and picks the deepest available owner for each stretch of cells. A World-only build can use World’s result directly. A deeper build can reuse the same World result by reference.

## Code and tests

| File | Responsibility |
| --- | --- |
| `contracts.py` | Resolve frozen rule, feature and target links. |
| `scope.py` | Use the parent, rule selectors and starting assignments to find eligible cells or components. |
| `claim_merge.py` | Merge claims from a rule group and reject conflicting or ineligible owners. |
| `connectivity.py` | Build shared connected-component domains for reference-point scopes. |
| `areas.py` | Uniform assignment and labelled geometric division. |
| `land_faces.py` | Clip land to the parent, cut boundary lines and join unchanged tiles. |
| `shores.py` | Shared physical shore extraction, owner attachment and indexes. |
| `nearest_rules.py` | Choose the shore references and eligible cells for each of the four nearest operations. |
| `nearest_shore_claims.py` | Write the cells or components claimed by each nearest-shore rule. |
| `engine.py` | Parent execution, checkpoints, stage dependencies and coverage. |
| `hierarchy.py` | Prepare each parent’s membership, reuse local results, and assemble the complete ownership grid. |
| `encoding.py` | Convert ownership and physical class to published map codes. |

Keep geographic choices in Neon and algorithms here. Generality and efficiency are equally required: reuse immutable geometry/indexes and vectorized intervals, measure substantial costs, and retain complete input coverage.

Tests beside the code cover rule contracts, area selection, connectivity, nearest assignments, merging claims and hierarchical reuse. Run the [map-building suite](../README.md#code-and-tests).
