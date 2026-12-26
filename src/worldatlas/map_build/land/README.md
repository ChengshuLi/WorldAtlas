# Assign land by distance

Nearest-land rules find the closest reference shore for each selected land component. [Parent division](../division/README.md) · [Connected components](../core/README.md#connected-components)

## Use

The map builder calls this code when a division has a `nearest_land` rule. [Map build guide](../README.md#use)

## How it works

Suppose a rule assigns an island to the closest mainland owner. A reference point on each mainland identifies its land component. The search finds the shortest distance between any cell centre on the island and an eligible shore cell centre on a selected mainland. The winning shore's owner gets the island cells that the rule can claim. For example, if the rule only claims unassigned cells, the search still considers the whole island and the claim covers only its unassigned cells.

The search starts with the owner of the sampled shore cell closest on a sphere to the component’s first cell. It then measures WGS84 distances to establish a distance the other owners have to beat. It uses distance bounds to rule out competitors and measures exact WGS84 distances when the bounds leave the winner open. The distance bounds allow an extra millimetre for rounding, and the spatial index rounds its search radius outward. These allowances only keep extra candidates in the search. The [division engine’s distance and tie rules](../division/README.md#how-it-works) determine the winner. The resulting owner applies to the whole eligible part of the component, so individual cells can be closer to another owner.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`reference_index.py`](reference_index.py) | Write temporary shore-run tile files and keep their metadata and sampled cells in memory. |
| [`assignments.py`](assignments.py) | Run the search and return two arrays with matching component and owner IDs. |
| [`search_engine.py`](search_engine.py) | Read component runs in batches and find the winner for each component. |
| [`certificates.py`](certificates.py) | Use large and small shore tiles to rule out competing owners. |
| [`exact_search.py`](exact_search.py) | Update the closest known shore match with exact distances from a component run. |

The division rule turns the returned IDs into a saved claim layer. [Land claim writer](../division/nearest_shore_claims.py)

Tests beside the code compare optimized land-distance searches with independent calculations. [Map-building tests](../README.md#code-and-tests)
