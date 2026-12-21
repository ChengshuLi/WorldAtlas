"""Execute geographic parent divisions using explicit data dependencies."""

from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import copy_context
from functools import cached_property, partial
from pathlib import Path
from typing import TypedDict, cast

import numpy as np

from worldatlas.map_build.core.component_builder import build_components
from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import LayerReport, write_layer, write_run_rows
from worldatlas.map_build.core.physical_codes import PHYSICAL_CODE_BY_CLASS
from worldatlas.map_build.core.rle import RowRunGrid, open_grid, overlay
from worldatlas.map_build.division.areas import assign_area, divide_area
from worldatlas.map_build.division.channels import channel_banks
from worldatlas.map_build.division.claim_merge import (
    ChildOwnershipEligibility,
    merge_rule_claims_for_row,
)
from worldatlas.map_build.division.connectivity import (
    build_eligible_components,
)
from worldatlas.map_build.division.contracts import (
    CompiledDivision,
    CompiledRule,
    DivisionReuseInputs,
    cuts_landmass,
)
from worldatlas.map_build.division.land_faces import (
    resolve_sources,
    scoped_components,
)
from worldatlas.map_build.division.nearest_rules import (
    BasinClaimReport,
    nearest_basin_water,
    nearest_land,
    nearest_water,
)
from worldatlas.map_build.division.scope import Scope
from worldatlas.map_build.division.shores import (
    OwnedShoreRuns,
    ShoreGeometry,
)
from worldatlas.map_build.execution.control import cancellation_context, check_cancelled
from worldatlas.map_build.execution.runtime import Checkpoints
from worldatlas.map_build.execution.timing import TaskTiming
from worldatlas.map_build.inputs.selection_types import (
    EligibleClass,
    PhysicalClass,
    RuleOperation,
)
from worldatlas.map_build.physical.components import write_world_grid
from worldatlas.map_build.physical.land_tiles import INDEX, LandSources
from worldatlas.shared.files import FilePin, JSONValue, compact_json_bytes

AREA_OPERATIONS = ("assign_area", "divide_area")


class OwnershipReceipt(TypedDict):
    """Identify a verified ownership layer and the inputs that produced it."""

    directory: str
    definition_sha256: str
    outputs: list[FilePin]
    reused: bool


class RuleGroupReceipt(OwnershipReceipt):
    """Record a group's merged ownership and each rule's saved claims."""

    claims: dict[str, OwnershipReceipt]


def rule_directory(calculation: Path | str, rule_id: str) -> Path:
    """Derive a stable output path for a rule.

    Args:
        calculation: Parent division directory.
        rule_id: Geographic rule identifier.

    Returns:
        Subdirectory named by a hash of the rule ID.
    """
    key = hashlib.sha256(rule_id.encode()).hexdigest()
    return Path(calculation) / ("rule-" + key)


def land_phase_rule_groups(
    rules: Sequence[CompiledRule],
) -> tuple[tuple[str, list[CompiledRule]], ...]:
    """Group explicit assignments, geographic land fills, and nearest-land rules.

    Args:
        rules: Compiled rules for the parent.

    Returns:
        Ordered (group_name, rule_list) pairs.
    """
    return (
        (
            "explicit",
            [
                rule
                for rule in rules
                if rule["operation"] in AREA_OPERATIONS and not rule["unassigned_only"]
            ],
        ),
        (
            "geographic-land-fill",
            [
                rule
                for rule in rules
                if rule["operation"] in AREA_OPERATIONS
                and rule["unassigned_only"]
                and rule["physical_class"] != "water"
            ],
        ),
        (
            "nearest-land",
            [rule for rule in rules if rule["operation"] == "nearest_land"],
        ),
    )


def water_phase_rule_groups(
    rules: Sequence[CompiledRule],
) -> tuple[tuple[str, list[CompiledRule]], ...]:
    """Group shore assignments, geographic water fills, and nearest-water rules.

    Args:
        rules: Compiled rules for the parent.

    Returns:
        Ordered (group_name, rule_list) pairs.
    """
    return (
        (
            "shore-water",
            [
                rule
                for rule in rules
                if rule["operation"] in ("nearest_coastal_water", "nearest_basin_water")
            ],
        ),
        (
            "geographic-water-fill",
            [
                rule
                for rule in rules
                if rule["operation"] in AREA_OPERATIONS
                and rule["unassigned_only"]
                and rule["physical_class"] == "water"
            ],
        ),
        (
            "nearest-water",
            [rule for rule in rules if rule["operation"] == "nearest_water"],
        ),
    )


