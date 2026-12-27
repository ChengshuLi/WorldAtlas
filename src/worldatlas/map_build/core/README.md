# Shared map grid operations

This package defines the map grid and how to read, write, group, divide, and compare its cells. Physical map building and geographic assignment share these operations. [Map build guide](../README.md)

## Use

Call these operations through the map builder. For example, a division rule can read an island's component or group unassigned water. [Run a map build](../README.md#use)

## How it works

### Grid coordinates and saved rows

Map cells use zero-based `(column, row)` coordinates from the northwest corner. Columns increase eastward and wrap at the longitude seam. Rows increase southward. A `GridWindow` stores `(left, right, top, bottom)` with exclusive right and bottom limits. [Grid coordinates](grid.py)

Layers and component grids store horizontal runs of cells in `runs.u32le`. The end column is the first column **after** the run.

| Format | Fields per run | Example |
| --- | --- | --- |
| [Layer](layers.py) | End column, value | In a physical row, `(3, 17), (5, 1)` puts land in columns 0–2 and water in columns 3–4. |
| [Component grid](component_grid.py) | Start column, end column, component ID | `(3, 6, 12)` assigns columns 3–5 to component 12. Gaps are omitted. |

The [row index](rle.py) locates each row's runs. A full grid uses `rows.u32le`. A grid that omits leading or trailing rows uses `row-window.u32le`, which also records the first saved row so map coordinates stay the same.

### Connected components

Land selectors use [landmasses and dry components](../physical/README.md#physical-connectivity) within the [parent's footprint](../division/README.md#land-selectors).

Water components and the optional `connected_to` filter use shared map cell edges, including across the longitude seam. Touching at a corner alone does not connect cells. [Component builder](component_builder.py) · [Run joining](run_components.py)

## Code and tests

| File | Responsibility |
| --- | --- |
| [`grid.py`](grid.py) | Convert between map coordinates and grid positions, including across the longitude seam. |
| [`physical_codes.py`](physical_codes.py) | Define the codes for land and water in the physical grid. |
| [`rle.py`](rle.py) | Read row-run grids and line up runs from multiple layers. |
| [`layers.py`](layers.py) | Merge assignment rows and write layer files and counts. |
| [`component_builder.py`](component_builder.py) | Group touching cells and write a component grid. |
| [`component_grid.py`](component_grid.py) | Read a component grid, find the component at a point, and count cells covered by polygons. |
| [`run_components.py`](run_components.py) | Track which runs belong to the same component as they are joined. |
| [`geometry.py`](geometry.py) | Find which grid cells a polygon covers. |
| [`partition.py`](partition.py) | Split a grid area along boundary lines. |
| [`distances.py`](distances.py) | Calculate shortest WGS84 distances between cell runs. |
| [`tiles.py`](tiles.py) | Find tile bounds, split runs at tile boundaries and group records by tile. |
| [`comparison.py`](comparison.py) | Find and count cells whose assignment changed between two finished maps. |

The shared geodesy package documents coordinate validation, WGS84 distance helpers, and GDAL layers. [Geodesy guide](../../geodesy/README.md)

Tests beside the code check wrapped coordinates, compact layer round trips, component connectivity, boundary splits, and changed cell counts. [Run the map-building tests](../README.md#run-the-tests)
