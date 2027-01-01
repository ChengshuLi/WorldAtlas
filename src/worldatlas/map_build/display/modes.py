"""Build per-level legends and color lookups over a single encoded map grid."""

import hashlib
from collections import Counter, defaultdict
from graphlib import TopologicalSorter
from pathlib import Path

from psycopg import Connection
from typing_extensions import TypedDict

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import covers_grid
from worldatlas.map_build.display.colors import RGB, assign_land_colors
from worldatlas.map_build.display.neighbors import (
    NEIGHBOR_DISTANCE_DEGREES,
    scan_color_neighbors,
)
from worldatlas.map_build.division.hierarchy import DivisionReport
from worldatlas.map_build.execution.runtime import RunFilePins
from worldatlas.map_build.inputs.configuration import DisplayColors
from worldatlas.map_build.inputs.selection_types import (
    GeographicSelection,
    MapCodeBinding,
)
from worldatlas.map_build.reports import BuildReport, ColoringPolicy
from worldatlas.shared.files import compact_json_bytes, read_json, write_json

# Bump when the palette generator, neighbor search, or color selection changes.
COLORING_POLICY_VERSION = 1


class LegendEntry(TypedDict):
    """Describe a legend entry. A missing land RGB uses the shared water blue."""

    id: int
    name: str
    color: list[int] | None
    count: int


class MapMode(TypedDict):
    """Describe how the shared grid is displayed at one geographic level."""

    level_id: str
    label: str
    entity_ids_in_map_code_order: list[int | None]
    legend: list[LegendEntry]
    unbuilt_cells: int


class MapModesResult(TypedDict):
    """Locate the mode snapshot and record the policy that produced its colors."""

    path: str
    coloring_policy: ColoringPolicy
    color_ownership_sha256: dict[str, str]


def summarize_ownership_levels(
    geography: GeographicSelection,
    division: DivisionReport,
) -> dict[str, tuple[str, bool]]:
    """Record which division results determine the owners in each built view.

    For example, Subcontinent depends on both the World split and the
    continent subdivisions. Adding a Location division leaves Province's
    summary unchanged.

    Args:
        geography: Entity and level relationships from the build's saved inputs.
        division: Completed division receipts keyed by parent entity ID.

    Returns:
        View level ID mapped to (ownership SHA-256, whether all contributing
        divisions were reused).
    """
    parent_receipts = division["parents"]
    children_by_level: dict[str, dict[str, list[int]]] = {}
    for entity in geography["entities"]:
        parent_id = str(entity["parent_id"])
        if parent_id in parent_receipts:
            children_by_parent = children_by_level.setdefault(entity["level_id"], {})
            children_by_parent.setdefault(parent_id, []).append(entity["id"])

    level_parents = {level["id"]: level["parent_id"] for level in geography["levels"]}
    level_order = TopologicalSorter(
        {
            level: () if parent is None else (parent,)
            for level, parent in level_parents.items()
        }
    ).static_order()
    summaries: dict[str, tuple[str, bool]] = {}
    for level in level_order:
        parent_level = level_parents[level]
        if parent_level is None:
            # World has no view of its own. Its name starts the checksum chain.
            summaries[level] = level, True
            continue
        if level not in children_by_level:
            continue

        parent_checksum, all_reused = summaries[parent_level]
        receipt_inputs = []
        for parent_id, child_ids in sorted(children_by_level[level].items()):
            receipt = parent_receipts[parent_id]
            # Reused layers retain their original output paths and checksums.
            receipt_inputs.append((parent_id, sorted(child_ids), receipt["outputs"]))
            all_reused = all_reused and receipt["reused"]
        checksum = hashlib.sha256(
            compact_json_bytes((level, parent_checksum, receipt_inputs))
        ).hexdigest()
        summaries[level] = checksum, all_reused

    return {level: summaries[level] for level in children_by_level}


