# Physical shores and water distances

This folder helps the division engine assign water to the nearest eligible shore owner. It supplies the shore and distance calculations for coastal water, named basins, and remaining water. [Parent division](../division/README.md)

## Use

Run the map builder with a parent whose rules assign water. The physical grid already marks each cell as land or water. The division engine selects the water cells each rule can claim and calls these helpers to find their owners. [Run the map builder](../README.md#use)

## How it works

### Which cells and shores each rule uses

Measure WGS84 distances between the centres of the water cell and eligible [shore cells](../division/README.md#how-it-works). Only owners that can receive water compete. See the [parent division order](../README.md#inside-one-parent-division) for when each rule reads ownership and how overlapping claims are merged.

| Rule | Water cells it can claim | Shores it searches | Distance limit |
| --- | --- | --- | --- |
| Coastal water (`nearest_coastal_water`) | Eligible water in the rule's scope | All eligible assigned shores | The rule's `coastal_band_metres`, including the exact limit |
| Named basin (`nearest_basin_water`) | Eligible water inside the basin polygon | All eligible shores of owners that border the basin, including their shores outside the polygon | None |
| Remaining water (`nearest_water`) | Eligible water in the rule's scope | All eligible assigned shores | None |

### How one check can assign many cells

The distance search tries to prove that one owner wins throughout a rectangle of cells. Suppose every cell is within 100 m of the rectangle's centre. If owner A's shore is at most 400 m from the centre and every competing shore is at least 800 m away, then A's shore is at most 500 m from any cell in the rectangle and the others are at least 700 m away. A wins for every eligible water cell there.

The rectangle search uses the complete shore indexes for the participating owners. It applies the coastal distance limit when the rule has one. If it cannot settle a rectangle, it splits it into smaller rectangles and can fall back to measuring individual cells. The same [distance and tie rules](../division/README.md#how-it-works) apply in both cases.

## Code and tests

- [`shore_index.py`](shore_index.py) indexes physical water-facing shores, including across the longitude seam. The division code adds owner IDs to those cells. [Shore ownership](../division/shores.py)
- [`basins.py`](basins.py) identifies bordering owners by counting the edges shared by owned land and all physical basin water, including water already assigned.
- [`shore_distance.py`](shore_distance.py) builds shore indexes and finds the nearest owner for a point. It uses distance bounds to skip owners that cannot win. When the bounds leave the winner unresolved, it compares exact WGS84 distances.
- [`nearest_shore_rectangles.py`](nearest_shore_rectangles.py) tests whether the same owner is nearest throughout a rectangle. It searches individual cells when the rectangle test cannot prove a winner.

Tests compare the results with independent distance searches. They cover wrapping at ±180°, exact ties, the coastal distance limit, and searches with many equally close shoreline cells.

Run the [map-building suite](../README.md#code-and-tests).
