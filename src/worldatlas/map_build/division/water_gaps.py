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


def shore_selection(grid: Grid, spans: np.ndarray, number: int) -> LandShoreOverride:
    """Identify a numbered gap independently of other gaps in this pass.

    Args:
        grid: Native grid.
        spans: Row-ordered (row, first, exclusive end, gap number) records.
        number: One-based gap number in this parent.

    Returns:
        First cell centre in row order and a checksum of the grid size and gap runs.
    """
    cells = spans[spans[:, 3] == number, :3]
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
        available = set(data["contacts"][:, 0])
        chosen = sorted(set(gap_numbers).union(map(int, data["overrides"])))
    result = []
    with open_grid(claim["directory"], grid) as layer:
        for number in chosen:
            if number not in available or not all(
                layer.crop(int(y), int(first), int(end)).all()
                for y, first, end, _ in spans[spans[:, 3] == number]
            ):
                raise ValueError(f"{rule_id} cannot override gap {number} in this pass")
            result.append(shore_selection(grid, spans, number))
    return result


def _contacts(
    components: ComponentGrid, spans: np.ndarray, claims: Sequence[RowRunGrid]
) -> np.ndarray:
    """Find the marine cells sharing an edge with each gap.

    Args:
        components: Parent-wide unassigned marine water.
        spans: Component runs numbered in first-cell order.
        claims: Earlier marine claims checked for agreement at merge.

    Returns:
        Runs (gap, owner, row, first, exclusive end) in row order.
    """
    width = components.grid.width
    parts = [np.empty((0, 5), dtype="<u4")]
    index = components.row_index
    for y in range(
        max(0, index.first_row - 1), min(components.grid.height, index.end_row + 1)
    ):
        active = [layer.row(y) for layer in claims if y in layer.stored_rows]
        if not active:
            continue
        _, ends, labels = overlay(*active)
        claim_row = (ends, np.maximum.reduce(labels))
        for row in (y - 1, y, y + 1):
            runs = spans[components.row_index.run_slice(row), 1:]
            if not len(runs):
                continue
            first, end, (owner, gap) = overlay(claim_row, complete_row(width, runs))
            # Only east and west wrap. On this row the touching cells are
            # the first and last cells of the assigned run.
            edges = (
                ((np.roll(gap, 1), first, first + 1), (np.roll(gap, -1), end - 1, end))
                if row == y
                else ((gap, first, end),)
            )
            for adjacent, left, right in edges:
                hit = (owner != 0) & (adjacent != 0)
                if hit.any():
                    parts.append(
                        np.column_stack(
                            (
                                adjacent[hit],
                                owner[hit],
                                np.full(hit.sum(), y),
                                left[hit],
                                right[hit],
                            )
                        )
                    )
    return np.concatenate(parts, dtype="<u4", casting="unsafe")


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
    # Most gaps border one owner. Search only where owners compete.
    count = int(contacts[:, 0].max(initial=0)) + 1
    owners = np.zeros(count, np.uint32)
    numbers, labels = contacts[:, :2].T
    owners[numbers] = labels
    multiple = np.unique(numbers[owners[numbers] != labels])
    competing = np.isin(spans[:, 3], multiple)
    simple = spans[~competing]
    simple[:, 3] = owners[simple[:, 3]]
    streams: list[Iterable[tuple[int, np.ndarray]]] = [rows_from_spans(simple)]
    for number in np.unique(spans[competing, 3]):
        _, owner, y, first, end = contacts[contacts[:, 0] == number].T
        offsets = np.bincount(y - y[0]).cumsum()
        references = OwnedShoreRuns(
            grid, RowRunIndex(int(y[0]), np.r_[0, offsets]), first, end, owner
        )
        rows = rows_from_spans(spans[spans[:, 3] == number])
        streams.append(
            nearest_water_rows(
                grid, rows, references, column_windows=((0, grid.width),)
            )
        )
    yield from merge_rows(streams)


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
        ids, first, inverse = np.unique(
            runs[:, 2], return_index=True, return_inverse=True
        )
        order = first.argsort()
        self.numbers = {int(key): n for n, key in enumerate(ids[order], 1)}
        rows = components.row_index.rows_for_runs(np.arange(len(runs)))
        self.spans = np.column_stack(
            (rows, runs[:, :2], order.argsort()[inverse] + 1)
        ).astype("<u4")
        self.contacts = _contacts(components, self.spans, claims)
        self.has_bordering_claim = np.zeros(len(ids) + 1, bool)
        self.has_bordering_claim[self.contacts[:, 0]] = True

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
        selected: dict[int, int] = {}
        for index, choice in enumerate(rule.get("land_shore_overrides", []), 1):
            key = self.components.component_id_at_point(
                choice["longitude"], choice["latitude"]
            )
            number = self.numbers[key] if key is not None else 0
            if (
                key is None
                or not self.has_bordering_claim[number]
                or number in selected
                or shore_selection(self.components.grid, self.spans, number) != choice
            ):
                raise ValueError(
                    f"{rule['id']}: stale or duplicate shore override {index}"
                )
            selected[number] = self.components.cell_counts_by_component[key]
        chosen = np.array(sorted(selected), dtype="<u4")
        use_water = self.has_bordering_claim.copy()
        use_water[chosen] = False
        shore = []
        marine = [np.empty((0, 4), dtype="<u4")]
        covered = np.zeros_like(use_water, dtype=np.uint64)
        width = self.components.grid.width
        for y, scope in eligible:
            runs = self.spans[self.components.row_index.run_slice(y), 1:]
            first, end, (inside, numbers) = overlay(
                complete_row(width, scope), complete_row(width, runs)
            )
            # Rows outside this scope never enter the loop. Compare cell
            # counts with the complete component, including those rows.
            hit = inside != 0
            if selected:
                np.add.at(covered, numbers[hit], end[hit] - first[hit])
            at_sea = hit & use_water[numbers]
            if at_sea.any():
                marine.append(
                    np.column_stack(
                        (
                            np.full(at_sea.sum(), y),
                            first[at_sea],
                            end[at_sea],
                            numbers[at_sea],
                        )
                    )
                )
            land = hit & ~at_sea
            if land.any():
                shore.append(
                    (
                        y,
                        np.column_stack((first[land], end[land], inside[land])).astype(
                            "<u4"
                        ),
                    )
                )
        for index, (number, size) in enumerate(selected.items(), 1):
            if covered[number] != size:
                raise ValueError(
                    f"{rule['id']}: shore override {index} for gap {number} "
                    "extends outside nearest_water scope"
                )
        return shore, np.concatenate(marine, dtype="<u4", casting="unsafe"), chosen

    def save(
        self, directory: Path | str, chosen: np.ndarray, *, has_shores: bool
    ) -> None:
        """Save gap spans, bordering claims and shore choices for review.

        Args:
            directory: Finished rule layer.
            chosen: Numbers of gaps assigned by explicit shore choice.
            has_shores: Whether the rule can assign any water by shore distance.
        """
        grid = self.components.grid
        np.savez_compressed(
            Path(directory) / GAP_ARCHIVE,
            width=grid.width,
            height=grid.height,
            spans=self.spans,
            contacts=self.contacts,
            overrides=chosen,
            has_shores=has_shores,
        )