def read_reusable_map_colors(
    source_run: Path,
    ownership: dict[str, tuple[str, bool]],
    policy: ColoringPolicy,
    files: RunFilePins,
) -> dict[str, dict[int, list[int]]]:
    """Copy land RGBs from an earlier build for views that kept their owners.

    The earlier build's report records its coloring settings and which
    division results contributed to each view. Use the pinned map-modes.json
    from that build, since Neon may hold colors from a later build.

    Args:
        source_run: Build directory supplied to --reuse-from.
        ownership: Each level's receipt checksum and whether all contributing
            divisions were reused.
        policy: Coloring version, neighbor distance, and reserved fills.
        files: The build attempt's file checksum cache.

    Returns:
        Dictionary keyed by level ID, with each level mapping entity IDs to
        saved three-integer RGB lists. Other levels can generate new colors.
    """
    report_path = source_run / "report.json"
    if not report_path.is_file():
        return {}
    report: BuildReport = read_json(report_path)
    if report.get("coloring_policy") != policy:
        return {}

    # A division omitted from this build has no reused flag. The checksum
    # also checks that both builds used the same set of results for this view.
    previous_ownership_checksums = report["color_ownership_sha256"]
    reusable_levels = {
        level
        for level, (checksum, reused) in ownership.items()
        if reused and checksum == previous_ownership_checksums.get(level)
    }
    if not reusable_levels:
        return {}

    files.verify([report["map_modes"]])
    modes: list[MapMode] = read_json(report["map_modes"]["path"])
    return {
        mode["level_id"]: {
            entry["id"]: color
            for entry in mode["legend"]
            if (color := entry["color"]) is not None
        }
        for mode in modes
        if mode["level_id"] in reusable_levels
    }


def write_map_modes(
    encoded_grid_directory: Path,
    grid: Grid,
    geography: GeographicSelection,
    display_colors: DisplayColors,
    map_modes_path: Path,
    division: DivisionReport,
    files: RunFilePins,
    *,
    reuse_from: Path | None = None,
) -> MapModesResult:
    """Save the colors, legend counts, and category lookup for every built level.

    Args:
        encoded_grid_directory: Completed map grid and its cell count report.
        grid: Dimensions of the completed map.
        geography: Frozen hierarchy and code bindings from the build.
        display_colors: Reserved RGB triples for water and unbuilt land.
        map_modes_path: Where to write the build's map-modes.json snapshot.
        division: Receipts for the current run's geographic assignments.
        files: The build attempt's file checksum cache.
        reuse_from: Earlier build that may supply unchanged land colors.

    Returns:
        Saved JSON path, policy, and ownership checksums for future reuse.
    """
    water, unbuilt_land = (
        display_colors["water_rgb"],
        display_colors["unbuilt_land_rgb"],
    )
    policy = ColoringPolicy(
        version=COLORING_POLICY_VERSION,
        neighbor_distance_degrees=NEIGHBOR_DISTANCE_DEGREES,
        water_rgb=list(water),
        unbuilt_land_rgb=list(unbuilt_land),
    )
    counts = read_json(encoded_grid_directory / "report.json")["counts"]
    # Local previews omit neighbors. Never exchange their palettes with
    # a global build, even when both used the same parent results.
    ownership = (
        summarize_ownership_levels(geography, division)
        if covers_grid(grid, counts)
        else {}
    )
    saved_colors = (
        {}
        if reuse_from is None or not ownership
        else read_reusable_map_colors(reuse_from, ownership, policy, files)
    )
    bindings = sorted(geography["category_bindings"], key=lambda item: item["code"])
    modes = build_map_modes(
        encoded_grid_directory,
        grid,
        geography,
        bindings,
        counts,
        (water, unbuilt_land),
        saved_colors=saved_colors,
    )
    return {
        "path": str(write_json(map_modes_path, modes)),
        "coloring_policy": policy,
        "color_ownership_sha256": {
            level: checksum for level, (checksum, _) in ownership.items()
        },
    }


def save_generated_colors(database: Connection, modes: list[MapMode]) -> None:
    """Update the catalog with the latest land RGBs from a completed build.

    Write the colors this build used, including reused RGBs. A build that
    reuses an older snapshot can restore its colors after an intervening
    build saved different ones.

    Args:
        database: Open writable catalog connection. The caller commits.
        modes: Saved map modes with RGB triples for entities with land cells.
    """
    ids: list[int] = []
    colors: list[str] = []
    for mode in modes:
        for entry in mode["legend"]:
            if (color := entry["color"]) is not None:
                ids.append(entry["id"])
                colors.append("#" + bytes(color).hex().upper())
    database.execute(
        """
        UPDATE atlas.geographic_entities AS entity
        SET color_rgb = generated.rgb
        FROM unnest(%s::bigint[], %s::text[]) AS generated(id, rgb)
        WHERE entity.id = generated.id AND entity.color_rgb IS DISTINCT FROM generated.rgb
        """,
        (ids, colors),
    )


