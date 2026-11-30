"""Find connected components from physical or eligible cell runs.

Cells connect across shared edges, including across the longitude seam.
Preserve run order so component IDs stay the same for identical inputs.
"""

from array import array
from collections.abc import Iterable, Iterator
from itertools import pairwise
from pathlib import Path

import numpy as np
from numba import njit

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.physical_codes import LAND_CELL_CODE, WATER_CELL_CODE
from worldatlas.map_build.core.rle import (
    RowRunGrid,
    RowRunIndex,
    open_grid,
    write_row_index,
)
from worldatlas.map_build.core.run_components import (
    connect_component_rows,
    resolve_component_ids,
)
from worldatlas.map_build.execution.control import check_cancelled


@njit(cache=True, boundscheck=True)
def _select_component_runs(
    run_ends: np.ndarray,
    run_codes: np.ndarray,
    width: int,
    included_cell_code: int,
    first_run_id: int,
) -> np.ndarray:
    """Keep the runs of one physical class in a complete row.

    Args:
        run_ends: Exclusive end columns for all runs in the row.
        run_codes: Matching array of physical codes.
        width: Full row width in cells.
        included_cell_code: Physical code to keep.
        first_run_id: ID to give the first selected run.

    Returns:
        An (N, 3) uint32 array of start columns, exclusive end columns, and
        sequential run IDs. Every run starts in its own component.

    Raises:
        ValueError: Run ends and codes are mismatched or do not describe a
            complete row with valid codes and no adjacent runs of the same code.
    """
    if len(run_ends) != len(run_codes):
        raise ValueError("run ends and codes differ in length")
    selected_runs = np.empty((len(run_ends), 3), dtype=np.uint32)
    count = 0
    start_column, previous_code = 0, -1
    for end_column, cell_code in zip(run_ends, run_codes):
        if (
            not start_column < end_column <= width
            or cell_code not in (0, LAND_CELL_CODE, WATER_CELL_CODE)
            or cell_code == previous_code
        ):
            raise ValueError("invalid or noncanonical physical run")
        if cell_code == included_cell_code:
            selected_runs[count, 0] = start_column
            selected_runs[count, 1] = end_column
            selected_runs[count, 2] = first_run_id + count
            count += 1
        start_column, previous_code = end_column, cell_code
    if start_column != width:
        raise ValueError("incomplete physical row")
    return selected_runs[:count]


def build_components_from_runs(
    grid: Grid,
    rows: Iterable[tuple[np.ndarray, np.ndarray]],
    directory: Path,
    *,
    first_row: int,
    included_cell_code: int,
) -> None:
    """Group runs of the selected code and write the component grid.

    Args:
        grid: Full map dimensions, including the longitude seam.
        rows: One pair of uint32 arrays per row, with exclusive end columns and
            cell codes. Supply complete rows in order, including rows with no
            selected cells, so components cannot connect across a gap.
        directory: New folder for the row index and component runs.
        first_row: Global row number of the first supplied row.
        included_cell_code: Code to group. Use 17 for land or 1 for water or
            eligible cells.

    Raises:
        ValueError: The code is unsupported or a row has invalid runs.
    """
    directory.mkdir()
    if included_cell_code not in (WATER_CELL_CODE, LAND_CELL_CODE):
        raise ValueError("components require a physical land or water class")
    row_offsets, packed_runs = array("I", [0]), array("I")
    for run_ends, run_codes in rows:
        check_cancelled()
        first_run_id = row_offsets[-1]
        selected_runs = _select_component_runs(
            run_ends, run_codes, grid.width, included_cell_code, first_run_id
        )
        row_offsets.append(first_run_id + len(selected_runs))
        packed_runs.frombytes(selected_runs.tobytes())

    spans = np.asarray(packed_runs).reshape(-1, 3)
    offsets = np.asarray(row_offsets)
    # The third column starts with each run's own ID. Connecting runs turns it
    # into links between runs. Resolving those links gives the component IDs
    # that we save alongside the start and end columns.
    component_sizes = np.ones(len(spans), dtype=np.uint32)
    row_count = len(offsets) - 1
    for batch_first_row in range(0, row_count, 256):
        check_cancelled()
        connect_component_rows(
            spans,
            offsets,
            component_sizes,
            grid.width,
            batch_first_row,
            min(row_count, batch_first_row + 256),
        )
    # Resolve the final IDs only after a later row can no longer join two parts.
    for first_run in range(0, len(spans), 65536):
        check_cancelled()
        resolve_component_ids(
            spans[:, 2], first_run, min(len(spans), first_run + 65536)
        )

    row_index = RowRunIndex(first_row, offsets).trimmed()
    write_row_index(directory, grid.height, row_index.first_row, row_index.offsets)
    spans.astype("<u4", copy=False).tofile(directory / "runs.u32le")


def _physical_run_rows(
    physical: RowRunGrid,
) -> Iterator[tuple[np.ndarray, np.ndarray]]:
    """Yield each saved physical row as arrays of run ends and cell codes.

    Args:
        physical: Open grid with alternating end columns and cell codes.

    Yields:
        Two uint32 array views for each saved row, in order.
    """
    for first_run, end_run in pairwise(physical.row_index.offsets):
        first, end = 2 * int(first_run), 2 * int(end_run)
        yield physical.runs[first:end:2], physical.runs[first + 1 : end : 2]


def build_components(
    grid: Grid,
    physical_directory: Path | str,
    directory: Path | str,
    *,
    included_cell_code: int,
) -> None:
    """Build the connected components of one class on the given grid.

    Args:
        grid: Physical grid dimensions.
        physical_directory: Directory with land and water row runs.
        directory: New directory for the row index and component runs.
        included_cell_code: Grid value to group. Use 17 for land or 1 for water.
    """
    with open_grid(physical_directory, grid) as physical:
        build_components_from_runs(
            grid,
            _physical_run_rows(physical),
            Path(directory),
            first_row=physical.row_index.first_row,
            included_cell_code=included_cell_code,
        )
