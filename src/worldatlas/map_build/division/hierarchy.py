"""Apply the same parent division recursively, reusing verified unchanged outputs."""

import hashlib
import shutil
import threading
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import NotRequired, TypedDict

import numpy as np

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import LayerReport, write_layer, write_run_rows
from worldatlas.map_build.core.rle import (
    complete_row,
    nonzero_row_spans,
    open_grid,
    overlay,
)
from worldatlas.map_build.division.contracts import (
    CompiledDivision,
    DivisionChild,
    DivisionReuseInputs,
    ParentDivisionDefinition,
)
from worldatlas.map_build.division.engine import (
    OwnershipReceipt,
    ParentDivision,
    RuleGroupReceipt,
)
from worldatlas.map_build.division.shores import ShoreGeometry
from worldatlas.map_build.execution.control import (
    check_cancelled,
    run_independent_tasks,
)
from worldatlas.map_build.execution.process_work import run_in_process
from worldatlas.map_build.execution.runtime import Checkpoints, RunFilePins
from worldatlas.map_build.execution.timing import CheckpointTiming
from worldatlas.map_build.inputs.selection_types import GeographicEntity
from worldatlas.shared.files import (
    FilePin,
    JSONValue,
    json_bytes,
    read_json,
    write_bytes_atomic,
    write_json,
)


class ParentMembership(TypedDict):
    """Find a parent's saved mask and identify the ancestor grid it came from."""

    directory: str
    ancestor_grid_sha256: list[str]
    outputs: list[FilePin]


class ParentDivisionReceipt(OwnershipReceipt):
    """Record a finished subdivision and whether it came from another build."""

    groups: dict[str, RuleGroupReceipt]
    membership: NotRequired[ParentMembership | None]


class DivisionReport(TypedDict):
    """Locate the assembled ownership grid and the results for each parent."""

    directory: str
    parents: dict[str, ParentDivisionReceipt]


def read_parent_receipts(directory: Path) -> dict[str, ParentDivisionReceipt]:
    """Load one receipt per parent listed in the division report.

    Args:
        directory: Completed division directory.

    Returns:
        Parent IDs as strings mapped to their individual receipts.
    """
    return {
        str(parent_id): read_json(directory / f"parent-{parent_id}" / "result.json")
        for parent_id in read_json(directory / "report.json")["parents"]
    }


def parent_division_reuse_inputs(
    parent: int,
    grid: Grid,
    physical: Path | str,
    membership: Path | str | None,
    *,
    compiled: CompiledDivision,
    files: RunFilePins,
) -> tuple[DivisionReuseInputs, ParentDivisionDefinition]:
    """Collect the inputs that must match to reuse a parent's subdivision.

    Args:
        parent: Entity to divide.
        grid: Grid used by this parent.
        physical: Directory with the physical row-run grid.
        membership: Directory marking the parent's cells, or None for the whole
            grid.
        compiled: This parent's child entities and assembled rules.
        files: Attempt-local file checksum verifier.

    Returns:
        Two dictionaries. The first has the inputs shared by every rule group.
        The second adds the compiled rules for whole-division reuse.
    """
    children = [
        DivisionChild(id=child_id, physical_class=child["physical_class"])
        for child_id, child in sorted(compiled.children_by_id.items())
    ]
    shared_reuse_inputs = DivisionReuseInputs(
        parent_id=parent,
        grid=vars(grid),
        children=children,
        # Reuse depends on the effective tie order. A saved division with the
        # same order is valid even if it originally got that order from map codes.
        land_owner_order=[
            child["id"] for child in children if child["physical_class"] != "water"
        ],
        physical={
            Path(pin["path"]).name: pin["sha256"] for pin in files.row_streams(physical)
        },
        membership=None
        if membership is None
        else {
            Path(pin["path"]).name: pin["sha256"]
            for pin in files.row_streams(membership)
        },
    )
    parent_definition = ParentDivisionDefinition(
        **shared_reuse_inputs,
        rules=compiled.rules,
    )
    return shared_reuse_inputs, parent_definition