def build_map_modes(
    final: Path,
    grid: Grid,
    geography: GeographicSelection,
    bindings: list[MapCodeBinding],
    counts: dict[str, int],
    fill_colors: tuple[RGB, RGB],
    *,
    saved_colors: dict[str, dict[int, list[int]]] | None = None,
) -> list[MapMode]:
    """Build the projected code lookup, legend, and unbuilt count for each mode.

    Args:
        final: Decoded canonical grid directory.
        grid: Dimensions of the completed map.
        geography: Frozen hierarchy from the build.
        bindings: Canonical bindings in the order used by the viewer config.
        counts: Cell counts keyed by map code as a string.
        fill_colors: Fixed RGB colors in (water, unassigned land) order.
        saved_colors: Proven unchanged land RGBs by level and entity ID.

    Returns:
        Mode descriptors ordered from shallowest to deepest geographic level.
    """
    entities = {entity["id"]: entity for entity in geography["entities"]}
    level_parents = {level["id"]: level["parent_id"] for level in geography["levels"]}
    owners_by_level: dict[str, dict[int, int]] = defaultdict(dict)
    land_codes = []
    for binding in bindings:
        code = binding["code"]
        # A reserved code with no cells contributes no owner to any view.
        if not counts.get(str(code), 0):
            continue
        if binding["physical_class"] == "land":
            land_codes.append(code)
        entity = entities[binding["entity_id"]]
        # A Location code shows the location in Location view and its ancestor
        # in each broader view, such as Asia in Continent view.
        while (parent := entity["parent_id"]) is not None:
            owners_by_level[entity["level_id"]][code] = entity["id"]
            entity = entities[parent]

    def level_depth(level: str) -> int:
        """Count the ancestor levels above a geographic level.

        Args:
            level: Catalog ID, for example, subcontinent.

        Returns:
            Number of levels above this level, including the root.
        """
        depth = 0
        while (parent := level_parents[level]) is not None:
            depth += 1
            level = parent
        return depth

    saved_colors = {} if saved_colors is None else saved_colors
    land_code_set = set(land_codes)
    levels_to_color = {
        level
        for level, owners in owners_by_level.items()
        if level not in saved_colors and not land_code_set.isdisjoint(owners)
    }
    # Scan the grid once for nearby map codes. Each view uses its code lookup
    # below to turn those pairs into entity neighbors when it needs new colors.
    neighboring_codes, codes_near_water = (
        scan_color_neighbors(final, grid, land_codes)
        if levels_to_color
        else (set(), set())
    )
    modes: list[MapMode] = []
    for level in sorted(owners_by_level, key=lambda name: (level_depth(name), name)):
        owners = owners_by_level[level]
        totals: Counter[int] = Counter()
        for code, entity_id in owners.items():
            totals[entity_id] += counts[str(code)]
        colors: dict[int, RGB] | dict[int, list[int]]
        if level in levels_to_color:
            neighbors: dict[int, set[int]] = {
                owners[code]: set() for code in land_codes if code in owners
            }
            # Two Location codes can both show Asia in Continent view.
            # Add a neighbor only when the codes show different owners here.
            for a, b in neighboring_codes:
                first, second = owners.get(a), owners.get(b)
                if first is not None and second is not None and first != second:
                    neighbors[first].add(second)
                    neighbors[second].add(first)
            land_near_water = {
                owners[code] for code in codes_near_water if code in owners
            }
            # Both inputs use entity IDs from this view. For example, with
            # neighbors = {10: {20}, 20: {10}, 30: set()}, 10 and 20 are
            # nearby, and 30 has no nearby land entity. If land_near_water
            # is {10, 30}, the picker also compares their colors to water blue.
            colors = assign_land_colors(neighbors, land_near_water, fill_colors)
        else:
            colors = saved_colors.get(level, {})
        modes.append(
            {
                "level_id": level,
                "label": level.replace("_", " ").capitalize(),
                "entity_ids_in_map_code_order": [
                    owners.get(binding["code"]) for binding in bindings
                ],
                "legend": [
                    {
                        "id": entity_id,
                        "name": entities[entity_id]["name"],
                        "color": list(colors[entity_id])
                        if entity_id in colors
                        else None,
                        "count": count,
                    }
                    for entity_id, count in sorted(totals.items())
                ],
                "unbuilt_cells": grid.width * grid.height - totals.total(),
            }
        )
    return modes
