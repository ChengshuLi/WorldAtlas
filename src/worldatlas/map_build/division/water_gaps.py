"""Continue explicit marine claims into gaps on the pre-fill ownership map."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import merge_rows
from worldatlas.map_build.core.rle import (
    RowRunGrid,
    RowRunIndex,
    complete_row,
    edge_contacts,
    nonzero_row_spans,
    open_grid,
    overlay,
    rows_from_spans,
)
from worldatlas.map_build.division.contracts import CompiledRule
from worldatlas.map_build.division.nearest_shore_claims import nearest_water_rows
from worldatlas.map_build.division.shores import OwnedShoreRuns
from worldatlas.map_build.inputs.selection_types import LandShoreOverride
from worldatlas.shared.files import FilePin, read_json, verify_pins

if TYPE_CHECKING:
    from worldatlas.map_build.division.engine import OwnershipReceipt

GAP_ARCHIVE = "water-gaps.npz"


def gap_archive_pin(claim: OwnershipReceipt) -> FilePin | None:
    """Find the gap archive recorded for this claim.

    Args:
        claim: Saved outputs of a nearest_water rule.

    Returns:
        The archive path and checksum, or None if the rule recorded no archive.
    """
    archive = Path(claim["directory"]) / GAP_ARCHIVE
    return next((pin for pin in claim["outputs"] if Path(pin["path"]) == archive), None)


def _land_shore_override(grid: Grid, cells: np.ndarray) -> LandShoreOverride:
    """Identify one whole gap independently of its number in this pass.

    Args:
        grid: Native grid.
        cells: The gap's (row, first column, exclusive end) runs in map order.

    Returns:
        First cell centre and a checksum of the grid size and gap runs.
    """
    y, x, _ = cells[0]
    digest = sha256(np.asarray([grid.width, grid.height], "<u4").tobytes())
    digest.update(cells.astype("<u4", copy=False).tobytes())
    return LandShoreOverride(
        longitude=float(grid.longitude(int(x))),
        latitude=float(grid.latitude(int(y))),
        footprint_sha256=digest.hexdigest(),
    )


def build_land_shore_overrides(
    parent: Path, rule_id: str, gap_numbers: list[int]
) -> list[LandShoreOverride]:
    """Translate this pass's gap numbers to persistent shore choices.

    Args:
        parent: Completed division/parent-N folder.
        rule_id: ID of the final nearest_water rule.
        gap_numbers: Gap numbers to add, keeping existing choices.

    Returns:
        Complete land_shore_overrides field for the next pass.

    Raises:
        ValueError: The rule cannot choose shores for a requested gap.
    """
    receipt = read_json(parent / "result.json")
    group = receipt["groups"].get("nearest-water")
    if not group or rule_id not in group["claims"]:
        raise ValueError(f"{rule_id} is not a nearest_water rule in this pass")
    claim = group["claims"][rule_id]
    verify_pins(claim["outputs"])
    archive = gap_archive_pin(claim)
    if archive is None:
        raise ValueError(f"{rule_id} has no marine gaps to override")
    with np.load(archive["path"]) as data:
        if not data["has_shores"]:
            raise ValueError(f"{rule_id} has no eligible reference shores")
        width = int(data["width"])
        grid = Grid(width, int(data["height"]), 360 / width)
        spans = data["spans"]
        bordering_gaps = set(data["contacts"][:, 0])
        requested_gaps = sorted(set(gap_numbers).union(map(int, data["overrides"])))
    overrides = []
    with open_grid(claim["directory"], grid) as layer:
        for number in requested_gaps:
            cells = spans[spans[:, 3] == number, :3]
            if number not in bordering_gaps or not all(
                layer.crop(int(y), int(first), int(end)).all()
                for y, first, end in cells
            ):
                raise ValueError(f"{rule_id} cannot override gap {number} in this pass")
            overrides.append(_land_shore_override(grid, cells))
    return overrides


def _iter_contacts(
    components: ComponentGrid, spans: np.ndarray, claims: Sequence[RowRunGrid]
) -> Iterator[tuple[int, int, int, int, int]]:
    """Find the marine cells sharing an edge with each gap.

    Args:
        components: Parent-wide unassigned marine water.
        spans: Component runs numbered in first-cell order.
        claims: Earlier marine claims checked for agreement at merge.

    Yields:
        Runs (gap, owner, row, first, exclusive end) in row order.
    """
    width = components.grid.width
    gap_starts, gap_ends, gap_numbers = spans[:, 1:].T
    index = components.row_index
    # A claim one row beyond the gap grid can still border a gap.
    for y in range(
        max(0, index.first_row - 1), min(components.grid.height, index.end_row + 1)
    ):
        claim_rows = [layer.row(y) for layer in claims if y in layer.stored_rows]
        if not claim_rows:
            continue
        # The builder has already checked that overlapping claims agree.
        claim_row = claim_rows[0]
        if len(claim_rows) > 1:
            _, ends, owners = overlay(*claim_rows)
            claim_row = (ends, np.maximum.reduce(owners))
        for first, stop, owner in nonzero_row_spans(*claim_row):
            for run, left, right in edge_contacts(
                y,
                int(first),
                int(stop),
                width,
                index.first_row,
                index.offsets,
                gap_starts,
                gap_ends,
            ):
                yield gap_numbers[run], owner, y, left, right


def marine_rows(
    grid: Grid, spans: np.ndarray, contacts: np.ndarray
) -> Iterator[tuple[int, np.ndarray]]:
    """Use only each gap's own bordering marine claims as references.

    Args:
        grid: Native grid.
        spans: In-scope (row, first, exclusive end, gap) runs in gaps that
            border marine claims.
        contacts: Border runs (gap, owner, row, first, exclusive end).

    Yields:
        Global row and owner-labelled spans.
    """
    # Each supplied gap borders at least one claim. Keep its owner only if
    # every contact agrees. Zero marks the gaps that need a distance search.
    gap_numbers, owner_ids = contacts[:, :2].T
    sole_owner = np.zeros(int(gap_numbers.max(initial=0)) + 1, np.uint32)
    sole_owner[gap_numbers] = owner_ids
    different_owner = sole_owner[gap_numbers] != owner_ids
    sole_owner[gap_numbers[different_owner]] = 0
    needs_search = sole_owner[spans[:, 3]] == 0
    single_owner_spans = spans[~needs_search]
    single_owner_spans[:, 3] = sole_owner[single_owner_spans[:, 3]]
    claim_streams: list[Iterable[tuple[int, np.ndarray]]] = [
        rows_from_spans(single_owner_spans)
    ]
    competing_spans = spans[needs_search]
    for number in np.unique(competing_spans[:, 3]):
        _, owners, rows, starts, ends = contacts[gap_numbers == number].T
        offsets = np.bincount(rows - rows[0]).cumsum()
        references = OwnedShoreRuns(
            grid, RowRunIndex(int(rows[0]), np.r_[0, offsets]), starts, ends, owners
        )
        gap_rows = rows_from_spans(competing_spans[competing_spans[:, 3] == number])
        claim_streams.append(
            nearest_water_rows(
                grid, gap_rows, references, column_windows=((0, grid.width),)
            )
        )
    yield from merge_rows(claim_streams)


class WaterGaps:
    """Share a fixed snapshot of unassigned marine components between rules."""

    def __init__(self, components: ComponentGrid, claims: Sequence[RowRunGrid]) -> None:
        """Number gaps in reading order and collect bordering references.

        Args:
            components: Unassigned seaward components before nearest water.
            claims: Marine claim grids from earlier rule groups.
        """
        self.components = components
        runs = components.runs
        # Water components use a run index as their ID, including zero.
        # Number gaps in first-cell order and reserve zero for non-gap cells.
        component_ids, first_runs = np.unique(runs[:, 2], return_index=True)
        self._gap_by_component = np.zeros(len(runs), dtype=np.uint32)
        self._gap_by_component[component_ids[first_runs.argsort()]] = np.arange(
            1, len(component_ids) + 1
        )
        rows = components.row_index.rows_for_runs(np.arange(len(runs)))
        self.spans = np.column_stack(
            (rows, runs[:, :2], self._gap_by_component[runs[:, 2]])
        ).astype("<u4")
        self.contacts = np.fromiter(
            _iter_contacts(components, self.spans, claims), dtype=("<u4", 5)
        )
        self.has_bordering_claim = np.zeros(len(component_ids) + 1, bool)
        self.has_bordering_claim[self.contacts[:, 0]] = True

    def _override_sizes(self, rule: CompiledRule) -> dict[int, int]:
        """Resolve saved overrides against the current parent before applying scope.

        Args:
            rule: Final water rule with any saved shore choices.

        Returns:
            Gap numbers in recipe order mapped to their full cell counts.

        Raises:
            ValueError: An override is stale or repeats a gap.
        """
        sizes: dict[int, int] = {}
        for index, choice in enumerate(rule.get("land_shore_overrides", []), 1):
            component_id = self.components.component_id_at_point(
                choice["longitude"], choice["latitude"]
            )
            if component_id is None:
                raise ValueError(f"{rule['id']}: stale shore override {index}")
            number = int(self._gap_by_component[component_id])
            cells = self.spans[self.spans[:, 3] == number, :3]
            if (
                not self.has_bordering_claim[number]
                or number in sizes
                or _land_shore_override(self.components.grid, cells) != choice
            ):
                raise ValueError(
                    f"{rule['id']}: stale or duplicate shore override {index}"
                )
            sizes[number] = self.components.cell_counts_by_component[component_id]
        return sizes

    def partition(
        self,
        eligible: Iterator[tuple[int, np.ndarray]],
        rule: CompiledRule,
    ) -> tuple[list[tuple[int, np.ndarray]], np.ndarray, np.ndarray]:
        """Split one rule's eligible runs between the shore and marine searches.

        Args:
            eligible: Sorted rows of eligible spans.
            rule: Final water rule with any saved shore choices.

        Returns:
            Shore rows, in-scope marine runs and the selected gap numbers.

        Raises:
            ValueError: A choice no longer identifies a distinct eligible gap.
        """
        override_sizes = self._override_sizes(rule)
        overridden_gaps = np.array(sorted(override_sizes), dtype="<u4")
        use_marine_claims = self.has_bordering_claim.copy()
        use_marine_claims[overridden_gaps] = False
        shore_rows = []
        marine_spans = [np.empty((0, 4), dtype="<u4")]
        covered_cells = np.zeros_like(use_marine_claims, dtype=np.uint64)
        width = self.components.grid.width
        for y, scope in eligible:
            gap_runs = self.spans[self.components.row_index.run_slice(y), 1:]
            starts, ends, (inside, gap_numbers) = overlay(
                complete_row(width, scope), complete_row(width, gap_runs)
            )
            in_scope = inside != 0
            if override_sizes:
                np.add.at(
                    covered_cells,
                    gap_numbers[in_scope],
                    ends[in_scope] - starts[in_scope],
                )
            marine = in_scope & use_marine_claims[gap_numbers]
            if marine.any():
                gap_row = np.full(marine.sum(), y)
                runs = (gap_row, starts[marine], ends[marine], gap_numbers[marine])
                marine_spans.append(np.column_stack(runs))
            shore = nonzero_row_spans(ends, in_scope & ~marine)
            if len(shore):
                shore_rows.append((y, shore))

        # A scope can omit whole rows of an overridden gap.
        for index, (number, size) in enumerate(override_sizes.items(), 1):
            if covered_cells[number] != size:
                raise ValueError(
                    f"{rule['id']}: shore override {index} for gap {number} "
                    "extends outside nearest_water scope"
                )
        return (
            shore_rows,
            np.concatenate(marine_spans, dtype="<u4", casting="unsafe"),
            overridden_gaps,
        )

    def save(
        self, directory: Path | str, overridden_gaps: np.ndarray, *, has_shores: bool
    ) -> None:
        """Save gap spans, bordering claims and shore choices for review.

        Args:
            directory: Finished rule layer.
            overridden_gaps: Numbers of gaps assigned by explicit shore choice.
            has_shores: Whether the rule can assign any water by shore distance.
        """
        grid = self.components.grid
        np.savez_compressed(
            Path(directory) / GAP_ARCHIVE,
            width=grid.width,
            height=grid.height,
            spans=self.spans,
            contacts=self.contacts,
            overrides=overridden_gaps,
            has_shores=has_shores,
        )
