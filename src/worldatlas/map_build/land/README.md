# Assign land by distance

Nearest-land rules find the closest reference shore for each selected land component. [Parent division](../division/README.md) · [Connected components](../core/README.md#connected-components)

## Use

The map builder calls this code when a division has a `nearest_land` rule. [Map build guide](../README.md#use)

## How it works

Suppose a rule assigns an island to the closest mainland owner. A reference point on each mainland identifies its land component. The search finds the shortest distance between any cell centre on the island and an eligible shore cell centre on a selected mainland. The winning shore's owner gets the island cells that the rule can claim. For example, if the rule only claims unassigned cells, the search still considers the whole island and the claim covers only its unassigned cells.

A narrow strip of dry land can pass between grid centers. Before measuring distances, the builder checks the [physical links](../physical/README.md) across corners and gaps of one missing cell. Both centers must share a continuous dry path inside their local window in the pinned water polygons. For an inland fragment, all its centers must also lie on one dry patch. The search ignores links that leave the parent.

When both fragments lie wholly on one dry patch, they enter the same distance search. If only a tip passes that test, it can follow the component at the other end without affecting that component's search. This matters when the grid joins separate islands across a narrow channel.

A group connected to one assigned bank follows its owner. Conflicting or unknown owners, multiple independent search targets or a mix of both types of contact leave the original components independent. Earlier assignments and distance references stay fixed.

The search picks a starting owner for each component using the shore sample closest to its first cell on a sphere. It then measures WGS84 distances to establish a distance the other owners have to beat. It uses distance bounds to rule out competitors and measures exact WGS84 distances when the bounds leave the winner open. The distance bounds allow an extra millimetre for rounding, and the spatial index rounds its search radius outward. These allowances only keep extra candidates in the search. The smaller measured distance wins, with the lower entity ID winning an exact tie.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`reference_index.py`](reference_index.py) | Write temporary shore-run tile files and keep their metadata and sampled cells in memory. |
| [`connections.py`](connections.py) | Group connected queries and return assignments in the original component IDs. |
| [`assignments.py`](assignments.py) | Run the search and return two arrays with matching component and owner IDs. |
| [`search_engine.py`](search_engine.py) | Read component runs in batches and find the winner for each component. |
| [`certificates.py`](certificates.py) | Use large and small shore tiles to rule out competing owners. |
| [`exact_search.py`](exact_search.py) | Update the closest known shore match with exact distances from a component run. |

The division rule turns the returned IDs into a saved claim layer. [Land claim writer](../division/nearest_shore_claims.py)

Tests beside the code compare optimized land-distance searches with independent calculations. [Map-building tests](../README.md#code-and-tests)
