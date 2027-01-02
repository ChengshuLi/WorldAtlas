"""Execute geographic parent divisions using explicit data dependencies."""

from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack
from functools import cached_property, partial
from pathlib import Path
from typing import cast

import numpy as np
from typing_extensions import TypedDict

from worldatlas.map_build.core.component_builder import build_components
from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import LayerReport, write_layer, write_run_rows
from worldatlas.map_build.core.physical_codes import PHYSICAL_CODE_BY_CLASS
from worldatlas.map_build.core.rle import RowRunGrid, complete_row, open_grid, overlay
from worldatlas.map_build.division.areas import assign_area, divide_area
from worldatlas.map_build.division.claim_merge import (
    ChildOwnershipEligibility,
    merge_rule_claims_for_row,
)
from worldatlas.map_build.division.connectivity import build_eligible_components
from worldatlas.map_build.division.contracts import (
    CompiledDivision,
    CompiledRule,
    DivisionReuseInputs,
    uses_landmass_cut,
)
from worldatlas.map_build.division.land_faces import scoped_components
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
from worldatlas.map_build.division.water_gaps import WaterGaps
from worldatlas.map_build.execution.control import check_cancelled, run_threaded
from worldatlas.map_build.execution.runtime import Checkpoints
from worldatlas.map_build.execution.timing import TaskTiming
from worldatlas.map_build.inputs.selection_types import (
    EligibleClass,
    PhysicalClass,
    RuleOperation,
)
from worldatlas.map_build.physical.components import write_world_grid
from worldatlas.map_build.physical.land_tiles import (
    DRY_LAND_ARCHIVE,
    LANDMASS_ARCHIVE,
    SOURCE_INDEX,
    LandSources,
)
from worldatlas.shared.files import FilePin, JSONValue, compact_json_bytes

