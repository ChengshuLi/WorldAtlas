# Assign land by distance

Nearest-land rules find the closest reference shore for each selected land component. [Parent division](../division/README.md) · [Connected components](../core/README.md#connected-components)

## Use

The map builder calls this code when a division has a `nearest_land` rule. [Map build guide](../README.md#use)

## How it works

Suppose a rule assigns an island to the closest mainland owner. A reference point on each mainland identifies its land component. The search finds the shortest distance between any cell centre on the island and an eligible shore cell centre on a selected mainland. The winning shore's owner gets the island cells that the rule can claim. For example, if the rule only claims unassigned cells, the search still considers the whole island and the claim covers only its unassigned cells.

The search groups all reference shores into one tile index. It measures the WGS84 distance from the component’s first cell to a shore cell in a nearby tile. This gives an upper bound on the shortest distance. If all shores in the tiles that could match or beat that distance belong to one owner, that owner wins.

When several owners remain, the search tightens the bound using runs of adjacent cells on the component. It then [measures the closest cell pairs](../core/distances.py) for the runs that can still win or tie. The search rounds its radius outward and allows an extra millimetre in the distance bounds to avoid discarding candidates.

The [division engine’s distance and tie rules](../division/README.md#process-claims) determine the winner. One owner receives all eligible cells in the component, even when individual cells lie closer to another owner’s shore.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`reference_index.py`](reference_index.py) | Group reference runs by tile in one temporary file and index their offsets. |
| [`assignments.py`](assignments.py) | Run the search and return two arrays with matching component and owner IDs. |
| [`search_engine.py`](search_engine.py) | Read component extents and split long query runs into batches. |
| [`exact_search.py`](exact_search.py) | Find competing reference tiles and resolve ownership by exact WGS84 distance. |

The division rule turns the returned IDs into a saved claim layer. [Land claim writer](../division/nearest_shore_claims.py)

Tests beside the code compare optimized land-distance searches with independent calculations. [Map-building tests](../README.md#run-the-tests)
