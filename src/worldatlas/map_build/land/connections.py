"""Group dry fragments for nearest-land searches without changing the grid."""

from collections import defaultdict
from collections.abc import Set
from typing import NamedTuple

import numpy as np
from numba import njit

from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.rle import RowRunGrid
from worldatlas.map_build.core.run_components import find_run_root, join_run_sets
from worldatlas.map_build.land.assignments import assign_components
from worldatlas.map_build.land.reference_index import ShoreReferenceIndex
from worldatlas.map_build.land.search_engine import GroupedRuns


@njit(cache=True)
def _inside_parent(
    links: np.ndarray, offsets: np.ndarray, runs: np.ndarray, first: int
) -> np.ndarray:
    """Keep only links with the full connecting window inside this parent.

    Args:
        links: Directed pairs of columns and rows.
        offsets: Parent row offsets.
        runs: Membership run ends and codes.
        first: Global index of the first stored row.

    Returns:
        Boolean mask of links inside the parent.
    """
    keep = np.zeros(len(links), np.bool_)
    for i, (x, y, u, v) in enumerate(links):
        if min(y, v) < first or max(y, v) >= first + len(offsets) - 1:
            continue
        keep[i] = True
        for row in range(int(min(y, v)) - first, int(max(y, v)) - first + 1):
            values = runs[offsets[row] : offsets[row + 1]]
            for col in range(min(x, u), max(x, u) + 1):
                index = np.searchsorted(values[:, 0], col, "right")
                if index == len(values) or not values[index, 1]:
                    keep[i] = False
                    break
    return keep


class ConnectedQueries(NamedTuple):
    """Partition queries into searches, known assignments and one-way attachments."""

    searches: dict[int, int]
    assigned: dict[int, int]
    follows: dict[int, int]


def connected_queries(
    components: ComponentGrid,
    links: np.ndarray,
    membership: RowRunGrid | None,
    starting: RowRunGrid,
    queries: Set[int],
) -> ConnectedQueries:
    """Join queries across proven inland gaps and resolve single-bank attachments.

    Args:
        components: Edge-connected land runs inside this parent.
        links: Pairs of dry cell centers (x, y, x, y) joined in the source.
        membership: Parent footprint, or None for World.
        starting: Explicit owners before nearest land.
        queries: Eligible component IDs.

    Returns:
        Each query maps to a search representative, a known bank owner or
        an independently searched component. Conflicts preserve separate searches.
    """
    if membership is not None:
        index = membership.row_index
        links = links[
            _inside_parent(
                links, index.offsets, membership.runs.reshape(-1, 2), index.first_row
            )
        ]
    parents = np.arange(max(queries) + 1, dtype=np.uint32)
    sizes = np.ones_like(parents)
    neighbors: set[tuple[int, int]] = set()
    contacts = []
    for offset in range(0, len(links), 65536):
        for x, y, u, v in links[offset : offset + 65536].tolist():
            a = components.component_id_at_cell(x, y)
            if a is None or a not in queries:
                continue
            b = components.component_id_at_cell(u, v)
            if b is None or a == b:
                continue
            if b in queries:
                neighbors.add((a, b))
            else:
                contacts.append((a, int(starting.crop(v, u, u + 1)[0])))

    # Only a two-way link proves both entire components belong together.
    # A one-way link can attach a tip to a larger body, but that body must
    # retain its own search. Its other end may cross a narrow channel.
    guides = []
    for a, b in sorted(neighbors):
        if (b, a) not in neighbors:
            guides.append((a, b))
        elif a < b:
            join_run_sets(parents, sizes, a, b)
    banks = defaultdict(set)
    for k, owner in contacts:
        banks[find_run_root(parents, k)].add(owner)
    targets = defaultdict(set)
    for k, guide in guides:
        targets[find_run_root(parents, k)].add(guide)
    searches = {}
    assigned = {}
    follows = {}
    for k in queries:
        root = find_run_root(parents, k)
        owners = banks.get(root)
        references = targets.get(root)
        if not owners and not references:
            searches[k] = root
        elif owners and len(owners) == 1 and 0 not in owners and not references:
            assigned[k] = next(iter(owners))
        elif references and len(references) == 1 and not owners:
            follows[k] = next(iter(references))
        else:
            searches[k] = k
    return ConnectedQueries(searches, assigned, follows)


def assign_connected_components(
    components: ComponentGrid,
    shore_index: ShoreReferenceIndex,
    queries: Set[int],
    links: np.ndarray,
    membership: RowRunGrid | None,
    starting: RowRunGrid,
) -> tuple[np.ndarray, np.ndarray]:
    """Search a dry group once and expand its result to the original components.

    Args:
        components: Parent land components.
        shore_index: The rule's reference shores.
        queries: Nonempty set of components to assign.
        links: Cell pairs sharing one continuous dry source polygon.
        membership: Parent coverage, or None for World.
        starting: Assigned cells before nearest land.

    Returns:
        Sorted original component IDs and the chosen owner for each.
    """
    groups, owners, follows = connected_queries(
        components, links, membership, starting, queries
    )
    if groups:
        search = components
        if any(key != root for key, root in groups.items()):
            runs = components.runs.copy()
            lookup = np.arange(len(runs), dtype=np.uint32)
            lookup[list(groups)] = list(groups.values())
            runs[:, 2] = lookup[runs[:, 2]]
            search = GroupedRuns(components.grid, components.row_index, runs)
        ids, results = assign_components(
            search, shore_index, component_ids_to_assign=set(groups.values())
        )
        winners = dict(zip(ids.tolist(), results.tolist(), strict=True))
        owners.update({key: winners[root] for key, root in groups.items()})
        owners.update({key: owners[guide] for key, guide in follows.items()})
    keys = sorted(owners)
    return np.asarray(keys, dtype=np.uint32), np.asarray(
        [owners[k] for k in keys], dtype=np.uint32
    )
