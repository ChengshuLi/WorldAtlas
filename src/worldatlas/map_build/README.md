# Map building

The builder uses raw coastline and inland-water files from R2 to mark each map cell as land or water. It uses rules from Neon to assign owners, then saves the final cell codes and a legend with colors for each built level. [Release packaging](../map_releases/README.md)

## Use

Set up the [project environment](../../../README.md#pipeline-code) and [connections](../../../README.md#connections-and-storage). Run the command from the repository root. Full builds started from Neon [write land colors back to that branch](display/README.md#reuse-colors-from-an-earlier-build).

```bash
work=/absolute/path/to/WorldAtlas-work
mkdir -p "$work/runs"
worldatlas-build src/worldatlas/map_build/config.json "$work/runs/preview" \
  --cache-dir "$work/inputs"
```

Keep each run directory separate from the [input cache shared across builds](../source_assets/README.md#how-it-works). For a fresh build, choose a new run directory whose parent exists. Use the existing run directory when resuming. Open the finished run’s `report.json` for the map file paths and timings.

| Option | When to use it |
| --- | --- |
| `--divide PARENT_ID` | Repeat to map several parents. A local build uses ancestors to determine membership and leaves cells outside the requested parents unassigned. Include World (`--divide 0`) to map the requested divisions and their ancestors worldwide. Omit the option to build all saved divisions. |
| `--reuse-from PREVIOUS_RUN` | Pass the root of an earlier run or a [standalone physical build](physical/README.md#use). Reuse requires the same grid, coastline and inland-water settings. The builder can also [reuse divisions, groups and individual rules](division/README.md#reuse-a-division). |
| `--recompute-division` | Off by default. Use with `--reuse-from` to reuse only the physical grid and recalculate the requested land and water assignments. |
| `--resume` | [Continue an interrupted build](execution/README.md#use) with its saved selection and options. Omit `--selection`, `--divide`, `--reuse-from`, and `--recompute-division`. |
| `--selection FILE` | Start a fresh build with a [saved selection](inputs/README.md#how-it-works). This keeps the build independent of Neon. For a release, follow the [restore instructions](../map_releases/README.md#restore-inputs). |

### Reuse and cleanup

If the earlier run reused its grid, the builder follows `physical_reuse.source_run` in `run-identity.json` to the original build. It checks `physical/report.json` there and verifies the original configuration, row streams, grid report and [three connectivity files](physical/README.md#physical-connectivity). A run that reuses a grid has no local `physical/` directory.

Before deleting a run, check the [output records](#reading-the-output) of runs you plan to keep. Their physical grid, membership masks and division results can still point to files in that run.

### Compare a finished build

Use `worldatlas-compare` to compare a completed worldwide run with an official release or numbered candidate on the same grid. It needs read access to `atlas.map_releases` and the release files in R2. The [worker launcher](../../../database/README.md#geography-worker-access) limits R2 access to raw sources. To compare worker passes, use the [division viewer](../../../docs/geography.md#review-the-map-and-the-cells).

Choose a new output directory whose parent exists.

```bash
work=/absolute/path/to/WorldAtlas-work
worldatlas-compare "$work/runs/preview" v8.3 "$work/runs/v8.3-diff" \
  --cache-dir "$work/inputs"
```

The command compares each cell by entity ID and physical class. Renumbering map codes alone leaves the counts unchanged. Renumbering entities counts as a change even when their names match.

`report.json` gives totals and counts by transition. Each transition uses the original map codes from the two builds. `changes.u32le` records the row, first column, exclusive end column, old code and new code for each changed span. `change-rows.u64le` indexes those records by row. [Comparison format](core/comparison.py)

## How it works

### Inputs

#### Physical grid

The [build configuration](config.json) defines the [world grid](../../../docs/data-strategy.md#map-projection-and-dimensions), physical inputs and processing options.

- Each layer in `sources.land_config.land` lists all required coastline files once in `files`. Set `dataset` to the ZIP member path, R2 key, or Neon source ID of the entry GDAL opens. For a Shapefile, select the `.shp` and pin the `.shp`, `.shx`, `.dbf`, `.prj` and any other files with the same stem in that directory. Set `where` to a filter expression on the layer’s fields, or use `"where": null` to select every polygon in the layer.
- `sources.inland_water` holds the rasterizer settings and raw water file list.

All physical stages use the same `Grid`. The builder saves its dimensions and source pins in `physical-build-config.json` so the [standalone physical command](physical/README.md#use) can repeat that part of the build. `physical_controls.minimum_free_bytes` sets one disk reserve for the physical stages.

For a cataloged file, set `r2_source` to its source ID, such as `"r2_source": "osm-land-polygons-split-4326"`. For a ZIP member, put the ID inside `archive`. A direct R2 reference supplies the bucket, key, byte size and SHA-256 in the configuration. [File verification and caching](../source_assets/README.md#how-it-works)

#### Geographic assignments

The builder saves [the selected Neon records](inputs/README.md#how-it-works) in the run folder. Run [source imports](../source_imports/README.md#run-one-construction) before the build if the construction settings have changed.

#### Concurrency

Both worker limits default to the number of logical CPUs available to Python, or one if Python cannot determine the count. You can override either limit in the build configuration.

`physical_controls.max_parallel_shards` limits parallel work on water shards, source indexing and polygon tiles. Each shard worker acquires and verifies its file before rasterizing it, so one process can download while another rasterizes.

`division_workers` limits parallel work at each hierarchy level.

- **One worker.** The main process runs all parents sequentially.
- **One parent with multiple workers.** The main process uses threads for independent rules or for tiles within a single rule. These thread pools never nest.
- **Multiple parents with multiple workers.** Each active parent runs its rules in order in a separate process. Waiting parents start as processes finish.

Each parent's tile limit stays fixed for the entire level, even as other parents finish.

- **At least as many parents as workers.** Each active parent processes one tile at a time.
- **Fewer parents than workers.** Parents split the workers evenly, with the remainder going to the first parents in ID order. With 18 workers and 10 parents, the first eight can each process two tiles at once and the last two process one each.

### From source files to cells

| Stage | Reads | Produces |
| --- | --- | --- |
| Prepare | Build configuration and working Neon records or a saved selection | Saved geography and the resolved sources and settings for the physical build. |
| Build the physical grid | Coastline polygons, inland-water polygons and grid settings | A land/water grid and [polygon connectivity files](physical/README.md#physical-connectivity). A cell is land when its center falls inside the coastline mask and outside the inland-water mask. |
| Divide each parent | The land/water grid, the parent’s cells and its rules | An entity ID for each cell, using the most detailed division that was built. |
| Encode and color (`package` in timing reports) | The assembled ownership grid, physical grid, and reserved display colors | Final map codes, counts, and the per-level legends with generated RGBs. The release command packages these outputs separately. |
| Verify | Final map files and input checksums | The completed run report with final file checksums and timings. |

### Dividing the hierarchy

The builder processes parents before their children. It starts with the whole grid for World → continents. If Asia has a selected subdivision, the builder then runs the same process on just the cells assigned to Asia. A subcontinent can be divided in turn using its own cells and rules. Each division replaces only the assignments within that parent’s territory. [Hierarchy code](division/hierarchy.py)

### Inside one parent division

Follow the [subdivision recipe](../../../docs/geography.md#subdivision-recipe) to choose rules for a parent. The builder runs them in the six steps below, skipping steps with no applicable rules.

See [division rules](division/README.md#how-it-works) for scope selectors, component majorities, physical eligibility and distance ties.

| Order | Rule operations | Calculation |
| --- | --- | --- |
| 1 | Explicit `assign_area` and `divide_area` | Apply area and boundary rules. Area rules name one child. Boundary rules cut the scope and use points to label the resulting faces. |
| 2 | Land or mixed `assign_area` and `divide_area` with `unassigned_only` | Fill unassigned cells within each rule’s scope. |
| 3 | `nearest_land` | Assign each remaining land component to the owner of the nearest reference shore. Reference points identify which components supply those shores. Check that every land cell has an owner. |
| 4 | Water `assign_area` and `divide_area` with `unassigned_only` | Use polygons or boundary lines to assign remaining water. |
| 5 | `nearest_coastal_water` and `nearest_basin_water` | Apply the [coastal and basin rules](water/README.md#which-cells-and-shores-each-rule-uses) to the same starting assignments. |
| 6 | `nearest_water` | Assign [remaining water](water/README.md#remaining-water) within the rule’s scope. Check that every cell in the parent has an owner. |

World alone reverses steps 4 and 5 so the [four ocean polygons](../../../docs/data-strategy.md#water-rules) fill open water after coastal and basin assignments.

Rules within a step can run in parallel because they all read the same starting assignments. The builder merges their claims before the next step. If two rules claim the same cell, they must agree on its owner. The builder also checks that the owner can contain that cell’s physical class.

### Coloring the finished map

After encoding the final grid, the builder saves a legend, a map-code lookup, and colors for each built geographic level. See [map views, colors and reuse](display/README.md) for the selection order and the conditions for keeping earlier colors.

### Reading the output

Grid layers use [row runs and offsets](core/README.md#grid-coordinates-and-saved-rows) so the reader can jump to any row.

The physical grid records land or water. The ownership grid records the IDs of World’s descendants. The final grid combines each owner and physical class into a [map code](../../../database/README.md#schema). For example, Asia’s land and water have different codes. In both the ownership and final grids, `0` means unassigned. A completed division leaves no unassigned cells inside its parent.

| File or directory | Purpose |
| --- | --- |
| `build-config.json` | Keeps the exact input configuration bytes. Release staging verifies this copy using the original request checksum. |
| `input-selection.json.gz` | Preserves the [frozen selection](inputs/README.md#how-it-works) for resume and replay. |
| `run-identity.json` | Records the options and input checksums required to resume the same run. |
| `physical-build-config.json` | Lets the standalone physical command read the grid, coastline settings, and inland-water settings and file pins from one file. |
| `physical/` | When built here, contains the masks, `components/` and the combined grid under `physical/physical/`. For a reused grid, follow `physical_directory` in the run report. |
| `division/parent-{ID}/` | Keeps calculations together for each parent. For example, World uses `division/parent-0/`. |
| `division/empty/` | Holds the compact empty ownership grid shared by all parent calculations. |
| `division/report.json` | Lists which parents were divided and where to find the assembled ownership grid. |
| `division/parent-{ID}/membership/` | Holds a newly calculated mask of the cells owned by a non-World parent. The receipt can also point to a mask from an earlier build. |
| `division/parent-{ID}/calculation/` | Keeps rule claims and group results for resume and reuse. See [how parent layers store rows](division/README.md#parent-layers). |
| `division/parent-{ID}/temporary/` | Holds [temporary parent layers and checkpoints](division/README.md#parent-layers) while the division is in progress. |
| `division/parent-{ID}/definition.json` | Stores the parent, children, grid, tie order, physical and membership checksums, and a checksum of the compiled rules. Read geometry from the frozen selection. Use `RuleIndex(selection["geography"]).compile(parent_id).rules` to resolve the rules. |
| `division/parent-{ID}/result.json` | Records the parent’s completed direct-child ownership grid and the saved results of its rule groups. Each result includes its input checksum and the paths and checksums of its output files. Those paths can point to an earlier run. |
| `division/ownership/` | Combined results when the output includes multiple divisions. [Assembly](division/README.md#assemble-the-ownership-grid) |
| `final/` | The finished map grid, encoded as map codes. |
| `final/report.json` | Counts the cells using each map code. The builder uses the counts to make the legends. |
| `map-modes.json` | Saves the category lookup, colors, and legend counts for each built level. Release packaging reads this file. |
| `report.json` | Marks the run complete and records final file paths, checksums and stage timings. Its `physical_directory` field locates the physical grid, including a grid reused from an earlier run. |
| `attempts/`, `checkpoints/` | [Build and task attempts](execution/README.md#checkpoints-and-attempts), including code snapshots, verified outputs and failures. |
| `timing-events.jsonl` | [Timing journal](execution/README.md#stopping-and-measuring-work) shared across attempts. |
| `run.lock` | Prevents two builders from writing to the same run at once. |

### Check a handoff

For a [division handoff](../../../docs/geography.md#report-and-hand-off-the-division), read the checksums from the completed run.

- **Selection.** `run-identity.json` stores `input_selection_sha256`. The builder and review tools hash the [compact, sorted JSON](../shared/files.py) of the complete selection returned by the [snapshot reader](inputs/README.md#how-it-works).
- **Map.** `report.json` stores the two stream checksums in `final.rows.sha256` and `final.runs.sha256`. Each covers the original uncompressed bytes. The [release viewer](../../../web/viewer/README.md#how-it-works) also shows a combined hash.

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
| [`reports.py`](reports.py) | Defines the saved run identity, physical reuse records and build report. |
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
