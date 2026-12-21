"""Uniform-area and multi-face assignment over the same prepared scope."""

from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import cast

import numpy as np

from worldatlas.geodesy.geojson import Point
from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import LayerReport, write_layer, write_run_rows
from worldatlas.map_build.core.partition import divide_regions, geographic_cuts
from worldatlas.map_build.core.rle import (
    RowRunIndex,
    complete_row,
    open_mapped_array,
    overlay,
)
from worldatlas.map_build.division.contracts import CompiledFeature, CompiledTarget
from worldatlas.map_build.division.land_faces import (
    cut_landmasses,
    label_faces,
)
from worldatlas.map_build.division.scope import Scope, selected
from worldatlas.map_build.execution.runtime import task_scratch
from worldatlas.map_build.physical.land_tiles import LandSources


def assign_area(scope: Scope, target: int, directory: Path | str) -> LayerReport:
    """Give every eligible cell in the scope to one child.

    Args:
        scope: Prepared geographic scope and output filters.
        target: Child entity ID to assign.
        directory: New directory for the rule's claim layer.

    Returns:
        Layer report with bounds, run count, and cell count for the child.
    """

    return write_single_owner_claims(
        scope.grid, scope.iter_eligible_cell_rows(), target, directory
    )


def write_single_owner_claims(
    grid: Grid,
    eligible_rows: Iterator[tuple[int, list[tuple[int, int, int]]]],
    target: int,
    directory: Path | str,
) -> LayerReport:
    """Give every cell in the supplied spans to the same child.

    Args:
        grid: Full map dimensions.
        eligible_rows: Sorted (row, spans) records. Each span gives the first
            column, exclusive end column, and mask value 1.
        target: Child entity ID to assign.
        directory: New directory for the claim layer.

    Returns:
        Claim layer report with bounds and cell counts.
    """
    return write_layer(
        directory,
        grid,
        (
            (row_index, [(start, end, target) for start, end, _ in spans])
            for row_index, spans in eligible_rows
        ),
    )


class Faces:
    """Read the owner of each piece produced by a boundary cut.

    Suppose a ten-cell row has records ``(0, 3, 8)``, ``(3, 7, 3)`` and
    ``(7, 10, 12)``. Each record gives the first column, exclusive end column
    and piece ID. With owners ``{8: 101, 3: 202, 12: 101}``, ``row(y)`` returns
    run ends ``[3, 7, 10]`` and owner IDs ``[101, 202, 101]``.
    """

    def __init__(
        self,
        row_index: RowRunIndex,
        nodes: np.ndarray,
        owners: dict[int, int],
        grid: Grid,
    ) -> None:
        """Index the owner labels for the supplied region runs.

        Args:
            row_index: Compact offsets into the runs in global row coordinates.
            nodes: Flat uint32 array of (first column, end column, region ID) runs.
            owners: Region root IDs mapped to child entity IDs.
            grid: Dimensions of the grid.
        """
        self.grid = grid
        self.row_index = row_index
        self.nodes = nodes.reshape(-1, 3)
        self.roots = np.asarray(sorted(owners), dtype=np.uint32)
        self.owners = np.asarray(
            [owners[int(root)] for root in self.roots], dtype=np.uint32
        )

    def row(self, y: int) -> tuple[np.ndarray, np.ndarray]:
        """Read the child entity IDs assigned to one row of the cut grid.

        Args:
            y: Zero-based row index.

        Returns:
            Two uint32 arrays of exclusive run ends and child entity IDs.
            Unlabelled cells have value zero.
        """
        nodes = self.nodes[self.row_index.run_slice(y)]
        if not len(nodes):
            return complete_row(self.grid.width, ())
        positions = np.searchsorted(self.roots, nodes[:, 2])
        safe = np.minimum(positions, len(self.roots) - 1)
        matched = (positions < len(self.roots)) & (self.roots[safe] == nodes[:, 2])
        values = np.where(matched, self.owners[safe], 0)
        return complete_row(
            self.grid.width,
            np.column_stack((nodes[:, :2], values)),
        )


