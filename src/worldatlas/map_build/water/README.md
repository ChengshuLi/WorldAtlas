# Physical shores and water distances

This folder helps the division engine assign water to the nearest eligible shore owner. It supplies the shore and distance calculations for coastal water, named basins, and remaining water. [Parent division](../division/README.md)

## Use

Run the map builder with a parent whose rules assign water. The physical grid already marks each cell as land or water. The division engine selects the water cells each rule can claim and calls these helpers to find their owners. [Run the map builder](../README.md#use)

## How it works

### Which cells and shores each rule uses

The division engine finds the physical shores once and labels them using the land ownership grid. Only entities allowed to own water can have their shores considered for a water assignment.

| Rule | Water cells it can claim | Shores it searches | Distance limit |
| --- | --- | --- | --- |
| Coastal water (`nearest_coastal_water`) | Eligible water in the rule's scope | All eligible assigned shores | The rule's `coastal_band_metres`, including the exact limit |
| Named basin (`nearest_basin_water`) | Eligible water inside the basin polygon | All eligible shores of owners that border the basin, including their shores outside the polygon | None |
| Remaining water (`nearest_water`) | Eligible water in the rule's scope | All eligible assigned shores | None |

For a named basin, `Scope` supplies both the physical water inside the polygon and the subset the rule can claim. The basin helper counts the edges that the physical water shares with owned land. That identifies which owners can participate, even where some basin cells already have an owner. Coastal and basin rules read the same land assignments and must agree wherever both claim the same cell. [Basin rule](../division/nearest_rules.py)

Between the shore rules and the remaining-water rule, the division engine can fill water using ocean polygons and connectivity. The World ocean rules use reference points to select connected water inside their polygons. The final World `nearest_water` rule claims unassigned water, including any enclosed pockets left over. [Ocean assignments](../division/README.md#how-it-works)

### How one check can assign many cells

For short coastal bands covering large areas, [project shore runs](../division/coastal.py) onto nearby rows. At a fixed pair of latitudes, a given longitude gap measures the same distance anywhere along the row. The search uses conservative bounds to determine which owners can reach each cell. It assigns a cell directly only when one owner is certainly in range and every other owner is out of range. Cells near the cutoff or within reach of several owners go to the exact point search.

For other water searches, the builder tries to prove that one owner wins throughout a rectangle of cells. Suppose every cell is within 100 m of the rectangle's centre. If owner A's shore is at most 400 m from the centre and every competing shore is at least 800 m away, then A's shore is at most 500 m from any cell in the rectangle and the others are at least 700 m away. A wins for every eligible water cell there.

The rectangle search uses the complete shore indexes for the participating owners. It applies the coastal distance limit when the rule has one. If it cannot settle a rectangle, it splits it into smaller rectangles and can fall back to measuring individual cells. The shorter WGS84 distance wins, and an exact tie goes to the lower entity ID.

## Code and tests

- [`shore_index.py`](shore_index.py) finds land cells that share an edge with water, including across the longitude seam. The division code adds owner IDs to those cells. [Shore ownership](../division/shores.py)
- [`basins.py`](basins.py) counts the basin's water cells and the edges they share with owned land.
- [`shore_distance.py`](shore_distance.py) builds shore indexes and finds the nearest owner for a point. It uses distance bounds to skip owners that cannot win. When the bounds leave the winner unresolved, it compares exact WGS84 distances.
- [`nearest_shore_rectangles.py`](nearest_shore_rectangles.py) tests whether the same owner is nearest throughout a rectangle. It searches individual cells when the rectangle test cannot prove a winner.

Tests compare the results with independent distance searches. They cover wrapping at ±180°, exact ties, the coastal distance limit, and searches with many equally close shoreline cells.

Run the [map-building suite](../README.md#code-and-tests).
