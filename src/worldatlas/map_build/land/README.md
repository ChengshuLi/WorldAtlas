# Assign land by distance

Nearest-land rules find the closest reference shore for each selected land component. [Parent division](../division/README.md) · [Connected components](../core/README.md#connected-components)

## Use

The map builder calls this code when a division has a `nearest_land` rule. [Map build guide](../README.md#use)

## How it works

Suppose a rule assigns an island to the closest mainland owner. A reference point on each mainland identifies its land component. The search finds the shortest distance between any cell centre on the island and an eligible shore cell centre on a selected mainland. The winning shore's owner gets the island cells that the rule can claim. For example, if the rule only claims unassigned cells, the search still considers the whole island and the claim covers only its unassigned cells.

The search groups all reference shores into one tile index. The WGS84 distance from the island’s first cell to a shore cell in a nearby tile gives an upper bound on the shortest distance. Before ruling out a tile, the search accounts for the full extent of both the island and the tile, so it can still find a closer shore at the island’s far end. If all remaining reference shores belong to one owner, that owner wins.

When several owners remain, the search tightens the bound using runs of adjacent cells on the island. It then [measures the closest cell pairs](../core/distances.py) for the runs that can still win or tie. A small margin widens the search bounds so rounding errors cannot rule out a potential winner or tie.

The [division engine’s distance and tie rules](../division/README.md#process-claims) determine the winner. One owner receives all eligible cells in the component, even when individual cells lie closer to another owner’s shore.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`reference_index.py`](reference_index.py) | Group reference runs by tile in one temporary file and index their offsets. |
| [`assignments.py`](assignments.py) | Run the search and return two arrays with matching component and owner IDs. |
| [`component_runs.py`](component_runs.py) | Find component bounds and split long runs into search intervals. |
| [`exact_search.py`](exact_search.py) | Find competing reference tiles and resolve ownership by exact WGS84 distance. |

The division rule turns the returned IDs into a saved claim layer. [Land claim writer](../division/nearest_shore_claims.py)

Tests beside the code compare optimized land-distance searches with independent calculations. [Map-building tests](../README.md#run-the-tests)