def component_owners(scope: Scope, faces: Faces) -> dict[str, dict[int, int]]:
    """Assign each selected component to the child labelling most of its cells.

    Suppose land component 42 is a ten-cell island. The cut gives entity 101
    two separate pieces of three cells each and gives entity 202 four cells.
    Entity 101 has six of the ten cells, so the result is ``{"land": {42: 101}}``.

    Args:
        scope: Rule scope giving eligible physical components.
        faces: Labelled regions of the scope. Separate regions can have the
            same child and contribute to that child's total.

    Returns:
        A mapping from physical class to component and majority owner IDs.
        A land fill leaves a fully labelled, unassigned island without a
        majority for the next rule. Already assigned pieces need no vote.

    Raises:
        ValueError: An eligible component needs a majority but has none.
    """
    results = {}
    counts = defaultdict(int)
    selected_ids_by_class = scope.selected_component_ids_by_class
    # Only a land fill can leave a whole island for nearest_land. Track which
    # components are eligible and which cannot safely pass to the next rule.
    fill = scope.rule["unassigned_only"] and scope.rule["physical_class"] == "land"
    eligible: set[int] = set()
    incomplete: set[int] = set()
    for y in scope.assignment_row_range:
        owner_runs = faces.row(y)
        filters = (scope.eligible_cell_runs_for_row(y),) if fill else ()
        for physical_class, roots in selected_ids_by_class.items():
            components = scope.physical_component_grid(physical_class)
            records = components.row(y)
            chosen = records[selected(records[:, 2], roots)]
            if not len(chosen):
                continue
            component = complete_row(
                scope.grid.width,
                np.column_stack((chosen[:, :2], chosen[:, 2].astype(np.uint64) + 1)),
            )
            starts, ends, (component_ids, owner_ids, *mask) = overlay(
                component, owner_runs, *filters
            )
            if mask:
                active = mask[0] != 0
                eligible.update(component_ids[active].tolist())
                incomplete.update(component_ids[~active | (owner_ids == 0)].tolist())
            valid = (component_ids != 0) & (owner_ids != 0)
            component_roots = component_ids[valid].astype(np.uint64) - 1
            # Put the component ID in the high 32 bits and the owner ID in
            # the low 32 bits so NumPy can group each pair as one number.
            keys = (component_roots << 32) | owner_ids[valid].astype(np.uint64)
            unique, inverse = np.unique(keys, return_inverse=True)
            lengths = np.zeros(len(unique), dtype=np.uint64)
            np.add.at(lengths, inverse, (ends[valid] - starts[valid]).astype(np.uint64))
            for key, n in zip(unique, lengths):
                counts[physical_class, int(key) >> 32, int(key) & 0xFFFFFFFF] += int(n)
    for physical_class, roots in selected_ids_by_class.items():
        totals = scope.physical_component_grid(physical_class).cell_counts_by_component
        results[physical_class] = {
            root: owner_id
            for (which, root, owner_id), n in counts.items()
            if which == physical_class and n * 2 > totals[root]
        }
        # The overlay reserves zero for cells outside the component scope.
        required = (
            {key - 1 for key in eligible & incomplete if key}
            if fill
            else set(map(int, roots))
        )
        missing = required.difference(results[physical_class])
        if missing:
            raise ValueError(
                f"rule {scope.rule['id']}: component {min(missing)} has no majority owner"
            )
    return results


