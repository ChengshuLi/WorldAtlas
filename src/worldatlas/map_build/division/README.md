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

A rule's scope combines its `scope_area` polygons and scope points within the parent. Without scope selectors, the rule covers the whole parent. `physical_class` limits which cells the rule can claim. With `unassigned_only=true`, it can claim only cells that had no owner when the rule group started.

GDAL determines which map cell centres fall inside a `scope_area` polygon. With `unit=cell`, the polygon selects those cells. With `unit=component`, the combined polygons must cover more than half of a component's cells to select it. For example, 51 of 100 cells select the whole island. A scope point can still select that island independently.

### Land selectors

Each scope or reference point for land must fall on dry land within the parent. [Choose the land scope](../../../../docs/geography.md#choose-the-land-scope) for the area rule and specify the reference separately in `nearest_land`. For example, selecting an island in `divide_area` lets it receive an owner. Its shores can attract nearby islands only if the reference selection also includes it.

| Selection | Scope | Reference for `nearest_land` |
| --- | --- | --- |
| All dry components on one landmass | `scope_landmass` | `reference_landmass` |
| One dry component | `scope_component` | `reference_component` |

For a child division, the builder determines [landmasses and dry components](../physical/README.md#physical-connectivity) within the parent's entire footprint, including its water cells. A path leaving the parent cannot connect two pieces. Each resulting ID is local to that parent. [Water connectivity](../core/README.md#connected-components) uses the grid.

### Boundary cuts and assignments

The selectors determine what `divide_area` cuts. The unit determines how it assigns the result.

- **Land rules with a `scope_landmass` or `scope_component` point.** The builder combines the landmass with any `scope_area` polygons inside the parent before cutting it. A boundary can cross inland water, so an island and the adjacent mainland can share a piece. Only eligible dry cells receive land assignments.
- **All other rules using `divide_area`.** The builder cuts the geographic scope on the grid.

A landmass cut follows the supplied boundary exactly. A line intended to reach the coast must meet the coastline polygon, even if its last map cell has a centre in water.

For polygon cuts, the builder tests cell centres in geographic coordinates to avoid rounding a nearby line onto a centre during pixel conversion. Both cutting methods use the same tie rule. When a line passes exactly through a centre, use the side immediately south. If the boundary continues due south, use the west side. Reversing the line gives the same result.

Label points identify the child that owns each piece. Labels on the same piece must agree.

- **`unit=cell`.** Each eligible cell receives its piece's owner. An eligible cell on an unlabelled piece stops the build.
- **`unit=component`.** Count each child's labelled cells across all pieces of the selected component. A child must have more than half the component's cells or the build stops. For example, a child with two pieces of three cells each wins a ten-cell island. Only eligible cells receive the winning owner.

### Process claims

For `nearest_land`, a reference shore includes land cells that share an edge with water or with a different dry component in the parent. This includes both banks of a channel too narrow to contain a water cell centre. A change of owner on continuous land does not create a shore. Water rules use only edges facing water cells.

When there is land to assign, each `nearest_land` rule builds a [search index](../land/README.md#how-it-works) for its chosen references. The parent's [water rules](../water/README.md#which-cells-and-shores-each-rule-uses) share shore indexes because land ownership stays fixed during the water phase.

The builder works with stretches of consecutive cells and skips rows outside the rule's scope. When an area selects a whole component, it keeps the full extent of that component.

Optional `connected_to` links retain cells connected to any of the linked points. Components are built over the parent, physical class and ownership snapshot before area selectors narrow the query. The same snapshot's component index is shared across rules. Invalid references stop the calculation; an empty eligible query needs no reference. [How connected components work](../core/README.md#connected-components)

The four World ocean rules link to explicit reference points and use S-130 polygons to determine ownership within those components. Remaining pockets reach the final `nearest_water` rule. Strictly smaller computed distances win, including tiny differences. In an exact tie, the lower entity ID wins. A coastal cutoff includes its exact threshold. Conservative search margins never change those decisions.

Coastal and basin claims run independently against the same ownership snapshot, sharing shore positions and indexes. Their overlapping claims must agree.

With `--reuse-from`, the builder can reuse a whole group when its rules, settings, and starting ownership grid match. Each group also records the input checksum and output files for each rule. If one rule changes, the builder can use the unchanged rules’ saved claims, run the changed rule, and merge all claims again. The merge verifies those files and checks that claims agree. A later group can still be reused if the changed group produces the same ownership grid.

Every division, including a water-only division, uses the same physical checksums for reuse. These cover the map grid, all three [connectivity files](../physical/README.md#physical-connectivity) and the coastline and inland-water settings. A parent can reuse its result when these checksums, its rules and the cells it inherits from its immediate ancestor still match. A rule change outside the parent can leave its result reusable.

The parent’s receipt records `reused: true` when the build took the whole division from `--reuse-from`. Resuming a build keeps the value it originally saved. When the build borrows a whole division, the group and rule receipts inside it still describe how that division was produced in the earlier build.

Ownership reports record the first and last occupied rows for each child. When preparing a province’s membership mask, the builder reads only its row range and writes the exact cells it owns. When the ancestor’s saved grid has the same checksums, the builder reuses the saved membership mask. All parents share one empty starting grid. The clipped physical grid is created only if a rule asks for it.

Per-parent layers save the row range from their first occupied row through their last. This applies to membership masks, clipped physical grids, rule claims, merged ownership results, and connected components. Temporary face grids and owner-labelled shore runs also use a compact row index. Readers use the first saved row to translate global row numbers. Outside the range, ordinary layers read as zero and sparse runs are empty. The whole-map inputs and final assembled output retain their full coverage.

The parent's `temporary/` directory holds shared grids and their checkpoints. When clipping to the parent, the builder checks the original land polygons. It reuses a physical tile if only open water lies outside the parent, but clips even a narrow land bridge that crosses the parent edge. Each rule reads the clipped tiles where available and the original tiles elsewhere. It recomputes only tiles touched by its own boundary lines or scope polygons. See [worker settings](../README.md#physical-grid) for tile parallelism.

Rule scratch files hold cut pieces or shore search indexes until the rule returns. Normal interruption removes scratch files. A retry clears scratch files left by a forced stop. The builder deletes `temporary/` after saving the parent's `result.json`. Rule claims and merged ownership grids remain available for reuse.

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
| [`coastal.py`](coastal.py) | Project [coastal bands](../water/README.md#how-one-check-can-assign-many-cells) onto rows of eligible water. |
| `nearest_shore_claims.py` | Write the cells or components claimed by each nearest-shore rule. |
| `engine.py` | Parent execution, checkpoints, stage dependencies and coverage. |
| `hierarchy.py` | Prepare each parent’s membership, reuse local results, and assemble the complete ownership grid. |
| `encoding.py` | Convert ownership and physical class to published map codes. |

Keep geographic choices in Neon and algorithms here. Generality and efficiency are equally required: reuse immutable geometry/indexes and vectorized intervals, measure substantial costs, and retain complete input coverage.

Tests beside the code cover rule contracts, area selection, connectivity, nearest assignments, merging claims and hierarchical reuse. Run the [map-building suite](../README.md#code-and-tests).
