"""Check which ownership claims can be merged into a parent row."""

import unittest

import numpy as np

from worldatlas.map_build.division.claim_merge import (
    ChildOwnershipEligibility,
    merge_rule_claims_for_row,
)


def rle(ends, values):
    return np.array(ends, dtype=np.uint32), np.array(values, dtype=np.uint32)


class ClaimMergeTests(unittest.TestCase):
    def test_division_requires_positive_child_ids(self):
        for labels in ({}, {0: "mixed"}, {101: "land", -1: "water"}):
            with self.subTest(labels=labels):
                with self.assertRaisesRegex(ValueError, "positive child IDs"):
                    ChildOwnershipEligibility(labels)

    def setUp(self):
        self.physical = rle([3, 8], [17, 1])
        self.parent = rle([7, 8], [1, 0])
        self.snapshot = rle([2, 8], [101, 0])
        self.allowed = ChildOwnershipEligibility({807: "water", 101: "mixed"})

    def test_agreement_can_overlap_and_conflicts_identify_both_claims(self):
        claim = rle([3, 7, 8], [101, 807, 0])
        run_ends, owner_ids = merge_rule_claims_for_row(
            self.physical,
            self.parent,
            self.snapshot,
            [claim, claim],
            row_index=9,
            rule_ids=["first", "second"],
            child_eligibility=self.allowed,
        )
        np.testing.assert_array_equal(run_ends, [2, 3, 7, 8])
        np.testing.assert_array_equal(owner_ids, [101, 101, 807, 0])
        conflicting = rle([3, 7, 8], [101, 101, 0])
        with self.assertRaisesRegex(ValueError, r"first -> 807; second -> 101"):
            merge_rule_claims_for_row(
                self.physical,
                self.parent,
                self.snapshot,
                [claim, conflicting],
                row_index=9,
                rule_ids=["first", "second"],
                child_eligibility=self.allowed,
            )

    def test_claims_must_match_the_parent_and_eligible_children(self):
        for claim, column in (
            (rle([3, 8], [807, 0]), 0),  # Water-only child on land.
            (rle([7, 8], [0, 101]), 7),  # Valid child outside the parent.
            (rle([2, 3, 8], [0, 503, 0]), 2),  # Entity that is not a child.
        ):
            with self.subTest(column=column):
                with self.assertRaisesRegex(
                    ValueError, f"ineligible cell at {column},0"
                ):
                    merge_rule_claims_for_row(
                        self.physical,
                        self.parent,
                        self.snapshot,
                        [claim],
                        row_index=0,
                        rule_ids=["claim"],
                        child_eligibility=self.allowed,
                    )

    def test_ineligible_owner_takes_precedence_over_an_earlier_conflict(self):
        for last, message in (
            (0, "input ownership -> 101"),
            (999, "ineligible cell at 3,4"),
        ):
            with self.subTest(last=last), self.assertRaisesRegex(ValueError, message):
                merge_rule_claims_for_row(
                    self.physical,
                    self.parent,
                    self.snapshot,
                    [rle([3, 7, 8], [200, last, 0])],
                    row_index=4,
                    rule_ids=["change"],
                    child_eligibility=ChildOwnershipEligibility(
                        {101: "mixed", 200: "mixed"}
                    ),
                )

    def test_conflict_check_rejects_invalid_saved_ownership(self):
        with self.assertRaisesRegex(ValueError, r"invalid input ownership at 0,2"):
            merge_rule_claims_for_row(
                self.physical,
                self.parent,
                rle([3, 8], [807, 0]),
                [],
                row_index=2,
                rule_ids=[],
                child_eligibility=self.allowed,
            )