AREA_OPERATIONS = ("assign_area", "divide_area")
LAND_COMPONENT_ARCHIVES = {"land": DRY_LAND_ARCHIVE, "landmass": LANDMASS_ARCHIVE}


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
    physical: RowRunGrid,
    parent: RowRunGrid,
    snapshot_directory: Path | str,
    claim_receipts: Mapping[str, OwnershipReceipt],
    directory: Path | str,
    child_eligibility: ChildOwnershipEligibility,
) -> LayerReport:
    """Combine a rule group's output with the previous ownership grid.

    Args:
        physical: Open land and water grid shared by all rule groups.
        parent: Open mask of cells belonging to this parent.
        snapshot_directory: Ownership grid before the group ran.
        claim_receipts: Verified claim layers in rule order, keyed by rule ID.
        directory: New output directory.
        child_eligibility: Physical classes each child may own.

    Returns:
        Layer report with the merged grid and cell counts by owner.

    Raises:
        ValueError: Two rules disagree or a claim is ineligible.
    """
    grid = physical.grid
    with ExitStack() as resources:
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
        marine = rule.get("marine_only", False)
        scope = Scope(
            rule,
            context.grid,
            context.marine_grid() if marine else context.full_physical_grid,
            context.membership_grid,
            snapshot,
            lambda kind: context.physical_component_grid(
                "marine" if marine and kind == "water" else kind
            ),
            get_eligible_component_grid=lambda physical_class, unassigned_only: (
                context.eligible_component_grid(
                    snapshot_directory, physical_class, unassigned_only, marine=marine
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
                    land_sources=context.land_sources(dry_land=False)
                    if uses_landmass_cut(rule)
                    else None,
                    workers=context.tile_workers,
                )
            case "nearest_land":
                result = nearest_land(context, scope, directory)
            case "nearest_coastal_water" | "nearest_water":
                result = nearest_water(
                    context,
                    scope,
                    directory,
                    distance_limit=rule.get("coastal_band_metres"),
                    gaps=context.water_gaps(snapshot_directory)
                    if operation == "nearest_water"
                    else None,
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
        rule_workers: int,
        tile_workers: int,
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
            rule_workers: Maximum concurrent rules in this parent.
            tile_workers: Maximum threads for tiles within a single rule.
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
        self.rule_workers = rule_workers
        self.tile_workers = tile_workers
        self.calculation_directory = Path(calculation_directory)
        self.calculation_directory.mkdir(exist_ok=True)
        self.full_physical_grid_directory = Path(full_physical_grid_directory)
        self.checkpoints = checkpoints
        self.timing = timing
        self.file_checksums = checkpoints.files
        self.temporary_directory = temporary_directory
        self._marine_grid: RowRunGrid | None = None
        self._water_gaps: WaterGaps | None = None
        self._parent_physical_grid = None
        self._parent_physical_grid_directory = None
        self.input_pins = list(input_pins)

        # Keep opened grids available to the rule workers until the division closes.
        self._open_grid_resources = ExitStack()
        # Preparing a component grid can re-enter the lock to load its sources
        # or the parent's clipped physical grid.
        self._cache_lock = threading.RLock()
        # Physical components depend only on the parent's land and water.
        # Eligible components also depend on which physical class the rule can
        # claim and whether it must skip cells that already have an owner.
        self._physical_components_by_class = {}
        self._sources: LandSources | None = None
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
                world_row = np.array([[0, grid.width, 1]], dtype=np.uint32)
                membership_directory = self.calculation_directory / "parent-membership"
                self.run_checkpointed_task(
                    "parent-membership",
                    partial(
                        write_layer,
                        membership_directory,
                        grid,
                        ((y, world_row) for y in range(grid.height)),
                    ),
                    [membership_directory],
                    inputs=self.input_pins,
                )
            self.membership_directory = Path(membership_directory)
            self.full_physical_grid = self._open_grid_resources.enter_context(
                open_grid(self.full_physical_grid_directory, grid)
            )
            self.membership_grid = self._open_grid_resources.enter_context(
                open_grid(self.membership_directory, grid)
            )
            if self.membership_grid.is_full_mask:
                self._parent_physical_grid_directory = self.full_physical_grid_directory
            self.current_ownership_directory = empty_ownership_directory
        except BaseException:
            # Release grids that opened before setup failed.
            self.close()
            raise

    def land_sources(self, *, dry_land: bool) -> LandSources:
        """Resolve original polygons for clipping and cutting.

        Args:
            dry_land: Subtract inland water when finding dry components. Keep
                the full coastal outline when cutting a landmass.

        Returns:
            Shared coastline records and an optional inland-water reader.
        """
        with self._cache_lock:
            if self._sources is None:
                self._sources = LandSources.from_build(
                    self.full_physical_grid_directory.parent,
                    self.file_checksums,
                    self._open_grid_resources,
                )
            return self._sources if dry_land else self._sources._replace(water=None)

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
            Original physical grid for a full mask, otherwise the clipped grid.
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

    def marine_grid(self) -> RowRunGrid:
        """Open the parent's water outside the original coastline.

        Returns:
            A compact physical mask shared by marine rules in this division.
        """
        with self._cache_lock:
            if self._marine_grid is None:
                directory = self.temporary_directory / "marine"
                land = self.physical_component_grid("landmass")

                def marine_rows() -> Iterator[tuple[int, np.ndarray, np.ndarray]]:
                    """Exclude original landmass cells.

                    Yields:
                        Row number, run ends and marine membership.
                    """
                    for y in self.membership_grid.stored_rows:
                        runs = land.row(y).copy()
                        runs[:, 2] = 1
                        _, ends, (inside, on_land) = overlay(
                            self.membership_grid.row(y),
                            complete_row(self.grid.width, runs),
                        )
                        yield (
                            y,
                            ends.astype(np.uint32),
                            ((inside != 0) & (on_land == 0)).astype(np.uint32),
                        )

                self.run_checkpointed_task(
                    "marine",
                    partial(
                        write_run_rows,
                        directory,
                        self.grid,
                        marine_rows(),
                        trim_empty_rows=True,
                    ),
                    [directory],
                    inputs=self.input_pins
                    + self.file_checksums.row_streams(self.membership_directory)
                    + self.file_checksums.row_streams(land.directory),
                    temporary=True,
                )
                self._marine_grid = self._open_grid_resources.enter_context(
                    open_grid(directory, self.grid)
                )
            return self._marine_grid

    def physical_component_grid(self, physical_class: str) -> ComponentGrid:
        """Find or build the parent's physical components of one class.

        A full mask reuses the saved land tiles. Otherwise, clip land to the
        parent before labelling connected pieces. Water follows paths through
        the parent's water map cells.

        Args:
            physical_class: "land" for dry land, "landmass" before subtracting
                inland water, or "water".

        Returns:
            Open component grid owned by this division.
        """
        with self._cache_lock:
            if physical_class not in self._physical_components_by_class:
                directory = self._component_directory(physical_class)
                components = self._open_grid_resources.enter_context(
                    ComponentGrid(directory, self.grid)
                )
                # Only dry-land and water rules use component sizes. Compute them
                # under the lock so concurrent rules share one calculation.
                if physical_class != "landmass":
                    components.cell_counts_by_component
                self._physical_components_by_class[physical_class] = components
            return self._physical_components_by_class[physical_class]

    def _component_directory(self, physical_class: str) -> Path:
        """Prepare a parent-scoped component grid once under the cache lock.

        Args:
            physical_class: Which surface to connect within this parent.

        Returns:
            Verified directory containing the component runs and row index.
        """
        if physical_class in ("water", "marine"):
            directory = self.temporary_directory / f"{physical_class}-components"
            if physical_class == "marine":
                self.marine_grid()
                physical = self.temporary_directory / "marine"
            else:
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
            archive = root / LAND_COMPONENT_ARCHIVES[physical_class]
            directory = self.temporary_directory / f"{archive.stem}-components"

            inputs = [self.file_checksums.pin(archive)]
            if self.membership_grid.is_full_mask:
                operation = partial(write_world_grid, self.grid, archive, directory)
            else:
                inputs += [
                    self.file_checksums.pin(root / SOURCE_INDEX),
                    *self.file_checksums.row_streams(self.membership_directory),
                ]

                def clip_land() -> None:
                    """Open raw sources only when the checkpoint needs rebuilding."""
                    scoped_components(
                        self.grid,
                        self.land_sources(dry_land=physical_class == "land"),
                        self.membership_grid,
                        directory,
                        workers=self.tile_workers,
                    )

                operation = clip_land
        self.run_checkpointed_task(
            directory.name,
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
                self._shore_references_for_water = shore_geometry.label_by_land_owner(
                    starting_ownership,
                    excluded_owner_entity_ids={
                        entity_id
                        for entity_id, child in self.children_by_id.items()
                        if child["physical_class"] == "land"
                    },
                )
            return self._shore_references_for_water

    def eligible_component_grid(
        self,
        snapshot_directory: Path | str,
        physical_class: EligibleClass,
        unassigned_only: bool,
        *,
        marine: bool = False,
    ) -> ComponentGrid:
        """Find connected pieces of the parent's eligible domain.

        Args:
            snapshot_directory: Owners at the start of the rule group.
            physical_class: Eligible class, or "mixed" for both.
            unassigned_only: Whether to exclude cells already assigned.
            marine: Limit water to the seaward side of the coastline.

        Returns:
            Cached component grid shared by rules that use the same domain.
        """
        scope_key = (str(snapshot_directory), physical_class, unassigned_only, marine)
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
                            self.marine_grid() if marine else self.full_physical_grid,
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

    def marine_claims(self) -> list[OwnershipReceipt]:
        """Find explicit marine claims already merged into this parent.

        Returns:
            Claim receipts in execution order, including those by mixed owners.
        """
        # A shore search inside a basin establishes no claim beyond its scope.
        marine_ids = {
            r["id"]
            for r in self.rules
            if r["operation"] in AREA_OPERATIONS and r.get("marine_only")
        }
        return [
            claim
            for group in self.rule_group_receipts.values()
            for key, claim in group["claims"].items()
            if key in marine_ids
        ]

    def water_gaps(self, snapshot: Path | str) -> WaterGaps | None:
        """Share one pre-fill partition across all final water rules.

        Args:
            snapshot: Merged assignments before nearest water.

        Returns:
            Unassigned marine components and bordering claims, if enabled.
        """
        claims = self.marine_claims()
        if not claims:
            return None
        with self._cache_lock:
            if self._water_gaps is None:
                components = self.eligible_component_grid(
                    snapshot, "water", True, marine=True
                )
                with ExitStack() as stack:
                    layers = [
                        stack.enter_context(open_grid(c["directory"], self.grid))
                        for c in claims
                    ]
                    self._water_gaps = WaterGaps(components, layers)
            return self._water_gaps

    def prepare_group_claims(
        self,
        rules: Sequence[CompiledRule],
        snapshot: Path,
        checkpoint_inputs: list[FilePin],
        starting_inputs: Mapping[str, JSONValue],
        saved_claims: Mapping[str, OwnershipReceipt],
    ) -> dict[str, OwnershipReceipt]:
        """Reuse or calculate each rule's claims against the same ownership grid.

        Args:
            rules: Rules that can run independently.
            snapshot: Ownership layer before this group.
            checkpoint_inputs: Files shared by the rules and their merge.
            starting_inputs: Shared division inputs and the starting grid's checksums.
            saved_claims: Claim receipts from an earlier build, keyed by rule ID.

        Returns:
            Claim receipts keyed by rule ID, in rule order.
        """
        # Resume verifies the files at their saved paths. Reuse across builds
        # compares their contents, which can match at different paths.
        starting_inputs_sha256 = hashlib.sha256(
            compact_json_bytes(starting_inputs)
        ).hexdigest()

        def run(rule: CompiledRule) -> tuple[str, OwnershipReceipt]:
            """Reuse or compute one rule's claims.

            Args:
                rule: Compiled geographic rule.

            Returns:
                Rule ID and the receipt for its claim layer.
            """
            rule_id = rule["id"]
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
                inputs=checkpoint_inputs,
            )
            claim_directory = Path(result["directory"])
            return rule_id, OwnershipReceipt(
                directory=str(claim_directory),
                definition_sha256=rule_definition_sha256,
                outputs=self.file_checksums.inventory([claim_directory]),
                reused=False,
            )

        return dict(run_threaded(run, rules, self.rule_workers))

    def merge_group_claims(
        self,
        name: str,
        snapshot: Path,
        checkpoint_inputs: list[FilePin],
        claim_receipts: Mapping[str, OwnershipReceipt],
    ) -> None:
        """Check a group's claims and advance the current ownership grid.

        Args:
            name: Name of the rule group.
            snapshot: Ownership layer before the group ran.
            checkpoint_inputs: Files pinned before preparing the rules' claims.
            claim_receipts: Claim layers in rule order, keyed by rule ID.
        """
        directory = self.calculation_directory / name
        # The checkpoint verifies every claim file before the merge reads it.
        claim_pins = [
            pin for receipt in claim_receipts.values() for pin in receipt["outputs"]
        ]
        result = self.run_checkpointed_task(
            name,
            partial(
                merge_claims,
                self.full_physical_grid,
                self.membership_grid,
                snapshot,
                claim_receipts,
                directory,
                self.child_eligibility,
            ),
            [directory],
            inputs=checkpoint_inputs + claim_pins,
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
        snapshot_pins = self.file_checksums.row_streams(snapshot)
        # Compare the starting grid's bytes so a new run can use the same
        # assignments even when they were written to a different directory.
        # Water groups leave the land owners intact. The starting grid still
        # contains the land labels used to choose shores.
        starting_inputs = {
            **self.shared_reuse_inputs,
            "starting_ownership": [pin["sha256"] for pin in snapshot_pins],
        }
        # Marine intent can change while every starting owner stays the same.
        donors = self.marine_claims() if name == "nearest-water" else []
        donor_pins = [pin for claim in donors for pin in claim["outputs"]]
        if donors:
            self.file_checksums.verify(donor_pins)
            # Reports include absolute paths. Only the donor grids affect the search.
            starting_inputs["marine_claims"] = [
                pin["sha256"]
                for claim in donors
                for pin in self.file_checksums.row_streams(claim["directory"])
            ]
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
            # The merge must reject any change to the inputs the rules used.
            checkpoint_inputs = [
                *self.input_pins,
                *snapshot_pins,
                *donor_pins,
                *self.file_checksums.row_streams(self.membership_directory),
            ]
            saved_claims = {} if saved_group is None else saved_group["claims"]
            claim_receipts = self.prepare_group_claims(
                rules, snapshot, checkpoint_inputs, starting_inputs, saved_claims
            )
            self.merge_group_claims(name, snapshot, checkpoint_inputs, claim_receipts)
            receipt = RuleGroupReceipt(
                directory=str(self.current_ownership_directory),
                definition_sha256=group_definition_sha256,
                outputs=self.file_checksums.layer(self.current_ownership_directory),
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
