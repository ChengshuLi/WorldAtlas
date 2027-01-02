# Map views and colors

This package builds a legend and color lookup for every geographic level with assignments. All views use the same encoded grid. [Map viewer](../../../../web/viewer/README.md)

## Use

The map builder writes `map-modes.json` after assembling and encoding the divisions. Release packaging uses it to make the viewer's configuration. [Map build](../README.md#use) · [Release files](../../map_releases/README.md#release-files-and-input-archive)

## How it works

### One grid, several views

The builder projects each [map code](../README.md#reading-the-output) onto its owner at each built level. For example, a location’s code can display its province in the Province view. In `map-modes.json`, each mode lists the owner IDs in map-code order (`entity_ids_in_map_code_order`). A `null` entry means the code is unused or its cells have no owner at this level.

The legend totals land and water cells by owner. Only cells without an owner at this level count toward `unbuilt_cells`. Unused codes contribute zero cells.

### Find neighbors and choose colors

The builder looks for land labels and water within 2° on the flat map, measured between full-resolution cell centres. It compares nearby runs along coasts and inland borders, including across the longitude seam. One pair of cells within the cutoff is enough to make their map codes neighbors. The builder scans once and then maps those pairs to the entities in each view that needs new colors. Two subcontinents can be neighbors even when they have different parent continents.

At each step, color the entity with the most distinct colors already present nearby, counting water blue where applicable. Break ties by most land neighbors, then lowest entity ID. A change in neighboring regions can therefore change the palette even if the entity keeps its ID.

The picker generates muted land colors. It scores each candidate by its distance in OKLab from the most similar nearby color. It keeps candidates that score at least 85% of the best local score. Among those, it picks the candidate whose closest already-used land color in the view is farthest away. For land close to water, the picker includes the shared water blue among the nearby colors. Unbuilt land stays out of the color calculation. The build's `display_colors` settings supply the two reserved RGB values. [Color selection](colors.py)

### Reuse colors from an earlier build

With `--reuse-from`, a view keeps its saved land colors when both checks pass.

1. **The ownership results match.** The build reused every division that determines the view's ownership. The builder compares checksums to verify that both builds used the same contributing results and child IDs. For example, if an earlier Subcontinent view included splits for Asia and Europe and a partial build selects only Asia's split, the checksums differ even when Asia's division was reused. The builder checks the division reports without comparing individual cells.
2. **The coloring settings match.** The build compares the reserved water and unbuilt-land RGBs, the neighbor distance, and the version of the palette and color selection rules.

Adding locations below unchanged provinces lets the Province view keep its colors. Rebuilding World triggers a fresh color calculation for the Continent view and the finer views that depend on it. For example, Asia's subdivision can be reused while a change to the Europe–Africa split gives it different neighbors. Every view still gets an updated map-code lookup and counts. The builder skips the neighbor scan when no view needs new land colors.

The builder copies RGBs by entity ID from the earlier build's `map-modes.json` and saves the reused and new values together. Release packaging reads the colors from the build it is packaging.

Local parent previews omit neighbors outside their scope. Their palettes stay local and are excluded from color reuse.

During verification, a worldwide build started from Neon writes both generated and reused land colors to `geographic_entities.color_rgb`. For example, reusing an older view can restore its colors in Neon. A build started with `--selection` saves its colors locally. Resume preserves the original choice, so use the same Neon branch when resuming a database-backed build. Water-only entities have no land RGB.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`modes.py`](modes.py) | Build the views, count cells, and read or save the colors for each level. |
| [`neighbors.py`](neighbors.py) | Find nearby map codes and land close to water. |
| [`colors.py`](colors.py) | Generate muted RGB values and choose colors for neighboring land entities. |

Tests check proximity at the cutoff and across the map seam, land color choices, and cell counts in nested views. [Run the map-building tests](../README.md#run-the-tests)
