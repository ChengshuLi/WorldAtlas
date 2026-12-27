# Assign land by distance

Nearest-land rules find the closest reference shore for each selected land component. [Parent division](../division/README.md) · [Connected components](../core/README.md#connected-components)

## Use

The map builder calls this code when a division has a `nearest_land` rule. [Map build guide](../README.md#use)

## How it works

Suppose a rule assigns an island to the closest mainland owner. A reference point on each mainland identifies its land component. The search finds the shortest distance between any cell centre on the island and an eligible shore cell centre on a selected mainland. The winning shore's owner gets the island cells that the rule can claim. For example, if the rule only claims unassigned cells, the search still considers the whole island and the claim covers only its unassigned cells.

The search groups reference runs into small tiles. It measures a WGS84 distance from one real cell on the component to one real shore cell. A tile can compete only if some part of it is within that distance of the component. If all competing tiles belong to one owner, the assignment is settled.

When several owners can compete, the search tightens the distance bound using individual component runs. It then [measures the closest cell pairs](../core/distances.py) for all runs that can still win or tie. The bounds include an extra millimetre for rounding and the tile search radius rounds outward. The smaller measured distance wins, with the lower entity ID winning an exact tie.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`reference_index.py`](reference_index.py) | Group reference runs by tile in one temporary file and index their offsets. |
| [`assignments.py`](assignments.py) | Run the search and return two arrays with matching component and owner IDs. |
| [`search_engine.py`](search_engine.py) | Read component extents and split long query runs into batches. |
| [`exact_search.py`](exact_search.py) | Find competing reference tiles and resolve ownership by exact WGS84 distance. |

The division rule turns the returned IDs into a saved claim layer. [Land claim writer](../division/nearest_shore_claims.py)

Tests beside the code compare optimized land-distance searches with independent calculations. [Map-building tests](../README.md#code-and-tests)
