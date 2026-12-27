# Physical land and water

Rasterize the selected global coastline polygons and inland-water shards on the current grid. These large raw sources feed rasterization directly; they do not need a second copy as vector records in Neon.

## Use

The map builder passes its grid and resolved settings directly to the physical stages. It saves those settings in `RUN/physical-build-config.json` so you can run just the physical build. The standalone command reads that file and creates the grid once. Choose an output directory separate from the recorded source directory and supply R2 credentials for uncached remote inputs.

```bash
worldatlas-build-physical \
  RUN/physical-build-config.json /absolute/path/to/new-physical-output
```

Press Ctrl+C to stop the standalone build. The coordinator stops parallel shard workers and keeps their completed checkpoints. Use `--resume` after interruption. The builder verifies completed land, water shard, union, composition and component checkpoints. Partial outputs stay in place for inspection until the task is retried. The coordinator removes incomplete parallel downloads after stopping the workers.

The standalone command gets coastline and inland-water files through `SourceCache`. The saved configuration contains the R2 references and the cache location. A warm cache lets both builds reuse the files already on disk. With one worker slot or one shard, the builder processes shards in the main process. Otherwise it runs them in separate processes and collects masks in source order.

## How it works

The coastline rasterizer validates each batch of polygons and indexes its rows by the strips they could touch. GDAL draws each strip from the original geometry in memory. The connectivity tiles still need direct lookup by feature ID to retrieve the original polygons during division.

For inland water, the builder skips the `ocean` and `physical` subtypes. The ocean is already represented by the coastline. Overture's `physical` records name features such as bays and straits, and can overlap the polygons used to fill water. A missing, blank, or non-text subtype leaves the shard incomplete. The builder draws valid polygons and multipolygons from the rows that pass this check. [Overture water guide](https://docs.overturemaps.org/guides/base/#water)

Both rasterizers use GDAL's default polygon fill, which selects cells by their centres. The water rasterizer combines polygons in batches, and its report records the tile width in cells as `tile_size`. The merge and composition steps read masks with one unsigned-byte band containing only 0 and 1.

For each water batch, the rasterizer reads and checks the selected shapes before drawing. It lists which shapes can reach each tile and keeps the original edges needed to draw that tile. It then updates the water mask one tile at a time.

The physical build saves one settings file per step under `configs/`. The coastline, water-shard, union and composition reports record the checksum of the settings they used. Each water task checks that it processed all rows. It identifies geometry problems by their zero-based row numbers in the original Parquet file. Invalid polygon rows are saved to `invalid-feature-rows.json` beside the shard report. Before merging the masks, the builder checks that every shard used the same rasterizer. After the merge, it verifies that the input files still match their checksums.

### Physical connectivity

A **component** is one connected piece, including everything reachable within it. The physical build determines land connectivity from the source polygons.

| Term | Meaning |
| --- | --- |
| Landmass | One connected area formed by joining the coastline polygons before subtracting inland water. |
| Dry land | All the area left after subtracting inland water from the landmasses. |
| Dry component | One connected piece of dry land. Each dry component belongs to exactly one landmass. |

For example, a lake with one island can leave a single landmass with two dry components, the surrounding mainland and the island. Even a channel narrower than a map cell can separate adjacent dry cells. A narrow land bridge can connect areas even when no map cell centre lands on it.

The builder indexes source files in parallel and combines the results in source order. The mask determines which cells need a polygon ID. The physical build and divisions that cut land polygons use the same procedure to assign those IDs. A window with one polygon uses the mask directly. With multiple polygons, each land cell gets one ID.

1. For a centre exactly on a dividing line inside land, use the [division tie rule](../division/README.md#boundary-cuts-and-assignments).
2. For a centre strictly inside one piece, use that piece.
3. A shore cell’s centre can lie on the coast or just outside it after clipping. Among the pieces covering positive area in that cell, use the one closest to its centre. A tie or a missing piece stops the build.

The physical stage saves three files under `components/` alongside its `report.json`. When a division needs source polygons, it uses the cache recorded in the original physical build’s `source_directory`. Missing files can require R2 access even with `--reuse-from`.

| File | Contents |
| --- | --- |
| `landmass.zip` | Landmass IDs and tile-edge contacts. |
| `dry-land.zip` | Dry component IDs and edge contacts for tiles and their smaller windows. |
| `source-index.npz` | Locations of the original coastline features and inland-water Parquet rows for each tile in the shared source cache. |

Both archives store tile-local IDs as runs of map cells. They retain pieces with no map cell centre because these can connect neighbouring tiles. Rebuild the physical grid if any of the three files are missing.

The builder joins tiles wherever interior paths cross a shared edge, including at 180°. Contact at a single point leaves two pieces separate. Each tile must match both physical masks cell for cell. The builder checks the total against the coastline mask before subtracting inland water. This catches omitted tiles even when water covers every landmass cell in the tile. Each division reuses intact tiles. When a parent covers part of a tile, the builder reuses the dry polygons’ cell IDs and contacts in each fully covered window. It joins the windows again because clipping can remove a connection elsewhere in the tile. [How divisions use the tiles](../division/README.md#how-it-works)

### Checkpoints and outputs

Each completed task has a receipt in the shared `checkpoints/` directory. Its receipt pins the task's inputs and outputs. The shared `timing-events.jsonl` records work and downloads. In a full build, both live at the run root alongside the receipts and timings for the other stages. In a standalone build, they live in its output directory. The standalone command prints timing with the grid report.

Both commands save the project code and setup files for each attempt in `attempts/{ATTEMPT_ID}/source-code.json.gz`. The matching `producer.json` records the archive checksum.

The physical build report's `directory` field points to the finished grid. That directory contains `physical-dry.tif`, `rows.u32le`, `runs.u32le` and `report.json`. Physical streams use code 17 for land and code 1 for water. Entity assignments are calculated later using registry bindings.

R2 uses the normal boto3 credential chain, with credentials outside the code. The physical stage caches the coastline ZIP and extracts its required files before drawing land. It can download the next water file while rasterizing the current file. Verified water files stay in the shared input cache for the next build. The current 32 files take about 29 GB. The physical report's `downloaded_shard_count` counts the water files downloaded during the attempt that saved the report. The timing report includes both kinds of downloads and counts overlapping rasterization as processing. A build that reuses a completed physical grid skips both downloads.

## Code and tests

| File | Responsibility |
| --- | --- |
| `sources.py` | Check source files and coordinate references; open selected polygons. |
| `land.py` | Rasterize global coastline polygons. |
| `water.py` | Read GeoParquet water records, apply the Overture subtype rules, and record the policy name in each report. |
| `water_shards.py` | Download and rasterize one shard, or verify and reuse its completed checkpoint. |
| `water_batch.py` | Validate and rasterize ordinary batches through GDAL's Python API. |
| `union.py` | Combine all water shards into one water mask. |
| `land_tiles.py` | Index original records and save local polygon connectivity. |
| `land_topology.py` | Subtract water and join polygon interiors across tile edges. |
| `components.py` | Join tile edges, assign connected IDs and check coverage. |
| `composition.py` | Subtract inland water from land and write the physical grid. |
| `build.py` | `PhysicalBuild.run()` shows the order of the raster tasks. Each task uses the shared cache, checkpoints and timing tools. |

Tests beside the code check the raster cells produced from small GeoJSON and Parquet files. They also cover land and water composition, source integrity, checkpoint reuse, interruption and timing.

Run the [map-building suite](../README.md#code-and-tests).