def merge_claims(
    grid: Grid,
    physical_directory: Path | str,
    parent_directory: Path | str,
    snapshot_directory: Path | str,
    claim_receipts: Mapping[str, OwnershipReceipt],
    directory: Path | str,
    child_eligibility: ChildOwnershipEligibility,
) -> LayerReport:
    """Combine a rule group's output with the previous ownership grid.

    Args:
        grid: Grid used by the inputs and output.
        physical_directory: Physical land and water grid.
        parent_directory: Mask of cells belonging to the parent.
        snapshot_directory: Ownership grid before the group ran.
        claim_receipts: Verified claim layers in rule order, keyed by rule ID.
        directory: New output directory.
        child_eligibility: Physical classes each child may own.

    Returns:
        Layer report with the merged grid and cell counts by owner.

    Raises:
        ValueError: Two rules disagree or a claim is ineligible.
    """
    # The rule group can produce any number of claim files.
    with ExitStack() as resources:
        physical = resources.enter_context(open_grid(physical_directory, grid))
        parent = resources.enter_context(open_grid(parent_directory, grid))
        snapshot = resources.enter_context(open_grid(snapshot_directory, grid))
        claim_layers = []
        for rule_id, receipt in claim_receipts.items():
            claim_grid = resources.enter_context(open_grid(receipt["directory"], grid))
            # The compact index already gives the global rows this claim can affect.
            claim_layers.append((rule_id, claim_grid, claim_grid.stored_rows))
        # Include claimed rows outside the parent so the merge can reject them.
        windows = [snapshot.stored_rows, *(window for _, _, window in claim_layers)]
        stored_rows = [window for window in windows if window]
        first = min((window.start for window in stored_rows), default=0)
        stop = max((window.stop for window in stored_rows), default=0)

        def merged_ownership_rows() -> Iterator[tuple[int, np.ndarray, np.ndarray]]:
            """Read and combine only the claims that can affect each row.

            Yields:
                (row, run_ends, owner_ids) for rows with assignments.
            """
            for y in range(first, stop):
                check_cancelled()
                active = [
                    (rule_id, claim_grid)
                    for rule_id, claim_grid, window in claim_layers
                    if y in window
                ]
                run_ends, owner_ids = merge_rule_claims_for_row(
                    physical.row(y),
                    parent.row(y),
                    snapshot.row(y),
                    [claim_grid.row(y) for _, claim_grid in active],
                    row_index=y,
                    rule_ids=[rule_id for rule_id, _ in active],
                    child_eligibility=child_eligibility,
                )
                if owner_ids.any():
                    yield y, run_ends, owner_ids

        return write_run_rows(
            directory, grid, merged_ownership_rows(), trim_empty_rows=True
        )


class RuleClaimReport(BasinClaimReport):
    """Describe a rule's claim grid and identify the calculation that wrote it."""

    rule_id: str
    operation: RuleOperation
    processing_seconds: float


