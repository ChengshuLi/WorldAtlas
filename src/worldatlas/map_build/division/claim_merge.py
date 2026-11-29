"""Merge each rule group's claims into its parent's ownership rows."""

from collections.abc import Mapping, Sequence

import numpy as np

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
        self._child_ids = np.asarray(
            sorted(physical_class_by_child_id), dtype=np.uint32
        )
        # A mixed child can own either class. Use 0 to skip its class check.
        allowed_code_by_class = {"mixed": 0, **PHYSICAL_CODE_BY_CLASS}
        self._allowed_physical_codes = np.asarray(
            [
                allowed_code_by_class[physical_class_by_child_id[int(child_id)]]
                for child_id in self._child_ids
            ],
            dtype=np.uint32,
        )
        if not len(self._child_ids) or self._child_ids[0] == 0:
            raise ValueError("a division requires positive child IDs")

    def ineligible_owner_mask(
        self, owner_ids: np.ndarray, physical_codes: np.ndarray
    ) -> np.ndarray:
        """Mark owners that are unknown or cannot claim the cell's class.

        Args:
            owner_ids: Array of child entity IDs.
            physical_codes: Matching array of land (17) and water (1) codes.

        Returns:
            Bool array marking unknown owners and class mismatches.
        """
        lookup_indices = np.searchsorted(self._child_ids, owner_ids)
        # An ID above the largest child ID would otherwise index past the array.
        clamped_indices = np.minimum(lookup_indices, len(self._child_ids) - 1)
        known_owners = (lookup_indices < len(self._child_ids)) & (
            self._child_ids[clamped_indices] == owner_ids
        )
        allowed_codes = self._allowed_physical_codes[clamped_indices]
        return ~known_owners | (
            (allowed_codes != 0) & (allowed_codes != physical_codes)
        )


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
    physical_codes, in_parent, starting_owners, *proposed_owners_by_rule = aligned_codes
    invalid_starting_owners = (starting_owners != 0) & (
        (in_parent == 0)
        | child_eligibility.ineligible_owner_mask(starting_owners, physical_codes)
    )
    if invalid_starting_owners.any():
        column = int(starts[np.flatnonzero(invalid_starting_owners)[0]])
        raise ValueError(f"invalid input ownership at {column},{row_index}")
    merged_owners = starting_owners.copy()
    # Record the first rule to fill an unowned interval for conflict reports.
    # An owner already present in the input grid keeps the value -1.
    first_claiming_rule_indices = np.full(len(starts), -1, dtype=np.int32)
    for rule_index, (rule_id, proposed_owners) in enumerate(
        zip(rule_ids, proposed_owners_by_rule)
    ):
        claimed = proposed_owners != 0
        ineligible_claims = claimed & (
            (in_parent == 0)
            | child_eligibility.ineligible_owner_mask(proposed_owners, physical_codes)
        )
        if ineligible_claims.any():
            column = int(starts[np.flatnonzero(ineligible_claims)[0]])
            raise ValueError(
                f"rule {rule_id} assigns an ineligible cell at {column},{row_index}"
            )
        # A conflict means two different owners for the same cells. The existing
        # owner may come from the starting grid or from an earlier rule in this
        # group. Two rules can claim the same cells for the same owner.
        conflicting_claims = (
            claimed & (merged_owners != 0) & (merged_owners != proposed_owners)
        )
        if conflicting_claims.any():
            conflict_index = int(np.flatnonzero(conflicting_claims)[0])
            prior_rule_index = int(first_claiming_rule_indices[conflict_index])
            prior_source = (
                "input ownership"
                if prior_rule_index < 0
                else rule_ids[prior_rule_index]
            )
            raise ValueError(
                f"ownership conflict at {int(starts[conflict_index])},{row_index}: "
                f"{prior_source} -> {int(merged_owners[conflict_index])}; "
                f"{rule_id} -> {int(proposed_owners[conflict_index])}"
            )
        newly_claimed = claimed & (merged_owners == 0)
        merged_owners[claimed] = proposed_owners[claimed]
        first_claiming_rule_indices[newly_claimed] = rule_index
    return ends.astype(np.uint32, copy=False), merged_owners.astype(
        np.uint32, copy=False
    )
