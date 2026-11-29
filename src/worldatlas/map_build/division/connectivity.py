"""Build connected components from the cells a rule may claim within its parent."""

from collections.abc import Iterator
from pathlib import Path

import numpy as np

from worldatlas.map_build.core.component_builder import build_components_from_runs
from worldatlas.map_build.core.physical_codes import PHYSICAL_CODE_BY_CLASS
from worldatlas.map_build.core.rle import RowRunGrid, merge_adjacent_runs, overlay
from worldatlas.map_build.inputs.selection_types import EligibleClass


def build_eligible_components(
    physical_grid: RowRunGrid,
    parent_membership_grid: RowRunGrid,
    starting_ownership_grid: RowRunGrid,
    physical_class: EligibleClass,
    unassigned_only: bool,
    output_directory: Path | str,
) -> None:
    """Write connected components of the cells a rule may claim.

    Apply parent, class and prior-ownership filters before any polygon scope.
    This lets a water rule use the full water component that contains its point.

    Args:
        physical_grid: Physical land and water streams.
        parent_membership_grid: Row-run mask of the parent's cells, with the
            shared grid dimensions.
        starting_ownership_grid: Row-run owner IDs before the rule group.
        physical_class: Eligible class, or "mixed" for both.
        unassigned_only: Whether to exclude cells that already have an owner.
        output_directory: New directory that will contain the ``components/`` folder.
    """
    requested_physical_code = PHYSICAL_CODE_BY_CLASS.get(physical_class)
    directory = Path(output_directory)
    directory.mkdir()

    def eligible_cell_rows() -> Iterator[tuple[np.ndarray, np.ndarray]]:
        """Mark eligible cells across each row in the parent window.

        Yields:
            Two uint32 arrays with exclusive end columns and cell codes.
            Value 1 marks eligible cells. Empty rows keep components separated.
        """
        for row_index in parent_membership_grid.stored_rows:
            # Build components across the parent. A rule applies its scope later.
            _, run_ends, (physical_codes, in_parent, starting_owners) = overlay(
                physical_grid.row(row_index),
                parent_membership_grid.row(row_index),
                starting_ownership_grid.row(row_index),
            )
            eligible_cells = in_parent != 0
            if requested_physical_code is not None:
                eligible_cells &= physical_codes == requested_physical_code
            if unassigned_only:
                eligible_cells &= starting_owners == 0
            yield merge_adjacent_runs(
                run_ends.astype(np.uint32, copy=False), eligible_cells.astype(np.uint32)
            )

    build_components_from_runs(
        parent_membership_grid.grid,
        eligible_cell_rows(),
        directory / "components",
        first_row=parent_membership_grid.row_index.first_row,
        included_cell_code=1,
    )
