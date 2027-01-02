# Physical shores and water distances

This folder helps the division engine assign water to the nearest eligible shore owner. It supplies the shore and distance calculations for coastal water, named basins, and remaining water. [Parent division](../division/README.md)

## Use

Run the map builder with a parent whose rules assign water. The physical grid already marks each cell as land or water. The division engine selects the water cells each rule can claim and calls these helpers to find their owners. [Run the map builder](../README.md#use)

## How it works

### Which cells and shores each rule uses

Measure WGS84 distances between the centres of the water cell and eligible [shore cells](../division/README.md#process-claims). Only owners that can receive water compete. See the [parent division order](../README.md#inside-one-parent-division) for when each rule reads ownership and how overlapping claims are merged.

| Rule | Water cells it can claim | Shores it searches | Distance limit |
| --- | --- | --- | --- |
| Coastal water (`nearest_coastal_water`) | Eligible water in the rule's scope | All eligible assigned shores | The rule's `coastal_band_metres`, including the exact limit |
| Named basin (`nearest_basin_water`) | Eligible water inside the basin polygon | All eligible shores of owners that border the basin, including their shores outside the polygon | None |
| [Remaining water](#remaining-water) (`nearest_water`) | Eligible water in the rule's scope | Adjacent marine claims or eligible shores | None |

### Remaining water

Set `marine_only=true` on a water rule to limit it to water outside the original coastline landmass, before applying connectivity or choosing basin shores. Omit the field for inland water. This choice describes the claim, independently of whether its owner also receives land.

Before `nearest_water` runs, group unassigned marine cells connected by shared edges inside the parent, including across 180°. Use the same starting map for every rule. Where a gap touches cells assigned by a marine-only `assign_area` or `divide_area`, each cell goes to the nearest such bordering cell. A shore-based assignment inside a basin or coastal band supplies no references beyond its scope. A corner or a claim outside the parent supplies no reference. Keep the search within the rule's writable scope while using references from the entire gap.

Use the ordinary eligible land shores for other water and for gaps selected by `land_shore_overrides`. Neither search changes an earlier assignment. If the selected search has no reference, establish the extent in an earlier rule.

After [reviewing the result](../../../../docs/geography.md), prepare the next recipe using the completed parent folder, rule ID and gap numbers from the same pass. In this example, `run` is the `Path` to the completed build. The function adds gaps 12, 37 and 89 to the rule’s existing choices.

```python
from worldatlas.map_build.division.water_gaps import build_land_shore_overrides

overrides = build_land_shore_overrides(
    run / "division/parent-54", "atlas-mountains-water-shores", [12, 37, 89]
)
```

Save the returned list as `land_shore_overrides` on that same `nearest_water` rule. Each override must cover a whole gap within that rule’s scope. To change only part of a gap, refine the earlier boundary. To remove a choice, remove its entry, omitting the field when none remain.

Gap numbers are temporary and never enter the recipe. Each override identifies the centre of the leftmost map cell in the gap’s northernmost row as `longitude` and `latitude`. The builder uses that point to find the gap, then checks `footprint_sha256` against the grid dimensions and all the map cells in the gap. A change in gap number alone is harmless. If the gap grows, shrinks, splits or merges, review it again.

### How one check can assign many cells

The distance search tries to prove that one owner wins throughout a rectangle of cells. Suppose every cell is within 100 m of the rectangle's centre. If owner A's shore is at most 400 m from the centre and every competing shore is at least 800 m away, then A's shore is at most 500 m from any cell in the rectangle and the others are at least 700 m away. A wins for every eligible water cell there.

The rectangle search uses the complete shore indexes for the participating owners. It applies the coastal distance limit when the rule has one. If it cannot settle a rectangle, it splits it into smaller rectangles and can fall back to measuring individual cells. The same [distance and tie rules](../division/README.md#process-claims) apply in both cases.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`shore_index.py`](shore_index.py) | Index physical water-facing shores, including across the longitude seam. The [division code](../division/shores.py) adds owner IDs. |
| [`basins.py`](basins.py) | Identify bordering owners by counting edges shared by owned land and all physical basin water, including water already assigned. |
| [`shore_distance.py`](shore_distance.py) | Build shore indexes and find the nearest owner for a point. Use bounds to rule out competitors and exact WGS84 distances to resolve uncertain cases. |
| [`nearest_shore_rectangles.py`](nearest_shore_rectangles.py) | Test whether one owner wins throughout a rectangle. Search individual cells when the rectangle test cannot prove a winner. |

Tests compare the results with independent distance searches. They cover wrapping at ±180°, exact ties, the coastal distance limit, and searches with many equally close shoreline cells.

Run the [map-building suite](../README.md#run-the-tests).