def write_parent_membership_mask(
    grid: Grid,
    ownership_directory: Path | str,
    parent_id: int,
    output_directory: Path | str,
    row_range: range,
) -> LayerReport:
    """Write a compact row-run mask with 1 for the parent's cells and 0 elsewhere.

    Read the ancestor's owner IDs and keep only the exact cells assigned to
    ``parent_id``. Write the row index and ``runs.u32le`` for the rows from the
    first occupied row through the last. Omitted rows read as all zeros.

    Args:
        grid: Dimensions of the ownership grid.
        ownership_directory: Folder with the immediate ancestor's subdivision.
        parent_id: Owner ID of the parent about to be divided.
        output_directory: New folder for the mask's row-run files and report.
        row_range: Rows with possible assignments in the ancestor result.

    Returns:
        The saved ``report.json`` as a dictionary, with the mask's directory,
        bounds, and cell count.
    """
    with open_grid(ownership_directory, grid) as owners:

        def parent_membership_rows() -> Iterator[tuple[int, np.ndarray, np.ndarray]]:
            """Mark the parent's cells on each occupied row.

            Yields:
                (row_index, run_ends, mask_values) covering the whole row.
                Value 1 marks cells owned by the parent.
            """
            for row_index in row_range:
                check_cancelled()
                run_ends, owner_ids = owners.row(row_index)
                parent_cells = owner_ids == parent_id
                if parent_cells.any():
                    yield row_index, run_ends, parent_cells.astype(np.uint32)

        return write_run_rows(
            output_directory, grid, parent_membership_rows(), trim_empty_rows=True
        )


def assigned_rows(report: Path, entity_id: int | None = None) -> range:
    """Read the half-open range of rows with owners from a layer report.

    Args:
        report: Pinned report written alongside a layer's row-run files.
        entity_id: Owner to look for. Omit to use the bounds of the whole layer.

    Returns:
        Global row indices that may contain assignments. An empty layer gives
        an empty range.
    """
    layer = read_json(report)
    if entity_id is not None:
        bounds = layer["row_bounds_by_code"].get(str(entity_id))
        return range(*bounds) if bounds is not None else range(0)
    bounds = layer["assigned_bounds"]
    return range(0) if bounds is None else range(bounds[2], bounds[3])


def assemble_ownership(
    grid: Grid,
    world: Path,
    local_results: dict[int, Path],
    compiled: dict[int, CompiledDivision],
    directory: Path,
) -> LayerReport:
    """Write one ownership grid with the deepest assigned owner of each cell.

    Start from World's result, which gives every cell a continent or ocean.
    Each local result has already been checked to cover exactly its parent's
    cells. Work on 256 rows at a time and read only local results that overlap
    the current block.
    Line up the runs (stretches of cells with the same owner) once per row.

    For example, in a six-cell row, World may assign cells 0–3 to Asia and
    4–5 to Europe. Asia's result assigns 0–1 to East Asia and 2–3 to West
    Asia. If East Asia's result assigns 0 to Japan and 1 to Korea, the
    assembled row is Japan, Korea, West Asia, West Asia, Europe, Europe.

    Args:
        grid: Dimensions shared by all layer files.
        world: World division output, covering every grid cell.
        local_results: Verified local grid directories keyed by parent ID,
            in ancestor-first order.
        compiled: Divisions keyed by parent ID, including World (ID 0).
        directory: New directory for ``rows.u32le``, ``runs.u32le``, and
            ``report.json``.

    Returns:
        Layer report dictionary with the output directory, total run count,
        bounds of assigned cells, and cell counts by owner ID.
    """
    # Continents and oceans are one level below World. The parent has a
    # depth by the time we reach its division because its ancestor came first.
    depths = {child: 1 for child in compiled[0].children_by_id}
    for parent in local_results:
        for child in compiled[parent].children_by_id:
            depths[child] = depths[parent] + 1

    # The report gives the first occupied row and the row after the last one.
    # Sort by first row so each result enters the list of active grids once.
    results = sorted(
        (bounds.start, bounds.stop, parent)
        for parent, path in local_results.items()
        if (bounds := assigned_rows(path / "report.json"))
    )

    def combined_rows() -> Iterator[tuple[int, np.ndarray, np.ndarray]]:
        """Read local results in row blocks and pick the deepest owners.

        Yields:
            One (row index, exclusive end columns, owner IDs) tuple per row.
            The last two items are matching one-dimensional uint32 arrays.
        """
        with open_grid(world, grid) as root:
            active: list[tuple[int, int, int]] = []
            next_result = 0
            for first in range(0, grid.height, 256):
                check_cancelled()
                stop = min(first + 256, grid.height)
                # Drop grids that ended before this block. Add grids that
                # start inside it. Grids spanning blocks stay on the list.
                active = [result for result in active if result[1] > first]
                while next_result < len(results) and results[next_result][0] < stop:
                    active.append(results[next_result])
                    next_result += 1

                # Read one parent at a time so wide layers and many siblings
                # do not require keeping all their files open at once.
                claims_by_row: dict[int, dict[int, list[tuple[int, int, int]]]] = {}
                for start_row, end_row, parent in active:
                    check_cancelled()
                    with open_grid(local_results[parent], grid) as children:
                        # Read only the rows shared by this grid and block.
                        for y in range(max(first, start_row), min(stop, end_row)):
                            ends, owners = children.row(y)
                            # Save (first column, end column, owner ID) for
                            # each stretch with an owner. Skip zero gaps.
                            claims = nonzero_row_spans(ends, owners)
                            if claims:
                                claims_by_depth = claims_by_row.setdefault(y, {})
                                claims_by_depth.setdefault(depths[parent], []).extend(
                                    claims
                                )

                for y in range(first, stop):
                    ends, owners = root.row(y)
                    if claims_by_depth := claims_by_row.get(y):
                        # Combine siblings at the same depth into one row.
                        # Columns they leave untouched get code zero.
                        local_rows = [
                            complete_row(grid.width, sorted(claims), minimum_code=1)
                            for _, claims in sorted(
                                claims_by_depth.items(), reverse=True
                            )
                        ]
                        _, ends, (owners, *shallower_owners) = overlay(
                            *local_rows, (ends, owners)
                        )
                        # Start with the deepest row. Look toward World only
                        # where the aligned stretches still have code zero.
                        for fallback in shallower_owners:
                            np.copyto(owners, fallback, where=owners == 0)
                    yield y, ends.astype(np.uint32, copy=False), owners

    return write_run_rows(directory, grid, combined_rows())