def execute_rule(
    context: ParentDivision,
    rule: CompiledRule,
    snapshot_directory: Path | str,
    directory: Path | str,
) -> RuleClaimReport:
    """Prepare one rule's scope and write its proposed assignments.

    Args:
        context: Shared parent grid, components and shores.
        rule: Resolved method, scope, references and targets.
        snapshot_directory: Ownership grid before the rule group.
        directory: New directory for the calculation and output.

    Returns:
        Rule report with the output layer and timing.
    """
    started = time.monotonic()
    with open_grid(snapshot_directory, context.grid) as snapshot:
        scope = Scope(
            rule,
            context.grid,
            context.full_physical_grid,
            context.membership_grid,
            snapshot,
            context.physical_component_grid,
            get_eligible_component_grid=lambda physical_class, unassigned_only: (
                context.eligible_component_grid(
                    snapshot_directory, physical_class, unassigned_only
                )
            ),
        )
        operation = rule["operation"]
        match operation:
            case "assign_area":
                result = assign_area(scope, rule["targets"][0]["entity_id"], directory)
            case "divide_area":
                result = divide_area(
                    scope,
                    rule["features"].get("boundary_line", ()),
                    rule["targets"],
                    directory,
                    land_sources=context.land_sources(dry=False)
                    if cuts_landmass(rule)
                    else None,
                    world=context.parent_id == 0,
                )
            case "nearest_land":
                result = nearest_land(context, scope, directory)
            case "nearest_coastal_water" | "nearest_water":
                result = nearest_water(
                    context,
                    scope,
                    directory,
                    distance_limit=rule.get("coastal_band_metres"),
                )
            case "nearest_basin_water":
                result = nearest_basin_water(context, scope, directory)
            case _:
                raise ValueError(f"unsupported rule operation: {operation!r}")
    return cast(
        RuleClaimReport,
        {
            **result,
            "rule_id": rule["id"],
            "operation": operation,
            "processing_seconds": time.monotonic() - started,
        },
    )


