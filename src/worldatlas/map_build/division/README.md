# Divide a geographic parent

Read the parent's children and rules from the frozen input selection. Prepare its physical components and geographic scopes, evaluate independent claims, and reject disagreeing ownership. The same operations apply to any parent.

## Use

Run the [map builder](../README.md#use). It calls this engine for each selected parent. Edit the [geographic rules in Neon](../../../../database/README.md#schema) to change the scope, targets or geometry of a division.

Follow the [geographic boundary policy](../../../../geography.md#define-the-division) when choosing how to divide a parent.

### Review a division

Use the candidate build's saved input selection and result. Start with what the map shows, the candidate ID, the parent entity ID, and the earlier build that defined the parent's cells. Trace how the candidate arrived at that result.

1. **Raw evidence.** Give each source ID, provider, edition, and the file, area record, page, or figure used. Explain how that evidence supports the geographic choice.
2. **Construction.** Give the Neon construction ID, importer method, and exact arguments that affect the geometry. Explain any selected parts, edited joins, or coordinate conversions.
3. **Structured geometry.** List the saved feature IDs and geometry types. Explain what each geometry represents and how a rule uses it.
4. **Assignment.** List each rule in build order and explain what it claims, which child receives those cells, and why the rule is needed. Give the operation, physical class, unit, `unassigned_only`, linked feature IDs and their roles, and target IDs. Include the actual values of any settings that affect the result, such as a coastal distance or connectivity point. Explain how the rule uses earlier assignments where it depends on them.
5. **Verification and review choices.** Give cell counts by child and physical class. Check complete parent coverage, conflicts, and agreement with the parent-level map. Show boundary, island, or longitude-seam examples where they matter. Explain geographic choices a reviewer should examine in the preview.

#### Example from v9.0-rc.1

Pacific Ocean (entity `8`) inherits its water cells from the v8.5 World division. The raw source `iho-s130-global-sea-areas` is the IHO S-130 Global Dataset ZIP, Edition 1.0.0, July 2026. The construction `s130-ocean-features-construction` uses method `s130_areas`. It takes that `source_id`, `gml_member` set to `S-130/DATASET_FILES/01AA/13001AA_GLOBAL01.gml`, and `selections` pairing the following source area IDs with Neon feature IDs. The importer assembles their linked surfaces and saves two GeoJSON `MultiPolygon` features, split at the longitude seam. [S-130 importer](../../source_imports/iho/README.md)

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

`scope_area` polygons and `scope_component` points select a union within the parent. With neither selector, use the parent. `physical_class` selects eligible output cells. `unassigned_only` filters them against the group's immutable input ownership snapshot. These filters never shorten reference sets, change component majority denominators or redefine the supplied dividing lines.

GDAL determines which cell centres a polygon covers. With `unit=component`, an area polygon covering 51 out of 100 island cells selects the whole island. With `unit=cell`, the rule can select individual cells within it.

`divide_area` uses the stored dividing lines and label points to assign the pieces. With `unit=component`, count the cells labelled for each child across all pieces. Give the whole component to the child with more than half of its cells. For example, a child with two pieces of three cells each wins a ten-cell island. A horizontal line through a cell centre gives the cell to the south side. A vertical line through a centre gives it to the west side. This convention uses exact coordinates and gives the same assignment when a line is reversed. The geometry also keeps pieces together when a thin connecting strip contains no cell centres. A missing label or an eligible cell left without an assignment stops the division.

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

Rule scratch files hold face data or shore search indexes until the rule returns. Normal interruption removes scratch files. Resume clears any scratch left by a forced stop when it retries the task. A parent's `temporary/` directory holds grids shared by rules and the checkpoints that let resume reuse them. For connectivity, the component builder reads eligible rows as they are calculated and saves the finished component grid. The builder deletes `temporary/` once it saves that parent's `result.json`. Rule claims and merged ownership grids remain available for reuse.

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
| `shores.py` | Shared physical shore extraction, owner attachment and indexes. |
| `nearest_rules.py` | Choose the shore references and eligible cells for each of the four nearest operations. |
| `nearest_shore_claims.py` | Write the cells or components claimed by each nearest-shore rule. |
| `engine.py` | Parent execution, checkpoints, stage dependencies and coverage. |
| `hierarchy.py` | Prepare each parent’s membership, reuse local results, and assemble the complete ownership grid. |
| `encoding.py` | Convert ownership and physical class to published map codes. |

Keep geographic choices in Neon and algorithms here. Generality and efficiency are equally required: reuse immutable geometry/indexes and vectorized intervals, measure substantial costs, and retain complete input coverage.

Tests beside the code cover rule contracts, area selection, connectivity, nearest assignments, merging claims and hierarchical reuse. Run the [map-building suite](../README.md#code-and-tests).