class HierarchyDivision:
    """Divide each configured parent after its own owner is known."""

    def __init__(
        self,
        entities: Sequence[GeographicEntity],
        grid: Grid,
        physical: Path | str,
        directory: Path | str,
        *,
        division_workers: int,
        compiled_divisions: dict[int, CompiledDivision],
        checkpoints: Checkpoints,
        timing: CheckpointTiming,
        reuse: Path | str | None = None,
        empty_ownership: Path | None = None,
    ) -> None:
        """Prepare the hierarchy, work directory, and optional reuse settings.

        Args:
            entities: Frozen geographic entities and their parents.
            grid: The build's physical grid dimensions.
            physical: Directory containing physical row-run files.
            directory: Output directory for division results.
            division_workers: Number of workers shared by the active parent divisions.
            compiled_divisions: Child entities and assembled rules keyed by parent ID.
            checkpoints: Checkpoint store for this run.
            timing: Run timer shared by all stages.
            reuse: Directory containing earlier division results.
            empty_ownership: Starting grid already prepared by the build process.
        """
        self.entities, self.grid, self.physical = entities, grid, Path(physical)
        self.division_directory = Path(directory)
        self.division_directory.mkdir(exist_ok=True)
        self.division_workers = division_workers
        self.checkpoints = checkpoints
        self.timing = timing
        self.files = checkpoints.files
        self.compiled_divisions = compiled_divisions
        self.previous_run_parent_receipts: dict[str, ParentDivisionReceipt] = (
            {} if reuse is None else read_parent_receipts(Path(reuse))
        )
        self._physical_shore_geometry = None
        self._physical_shore_lock = threading.Lock()
        self._empty_ownership_directory = empty_ownership

    def get_physical_shore_geometry(self) -> ShoreGeometry:
        """Find the whole map's land cells that share an edge with water.

        The first rule to ask builds the shore geometry. The lock lets other
        rule workers wait for that one calculation and share the result across
        all parents in the build.

        Returns:
            Shared shore geometry without owner labels.
        """
        with self._physical_shore_lock:
            if self._physical_shore_geometry is None:
                with open_grid(self.physical, self.grid) as physical:
                    self._physical_shore_geometry = ShoreGeometry(physical)
            return self._physical_shore_geometry

    @property
    def empty_ownership_directory(self) -> Path:
        """Prepare the grid of unassigned cells shared by all parents.

        Returns:
            Directory containing the compact, empty starting ownership grid.
        """
        if self._empty_ownership_directory is None:
            directory = self.division_directory / "empty"
            self.run_checkpointed_task(
                "empty-ownership",
                partial(write_layer, directory, self.grid, ()),
                [],
                [directory],
            )
            self._empty_ownership_directory = directory
        return self._empty_ownership_directory

    def get_or_build_parent_mask(
        self,
        parent_id: int,
        parent_directory: Path,
        ancestor: ParentDivisionReceipt,
        saved: ParentMembership | None,
    ) -> ParentMembership:
        """Get the mask for the cells the ancestor assigned to this parent.

        Args:
            parent_id: Entity whose cells to select.
            parent_directory: Current build's directory for this parent.
            ancestor: Completed subdivision that assigned the parent's cells.
            saved: Earlier membership mask and ancestor grid checksums, if available.

        Returns:
            Directory and file pins for the new or verified reused mask.
        """
        ancestor_directory = Path(ancestor["directory"])
        ancestor_grid_sha256 = [
            pin["sha256"] for pin in self.files.row_streams(ancestor_directory)
        ]
        if saved is not None and saved["ancestor_grid_sha256"] == ancestor_grid_sha256:
            self.files.verify(saved["outputs"])
            return saved

        directory = parent_directory / "membership"
        self.run_checkpointed_task(
            f"membership-{parent_id}",
            partial(
                write_parent_membership_mask,
                self.grid,
                ancestor_directory,
                parent_id,
                directory,
                assigned_rows(ancestor_directory / "report.json", parent_id),
            ),
            ancestor["outputs"],
            [directory],
        )
        return ParentMembership(
            directory=str(directory),
            ancestor_grid_sha256=ancestor_grid_sha256,
            outputs=self.files.row_streams(directory),
        )

    def run_checkpointed_task[Result: JSONValue](
        self,
        name: str,
        operation: Callable[[], Result],
        inputs: list[FilePin],
        outputs: list[Path],
    ) -> Result:
        """Run a hierarchy stage and return its calculated or saved result.

        Args:
            name: Checkpoint ID for this stage.
            operation: Function with all its inputs supplied.
            inputs: Pinned input files.
            outputs: Files or directories produced by the stage.

        Returns:
            Calculated or verified saved stage result.
        """
        return self.checkpoints.run_function(
            name,
            "division",
            operation,
            timing=self.timing,
            inputs=inputs,
            outputs=outputs,
        )

    def divide_or_reuse_parent(
        self,
        parent_id: int,
        compiled_division: CompiledDivision,
        ancestor_receipt: ParentDivisionReceipt | None,
    ) -> ParentDivisionReceipt:
        """Prepare one parent's membership and save its finished division receipt.

        Args:
            parent_id: Entity whose cells will be assigned to its children.
            compiled_division: The parent's children and compiled rules.
            ancestor_receipt: Result that assigned cells to this parent. World
                uses the whole grid and has no ancestor receipt.

        Returns:
            Paths, checksums, and reuse details for this parent's completed grid.
        """
        parent_division_directory = self.division_directory / f"parent-{parent_id}"
        parent_division_directory.mkdir(exist_ok=True)
        temporary_directory = parent_division_directory / "temporary"
        parent_receipt_path = parent_division_directory / "result.json"
        current_receipt: ParentDivisionReceipt | None = (
            read_json(parent_receipt_path) if parent_receipt_path.exists() else None
        )
        previous_parent_receipt = self.previous_run_parent_receipts.get(str(parent_id))
        membership = None
        if ancestor_receipt is not None:
            saved_receipt = current_receipt or previous_parent_receipt
            membership = self.get_or_build_parent_mask(
                parent_id,
                parent_division_directory,
                ancestor_receipt,
                None if saved_receipt is None else saved_receipt.get("membership"),
            )
        membership_directory = (
            None if membership is None else Path(membership["directory"])
        )
        shared_reuse_inputs, parent_definition = parent_division_reuse_inputs(
            parent_id,
            self.grid,
            self.physical,
            membership_directory,
            compiled=compiled_division,
            files=self.files,
        )
        definition_bytes = json_bytes(parent_definition)
        definition_sha256 = hashlib.sha256(definition_bytes).hexdigest()
        definition_path = parent_division_directory / "definition.json"
        if definition_path.exists():
            if self.files.pin(definition_path)["sha256"] != definition_sha256:
                raise ValueError("parent definition changed on resume")
        else:
            write_bytes_atomic(definition_path, definition_bytes)
        # Keep the original reuse status when resuming this build.
        if current_receipt is not None:
            self.files.verify(current_receipt["outputs"])
            with suppress(FileNotFoundError):
                shutil.rmtree(temporary_directory)
            return current_receipt

        # Reuse the whole parent division when its shared inputs and every rule
        # match. The saved grid already assigns this parent's cells to its children.
        if (
            previous_parent_receipt is not None
            and previous_parent_receipt["definition_sha256"] == definition_sha256
        ):
            self.files.verify(previous_parent_receipt["outputs"])
            parent_receipt = previous_parent_receipt.copy()
            parent_receipt["reused"] = True
        else:
            # Reuse any groups whose inputs still match. In a changed
            # group, reuse unchanged rule claims and merge them again.
            saved_rule_group_receipts = (
                {}
                if previous_parent_receipt is None
                else previous_parent_receipt["groups"]
            )
            definition_pin: FilePin = {
                "path": str(definition_path.resolve()),
                "sha256": definition_sha256,
            }
            parent_division = ParentDivision(
                self.entities,
                parent_id,
                self.grid,
                self.physical,
                parent_division_directory / "calculation",
                division_workers=self.division_workers,
                compiled=compiled_division,
                shared_reuse_inputs=shared_reuse_inputs,
                saved_rule_group_receipts=saved_rule_group_receipts,
                get_physical_shore_geometry=self.get_physical_shore_geometry,
                empty_ownership_directory=self.empty_ownership_directory,
                temporary_directory=temporary_directory,
                membership_directory=membership_directory,
                checkpoints=self.checkpoints,
                timing=self.timing,
                input_pins=[definition_pin],
            )
            try:
                parent_division.run_land_phase()
                # The last group supplies the finished grid of direct child IDs.
                # Its directory can point to a group reused from an earlier run.
                ownership_directory = parent_division.run_water_phase()
            finally:
                parent_division.close()
            # Pin the row index, run data, and layer report for reuse.
            ownership_file_pins = [
                *self.files.row_streams(ownership_directory),
                self.files.pin(ownership_directory / "report.json"),
            ]
            parent_receipt = ParentDivisionReceipt(
                directory=str(ownership_directory),
                definition_sha256=definition_sha256,
                reused=False,
                # Each group records its merged grid and its claims by rule ID.
                groups=parent_division.rule_group_receipts,
                outputs=ownership_file_pins,
            )
        parent_receipt["membership"] = membership
        write_json(parent_receipt_path, parent_receipt)
        with suppress(FileNotFoundError):
            shutil.rmtree(temporary_directory)
        return parent_receipt

    def assemble_parent_results(
        self, parent_receipts: dict[str, ParentDivisionReceipt]
    ) -> DivisionReport:
        """Combine the finished parent results and report the ownership grid.

        Args:
            parent_receipts: Completed division receipts keyed by parent ID.

        Returns:
            The finished ownership directory and each parent's receipt.

        Raises:
            ValueError: No geographic division was selected.
        """
        if not parent_receipts:
            raise ValueError("no geographic division selected")

        world_ownership_directory = Path(parent_receipts["0"]["directory"])
        assembled_ownership_directory = world_ownership_directory
        if len(parent_receipts) > 1:
            local_ownership_directories = {
                int(parent_id): Path(receipt["directory"])
                for parent_id, receipt in parent_receipts.items()
                if parent_id != "0"
            }
            assembled_ownership_directory = self.division_directory / "ownership"
            self.run_checkpointed_task(
                "combine-ownership",
                partial(
                    assemble_ownership,
                    self.grid,
                    world_ownership_directory,
                    local_ownership_directories,
                    self.compiled_divisions,
                    assembled_ownership_directory,
                ),
                [
                    pin
                    for receipt in parent_receipts.values()
                    for pin in receipt["outputs"]
                ],
                [assembled_ownership_directory],
            )
        return DivisionReport(
            directory=str(assembled_ownership_directory),
            parents=parent_receipts,
        )

    def run(self) -> DivisionReport:
        """Divide successive hierarchy levels and assemble one ownership grid.

        Returns:
            Division report with the final layer directory and each parent's
            output and reuse details.
        """
        parent_receipts: dict[str, ParentDivisionReceipt] = {}
        entities_by_id = {entity["id"]: entity for entity in self.entities}
        depth_by_parent: dict[int, int] = {}
        parents_by_depth: defaultdict[int, list[tuple[int, int | None]]] = defaultdict(
            list
        )
        # Compiled divisions arrive in depth and entity ID order.
        for parent_id in self.compiled_divisions:
            ancestor_id = entities_by_id[parent_id]["parent_id"]
            depth = 0 if ancestor_id is None else depth_by_parent[ancestor_id] + 1
            depth_by_parent[parent_id] = depth
            parents_by_depth[depth].append((parent_id, ancestor_id))

        for parents in parents_by_depth.values():
            # Every ancestor at this level already has a stable receipt.
            inputs = [
                (
                    parent_id,
                    self.compiled_divisions[parent_id],
                    None if ancestor_id is None else parent_receipts[str(ancestor_id)],
                )
                for parent_id, ancestor_id in parents
            ]
            if self.division_workers == 1 or len(inputs) == 1:
                results = [self.divide_or_reuse_parent(*request) for request in inputs]
            else:
                # Prepare the one checkpoint shared by otherwise independent parents.
                empty = self.empty_ownership_directory
                tasks = [
                    partial(
                        run_in_process,
                        ParentDivisionTask(
                            entities=self.entities,
                            grid=self.grid,
                            physical=self.physical,
                            division_directory=self.division_directory,
                            checkpoint_root=self.checkpoints.root,
                            attempt=self.checkpoints.build_attempt_id,
                            empty_ownership=empty,
                            parent_id=parent_id,
                            division=division,
                            ancestor=ancestor,
                            previous=self.previous_run_parent_receipts.get(
                                str(parent_id)
                            ),
                        ).run,
                        self.timing,
                    )
                    for parent_id, division, ancestor in inputs
                ]
                results = run_independent_tasks(tasks, self.division_workers)
            parent_receipts.update(
                (str(parent_id), receipt)
                for (parent_id, _), receipt in zip(parents, results, strict=True)
            )

        division_report = self.assemble_parent_results(parent_receipts)
        division_report_path = self.division_directory / "report.json"
        if not division_report_path.exists():
            write_json(
                division_report_path,
                {
                    "directory": division_report["directory"],
                    "parents": list(parent_receipts),
                },
            )
        return division_report