class ParentDivision:
    """Assign one parent's cells to its direct children."""

    def __init__(
        self,
        parent_id: int,
        grid: Grid,
        full_physical_grid_directory: Path | str,
        calculation_directory: Path | str,
        *,
        division_workers: int,
        compiled: CompiledDivision,
        shared_reuse_inputs: DivisionReuseInputs,
        saved_rule_group_receipts: Mapping[str, RuleGroupReceipt],
        checkpoints: Checkpoints,
        timing: TaskTiming,
        get_physical_shore_geometry: Callable[[], ShoreGeometry],
        empty_ownership_directory: Path,
        temporary_directory: Path,
        membership_directory: Path | str | None = None,
        input_pins: Iterable[FilePin] = (),
    ) -> None:
        """Prepare the grids and rule state for dividing one parent.

        Args:
            parent_id: ID of the entity whose cells will be divided.
            grid: Shared map dimensions and cell coordinates.
            full_physical_grid_directory: Land and water row files for the whole map.
            calculation_directory: Where this parent saves rule claims and group grids, such
                as ``division/parent-2/calculation`` within a build.
            division_workers: Maximum number of rules to run at once in a group.
            compiled: Direct children by ID and the rules that assign cells to them.
            shared_reuse_inputs: Physical grid, membership and child information
                that every group must match to reuse saved work.
            saved_rule_group_receipts: Earlier group and rule results to consider
                for reuse, keyed by group name.
            checkpoints: Checkpoint store for this run.
            timing: Run timer shared by all stages.
            get_physical_shore_geometry: Function that supplies the whole map's
                shared shore cells, before any division attaches owner labels.
            empty_ownership_directory: Shared starting grid with no child assignments.
            temporary_directory: Grids and checkpoints kept until the parent's result is saved.
            membership_directory: Row files with 1 for the parent's cells and 0
                elsewhere. The root can omit this because it owns the entire map.
            input_pins: Paths and SHA-256 digests for this division's inputs.

        Raises:
            ValueError: A non-root division is missing its parent mask.
        """
        self.parent_id = parent_id
        self.grid = grid
        self.children_by_id = compiled.children_by_id
        self.rules = compiled.rules
        self.channel_boundaries = list(
            {
                feature["id"]: feature
                for rule in self.rules
                if cuts_landmass(rule)
                for feature in rule["features"].get("boundary_line", ())
            }.values()
        )
        # Keep reuse candidates separate from the results this division actually uses.
        self.shared_reuse_inputs = shared_reuse_inputs
        self.saved_rule_group_receipts = saved_rule_group_receipts
        self.rule_group_receipts: dict[str, RuleGroupReceipt] = {}
        self.child_eligibility = ChildOwnershipEligibility(
            {
                child_id: child["physical_class"]
                for child_id, child in self.children_by_id.items()
            }
        )
        self.division_workers = division_workers
        self.calculation_directory = Path(calculation_directory)
        self.calculation_directory.mkdir(exist_ok=True)
        self.full_physical_grid_directory = Path(full_physical_grid_directory)
        self.checkpoints = checkpoints
        self.timing = timing
        self.file_checksums = checkpoints.files
        self.temporary_directory = temporary_directory
        self._parent_physical_grid = None
        self._parent_physical_grid_directory = None
        self.input_pins = list(input_pins)

        # Keep opened grids available to the rule workers until the division closes.
        self._open_grid_resources = ExitStack()
        # Workers share this parent's component grids and labelled shore references.
        self._cache_lock = threading.RLock()
        # Physical components depend only on the parent's land and water.
        # Eligible components also depend on which physical class the rule can
        # claim and whether it must skip cells that already have an owner.
        self._physical_components_by_class = {}
        self._sources: dict[bool, LandSources] = {}
        self._eligible_components_by_scope = {}
        # Physical shore cells have no owners. Once the land rules finish, attach
        # the land owners that can also own water to build the water-rule references.
        self.get_physical_shore_geometry = get_physical_shore_geometry
        self._shore_references_for_water = None
        try:
            if membership_directory is None:
                if parent_id != 0:
                    raise ValueError(
                        "a non-root division requires inherited parent membership"
                    )
                # World owns every cell. One run of 1 per row is its whole mask.
                membership_directory = self.calculation_directory / "parent-membership"
                self.run_checkpointed_task(
                    "parent-membership",
                    partial(
                        write_layer,
                        membership_directory,
                        grid,
                        ((y, [(0, grid.width, 1)]) for y in range(grid.height)),
                    ),
                    [membership_directory],
                    inputs=self.input_pins,
                )
                self._parent_physical_grid_directory = self.full_physical_grid_directory
            self.membership_directory = Path(membership_directory)
            self.full_physical_grid = self._open_grid_resources.enter_context(
                open_grid(self.full_physical_grid_directory, grid)
            )
            self.membership_grid = self._open_grid_resources.enter_context(
                open_grid(self.membership_directory, grid)
            )
            self.current_ownership_directory = empty_ownership_directory
        except BaseException:
            # Release grids that opened before setup failed.
            self.close()
            raise

    def land_sources(self, *, dry: bool) -> LandSources:
        """Resolve original polygons for clipping and cutting.

        Returns:
            Shared source records for the coastline and, for dry land, inland water.
        """
        with self._cache_lock:
            if dry not in self._sources:
                self._sources[dry] = resolve_sources(
                    self.full_physical_grid_directory.parent,
                    self.file_checksums,
                    self._open_grid_resources,
                    dry=dry,
                )
            return self._sources[dry]

    def _clip_components(self, physical_class: str, directory: Path) -> None:
        """Clip original land to this parent before finding its connected parts."""
        if self.parent_id == 0:
            root = self.full_physical_grid_directory.parent / 'components'
            write_world_grid(self.grid, root / f'{physical_class}.zip', directory)
        else:
            sources = self.land_sources(dry=physical_class == "land")
            scoped_components(self.grid, sources, self.membership_grid, directory)

    def close(self) -> None:
        """Close the division's open maps and other resources."""
        self._open_grid_resources.close()

    @cached_property
    def _temporary_checkpoints(self) -> Checkpoints:
        """Open the checkpoint store used by temporary grid tasks.

        The caller holds the cache lock when preparing those grids.

        Returns:
            This parent's temporary checkpoint store.
        """
        self.temporary_directory.mkdir(exist_ok=True)
        return Checkpoints(
            self.temporary_directory / "checkpoints",
            self.checkpoints.build_attempt_id,
            parent=self.checkpoints,
        )

    def run_checkpointed_task[Result: JSONValue](
        self,
        name: str,
        operation: Callable[[], Result],
        outputs: Iterable[Path | str],
        *,
        inputs: list[FilePin],
        temporary: bool = False,
    ) -> Result:
        """Run one calculation inside the parent's checkpoint namespace.

        Args:
            name: Local stage name.
            operation: Function with all inputs supplied.
            outputs: Files or directories it produces.
            inputs: File pins to verify before and after work.
            temporary: Keep this checkpoint in the parent's temporary directory.
                Resume can use it until the parent's result is saved.

        Returns:
            Calculated or verified saved stage result.
        """
        checkpoints = self._temporary_checkpoints if temporary else self.checkpoints
        return checkpoints.run_function(
            f"parent-{self.parent_id}-{name}",
            "division",
            operation,
            timing=self.timing,
            inputs=inputs,
            outputs=outputs,
        )

    def get_parent_physical_grid_directory(self) -> Path:
        """Prepare the physical grid only if a rule needs it.

        Returns:
            Original physical grid for World or the clipped grid for this parent.
        """
        with self._cache_lock:
            if self._parent_physical_grid_directory is None:
                directory = self.temporary_directory / "parent-physical"
                # For Asia, keep land and water inside Asia and use 0 outside.
                self.run_checkpointed_task(
                    "parent-physical",
                    partial(self._prepare_physical, directory),
                    [directory],
                    inputs=self.input_pins
                    + self.file_checksums.row_streams(self.membership_directory),
                    temporary=True,
                )
                self._parent_physical_grid_directory = directory
            return self._parent_physical_grid_directory

    @property
    def parent_physical_grid(self) -> RowRunGrid:
        """Open the physical grid restricted to the current parent.

        Returns:
            Grid kept open until this parent finishes.
        """
        directory = self.get_parent_physical_grid_directory()
        if directory == self.full_physical_grid_directory:
            return self.full_physical_grid
        with self._cache_lock:
            if self._parent_physical_grid is None:
                self._parent_physical_grid = self._open_grid_resources.enter_context(
                    open_grid(directory, self.grid)
                )
            return self._parent_physical_grid

    def _prepare_physical(self, directory: Path) -> LayerReport:
        """Write land and water runs limited to the parent's cells.

        Args:
            directory: Destination for the clipped row-run grid.

        Returns:
            Layer report for the clipped physical grid.
        """

        def parent_physical_rows() -> Iterator[tuple[int, np.ndarray, np.ndarray]]:
            """Find the physical runs inside the parent for each row.

            Yields:
                (row_index, run_ends, physical_codes) covering the whole row.
                Value 0 marks cells outside the parent.
            """
            for row_index in self.membership_grid.stored_rows:
                _, run_ends, (physical_codes, in_parent) = overlay(
                    self.full_physical_grid.row(row_index),
                    self.membership_grid.row(row_index),
                )
                parent_physical_codes = np.where(in_parent != 0, physical_codes, 0)
                if parent_physical_codes.any():
                    yield (
                        row_index,
                        run_ends.astype(np.uint32, copy=False),
                        parent_physical_codes,
                    )

        return write_run_rows(
            directory, self.grid, parent_physical_rows(), trim_empty_rows=True
        )

    def physical_component_grid(self, physical_class: str) -> ComponentGrid:
        """Find or build the parent's physical components of one class.

        World uses its saved physical IDs. Descendants intersect the original
        land polygons with their own footprint before labelling connected
        pieces. Water follows paths through the parent's water map cells.

        Args:
            physical_class: Dry land, coastal footprint or water.

        Returns:
            Open component grid owned by this division.
        """
        with self._cache_lock:
            if physical_class not in self._physical_components_by_class:
                directory = self._component_directory(physical_class)
                components = self._open_grid_resources.enter_context(
                    ComponentGrid(directory, self.grid)
                )
                # Compute counts under the lock before sharing the grid with workers.
                components.cell_counts_by_component
                self._physical_components_by_class[physical_class] = components
            return self._physical_components_by_class[physical_class]

    def _component_directory(self, physical_class: str) -> Path:
        """Prepare a parent-scoped component grid once under the cache lock.

        Returns:
            Verified directory containing the component runs and row index.
        """
        directory = self.temporary_directory / f"{physical_class}-components"
        if physical_class == "water":
            physical = self.get_parent_physical_grid_directory()
            operation = partial(
                build_components,
                self.grid,
                physical,
                directory,
                included_cell_code=PHYSICAL_CODE_BY_CLASS["water"],
            )
            inputs = self.file_checksums.row_streams(physical)
        else:
            root = self.full_physical_grid_directory.parent / "components"
            operation = partial(self._clip_components, physical_class, directory)
            inputs = [
                self.file_checksums.pin(root / f"{physical_class}.zip"),
                self.file_checksums.pin(root / INDEX),
                *self.file_checksums.row_streams(self.membership_directory),
            ]
        self.run_checkpointed_task(
            f"{physical_class}-components",
            operation,
            [directory],
            inputs=self.input_pins + inputs,
            temporary=True,
        )
        return directory

    def shore_references_for_water(
        self, starting_ownership: RowRunGrid
    ) -> OwnedShoreRuns:
        """Attach land owners to shores that can assign water.

        Args:
            starting_ownership: Ownership grid at the start of a water rule group.

        Returns:
            Labelled shore runs for children that can own water.
        """
        with self._cache_lock:
            # Later groups only add water owners, so the land shore labels
            # stay valid for the rest of the parent division.
            if self._shore_references_for_water is None:
                shore_geometry = self.get_physical_shore_geometry()
                labelled = shore_geometry.label_by_land_owner(
                    starting_ownership,
                    excluded_owner_entity_ids={
                        entity_id
                        for entity_id, child in self.children_by_id.items()
                        if child["physical_class"] == "land"
                    },
                )
                if self.channel_boundaries and len(labelled.shore_owner_entity_ids) > 1:
                    labelled.channels = channel_banks(
                        self.parent_physical_grid,
                        starting_ownership,
                        self.channel_boundaries,
                        self.land_sources(dry=True),
                    )
                self._shore_references_for_water = labelled
            return self._shore_references_for_water

    def eligible_component_grid(
        self,
        snapshot_directory: Path | str,
        physical_class: EligibleClass,
        unassigned_only: bool,
    ) -> ComponentGrid:
        """Find connected pieces of the parent's eligible domain.

        Args:
            snapshot_directory: Owners at the start of the rule group.
            physical_class: Eligible class, or "mixed" for both.
            unassigned_only: Whether to exclude cells already assigned.

        Returns:
            Cached component grid shared by rules that use the same domain.
        """
        scope_key = (str(snapshot_directory), physical_class, unassigned_only)
        with self._cache_lock:
            if scope_key not in self._eligible_components_by_scope:
                checkpoint_name = (
                    "connectivity-"
                    + hashlib.sha256(repr(scope_key).encode()).hexdigest()
                )
                connectivity_directory = self.temporary_directory / checkpoint_name
                with open_grid(snapshot_directory, self.grid) as snapshot:
                    self.run_checkpointed_task(
                        checkpoint_name,
                        partial(
                            build_eligible_components,
                            self.full_physical_grid,
                            self.membership_grid,
                            snapshot,
                            physical_class,
                            unassigned_only,
                            connectivity_directory,
                        ),
                        [connectivity_directory],
                        inputs=self.input_pins
                        + self.file_checksums.row_streams(snapshot_directory)
                        + self.file_checksums.row_streams(self.membership_directory)
                        + self.file_checksums.row_streams(
                            self.full_physical_grid_directory
                        ),
                        temporary=True,
                    )
                component_grid = self._open_grid_resources.enter_context(
                    ComponentGrid(connectivity_directory / "components", self.grid)
                )
                self._eligible_components_by_scope[scope_key] = component_grid
            return self._eligible_components_by_scope[scope_key]

    def prepare_group_claims(
        self,
        rules: Sequence[CompiledRule],
        snapshot: Path,
        starting_inputs: Mapping[str, JSONValue],
        saved_claims: Mapping[str, OwnershipReceipt],
    ) -> dict[str, OwnershipReceipt]:
        """Reuse or calculate each rule's claims against the same ownership grid.

        Args:
            rules: Rules that can run independently.
            snapshot: Ownership layer before this group.
            starting_inputs: Shared division inputs and the starting grid's checksums.
            saved_claims: Claim receipts from an earlier build, keyed by rule ID.

        Returns:
            Claim receipts keyed by rule ID, in rule order.
        """
        # Every rule reads the same starting ownership grid and writes its own
        # claim grid. The caller merges the claims after the rules finish.
        inputs = (
            self.input_pins
            + self.file_checksums.row_streams(snapshot)
            + self.file_checksums.row_streams(self.membership_directory)
        )
        # Resume verifies the files at their saved paths. Reuse across builds
        # compares their contents, which can match at different paths.
        starting_inputs_sha256 = hashlib.sha256(
            compact_json_bytes(starting_inputs)
        ).hexdigest()

        failure = None
        failure_lock = threading.Lock()
        with cancellation_context() as cancelled:

            def run(rule: CompiledRule) -> tuple[str, OwnershipReceipt]:
                """Prepare one rule's claims and request cancellation if it fails.

                Args:
                    rule: Compiled geographic rule.

                Returns:
                    Rule ID and the receipt for its claim layer.
                """
                nonlocal failure
                check_cancelled()
                rule_id = rule["id"]
                try:
                    rule_inputs = {
                        "starting_inputs_sha256": starting_inputs_sha256,
                        "rules": [rule],
                    }
                    rule_definition_sha256 = hashlib.sha256(
                        compact_json_bytes(rule_inputs)
                    ).hexdigest()
                    saved_claim = saved_claims.get(rule_id)
                    # Even if the group needs a new merge, reuse this rule's claims
                    # when its own definition and the group's starting state match.
                    if (
                        saved_claim is not None
                        and saved_claim["definition_sha256"] == rule_definition_sha256
                    ):
                        # Keep the earlier build's receipt intact. The merge
                        # will verify its files before reading the claims.
                        receipt = saved_claim.copy()
                        receipt["reused"] = True
                        return rule_id, receipt

                    # Resume may already have a completed checkpoint for this rule.
                    directory = rule_directory(self.calculation_directory, rule_id)
                    result = self.run_checkpointed_task(
                        directory.name,
                        partial(execute_rule, self, rule, snapshot, directory),
                        [directory],
                        inputs=inputs,
                    )
                    claim_directory = Path(result["directory"])
                    return rule_id, OwnershipReceipt(
                        directory=str(claim_directory),
                        definition_sha256=rule_definition_sha256,
                        outputs=[
                            *self.file_checksums.row_streams(claim_directory),
                            self.file_checksums.pin(claim_directory / "report.json"),
                        ],
                        reused=False,
                    )
                except Exception as error:
                    # Record the first failure before asking peers to stop.
                    with failure_lock:
                        if failure is None:
                            failure = error
                            cancelled.set()
                    raise

            if self.division_workers == 1 or len(rules) <= 1:
                return dict(map(run, rules))
            with ThreadPoolExecutor(max_workers=self.division_workers) as executor:
                # Each thread needs a copy of the context that holds the stop flag.
                # Collect results in rule order so the merge receives a stable order.
                futures = [executor.submit(copy_context().run, run, r) for r in rules]
                try:
                    return dict(future.result() for future in futures)
                except BaseException as error:
                    cancelled.set()
                    for future in futures:
                        future.cancel()
                    # A peer can report cancellation before we read the failed rule's
                    # result. Use the recorded failure to explain why the group stopped.
                    if (
                        isinstance(error, InterruptedError)
                        and failure is not None
                        and error is not failure
                    ):
                        raise failure from None
                    raise

    def merge_group_claims(
        self, name: str, snapshot: Path, claim_receipts: Mapping[str, OwnershipReceipt]
    ) -> None:
        """Check a group's claims and advance the current ownership grid.

        Args:
            name: Name of the rule group.
            snapshot: Ownership layer before the group ran.
            claim_receipts: Claim layers in rule order, keyed by rule ID.
        """
        inputs = (
            self.input_pins
            + self.file_checksums.row_streams(snapshot)
            + self.file_checksums.row_streams(self.membership_directory)
        )
        directory = self.calculation_directory / name
        # The checkpoint verifies every claim file before the merge reads it.
        claim_pins = [
            pin for receipt in claim_receipts.values() for pin in receipt["outputs"]
        ]
        result = self.run_checkpointed_task(
            name,
            partial(
                merge_claims,
                self.grid,
                self.full_physical_grid_directory,
                self.membership_directory,
                snapshot,
                claim_receipts,
                directory,
                self.child_eligibility,
            ),
            [directory],
            inputs=inputs + claim_pins,
        )
        self.current_ownership_directory = Path(result["directory"])

    def run_rule_group(self, name: str, rules: Sequence[CompiledRule]) -> None:
        """Reuse or calculate one group, then advance the ownership grid.

        Args:
            name: Name of the rule group.
            rules: Rules sharing one starting ownership layer.
        """
        if not rules:
            return
        snapshot = self.current_ownership_directory
        # Compare the starting grid's bytes so a new run can use the same
        # assignments even when they were written to a different directory.
        # Water groups leave the land owners intact. The starting grid still
        # contains the land labels used to choose shores.
        starting_inputs = {
            **self.shared_reuse_inputs,
            "starting_ownership": [
                pin["sha256"] for pin in self.file_checksums.row_streams(snapshot)
            ],
        }
        # A divide can move within a channel without changing any land owners.
        if name in ("shore-water", "nearest-water") and self.channel_boundaries:
            starting_inputs["channel_boundaries"] = hashlib.sha256(
                compact_json_bytes(self.channel_boundaries)
            ).hexdigest()
        group_reuse_inputs = {
            **starting_inputs,
            "rules": list(rules),
        }
        group_definition_sha256 = hashlib.sha256(
            compact_json_bytes(group_reuse_inputs)
        ).hexdigest()
        saved_group = self.saved_rule_group_receipts.get(name)
        # Reuse the whole group's merged grid when all its rules, the shared
        # parent inputs, and the starting ownership grid match.
        if (
            saved_group is not None
            and saved_group["definition_sha256"] == group_definition_sha256
        ):
            self.file_checksums.verify(saved_group["outputs"])
            self.current_ownership_directory = Path(saved_group["directory"])
            receipt = saved_group.copy()
            receipt["reused"] = True
        else:
            saved_claims = {} if saved_group is None else saved_group["claims"]
            claim_receipts = self.prepare_group_claims(
                rules, snapshot, starting_inputs, saved_claims
            )
            self.merge_group_claims(name, snapshot, claim_receipts)
            receipt = RuleGroupReceipt(
                directory=str(self.current_ownership_directory),
                definition_sha256=group_definition_sha256,
                outputs=[
                    *self.file_checksums.row_streams(self.current_ownership_directory),
                    self.file_checksums.pin(
                        self.current_ownership_directory / "report.json"
                    ),
                ],
                reused=False,
                claims=claim_receipts,
            )
        self.rule_group_receipts[name] = receipt

    def require_all_cells_assigned(
        self, physical_class: PhysicalClass | None = None
    ) -> None:
        """Check for unassigned cells inside the parent.

        Args:
            physical_class: Optional "land" or "water" filter. None checks both.

        Raises:
            ValueError: An eligible cell is missing its owner.
        """
        with open_grid(self.current_ownership_directory, self.grid) as owners:
            for y in self.membership_grid.stored_rows:
                starts, _, (physical_codes, parent, assigned) = overlay(
                    self.full_physical_grid.row(y),
                    self.membership_grid.row(y),
                    owners.row(y),
                )
                eligible = parent != 0
                if physical_class is not None:
                    eligible &= physical_codes == PHYSICAL_CODE_BY_CLASS[physical_class]
                missing = eligible & (assigned == 0)
                if missing.any():
                    x = int(starts[np.flatnonzero(missing)[0]])
                    raise ValueError(
                        f"parent {self.parent_id}: unassigned {physical_class or 'geographic'} cell {x},{y}"
                    )

    def run_land_phase(self) -> None:
        """Run the land rule groups and check that all land cells have an owner."""
        for name, rules in land_phase_rule_groups(self.rules):
            self.run_rule_group(name, rules)
        self.require_all_cells_assigned("land")

    def run_water_phase(self) -> Path:
        """Run water rules after the land phase and check the entire parent.

        Returns:
            Directory containing the completed ownership grid.

        Raises:
            ValueError: A cell in the parent still lacks an owner.
        """
        for name, rules in water_phase_rule_groups(self.rules):
            self.run_rule_group(name, rules)
        self.require_all_cells_assigned()
        return self.current_ownership_directory
