# Physical shores and water distances

This folder supplies the division engine’s shore and distance calculations for coastal water, named basins and remaining water. [Parent division](../division/README.md)

## Use

Run the map builder with a parent whose rules assign water. The physical grid already marks each cell as land or water. The division engine selects the water cells each rule can claim and calls these helpers to find their owners. [Run the map builder](../README.md#use)

## How it works

### Which cells and shores each rule uses

Each search measures WGS84 distances between map cell centres. Its references are eligible [land shore cells](../division/README.md#process-claims) or assigned marine cells bordering a gap. Only owners that can receive water compete. See the [parent division order](../README.md#inside-one-parent-division) for when each rule reads ownership and how overlapping claims are merged.

| Rule | Water cells it can claim | Reference cells | Distance limit |
| --- | --- | --- | --- |
| Coastal water (`nearest_coastal_water`) | Eligible water in the rule's scope | All eligible assigned shores | The rule's `coastal_band_metres`, including the exact limit |
| Named basin (`nearest_basin_water`) | Eligible water inside the basin polygon | All eligible shores of owners that border the basin, including their shores outside the polygon | None |
| [Remaining water](#remaining-water) (`nearest_water`) | Eligible water in the rule's scope | Adjacent marine claims or eligible shores | None |

### Remaining water

On a water rule, `marine_only=true` limits the scope to water outside the original coastline landmass before the builder checks connectivity or identifies basin shores. Omitting the field allows both inland and marine water within the scope. A mixed child can receive a marine claim.

All `nearest_water` rules use the same starting map. A gap is a group of unassigned marine cells connected by shared edges inside the parent, including across 180°. Each rule assigns only eligible cells in its scope.

- **Marine references.** A reference cell must share an edge with the gap inside the parent and come from `assign_area` or `divide_area` with `marine_only=true`. Each eligible cell goes to the owner of its nearest reference cell. A gap can therefore split among several children.
- **Land references.** Use the nearest eligible land shore for water without marine references and for gaps listed in `land_shore_overrides`. If there is no eligible shore, assign that water in an earlier rule.

After [reviewing the result](../../../../docs/geography.md#subdivision-recipe), use the parent folder, `nearest_water` rule ID and gap numbers from the same pass. The rule must have eligible land shores and a saved `water-gaps.npz` in its claim folder.

In this example, `parent` is the path to the completed parent folder, such as `run / "division/parent-54"`. The call adds gaps 1 and 2 to the existing choices for `rule_id`.

```python
from worldatlas.map_build.division.water_gaps import build_land_shore_overrides

overrides = build_land_shore_overrides(parent, rule_id, [1, 2])
```

Save the returned list as `land_shore_overrides` on that same `nearest_water` rule. Each override must cover a whole gap within that rule’s scope. To remove a choice, remove its entry, omitting the field when none remain.

Gap numbers are temporary and never enter the recipe. Each override identifies the centre of the leftmost map cell in the gap’s northernmost row as `longitude` and `latitude`. The builder uses that point to find the gap, then checks `footprint_sha256` against the grid dimensions and all the map cells in the gap. A change in gap number alone is harmless. If the gap grows, shrinks, splits or merges, review it again.

### How one check can assign many cells

The distance search tries to prove that one owner wins throughout a rectangle of cells. Suppose every cell is within 100 m of the rectangle's centre. If owner A has a reference cell within 400 m of the centre and every competing reference cell is at least 800 m away, then A's reference cell is at most 500 m from any cell in the rectangle and the others are at least 700 m away. A wins for every eligible water cell there.

The rectangle search applies the coastal distance limit when the rule has one. If it cannot settle a rectangle, it splits it into smaller rectangles and can fall back to measuring individual cells. The same [distance and tie rules](../division/README.md#process-claims) apply in both cases.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`shore_index.py`](shore_index.py) | Index physical water-facing shores, including across the longitude seam. The [division code](../division/shores.py) adds owner IDs. |
| [`basins.py`](basins.py) | Identify bordering owners by counting edges shared by owned land and all physical basin water, including water already assigned. |
| [`shore_distance.py`](shore_distance.py) | Build shore indexes and find the nearest owner for a point. Use bounds to rule out competitors and exact WGS84 distances to resolve uncertain cases. |
| [`nearest_shore_rectangles.py`](nearest_shore_rectangles.py) | Test whether one owner wins throughout a rectangle. Search individual cells when the rectangle test cannot prove a winner. |

Tests compare the results with independent distance searches. They cover wrapping at ±180°, exact ties, the coastal distance limit, and searches with many equally close shoreline cells.

Run the [map-building suite](../README.md#run-the-tests).
