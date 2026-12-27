"""Merge each rule group's claims into its parent's ownership rows."""

from collections.abc import Mapping, Sequence

import numpy as np
from numba import njit

from worldatlas.map_build.core.physical_codes import PHYSICAL_CODE_BY_CLASS
from worldatlas.map_build.core.rle import overlay


class ChildOwnershipEligibility:
    """Check which physical classes each child can own."""

    def __init__(self, physical_class_by_child_id: Mapping[int, str]) -> None:
        """Index the class allowed for each child.

        Args:
            physical_class_by_child_id: Child IDs mapped to "land", "water" or "mixed".

        Raises:
            ValueError: No children are supplied or a child ID is zero.
        """
        self.child_ids = np.asarray(sorted(physical_class_by_child_id), dtype=np.uint32)
        # A mixed child can own either class. Use 0 to skip its class check.
        allowed_code_by_class = {"mixed": 0, **PHYSICAL_CODE_BY_CLASS}
        self.allowed_physical_codes = np.asarray(
            [
                allowed_code_by_class[physical_class_by_child_id[int(child_id)]]
                for child_id in self.child_ids
            ],
            dtype=np.uint32,
        )
        if not len(self.child_ids) or self.child_ids[0] == 0:
            raise ValueError("a division requires positive child IDs")


@njit(cache=True, boundscheck=True)
def _apply_owners(
    proposed: np.ndarray,
    physical: np.ndarray,
    parent: np.ndarray,
    child_ids: np.ndarray,
    allowed_codes: np.ndarray,
    merged: np.ndarray,
) -> tuple[int, bool] | None:
    """Validate and merge one input across the row's shared intervals.

    Args:
        proposed: Input owners, with zero for unclaimed intervals.
        physical: Physical class codes for the same intervals.
        parent: Mask of intervals belonging to this parent.
        child_ids: Sorted IDs of the parent's children.
        allowed_codes: Physical code for each child or zero for mixed.
        merged: Owners accepted so far, updated in place.

    Returns:
        None on success. On failure, the interval index and whether the
        failure is a conflict. Ineligible claims take precedence.
    """
    conflict = -1
    for i, owner in enumerate(proposed):
        if owner == 0:
            continue
        child = np.searchsorted(child_ids, owner)
        if (
            not parent[i]
            or child == len(child_ids)
            or child_ids[child] != owner
            or (allowed_codes[child] != 0 and allowed_codes[child] != physical[i])
        ):
            return i, False
        if merged[i] == 0:
            merged[i] = owner
        elif merged[i] != owner and conflict < 0:
            conflict = i
    if conflict >= 0:
        return conflict, True
    return None


def merge_rule_claims_for_row(
    physical_row: tuple[np.ndarray, np.ndarray],
    parent_mask_row: tuple[np.ndarray, np.ndarray],
    starting_owners_row: tuple[np.ndarray, np.ndarray],
    rule_claim_rows: Sequence[tuple[np.ndarray, np.ndarray]],
    *,
    row_index: int,
    rule_ids: Sequence[str],
    child_eligibility: ChildOwnershipEligibility,
) -> tuple[np.ndarray, np.ndarray]:
    """Merge rule claims and reject conflicting or ineligible owners.

    Args:
        physical_row: Row runs with land or water codes.
        parent_mask_row: Row runs marking the parent's cells.
        starting_owners_row: Row runs with owner IDs before the rule group.
        rule_claim_rows: One row of proposed owner IDs for each rule.
        row_index: Row number for error messages.
        rule_ids: Rule IDs in the same order as the claim rows.
        child_eligibility: Child IDs and the physical classes they can own.

    Returns:
        Two uint32 arrays of exclusive run ends and owner IDs covering the
        whole row. Owner 0 marks gaps. The writer merges adjacent equal owners.

    Raises:
        ValueError: A claim is ineligible or two owners claim the same cell.
    """
    starts, ends, aligned_codes = overlay(
        physical_row, parent_mask_row, starting_owners_row, *rule_claim_rows
    )
    physical_codes, in_parent, *inputs = aligned_codes
    merged = np.zeros(len(ends), dtype=np.uint32)
    for source, proposed in enumerate(inputs):
        error = _apply_owners(
            proposed,
            physical_codes,
            in_parent,
            child_eligibility.child_ids,
            child_eligibility.allowed_physical_codes,
            merged,
        )
        if error is None:
            continue
        i, conflict = error
        position = f"{int(starts[i])},{row_index}"
        if source == 0:
            raise ValueError(f"invalid input ownership at {position}")
        rule_id = rule_ids[source - 1]
        if not conflict:
            raise ValueError(f"rule {rule_id} assigns an ineligible cell at {position}")
        # Only a conflict needs the name of the first rule to claim the cell.
        prior = next(j for j, owners in enumerate(inputs) if owners[i])
        prior_source = "input ownership" if prior == 0 else rule_ids[prior - 1]
        raise ValueError(
            f"ownership conflict at {position}: "
            f"{prior_source} -> {int(merged[i])}; {rule_id} -> {int(proposed[i])}"
        )
    return ends.astype(np.uint32, copy=False), merged
