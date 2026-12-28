# Physical land and water

Rasterize the selected global coastline polygons and inland-water shards on the current grid. These large raw sources feed rasterization directly; they do not need a second copy as vector records in Neon.

## Use

A full build saves its resolved settings in `RUN/physical-build-config.json`. To build the physical grid separately, keep that file at a stable path outside the new output directory. Its `source_directory` points to the shared cache. Uncached inputs require R2 credentials.

```bash
work=/absolute/path/to/WorldAtlas-work
base="$work/runs/new-physical-base"
mkdir "$base" &&
  cp "$work/runs/preview/physical-build-config.json" "$base/physical-build-config.json" &&
  worldatlas-build-physical "$base/physical-build-config.json" "$base/physical"
```

For a later [full build](../README.md#use), pass `--reuse-from "$base"`. The builder looks for `physical/report.json` under that directory and verifies the configuration at its original path.

Use the [stop and resume instructions](../execution/README.md#use) after an interruption. The coordinator removes incomplete parallel downloads after stopping the workers.

With one worker slot or one shard, the builder processes shards in the main process. Otherwise it runs them in separate processes and collects masks in source order.

## How it works

The coastline rasterizer validates polygons in batches and indexes them by the horizontal strips of map rows they could touch. GDAL draws each strip from the original geometry in memory. The builder also needs direct lookup by feature ID to retrieve coastline polygons when it creates connectivity tiles or rebuilds them during division.

For inland water, the builder skips the `ocean` and `physical` subtypes. The ocean is already represented by the coastline. Overture's `physical` records name features such as bays and straits, and can overlap the polygons used to fill water. A missing, blank, or non-text subtype leaves the shard incomplete. The builder draws valid polygons and multipolygons from the rows that pass this check. [Overture water guide](https://docs.overturemaps.org/guides/base/#water)

Both rasterizers use GDAL's default polygon fill, which selects cells by their centres. The water rasterizer combines polygons in batches, and its report records the tile width in cells as `tile_size`. The merge and composition steps read masks with one unsigned-byte band containing only 0 and 1.

For each water batch, the rasterizer reads and checks the selected shapes before drawing. It lists which shapes can reach each tile and keeps the original edges needed to draw that tile. It then updates the water mask one tile at a time.

The physical build saves settings under `configs/`. The coastline, water-shard, union and composition reports record the checksum of the settings they used.

Each water task checks that it processed all rows. If it finds invalid polygons, it writes their zero-based Parquet row numbers to `invalid-feature-rows.json` beside the shard report. Before merging the masks, the builder checks that every shard used the same rasterizer. After the merge, it verifies the checksums of each shard’s mask and report.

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

The builder joins tiles wherever interior paths cross a shared edge, including at 180°. Contact at a single point leaves two pieces separate. Each tile’s landmass and dry component IDs must cover exactly the cells in their respective masks. The builder also checks the total number of landmass cells against the coastline mask. This catches omitted tiles even when inland water covers every landmass cell in the tile.

A full tile measures 1,024 × 1,024 cells and contains 64 windows of 128 × 128 cells. If a parent boundary cuts through a tile, the builder can reuse the dry component IDs and edge contacts for windows entirely inside the parent. It joins the windows again because clipping can remove a connection elsewhere in the tile. [How divisions reuse tiles](../division/README.md#parent-layers)

### Checkpoints and outputs

A standalone build keeps [checkpoints, timing and code snapshots](../execution/README.md#checkpoints-and-attempts) in its output directory and prints the physical build report with timing. In a full build these records live at the run root.

The two reports below describe the overall build and the finished grid. The coastline, water shards and water-mask union also have individual reports. Paths are relative to the standalone output directory (`$base/physical` in the example) or `RUN/physical` in a full build that creates the grid.

| Report | Contents |
| --- | --- |
| `report.json` | Settings, stage reports and checksums for the whole physical build. Its `directory` field points to the finished grid. |
| `physical/report.json` | Grid dimensions, the dry-cell count and checksums for `physical-dry.tif`, `rows.u32le` and `runs.u32le` in the same directory. |

The row streams use code 17 for land and code 1 for water. Entity assignments are calculated later using registry bindings.

The physical stage reads coastline files and water shards through the [shared input cache](../../source_assets/README.md#how-it-works). The physical report’s `downloaded_shard_count` counts each water shard once if rasterization or connectivity downloaded it during the attempt that saved the report. The [timing report](../execution/README.md#stopping-and-measuring-work) includes coastline and water downloads and counts overlapping rasterization as processing. Reusing the physical grid skips rasterization and its downloads.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`sources.py`](sources.py) | Check source files and coordinate references; open selected polygons. |
| [`land.py`](land.py) | Rasterize global coastline polygons. |
| [`water.py`](water.py) | Read GeoParquet water records, apply the Overture subtype rules, and record the policy name in each report. |
| [`water_shards.py`](water_shards.py) | Download and rasterize one shard, or verify and reuse its completed checkpoint. |
| [`water_batch.py`](water_batch.py) | Validate and rasterize ordinary batches through GDAL's Python API. |
| [`union.py`](union.py) | Combine all water shards into one water mask. |
| [`land_tiles.py`](land_tiles.py) | Index original records and save local polygon connectivity. |
| [`land_topology.py`](land_topology.py) | Subtract water and join polygon interiors across tile edges. |
| [`components.py`](components.py) | Join tile edges, assign connected IDs and check coverage. |
| [`composition.py`](composition.py) | Subtract inland water from land and write the physical grid. |
| [`build.py`](build.py) | `PhysicalBuild.run()` shows the order of the raster tasks. Each task uses the shared cache, checkpoints and timing tools. |

Tests beside the code check the raster cells produced from small GeoJSON and Parquet files. They also cover land and water composition, source integrity, checkpoint reuse, interruption and timing.

Run the [map-building suite](../README.md#run-the-tests).