@dataclass(frozen=True, slots=True)
class ParentDivisionTask:
    """Pass one parent's saved inputs and output paths to its interpreter."""

    entities: Sequence[GeographicEntity]
    grid: Grid
    physical: Path
    division_directory: Path
    checkpoint_root: Path
    attempt: str
    empty_ownership: Path
    parent_id: int
    division: CompiledDivision
    ancestor: ParentDivisionReceipt | None
    previous: ParentDivisionReceipt | None

    def run(self, timing: CheckpointTiming) -> ParentDivisionReceipt:
        """Produce a parent receipt using the build's checkpoint and journal paths.

        Args:
            timing: Recorder supplied by the process that manages this build.

        Returns:
            The verified ownership receipt for this parent.
        """
        hierarchy = HierarchyDivision(
            self.entities,
            self.grid,
            self.physical,
            self.division_directory,
            division_workers=1,
            compiled_divisions={self.parent_id: self.division},
            checkpoints=Checkpoints(self.checkpoint_root, self.attempt),
            timing=timing,
            empty_ownership=self.empty_ownership,
        )
        if self.previous is not None:
            hierarchy.previous_run_parent_receipts[str(self.parent_id)] = self.previous
        return hierarchy.divide_or_reuse_parent(
            self.parent_id, self.division, self.ancestor
        )
