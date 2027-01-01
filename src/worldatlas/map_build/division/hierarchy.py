"""Divide parents by hierarchy level and reuse verified outputs."""

import hashlib
import shutil
import threading
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from functools import cache, cached_property, partial
from pathlib import Path
from typing import NotRequired

import numpy as np
from typing_extensions import TypedDict

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import (
    LayerReport,
    merge_spans,
    write_layer,
    write_run_rows,
)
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
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.execution.processes import run_processes
from worldatlas.map_build.execution.runtime import Checkpoints, RunFilePins, RunLock
from worldatlas.map_build.execution.timing import TaskTiming, Timing
from worldatlas.map_build.inputs.selection_types import GeographicSelection
from worldatlas.shared.files import (
    FilePin,
    JSONValue,
    compact_json_bytes,
    json_bytes,
    link_verified_file,
    read_json,
    sha256_file,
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


def parent_directories(directory: Path) -> dict[str, Path]:
    """Locate the parents listed in the completed division report.

    Args:
        directory: Completed division directory.

    Returns:
        Parent IDs as strings mapped to their division directories.
    """
    return {
        str(parent_id): directory / f"parent-{parent_id}"
        for parent_id in read_json(directory / "report.json")["parents"]
    }


def parent_division_reuse_inputs(
    parent: int,
    grid: Grid,
    physical_inputs: dict[str, str],
    membership: Path | str | None,
    *,
    compiled: CompiledDivision,
    files: RunFilePins,
) -> tuple[DivisionReuseInputs, ParentDivisionDefinition]:
    """Collect the inputs that must match to reuse a parent's subdivision.

    Args:
        parent: Entity to divide.
        grid: Grid used by this parent.
        physical_inputs: Physical checksums shared by all parents.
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
        physical=physical_inputs,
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
    base: Path,
    local_results: dict[int, Path],
    depths: dict[int, int],
    directory: Path,
) -> LayerReport:
    """Write one ownership grid with the deepest assigned owner of each cell.

    Start from the shallowest selected result. It may cover only one parent.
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
        base: First selected grid in hierarchy order, often World.
        local_results: Verified local grid directories keyed by parent ID.
        depths: Scheduling depth of each parent, with World at zero.
        directory: New directory for ``rows.u32le``, ``runs.u32le``, and
            ``report.json``.

    Returns:
        Layer report dictionary with the output directory, total run count,
        bounds of assigned cells, and cell counts by owner ID.
    """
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
        with open_grid(base, grid) as root:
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
                claims_by_row: dict[int, dict[int, list[np.ndarray]]] = {}
                for start_row, end_row, parent in active:
                    check_cancelled()
                    with open_grid(local_results[parent], grid) as children:
                        # Read only the rows shared by this grid and block.
                        for y in range(max(first, start_row), min(stop, end_row)):
                            ends, owners = children.row(y)
                            # Save (first column, end column, owner ID) for
                            # each stretch with an owner. Skip zero gaps.
                            claims = nonzero_row_spans(ends, owners)
                            if len(claims):
                                claims_by_depth = claims_by_row.setdefault(y, {})
                                claims_by_depth.setdefault(depths[parent], []).append(
                                    claims
                                )

                for y in range(first, stop):
                    ends, owners = root.row(y)
                    if claims_by_depth := claims_by_row.get(y):
                        # Combine siblings at the same depth into one row.
                        # Columns they leave untouched get code zero.
                        local_rows = [
                            complete_row(
                                grid.width, merge_spans(claims), minimum_code=1
                            )
                            for _, claims in sorted(
                                claims_by_depth.items(), reverse=True
                            )
                        ]
                        _, ends, (owners, *shallower_owners) = overlay(
                            *local_rows, (ends, owners)
                        )
                        # Start with the deepest row. Look toward the base only
                        # where the aligned stretches still have code zero.
                        for fallback in shallower_owners:
                            np.copyto(owners, fallback, where=owners == 0)
                    if owners.any():
                        yield y, ends.astype(np.uint32, copy=False), owners

    return write_run_rows(directory, grid, combined_rows(), trim_empty_rows=True)


@dataclass(frozen=True, slots=True)
class ParentJob:
    """Inputs and destination for one geographic division."""

    parent_id: int
    compiled: CompiledDivision
    grid: Grid
    physical: Path
    physical_inputs: dict[str, str]
    directory: Path
    ancestor_receipt: ParentDivisionReceipt | None
    previous_directory: Path | None


def read_physical_shores(physical: Path, grid: Grid) -> ShoreGeometry:
    """Read the physical shore cells before assigning ownership.

    Args:
        physical: Directory holding the physical land and water grid.
        grid: Dimensions and position of that grid.

    Returns:
        Shore geometry shared by the rules that need it.
    """
    with open_grid(physical, grid) as rows:
        return ShoreGeometry(rows)


def get_or_build_parent_mask(
    job: ParentJob,
    ancestor_receipt: ParentDivisionReceipt,
    saved: ParentMembership | None,
    checkpoints: Checkpoints,
    timing: TaskTiming,
) -> ParentMembership:
    """Get the mask for the cells the ancestor assigned to this parent.

    Args:
        job: Parent and output directory to use.
        ancestor_receipt: Completed subdivision that assigned the parent's cells.
        saved: Earlier membership mask and ancestor grid checksums, if available.
        checkpoints: Store for the verified mask.
        timing: Recorder for checkpoint events.

    Returns:
        Directory and file pins for the new or verified reused mask.
    """
    ancestor_directory = Path(ancestor_receipt["directory"])
    ancestor_grid_sha256 = [
        pin["sha256"] for pin in checkpoints.files.row_streams(ancestor_directory)
    ]
    if saved is not None and saved["ancestor_grid_sha256"] == ancestor_grid_sha256:
        checkpoints.files.verify(saved["outputs"])
        return saved

    directory = job.directory / "membership"
    checkpoints.run_function(
        f"membership-{job.parent_id}",
        "division",
        partial(
            write_parent_membership_mask,
            job.grid,
            ancestor_directory,
            job.parent_id,
            directory,
            assigned_rows(ancestor_directory / "report.json", job.parent_id),
        ),
        timing=timing,
        inputs=ancestor_receipt["outputs"],
        outputs=[directory],
    )
    return ParentMembership(
        directory=str(directory),
        ancestor_grid_sha256=ancestor_grid_sha256,
        outputs=checkpoints.files.row_streams(directory),
    )


def divide_parent(
    job: ParentJob,
    *,
    checkpoints: Checkpoints,
    timing: TaskTiming,
    rule_workers: int,
    tile_workers: int,
    empty_ownership: Callable[[], Path],
    physical_shores: Callable[[], ShoreGeometry],
) -> ParentDivisionReceipt:
    """Prepare one parent's membership and save its finished division receipt.

    Args:
        job: Inputs and output paths for one parent.
        checkpoints: Checkpoint store for this build attempt.
        timing: Recorder for checkpoint events.
        rule_workers: Maximum concurrent rules inside this parent.
        tile_workers: Maximum threads for tiles within one rule.
        empty_ownership: Supplies the empty starting ownership grid.
        physical_shores: Supplies the physical shore geometry on first use.

    Returns:
        Paths, checksums, and reuse details for this parent's completed grid.
    """
    files = checkpoints.files
    job.directory.mkdir(exist_ok=True)
    temporary_directory = job.directory / "temporary"
    parent_receipt_path = job.directory / "result.json"
    current_receipt: ParentDivisionReceipt | None = (
        read_json(parent_receipt_path) if parent_receipt_path.exists() else None
    )
    previous = job.previous_directory
    previous_run_receipt: ParentDivisionReceipt | None = (
        read_json(previous / "result.json") if previous is not None else None
    )
    membership = None
    if job.ancestor_receipt is not None:
        saved_receipt = current_receipt or previous_run_receipt
        membership = get_or_build_parent_mask(
            job,
            job.ancestor_receipt,
            None if saved_receipt is None else saved_receipt.get("membership"),
            checkpoints,
            timing,
        )
    membership_directory = None if membership is None else Path(membership["directory"])
    shared_reuse_inputs, parent_definition = parent_division_reuse_inputs(
        job.parent_id,
        job.grid,
        job.physical_inputs,
        membership_directory,
        compiled=job.compiled,
        files=files,
    )
    definition_bytes = compact_json_bytes(parent_definition)
    definition_sha256 = hashlib.sha256(definition_bytes).hexdigest()
    definition_path = job.directory / "definition.json"
    # The published baseline uses indented JSON. Keep its verified file and
    # receipt together when only the encoding differs.
    reuse_parent = False
    if previous_run_receipt is not None:
        saved_hash = previous_run_receipt["definition_sha256"]
        reuse_parent = (
            saved_hash == definition_sha256
            or saved_hash == hashlib.sha256(json_bytes(parent_definition)).hexdigest()
        )
        if reuse_parent:
            definition_sha256 = saved_hash
    if definition_path.exists():
        if sha256_file(definition_path) != definition_sha256:
            raise ValueError("parent definition changed on resume")
    elif reuse_parent:
        # The definition is immutable. Each run keeps its own directory entry.
        assert previous is not None
        link_verified_file(
            previous / "definition.json", definition_path, definition_sha256
        )
    else:
        write_bytes_atomic(definition_path, definition_bytes)
    # Keep the original reuse status when resuming this build.
    if current_receipt is not None:
        files.verify(current_receipt["outputs"])
        with suppress(FileNotFoundError):
            shutil.rmtree(temporary_directory)
        return current_receipt

    # Reuse the whole parent division when its shared inputs and every rule
    # match. The saved grid already assigns this parent's cells to its children.
    if reuse_parent:
        assert previous_run_receipt is not None
        files.verify(previous_run_receipt["outputs"])
        parent_receipt = previous_run_receipt.copy()
        parent_receipt["reused"] = True
    else:
        # Reuse any groups whose inputs still match. In a changed
        # group, reuse unchanged rule claims and merge them again.
        saved_rule_group_receipts = (
            {} if previous_run_receipt is None else previous_run_receipt["groups"]
        )
        definition_pin: FilePin = {
            "path": str(definition_path.resolve()),
            "sha256": definition_sha256,
        }
        parent_division = ParentDivision(
            job.parent_id,
            job.grid,
            job.physical,
            job.directory / "calculation",
            rule_workers=rule_workers,
            tile_workers=tile_workers,
            compiled=job.compiled,
            shared_reuse_inputs=shared_reuse_inputs,
            saved_rule_group_receipts=saved_rule_group_receipts,
            get_physical_shore_geometry=physical_shores,
            empty_ownership_directory=empty_ownership(),
            temporary_directory=temporary_directory,
            membership_directory=membership_directory,
            checkpoints=checkpoints,
            timing=timing,
            input_pins=[definition_pin],
        )
        try:
            parent_division.run_land_phase()
            # The last group supplies the finished grid of direct child IDs.
            # Its directory can point to a group reused from an earlier run.
            ownership_directory = parent_division.run_water_phase()
        finally:
            parent_division.close()
        parent_receipt = ParentDivisionReceipt(
            directory=str(ownership_directory),
            definition_sha256=definition_sha256,
            reused=False,
            # Each group records its merged grid and its claims by rule ID.
            groups=parent_division.rule_group_receipts,
            outputs=files.layer(ownership_directory),
        )
    parent_receipt["membership"] = membership
    write_json(parent_receipt_path, parent_receipt)
    with suppress(FileNotFoundError):
        shutil.rmtree(temporary_directory)
    return parent_receipt


def _tile_workers(workers: int, parents: int, index: int) -> int:
    """Split a level's worker budget evenly, giving earlier parents the remainder.

    Args:
        workers: Worker limit for the level.
        parents: Number of parent jobs at this level.
        index: Zero-based position in the job list.

    Returns:
        Concurrent tile workers for this parent, including the calling thread
        when it works alone.
    """
    # When parents outnumber CPUs, the process queue limits active parents.
    share, extra = divmod(workers, parents)
    return max(1, share + (index < extra))


def divide_parent_in_process(
    job: ParentJob,
    checkpoint_root: Path,
    attempt_id: str,
    empty_ownership: Path,
    tile_workers: int,
    timing: TaskTiming,
) -> ParentDivisionReceipt:
    """Reopen the build inputs and divide one parent in a worker.

    Args:
        job: Inputs and destination for one parent.
        checkpoint_root: Active build's checkpoint directory.
        attempt_id: Active build attempt used by all checkpoints.
        empty_ownership: Shared starting grid prepared by the coordinator.
        tile_workers: This parent's share of the level's CPU budget.
        timing: Connection to the build's journal.

    Returns:
        Verified receipt for the completed parent division.
    """
    return divide_parent(
        job,
        checkpoints=Checkpoints(checkpoint_root, attempt_id),
        timing=timing,
        rule_workers=1,
        tile_workers=tile_workers,
        empty_ownership=lambda: empty_ownership,
        physical_shores=cache(partial(read_physical_shores, job.physical, job.grid)),
    )


class HierarchyDivision:
    """Divide each configured parent after its own owner is known."""

    def __init__(
        self,
        geography: GeographicSelection,
        grid: Grid,
        physical: Path | str,
        directory: Path | str,
        *,
        physical_inputs: dict[str, str],
        division_workers: int,
        compiled_divisions: dict[int, CompiledDivision],
        checkpoints: Checkpoints,
        timing: Timing,
        run_lock: RunLock,
        reuse: Path | str | None = None,
    ) -> None:
        """Prepare the hierarchy, work directory, and optional reuse settings.

        Args:
            geography: Frozen geographic rules, entities and features.
            grid: The build's physical grid dimensions.
            physical: Directory containing physical row-run files.
            directory: Output directory for division results.
            physical_inputs: Physical checksums shared by all parents.
            division_workers: Limit on concurrent parents, rules or tiles.
            compiled_divisions: Child entities and assembled rules keyed by parent ID.
            checkpoints: Checkpoint store for this run.
            timing: Run timer shared by all stages.
            run_lock: Held run lock that parent division workers retain.
            reuse: Directory containing earlier division results.
        """
        self.geography, self.grid, self.physical = geography, grid, Path(physical)
        self.physical_inputs = physical_inputs
        self.division_directory = Path(directory)
        self.division_directory.mkdir(exist_ok=True)
        self.division_workers = division_workers
        self.checkpoints = checkpoints
        self.timing = timing
        self.run_lock = run_lock
        self.compiled_divisions = compiled_divisions
        self.previous_parents = {} if reuse is None else parent_directories(Path(reuse))
        self._physical_shore_geometry = None
        self._physical_shore_lock = threading.Lock()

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
                self._physical_shore_geometry = read_physical_shores(
                    self.physical, self.grid
                )
            return self._physical_shore_geometry

    @cached_property
    def empty_ownership_directory(self) -> Path:
        """Prepare the grid of unassigned cells shared by all parents.

        Returns:
            Directory containing the compact, empty starting ownership grid.
        """
        directory = self.division_directory / "empty"
        self.run_checkpointed_task(
            "empty-ownership",
            partial(write_layer, directory, self.grid, ()),
            [],
            [directory],
        )
        return directory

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

    def assemble_parent_results(
        self,
        parent_receipts: dict[str, ParentDivisionReceipt],
        depths: dict[int, int],
        output_parents: set[int] | None,
    ) -> DivisionReport:
        """Combine the finished parent results and report the ownership grid.

        Args:
            parent_receipts: Completed division receipts keyed by parent ID.
            depths: Scheduling depth of each parent, with World at zero.
            output_parents: Parents to include, or None for the full hierarchy.

        Returns:
            The finished ownership directory and each parent's receipt.

        Raises:
            ValueError: No geographic division was selected.
        """
        # A single parent already has the grid needed for packaging.
        selected = {
            parent: Path(parent_receipts[str(parent)]["directory"])
            for parent in depths
            if output_parents is None or parent in output_parents
        }
        if not selected:
            raise ValueError("no geographic division selected")
        base = selected.pop(min(selected, key=depths.__getitem__))
        assembled_ownership_directory = base
        if selected:
            assembled_ownership_directory = self.division_directory / "ownership"
            self.run_checkpointed_task(
                "combine-ownership",
                partial(
                    assemble_ownership,
                    self.grid,
                    base,
                    selected,
                    depths,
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

    def run(self, output_parents: set[int] | None = None) -> DivisionReport:
        """Complete each hierarchy level before running its descendants.

        Args:
            output_parents: Parents to package, or None for the full hierarchy.

        Returns:
            Division report with the final layer directory and each parent's
            output and reuse details.
        """
        parent_receipts: dict[str, ParentDivisionReceipt] = {}
        entities_by_id = {entity["id"]: entity for entity in self.geography["entities"]}
        depths: dict[int, int] = {}
        parents_by_depth: defaultdict[int, list[int]] = defaultdict(list)
        # The compiler puts World first, then orders each deeper level by entity ID.
        # Grouping by depth preserves that order.
        for parent_id in self.compiled_divisions:
            ancestor_id = entities_by_id[parent_id]["parent_id"]
            depth = 0 if ancestor_id is None else depths[ancestor_id] + 1
            depths[parent_id] = depth
            parents_by_depth[depth].append(parent_id)

        for parents in parents_by_depth.values():
            # For each non-root parent, the previous level defines its cells.
            jobs = []
            for parent_id in parents:
                ancestor_id = entities_by_id[parent_id]["parent_id"]
                jobs.append(
                    ParentJob(
                        parent_id=parent_id,
                        compiled=self.compiled_divisions[parent_id],
                        grid=self.grid,
                        physical=self.physical,
                        physical_inputs=self.physical_inputs,
                        directory=self.division_directory / f"parent-{parent_id}",
                        ancestor_receipt=None
                        if ancestor_id is None
                        else parent_receipts[str(ancestor_id)],
                        previous_directory=self.previous_parents.get(str(parent_id)),
                    )
                )
            if self.division_workers == 1 or len(jobs) == 1:
                # Run in the main process when there is only one parent or one
                # worker slot. A lone parent can still run independent rules in
                # threads when more than one worker slot is available.
                receipts = [
                    divide_parent(
                        job,
                        checkpoints=self.checkpoints,
                        timing=self.timing,
                        rule_workers=self.division_workers,
                        tile_workers=self.division_workers,
                        empty_ownership=lambda: self.empty_ownership_directory,
                        physical_shores=self.get_physical_shore_geometry,
                    )
                    for job in jobs
                ]
            else:
                # Each process writes its own rule checkpoints serially. Share
                # spare CPUs among parents for independent polygon tiles.
                empty = self.empty_ownership_directory
                receipts = run_processes(
                    [
                        partial(
                            divide_parent_in_process,
                            job,
                            self.checkpoints.root,
                            self.checkpoints.build_attempt_id,
                            empty,
                            _tile_workers(self.division_workers, len(jobs), i),
                        )
                        for i, job in enumerate(jobs)
                    ],
                    self.division_workers,
                    self.timing,
                    run_lock=self.run_lock,
                )
            # The whole level has finished. Record receipts in entity ID order
            # even when the workers finished in a different order.
            parent_receipts.update(
                (str(job.parent_id), receipt)
                for job, receipt in zip(jobs, receipts, strict=True)
            )

        division_report = self.assemble_parent_results(
            parent_receipts, depths, output_parents
        )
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
