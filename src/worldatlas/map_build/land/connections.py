"""Group dry fragments for nearest-land searches without changing the grid."""

from collections import defaultdict
from collections.abc import Set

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
        links: Pairs of columns and rows in north-to-south order.
        offsets: Parent row offsets.
        runs: Membership run ends and codes.
        first: Global index of the first stored row.

    Returns:
        Boolean mask of links inside the parent.
    """
    keep = np.zeros(len(links), np.bool_)
    for i, (x, y, u, v) in enumerate(links):
        if y < first or v >= first + len(offsets) - 1:
            continue
        keep[i] = True
        for row in range(int(y) - first, int(v) - first + 1):
            values = runs[offsets[row] : offsets[row + 1]]
            for col in range(min(x, u), max(x, u) + 1):
                index = np.searchsorted(values[:, 0], col, "right")
                if index == len(values) or not values[index, 1]:
                    keep[i] = False
                    break
    return keep


def connected_queries(
    components: ComponentGrid,
    links: np.ndarray,
    membership: RowRunGrid | None,
    starting: RowRunGrid,
    queries: Set[int],
) -> tuple[dict[int, int], dict[int, int]]:
    """Join queries across proven inland gaps and resolve single-bank attachments.

    Args:
        components: Edge-connected land runs inside this parent.
        links: Pairs of dry cell centers (x, y, x, y) joined in the source.
        membership: Parent footprint, or None for World.
        starting: Explicit owners before nearest land.
        queries: Eligible component IDs.

    Returns:
        Component to search representative, and owners for groups attached
        to one bank. Competing banks leave the original queries independent.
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
    contacts = []
    for x, y, u, v in links.tolist():
        a = components.component_id_at_cell(x, y)
        if a is None:
            continue
        b = components.component_id_at_cell(u, v)
        if b is None or a == b or (a not in queries and b not in queries):
            continue
        if a in queries and b in queries:
            join_run_sets(parents, sizes, a, b)
        else:
            if b in queries:
                a, u, v = b, x, y
            owner = int(starting.crop(v, u, u + 1)[0])
            contacts.append((a, owner))
    banks = defaultdict(set)
    for k, owner in contacts:
        banks[find_run_root(parents, k)].add(owner)
    groups = {}
    attached = {}
    for k in queries:
        root = find_run_root(parents, k)
        owners = banks.get(root)
        if not owners:
            groups[k] = root
        elif len(owners) == 1 and 0 not in owners:
            attached[k] = next(iter(owners))
        else:
            groups[k] = k
    return groups, attached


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
    groups, owners = connected_queries(components, links, membership, starting, queries)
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
    keys = sorted(owners)
    return np.asarray(keys, dtype=np.uint32), np.asarray(
        [owners[k] for k in keys], dtype=np.uint32
    )
