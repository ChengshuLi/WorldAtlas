# Map views and colors

This package builds a legend and color lookup for every geographic level with assignments. All views use the same encoded grid. [Map viewer](../../../../web/viewer/README.md)

## Use

The map builder writes `map-modes.json` after assembling and encoding the divisions. Release packaging uses it to make the viewer's configuration. [Map build](../README.md#use) · [Release files](../../map_releases/README.md#release-files-and-input-archive)

## How it works

### One grid, several views

Each map code identifies an entity and whether the cell is land or water. A cell owned by a location can show that location, its province, or any of its other ancestors in the corresponding view. The builder records which entity to display for each map code and counts the cells for each legend entry. Land still unbuilt at a level appears gray. Water stays blue in every view and can be selected by owner when it has an assignment at that level.

### Find neighbors and choose colors

The builder looks for land labels and water within 2° on the flat map, measured between full-resolution cell centres. It compares nearby runs along coasts and inland borders, including across the longitude seam. One pair of cells within the cutoff is enough to make their map codes neighbors. The builder scans once and then maps those pairs to the entities in each view that needs new colors. Two subcontinents can be neighbors even when they have different parent continents.

At each step, color the entity with the most distinct colors already present nearby, counting water blue where applicable. Break ties by most land neighbors, then lowest entity ID. A change in neighboring regions can therefore change the palette even if the entity keeps its ID.

The picker generates muted land colors. It scores each candidate by its distance in OKLab from the most similar nearby color. It keeps candidates that score at least 85% of the best local score. Among those, it picks the candidate whose closest already-used land color in the view is farthest away. For land close to water, the picker includes the shared water blue among the nearby colors. Unbuilt land stays out of the color calculation. The build's `display_colors` settings supply the two reserved RGB values. [Color selection](colors.py)

### Reuse colors from an earlier build

With `--reuse-from`, a view keeps its saved land colors when both checks pass.

1. **The ownership results match.** The build reused every division that determines the view's ownership. The builder compares checksums to verify that both builds used the same contributing results and child IDs. For example, if an earlier Subcontinent view included splits for Asia and Europe and a partial build selects only Asia's split, the checksums differ even when Asia's division was reused. The builder checks the division reports without comparing individual cells.
2. **The coloring settings match.** The build compares the reserved water and unbuilt-land RGBs, the neighbor distance, and the version of the palette and color selection rules.

Adding locations below unchanged provinces lets the Province view keep its colors. If World is rebuilt, the Continent view and the finer views that depend on it get new colors. For example, Asia's subdivision can be reused while a change to the Europe–Africa split gives it different neighbors. Every view still gets an updated map-code lookup and counts. The builder skips the neighbor scan when no view needs new land colors.

The builder copies RGBs by entity ID from the earlier build's `map-modes.json` and saves the reused and new values together. Release packaging reads the colors from the build it is packaging.

A build that reads its inputs from Neon also writes its land colors to `geographic_entities.color_rgb`. If build B replaced the colors that build A wrote, a later build that reuses A can write A's colors back alongside new colors for finer levels. A build started with `--selection` saves its colors locally. Water-only entities use the shared blue and have no land RGB.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`modes.py`](modes.py) | Build the views, count cells, and read or save the colors for each level. |
| [`neighbors.py`](neighbors.py) | Find nearby map codes and land close to water. |
| [`colors.py`](colors.py) | Generate muted RGB values and choose colors for neighboring land entities. |

Tests check proximity at the cutoff and across the map seam, land color choices, and cell counts in nested views. [Run the map-building tests](../README.md#run-the-tests)
