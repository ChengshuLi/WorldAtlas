# Divide a geographic parent

Read the parent's children and rules from the frozen input selection. Prepare its physical components and geographic scopes, evaluate independent claims, and reject disagreeing ownership. The same operations apply to any parent.

## Use

Run the [map builder](../README.md#use). It calls this engine for each selected parent. Edit the [geographic rules in Neon](../../../../database/README.md#schema) to change the scope, targets or geometry of a division.

Follow the [geographic boundary policy](../../../../docs/geography.md#plan-the-division) when choosing how to divide a parent.

### Review a division

For `divide_area` with `unit=component`, check how the [ownership majority](#boundary-cuts-and-assignments) affects islands crossed by a boundary. Follow the geography guide to [review the map](../../../../docs/geography.md#review-the-map-and-the-cells) and [hand off the division](../../../../docs/geography.md#report-and-hand-off-the-division).

### Example — Pacific Ocean

Two `assign_area` rules divide the Pacific Ocean into the North Pacific Ocean and South Pacific Ocean. Each uses its corresponding [IHO S-130 polygon](../../source_imports/vector/README.md#iho-s-130-sea-areas) as `scope_area` and claims the parent’s water cells whose centres fall inside it. Both rules run in the same step with `physical_class=water`, `unit=cell` and `unassigned_only=false`.

Check that the two claims cover the parent without gaps or overlaps. The S-130 boundary departs from the equator near the Galápagos and the northern Gilbert Islands. Near the Gilberts, check that the disconnected South Pacific pocket follows the source polygon.

## How it works

The [execution order](../README.md#inside-one-parent-division) determines when each rule sees previous assignments. The [land](../land/README.md#how-it-works) and [water](../water/README.md#which-cells-and-shores-each-rule-uses) guides explain which shores compete for a claim.

A rule's scope combines its `scope_area` polygons and scope points within the parent. Without scope selectors, the rule covers the whole parent. `physical_class` limits which cells the rule can claim. With `unassigned_only=true`, it can claim only cells that had no owner when the rule group started.

GDAL determines which map cell centres fall inside a `scope_area` polygon. With `unit=cell`, the polygon selects those cells. With `unit=component`, the combined polygons select a whole component only if they cover more than half its cells. For example, covering 51 of 100 cells selects the entire island. A scope point can also select it directly. This test decides which components enter the rule. For `divide_area`, a separate [majority decides ownership](#boundary-cuts-and-assignments).

### Boundary envelopes

A `divide_area` rule can link the same `LineString` as both `boundary_line` and `scope_envelope`. At compilation, each such line contributes one `scope_area` using its own western, eastern, southern and northern limits. A date-line crossing splits the rectangle at 180°. A line with no width or height cannot define an area.

For example, a rule dividing mainland Africa, Europe and Asia can use the Suez Canal, Ural and Caucasus boundaries as `boundary_line` features. If only the Suez Canal also has the `scope_envelope` role, the canal alone determines the rectangle. Moving a label never changes the scope.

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
- **`unit=component`.** To decide ownership, count each child's labelled cells across all pieces of the selected component. A child must have more than half of all cells in the component or the build stops. For example, a child with two pieces of three cells each wins a ten-cell island. Only eligible cells receive the winning owner.

### Process claims

For `nearest_land`, a reference shore includes land cells that share an edge with water or with a different dry component in the parent. This includes both banks of a channel too narrow to contain a water cell centre. A change of owner on continuous land does not create a shore. Water rules that search for the nearest land shore use only edges facing water cells.

When there is land to assign, each `nearest_land` rule builds a [search index](../land/README.md#how-it-works) for its chosen references. [Water rules](../water/README.md#which-cells-and-shores-each-rule-uses) that search for land shores share the same indexes because land ownership is final by the time those searches begin. When explicit marine claims exist, [`nearest_water`](../water/README.md#remaining-water) separately tracks which claims border each gap.

The builder works with stretches of consecutive cells and skips rows outside the rule's scope. When an area selects a whole component, it keeps the full extent of that component.

Optional `connected_to` links retain cells connected to any of the linked points. The builder finds [connected components](../core/README.md#connected-components) across the eligible cells of the parent before applying area selectors. Rules share a component index when they use the same physical class, marine filter and ownership filter. Only `unassigned_only=true` makes the index depend on the starting ownership grid. Invalid references stop the calculation. An empty eligible query needs no reference.

Strictly smaller computed distances win, including tiny differences. In an exact tie, the lower entity ID wins. Conservative search margins never change those decisions.

### Reuse a division

With `--reuse-from`, the builder can reuse a whole group when its rules, settings, and starting ownership grid match. Each group also records the input checksum and output files for each rule. If one rule changes, the builder can use the unchanged rules’ saved claims, run the changed rule, and merge all claims again. The merge verifies those files and checks that claims agree. For `nearest_water`, the earlier explicit marine claims must also match. Two rules can produce identical ownership while supplying different marine references.

Every division, including a water-only division, uses the same physical checksums for reuse. These cover the map grid, all three [connectivity files](../physical/README.md#physical-connectivity) and the coastline and inland-water settings. A parent can reuse its result when these checksums, its rules and the cells it inherits from its immediate ancestor still match. A rule change outside the parent can leave its result reusable.

The parent’s receipt records `reused: true` when the build took the whole division from `--reuse-from`. Resuming a build keeps the value it originally saved. When the build borrows a whole division, the group and rule receipts inside it still describe how that division was produced in the earlier build.

Ownership reports record the first and last occupied rows for each child. When preparing a province’s membership mask, the builder reads only its row range and writes the exact cells it owns. When the ancestor’s saved grid has the same checksums, the builder reuses the saved membership mask. Water connectivity applies the parent mask directly while reading rows.

### Parent layers

Per-parent layers save the row range from their first occupied row through their last. This applies to membership masks, marine masks, rule claims, merged ownership results, and connected components. Temporary face grids and owner-labelled shore runs also use a compact row index. Readers use the first saved row to translate global row numbers. Outside the range, ordinary layers read as zero and sparse runs are empty. The final map uses the same row format. Worldwide maps retain their full coverage.

The parent's `temporary/` directory holds shared grids and their checkpoints. When clipping to the parent, the builder checks the original land polygons. It reuses a physical tile if only open water lies outside the parent, but clips even a narrow land bridge that crosses the parent edge. Each rule reads the clipped tiles where available and the original tiles elsewhere. It recomputes only tiles touched by its own boundary lines or scope polygons. See [worker settings](../README.md#physical-grid) for tile parallelism.

Rule scratch files hold cut pieces or shore search indexes until the rule returns. Normal interruption removes scratch files. A retry clears scratch files left by a forced stop. The builder deletes `temporary/` after saving the parent's `result.json`. Rule claims and merged ownership grids remain available for reuse.

### Assemble the ownership grid

Each division checks that only its direct children claim cells and that they cover exactly its parent’s cells. For one [requested parent](../README.md#use), the encoder reads that parent’s result directly. For several, one checkpoint combines the requested results a block of rows at a time, lines up the runs once per row, and picks the deepest available owner for each stretch of cells.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`contracts.py`](contracts.py) | Resolve frozen rule, feature and target links. |
| [`database_contracts.py`](database_contracts.py) | Generate [database checks](../../../../database/README.md#editing-and-replay) from the same rule requirements. |
| [`scope.py`](scope.py) | Use the parent, rule selectors and starting assignments to find eligible cells or components. |
| [`claim_merge.py`](claim_merge.py) | Merge claims from a rule group and reject conflicting or ineligible owners. |
| [`connectivity.py`](connectivity.py) | Find connected cells for water components, marine gaps and `connected_to` scopes. |
| [`areas.py`](areas.py) | Uniform assignment and labelled geometric division. |
| [`land_faces.py`](land_faces.py) | Clip land to the parent, cut boundary lines and join unchanged tiles. |
| [`shores.py`](shores.py) | Shared physical shore extraction, owner attachment and indexes. |
| [`nearest_rules.py`](nearest_rules.py) | Choose references and eligible cells for each of the four nearest operations. |
| [`nearest_shore_claims.py`](nearest_shore_claims.py) | Write the cells or components claimed by each nearest-shore rule. |
| [`water_gaps.py`](water_gaps.py) | Identify marine gaps and bordering claims, apply shore overrides and save the results for review. |
| [`land_shore_overrides.py`](land_shore_overrides.py) | Convert reviewed gap numbers into shore overrides for the next pass. |
| [`engine.py`](engine.py) | Parent execution, checkpoints, stage dependencies and coverage. |
| [`hierarchy.py`](hierarchy.py) | Prepare each parent’s membership, reuse local results, and assemble the complete ownership grid. |
| [`encoding.py`](encoding.py) | Convert ownership and physical class to published map codes. |

Tests beside the code cover rule contracts, area selection, connectivity, nearest assignments, merging claims and hierarchical reuse. Run the [map-building suite](../README.md#run-the-tests).
