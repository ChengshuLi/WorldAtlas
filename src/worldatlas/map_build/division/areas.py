"""Uniform-area and multi-face assignment over the same prepared scope."""

from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import cast

import numpy as np

from worldatlas.geodesy.geojson import Point
from worldatlas.map_build.core.component_grid import ComponentGrid, match_component_runs
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import (
    LayerReport,
    merge_spans,
    write_layer,
    write_run_rows,
)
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

    def rows() -> Iterator[tuple[int, np.ndarray, np.ndarray]]:
        """Reuse the eligibility runs without converting them to spans.

        Yields:
            Row number, exclusive run ends and target IDs with zero in gaps.
        """
        for y in scope.assignment_row_range:
            ends, eligible = scope.eligible_cell_runs_for_row(y)
            if eligible.any():
                yield y, ends, eligible * target

    return write_run_rows(directory, scope.grid, rows(), trim_empty_rows=True)


def write_single_owner_claims(
    grid: Grid,
    eligible_rows: Iterator[tuple[int, np.ndarray]],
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

    def rows() -> Iterator[tuple[int, np.ndarray]]:
        """Replace the mask code without changing the basin's physical spans.

        Yields:
            Row number and spans labelled with the target child.
        """
        for y, spans in eligible_rows:
            claims = spans.copy()
            claims[:, 2] = target
            yield y, claims

    return write_layer(directory, grid, rows())


def owner_spans(runs: np.ndarray, ids: np.ndarray, owners: np.ndarray) -> np.ndarray:
    """Replace selected face or component IDs with their child IDs.

    Args:
        runs: N-by-3 uint32 array of (start column, exclusive end column, ID).
        ids: Sorted IDs with assigned owners.
        owners: Child IDs in the same order as ids.

    Returns:
        A copy of the matching runs in row order, with child IDs in column 3.
        Omitted runs become gaps when complete_row fills the row.
    """
    indices, positions = match_component_runs(runs[:, 2], ids)
    spans = runs[indices]
    spans[:, 2] = owners[positions]
    return spans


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
        return complete_row(
            self.grid.width, owner_spans(nodes, self.roots, self.owners)
        )


def component_owners(
    scope: Scope, faces: Faces
) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Assign each selected component to the child labelling most of its cells.

    Suppose land component 42 is a ten-cell island. The cut gives entity 101
    two separate pieces of three cells each and gives entity 202 four cells.
    Entity 101 has six of the ten cells, so it owns the entire island.

    Args:
        scope: Rule scope giving eligible physical components.
        faces: Labelled regions of the scope. Separate regions can have the
            same child and contribute to that child's total.

    Returns:
        Physical class mapped to sorted component IDs and their matching child
        IDs, both one-dimensional uint32 arrays.

    Raises:
        ValueError: No child labels more than half of a selected component.
    """
    results = {}
    counts = defaultdict(int)
    selected_ids_by_class = scope.selected_component_ids_by_class
    for y in scope.assignment_row_range:
        owner_runs = faces.row(y)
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
            starts, ends, (component_ids, owner_ids) = overlay(component, owner_runs)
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
        result = {
            root: owner_id
            for (which, root, owner_id), n in counts.items()
            if which == physical_class and n * 2 > totals[root]
        }
        for root in map(int, roots):
            if root not in result:
                raise ValueError(
                    f"rule {scope.rule['id']}: component {root} has no majority owner"
                )
        # Scope already supplies sorted IDs for the row lookups.
        owners = np.asarray([result[int(root)] for root in roots], dtype=np.uint32)
        results[physical_class] = roots, owners
    return results


def divide_area(
    scope: Scope,
    boundaries: Sequence[CompiledFeature],
    targets: Sequence[CompiledTarget],
    directory: Path | str,
    *,
    land_sources: LandSources | None = None,
    workers: int = 1,
) -> LayerReport:
    """Cut the geographic scope along lines and assign each labelled region.

    A landmass cut follows polygons within the parent, including across
    inland water. A grid cut uses the rule's geographic scope. Both claim
    only eligible cells after the split.

    Args:
        scope: Prepared area and output filters.
        boundaries: Source features holding boundary lines.
        targets: Child IDs and their label point geometries.
        directory: New directory for the claim layer.
        land_sources: Source tiles for a polygon cut. Without them, cut the grid.
        workers: Available threads for independent polygon tiles.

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
    with task_scratch(directory) as scratch, ExitStack() as stack:
        faces_directory = scratch / "faces"
        if land_sources is not None:
            # For land selected by scope_component or scope_landmass, cut
            # the original polygons to keep narrow land bridges. Any extra
            # scope_area polygons join the same cut.
            cut_landmasses(
                grid,
                land_sources,
                scope.parent_membership,
                boundaries,
                scope.rule["features"].get("scope_area", ()),
                faces_directory,
                components=scope.physical_component_grid("landmass").directory,
                workers=workers,
            )
            land = stack.enter_context(ComponentGrid(faces_directory, grid))
            faces = Faces(land.row_index, land.runs, label_faces(land, labels), grid)
        else:
            # Cut the grid for water, mixed rules and land without either
            # point selector. A scope_area can then connect islands across
            # open water even when only land cells receive assignments.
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
        return write_run_rows(
            directory / "claims", grid, _claim_rows(scope, faces), trim_empty_rows=True
        )


def _claim_rows(
    scope: Scope, faces: Faces
) -> Iterator[tuple[int, np.ndarray, np.ndarray]]:
    """Apply the labelled faces to eligible cells or whole components.

    Args:
        scope: Selected cells and assignment filters.
        faces: Owner labels from either cut method.

    Yields:
        (row, run ends, owner IDs) for each row with claims. Zero marks
        cells the rule does not claim.

    Raises:
        ValueError: An eligible cell has no owner.
    """
    # A cell takes its face's owner directly. A whole component needs one
    # majority owner across all its faces, determined before writing any row.
    owners_by_class = (
        component_owners(scope, faces) if scope.rule["unit"] == "component" else {}
    )
    for row_index in scope.assignment_row_range:
        eligible_cell_runs = scope.eligible_cell_runs_for_row(row_index)
        if owners_by_class:
            owner_spans_by_class = []
            for physical_class, (component_ids, child_ids) in owners_by_class.items():
                components = scope.physical_component_grid(physical_class)
                owner_spans_by_class.append(
                    owner_spans(components.row(row_index), component_ids, child_ids)
                )
            proposed_owner_runs = complete_row(
                scope.grid.width, merge_spans(owner_spans_by_class)
            )
        else:
            proposed_owner_runs = faces.row(row_index)
        starts, ends, (eligible_codes, proposed_owner_ids) = overlay(
            eligible_cell_runs, proposed_owner_runs
        )
        missing_owner = (eligible_codes != 0) & (proposed_owner_ids == 0)
        if missing_owner.any():
            column_index = int(starts[np.flatnonzero(missing_owner)[0]])
            raise ValueError(
                f"rule {scope.rule['id']}: eligible cell "
                f"{column_index},{row_index} has no face label"
            )
        owner_ids = np.where(eligible_codes != 0, proposed_owner_ids, 0)
        if owner_ids.any():
            yield row_index, ends.astype(np.uint32, copy=False), owner_ids
