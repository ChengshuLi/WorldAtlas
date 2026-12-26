# Map building

The builder uses raw coastline and inland-water files from R2 to mark each map cell as land or water. It uses rules from Neon to assign owners, then saves the final cell codes and a legend with colors for each built level. [Release packaging](../map_releases/README.md)

## Use

Set up the project environment, the working Neon connection and R2 credentials. Run this from the repository root. [Environment and credentials](../../../README.md#pipeline-code)

```bash
mkdir -p /absolute/path/to/worldatlas-work/runs
worldatlas-build \
  src/worldatlas/map_build/config.json \
  /absolute/path/to/worldatlas-work/runs/preview \
  --cache-dir /absolute/path/to/worldatlas-work/inputs
```

Supply the run directory and `--cache-dir` for every build. The run directory holds the build outputs, and the cache holds downloaded inputs that builds and source imports can share. Keep the two directories separate. For a fresh build, choose a new run directory whose parent exists. Use the existing run directory when resuming. Open the finished run’s `report.json` for the map file paths and timings.

| Option | When to use it |
| --- | --- |
| `--divide PARENT_ID` | Optional. By default, divide every parent with rules in the saved selection. Supply a parent entity ID to run only its division and the ancestor divisions it needs. For example, `--divide 0` divides World into continents. Repeat the option to select several parents. |
| `--reuse-from PREVIOUS_RUN` | Use an earlier physical grid when its grid and physical input settings match. The builder verifies the row-run files and their report. It also reuses complete divisions, merged rule groups, or individual rule claims whose inputs match. |
| `--recompute-division` | Off by default. Use with `--reuse-from` to reuse only the physical grid and recalculate the requested land and water assignments. |
| `--resume` | Continue an interrupted build using its saved selection and options. Pass the original config, run directory, and `--cache-dir`. Omit `--selection`, `--divide`, `--reuse-from`, and `--recompute-division`. |
| `--selection INPUT_SELECTION.json` | Start a fresh build with a saved geographic selection. The build saves its colors locally and skips updating Neon. To rebuild a release, use its restored configuration, selection and captured code. |

To run a restored copy of the builder directly, use `python -m worldatlas.map_build.build` from the archive’s `src` directory in its recorded environment. [Restore a release for rebuilding](../map_releases/README.md#restore-inputs)

### Compare a finished build

Run `worldatlas-compare` after the build finishes. Pick an official release or a numbered candidate with the same grid, and give the comparison a new output directory whose parent already exists.

```bash
workspace=/absolute/path/to/worldatlas-work
worldatlas-compare "$workspace/runs/preview" v8.3 "$workspace/v8.3-diff" \
  --work-dir "$workspace"
```

The command looks up the release in Neon and reuses its files from the workspace’s `inputs/` cache when available. It compares cells by entity and land or water class, so renumbering map codes alone does not count as a change. The output contains `report.json` with totals and `changes.u32le` and `change-rows.u64le` with the exact changed spans. [Comparison command](compare.py)

## How it works

### Inputs

#### Physical grid

The build configuration sets the grid, physical inputs and processing options. The checked-in grid has 131,072 columns and 54,613 rows. The east and west edges meet at the antimeridian. [Build configuration](config.json)

- Each layer in `sources.land_config.land` lists all required coastline files once in `files`. Set `dataset` to the ZIP member path, R2 key, or Neon source ID of the entry GDAL opens. For a Shapefile, select the `.shp` and include its companion files in the list. Set `where` to a filter expression on the layer’s fields, or use `"where": null` to select every polygon in the layer.
- `sources.inland_water` holds the rasterizer settings and raw water file list.

Every raw file has an R2 reference. A catalog reference gets its location, size and checksum from Neon. A direct R2 reference supplies the bucket, key, size and checksum in the configuration. `SourceCache` verifies the files and gives the rasterizers their local paths.

All physical stages use the same `Grid`. The builder saves its dimensions and source pins in `physical-build-config.json` so the [standalone physical command](physical/README.md#use) can repeat that part of the build. `physical_controls.minimum_free_bytes` sets one disk reserve for the physical stages.

Set `r2_source` to the raw file’s Neon catalog ID, such as `"r2_source": "osm-land-polygons-split-4326"`. For a ZIP member, put the source ID inside its `archive` entry. The catalog gives the builder the R2 location, expected size and checksum. The builder keeps verified downloads in `--cache-dir` for future builds.

`physical_controls.max_parallel_shards` sets how many water files can be in progress at once. Each worker acquires and verifies a file before rasterizing it. When several shards run together, each has its own process. One process can download while another rasterizes. `division_workers` limits active parent processes at a hierarchy level. With one parent, the same budget applies to independent rules. A single rule can use it for polygon tiles.

#### Geographic assignments

Source imports save the coordinates of boundaries, areas and reference points in Neon. The builder reads the coordinates, rules, entity hierarchy, map codes and source records in one read-only transaction, so they all come from the same snapshot. It closes the transaction before downloading files or processing the grid and saves the selected records in `input-selection.json`. Each coastal-water rule stores its distance limit in `coastal_band_metres`. [Source imports](../source_imports/README.md) · [Input selection code](inputs/selection.py) · [Division rules](division/README.md)

### From source files to cells

| Stage | Reads | Produces |
| --- | --- | --- |
| Prepare | Build configuration and working Neon records or a saved selection | Saved geography and the resolved sources and settings for the physical build. |
| Build the physical grid | Coastline polygons, inland-water polygons and grid settings | A land/water grid. A cell is land if it falls inside the coastline mask and outside the inland-water mask. |
| Divide each parent | The land/water grid, the parent’s cells and its rules | An entity ID for each cell, using the most detailed division that was built. |
| Encode and color (`package` in timing reports) | The assembled ownership grid, physical grid, and reserved display colors | Final map codes, counts, and the per-level legends with generated RGBs. The release command packages these outputs separately. |
| Verify | Final map files and input checksums | The completed run report with final file checksums and timings. A build that read its inputs from Neon also updates the catalog's generated colors. |

### Dividing the hierarchy

The builder processes parents before their children. It starts with the whole grid for World → continents. If Asia has a selected subdivision, the builder then runs the same process on just the cells assigned to Asia. A subcontinent can be divided in turn using its own cells and rules. Each division replaces only the assignments within that parent’s territory. [Hierarchy code](division/hierarchy.py)

### Inside one parent division

Each parent supplies its own rules. The builder uses the same step order for every parent and skips steps with no applicable rules.

- **Choose where the rule applies.** A `scope_area` polygon defines an area. A `scope_component` point selects one connected piece of dry land or water. A `scope_landmass` point includes every dry piece on the same landmass within the parent. The rule combines all its selectors. With no selectors, it uses the whole parent.
- **Choose how to assign the territory.** `assign_area` gives the selected territory to one child. `divide_area` cuts the scope into pieces using boundary lines. A label point in each piece identifies the child that owns it.
- **Choose the unit.** A cell-based rule can split an island. A component-based area rule selects an entire island when the polygon covers more than half its cells. A component-based division counts cells by child across all labelled pieces and gives the whole island to the child with more than half its cells. The build raises an error if an eligible component has no majority.
- **Filter the cells the rule can claim.** `physical_class` limits claims to land, water or both. `unassigned_only` limits claims to cells still without an owner when that step begins.

| Order | Rule operations | Calculation |
| --- | --- | --- |
| 1 | Explicit `assign_area` and `divide_area` | Apply area and boundary rules. Area rules name one child. Boundary rules cut the scope and use points to label the resulting faces. |
| 2 | Land or mixed `assign_area` and `divide_area` with `unassigned_only` | Fill unassigned cells within each rule’s scope. |
| 3 | `nearest_land` | Assign each remaining land component to the owner of the nearest reference shore. Reference points identify which components supply those shores. Check that every land cell has an owner. |
| 4 | `nearest_coastal_water` and `nearest_basin_water` | Assign coastal water to its nearest eligible shore within the rule's cutoff. The World rule uses 22,224 m. For a named basin, use only the shores of owners that border it. Both operations use the same land assignments. |
| 5 | Water `assign_area` and `divide_area` with `unassigned_only` | Use polygons or boundary lines to assign remaining water. At World, the four ocean rules claim water inside S-130 polygons that connects through remaining water to a rule’s `connected_to` point. |
| 6 | `nearest_water` | Assign any remaining water in the rule’s scope to the owner of the nearest eligible shore. At World, this fills the pockets left by the ocean rules. Check that every cell in the parent has an owner. |

Rules within a step can run in parallel because they all read the same starting assignments. The builder merges their claims before the next step. If two rules claim the same cell, they must agree on its owner. The builder also checks that the owner can contain that cell’s physical class.

Water rules use land cells that share an edge with water. For `nearest_land`, adjacent dry cells on separate components also count as banks of a narrow channel. The builder measures WGS84 distances between cell centres. The smaller distance wins. In an exact tie, the lower entity ID wins. [Division guide](division/README.md) · [Water guide](water/README.md)

#### Which steps carry over to finer divisions?

- **Step 1. Explicit areas and boundaries.** Use direct area assignments or boundary lines wherever the geography defines which child owns an area. If these rules cover the entire parent, step 1 can do all the assignment.
- **Step 2. Fill land or mixed gaps.** Use an area or boundary rule to fill gaps within its scope while preserving assignments from step 1. For example, a district polygon can fill gaps even where it overlaps a more precise boundary rule.
- **Step 3. Nearest land.** Use this when whole land components still need an owner and the parent supplies reference shores for the distance check.
- **Step 4. Coastal and basin water.** Use shore ownership when it should determine the assignment of nearby water or a named basin. The basin can be inland, such as a lake with shores in several children.
- **Step 5. Water areas and boundaries.** Use an explicit polygon or boundary line for water that still needs an owner. The four S-130 ocean assignments are specific to World → continents. The same operation could divide a water-only parent such as the Pacific Ocean.
- **Step 6. Remaining water by shore.** Use the nearest eligible shore for water that remains unassigned. Skip this step when the earlier rules cover all water or the parent contains only land.

### Coloring the finished map

After encoding the final grid, the builder saves a legend, a map-code lookup, and colors for each built geographic level. Compatible earlier builds can supply saved colors. [Map views, colors, and reuse](display/README.md)

### Reading the output

Within each row, the builder groups consecutive cells with the same value into stretches called *runs*. A row with three land cells followed by two water cells has two runs.

- `runs.u32le` stores the stretches. Each entry gives the first column **after** the stretch and the value of the cells in it. In the example, `(3, 17)` means land (code 17) in columns 0 through 2. Then `(5, 1)` means water (code 1) in columns 3 and 4.
- `rows.u32le` tells the builder where each row's stretches begin and end in `runs.u32le`. The builder can jump straight to the row it needs.

Each layer has its own pair of files. The physical grid stores land or water. The ownership grid stores the IDs of World’s descendants and uses zero for unassigned cells. World itself has entity ID zero in Neon and serves as the starting territory for the division. The final map uses a number for each combination of owner and cell type. For example, Asia’s land and water have different map codes.

| File or directory | Purpose |
| --- | --- |
| `build-config.json` | Keeps the exact input configuration bytes. Release staging verifies this copy using the original request checksum. |
| `input-selection.json` | Preserves the rules, geometry, entity IDs, map-code bindings and catalog entries the builder checked. Resume and replay use this snapshot. |
| `run-identity.json` | Records the options and input checksums required to resume the same run. |
| `physical-build-config.json` | Lets the standalone physical command read the grid, coastline settings, and inland-water settings and file pins from one file. |
| `physical/` | Keeps the coastline mask, inland-water masks and combined physical grid so rasterization can resume and later builds can reuse the grid. |
| `division/parent-{ID}/` | Keeps calculations together for each parent. For example, World uses `division/parent-0/`. |
| `division/empty/` | Holds the compact empty ownership grid shared by all parent calculations. |
| `division/report.json` | Lists which parents were divided and where to find the assembled ownership grid. |
| `division/parent-{ID}/membership/` | Holds a newly calculated mask of the cells owned by a non-World parent. The receipt can also point to a mask from an earlier build. |
| `division/parent-{ID}/calculation/` | Keeps rule claims and group results for resume and reuse. Its grid layers also omit outer empty rows. |
| `division/parent-{ID}/temporary/` | Holds shared grids and their checkpoints so resume can use them. The builder deletes this directory after saving the parent’s `result.json`. |
| `division/parent-{ID}/definition.json` | Records the operative rules, geometry, and physical and membership file checksums that identify this parent calculation. |
| `division/parent-{ID}/result.json` | Records the parent’s completed direct-child ownership grid and the saved results of its rule groups. Each result includes its input checksum and the paths and checksums of its output files. Those paths can point to an earlier run. |
| `division/ownership/` | Ownership assembled after all selected subdivisions. A World-only build uses World’s result directly. |
| `final/` | The finished map grid, encoded as map codes. |
| `final/report.json` | Counts the cells using each map code. The builder uses the counts to make the legends. |
| `map-modes.json` | Saves the category lookup, colors, and legend counts for each built level. Release packaging reads this file. |
| `report.json` | Marks the run complete and records final file paths, checksums and stage timings. Its `physical_directory` field locates the physical grid, including a grid reused from an earlier run. |
| `attempts/` | Records the code and runtime for each run attempt. Release staging uses these records to package the code needed for replay. |
| `checkpoints/` | Records inputs and outputs for completed steps so resume can verify and reuse them. |
| `checkpoints/{STEP}/complete.json` | Stores the task's return value and the checksums needed to reuse it. The builder writes it after the task and its output checks finish. |
| `checkpoints/{STEP}/attempt-{ID}/admitted.json` | Records what the task started with. The builder removes the record after saving `complete.json` for that attempt. |
| `checkpoints/{STEP}/attempt-{ID}/error.log` | The traceback for a failed task, kept beside its admission record. |
| `timing-events.jsonl` | Keeps timing events as work runs so totals can be reconstructed after an interruption. |
| `attempts/{ATTEMPT_ID}/failure.json` | Summarizes progress and timing if a caught error or interruption stops the build after setup. Setup failures are recorded in the timing log. |
| `run.lock` | Prevents two builders from writing to the same run at once. |

See how the builder verifies checkpoints, measures time, and saves code for replay. [Build execution and resume](execution/README.md)

## GDAL and release replays

New builds use the GDAL and PROJ packages from Conda Forge in the project environment. Python loads the GDAL library from that environment, and PROJ uses the data installed there. Reusing a verified physical grid skips rasterization. [Project environment](../../../environment.yml)

To reproduce an existing release byte for byte, follow the map-building instructions in its restored source archive. V8.3 uses GDAL 3.10.3 compiled with `-ffp-contract=off`. Different builds of the same GDAL version can round polygon edges differently. [Restore a release](../map_releases/README.md#restore-inputs)

## Code and tests

### Where to start

Start with `build.py`. Its `main()` reads the command options. `Pipeline.run()` opens the workspace, runs setup and the build stages, and releases the run lock when the attempt ends. [Build entry point](build.py)

| Code | What it does |
| --- | --- |
| [`inputs/`](inputs/README.md) | Reads rules, coordinates and source records from Neon. |
| [`physical/`](physical/README.md) | Turns coastline and inland-water polygons into the land/water grid. |
| [`division/hierarchy.py`](division/hierarchy.py) | Runs the selected parent divisions in order, starting at World. Reuses earlier divisions when their inputs match. |
| [`division/`](division/README.md) | Runs the rules for one parent, merges the assignments and checks that each cell has an owner. |
| [`land/`](land/README.md) | Assigns land components, such as islands, by distance to selected shores. |
| [`water/`](water/README.md) | Finds shores and identifies which land owners border a basin. |
| [`division/encoding.py`](division/encoding.py) | Combines ownership and land/water to write the final map codes. |
| [`display/`](display/README.md) | Builds the category lookup, colors, and legend for each view. |
| [`compare.py`](compare.py) | Compares a completed build with a release and writes the results to a separate directory. |
| [`core/comparison.py`](core/comparison.py) | Compares every cell in two finished maps and records the locations and counts of changed assignments. |
| [`core/`](core/README.md) | Shared code for cell coordinates, shapes, connected components and row-run files. |
| [`execution/`](execution/README.md) | Saves progress for resume, records timing and captures the code used for each attempt. |
| [`worldatlas/shared/`](../shared/README.md) | Opens connections and reads, verifies, and writes files for builds and releases. |

### Run the tests

Set up the PostgreSQL tools and the `pg_jsonschema` extension once. Then run this from the repository root in the project environment. [Database test setup](../../../database/README.md#tests)

```bash
python .github/scripts/run_tests.py --suite map_build
```

The runner starts and stops its own temporary PostgreSQL server. Build tests use small fixtures in temporary source caches and fake R2 responses. They need no cloud credentials.

- The end-to-end test builds a small map from source files and checks the final assignments. [`test_end_to_end.py`](test_end_to_end.py)
- The resume tests verify that the builder reuses completed work and rejects changed inputs or outputs. [`test_resume.py`](test_resume.py)
- Tests beside the code check individual operations, such as cutting along a boundary, detecting conflicting assignments and finding the nearest shore.