def divide_area(
    scope: Scope,
    boundaries: Sequence[CompiledFeature],
    targets: Sequence[CompiledTarget],
    directory: Path | str,
    *,
    land_sources: LandSources | None = None,
    world: bool = False,
) -> LayerReport:
    """Cut the geographic scope along lines and assign each labelled region.

    The cuts use the whole geographic scope. Physical class and existing
    owners filter the cells the rule can claim after the split.

    Args:
        scope: Prepared area and output filters.
        boundaries: Source features holding boundary lines.
        targets: Child IDs and their label point geometries.
        land_sources: Original source tiles for a continuous landmass cut.
        world: Whether the parent covers every map cell.
        directory: New directory for the claim layer.

    Returns:
        Layer report with the assigned bounds and cell counts by owner.

    Raises:
        ValueError: A label is invalid, two labels disagree, or an eligible
            cell or component has no labelled face.
    """
    geographic_rows = scope.geographic_scope_row_range
    if not geographic_rows:
        return write_layer(directory, scope.grid, ())
    directory = Path(directory)
    directory.mkdir()
    grid = scope.grid
    labels = []
    for target in targets:
        # Compilation requires a point for every divide_area target.
        point = cast(Point[list[float]], target["point"])
        lon, lat = point["coordinates"]
        cell = grid.cell_at(lon, lat)
        if cell is None:
            raise ValueError("divided-face label is outside the grid")
        labels.append((target["entity_id"], *cell))
    with task_scratch(directory) as scratch:
        faces_directory = scratch / "faces"
        with ExitStack() as stack:
            if land_sources is not None:
                cut_landmasses(
                    grid,
                    land_sources,
                    None if world else scope.parent_membership,
                    boundaries,
                    scope.rule["features"].get("scope_area", ()),
                    faces_directory,
                    components=scope.physical_component_grid("coast").directory,
                )
                land = stack.enter_context(ComponentGrid(faces_directory, grid))
                faces = Faces(
                    land.row_index, land.runs, label_faces(land, labels), grid
                )
            else:
                cuts = geographic_cuts([dict(f["geometry"]) for f in boundaries], grid)
                row_index, owners = divide_regions(
                    scope.geographic_scope_spans_for_row,
                    grid,
                    cuts,
                    labels,
                    faces_directory,
                    rows=geographic_rows,
                )
                nodes = stack.enter_context(
                    open_mapped_array(faces_directory / "nodes.u32le", "<u4")
                )
                faces = Faces(row_index, nodes, owners, grid)
            component_owner_lookup_by_class = {}
            if scope.rule["unit"] == "component":
                for physical_class, owner_by_component in component_owners(
                    scope, faces
                ).items():
                    sorted_component_ids = sorted(owner_by_component)
                    component_owner_lookup_by_class[physical_class] = (
                        np.asarray(sorted_component_ids, dtype=np.uint32),
                        np.asarray(
                            [
                                owner_by_component[component_id]
                                for component_id in sorted_component_ids
                            ],
                            dtype=np.uint32,
                        ),
                    )

            def claim_rows() -> Iterator[tuple[int, np.ndarray, np.ndarray]]:
                """Read each eligible row and claim the owner chosen by the split.

                Yields:
                    (row, run_ends, owner_ids) covering the whole row.
                    Owner 0 marks cells the rule does not claim.

                Raises:
                    ValueError: An eligible cell has no owner.
                """
                for row_index in scope.assignment_row_range:
                    eligible_cell_runs = scope.eligible_cell_runs_for_row(row_index)
                    if component_owner_lookup_by_class:
                        owner_spans_by_class = []
                        for physical_class, (
                            component_ids,
                            child_ids,
                        ) in component_owner_lookup_by_class.items():
                            component_spans = scope.physical_component_grid(
                                physical_class
                            ).row(row_index)
                            selected_spans = component_spans[
                                selected(component_spans[:, 2], component_ids)
                            ]
                            owner_ids = child_ids[
                                np.searchsorted(component_ids, selected_spans[:, 2])
                            ]
                            owner_spans_by_class.append(
                                np.column_stack((selected_spans[:, :2], owner_ids))
                            )
                        # Put the land and water spans back into column order.
                        owner_spans = np.concatenate(owner_spans_by_class)
                        proposed_owner_runs = complete_row(
                            grid.width,
                            owner_spans[np.argsort(owner_spans[:, 0], kind="stable")],
                        )
                    else:
                        proposed_owner_runs = faces.row(row_index)
                    starts, ends, (eligible_codes, proposed_owner_ids) = overlay(
                        eligible_cell_runs, proposed_owner_runs
                    )
                    if not component_owner_lookup_by_class:
                        missing = (eligible_codes != 0) & (proposed_owner_ids == 0)
                        if missing.any():
                            column = int(starts[np.flatnonzero(missing)[0]])
                            raise ValueError(
                                f"rule {scope.rule['id']}: eligible cell "
                                f"{column},{row_index} has no face label"
                            )
                    owner_ids = np.where(eligible_codes != 0, proposed_owner_ids, 0)
                    if owner_ids.any():
                        yield row_index, ends.astype(np.uint32, copy=False), owner_ids

            return write_run_rows(
                directory / "claims", grid, claim_rows(), trim_empty_rows=True
            )
