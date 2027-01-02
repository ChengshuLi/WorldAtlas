"""Merge sparse assignment rows and write complete row-run layers."""

import heapq
import itertools
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path

import numpy as np
from numba import njit
from typing_extensions import TypedDict

from worldatlas.map_build.core.grid import Grid, column_windows
from worldatlas.map_build.core.rle import (
    complete_row,
    merge_adjacent_runs,
    write_row_index,
)
from worldatlas.shared.files import write_json


class LayerGridDimensions(TypedDict):
    """Record the layer's width, height, and cell size in degrees."""

    width: int
    height: int
    step: float


class LayerReport(TypedDict):
    """Locate a layer and describe the cells with nonzero codes.

    ``assigned_bounds`` stores [first column, end column, first row, end row]
    or None for an empty layer. Each entry in ``row_bounds_by_code`` stores
    [first row, end row]. End positions are exclusive. Codes are string keys
    in both ``counts`` and ``row_bounds_by_code``.
    """

    directory: str
    assigned_bounds: list[int] | None
    grid: LayerGridDimensions
    counts: dict[str, int]
    row_bounds_by_code: dict[str, list[int]]
    run_count: int


def covers_grid(grid: Grid, counts: dict[str, int]) -> bool:
    """Check whether every cell in the grid has an assignment.

    Args:
        grid: Full grid dimensions.
        counts: Cell counts by nonzero code from the layer report.

    Returns:
        True when the assigned cells cover the whole grid.
    """
    return sum(counts.values()) == grid.width * grid.height


def merge_spans(parts: list[np.ndarray]) -> np.ndarray:
    """Merge disjoint spans in map order.

    Args:
        parts: One or more ordered arrays of (start, exclusive end, code)
            for a single row, or (row, start, exclusive end, code) for
            tiles supplied from west to east.

    Returns:
        Spans sorted by the first column of the array. A stable sort keeps
        spans on the same row in west-to-east order across tiles.
    """
    if len(parts) == 1:
        return parts[0]
    spans = np.concatenate(parts)
    return spans[spans[:, 0].argsort(kind="stable")]


def merge_rows(
    streams: list[Iterable[tuple[int, np.ndarray]]],
) -> Iterator[tuple[int, np.ndarray]]:
    """Merge row streams from disjoint tiles, including across ±180°.

    Args:
        streams: Streams sorted by row. Each row contains (first_column,
            end_column, code) spans.

    Yields:
        (row, spans) in row order, with each row's spans sorted by column.
    """
    if len(streams) == 1:
        yield from streams[0]
        return
    merged = heapq.merge(*streams, key=lambda item: item[0])
    for y, records in itertools.groupby(merged, key=lambda item: item[0]):
        yield y, merge_spans([values for _, values in records])


def write_layer(
    directory: Path | str,
    grid: Grid,
    rows: Iterable[tuple[int, np.ndarray]],
) -> LayerReport:
    """Write sparse row spans without storing the empty outer rows.

    Args:
        directory: Path for the layer files. The directory must not exist.
        grid: Dimensions of the complete output.
        rows: Ordered (row, spans) pairs. Each N-by-3 integer array contains
            (first column, exclusive end, positive code). Gaps get code zero.

    Returns:
        Layer report with the directory, grid dimensions, run count, assigned
        bounds, and cell counts and row ranges by code.

    Raises:
        ValueError: A row or span is invalid, or the run offsets exceed uint32.
    """
    return _write_merged_run_rows(
        directory,
        grid,
        ((y, *complete_row(grid.width, spans, minimum_code=1)) for y, spans in rows),
        trim_empty_rows=True,
    )


def write_run_rows(
    directory: Path | str,
    grid: Grid,
    rows: Iterable[tuple[int, np.ndarray, np.ndarray]],
    *,
    trim_empty_rows: bool = False,
) -> LayerReport:
    """Merge neighboring runs of equal code and write full-width rows.

    Both formats save (exclusive end column, code) pairs in ``runs.u32le``.
    A full layer saves its offsets in ``rows.u32le``, starting at global row
    zero. A compact layer uses ``row-window.u32le``. Its first value is the
    first saved global row, followed by the offsets for the saved rows and
    one ending offset. For example, if only rows 3 and 5 have assignments,
    the compact index starts with 3 and the run file includes an empty row 4.

    Args:
        directory: New directory for the streams and layer report.
        grid: Dimensions of the complete output.
        rows: Ordered (row, ends, codes) tuples. Both arrays are one-dimensional
            uint32 with equal length. Ends are exclusive columns in increasing
            order, with the grid width last. Code zero marks unassigned cells.
            An omitted row is entirely unassigned.
        trim_empty_rows: Skip rows before the first supplied row and after the
            last, using the compact index if any rows are skipped. By default,
            store every row with the full index.

    Returns:
        Layer report with assigned bounds, total runs, and cell counts and
        half-open row ranges by code. A range [3, 6] covers rows 3 through 5.

    Raises:
        ValueError: Row numbers are invalid or the run offsets exceed uint32.
    """
    return _write_merged_run_rows(
        directory,
        grid,
        ((y, *merge_adjacent_runs(ends, codes)) for y, ends, codes in rows),
        trim_empty_rows=trim_empty_rows,
    )


@njit(cache=True)
def _encode_row(
    ends: np.ndarray, codes: np.ndarray
) -> tuple[np.ndarray, int, int, list[tuple[int, int]]]:
    """Pack a complete row and count its assigned cells by code.

    Args:
        ends: Exclusive end columns of the row's runs.
        codes: Matching array of cell codes. Zero means unassigned.

    Returns:
        Interleaved (end, code) records, first assigned column, exclusive last
        assigned column, and (code, count) pairs. Empty rows have bounds (-1, 0).
    """
    records = np.empty((len(ends), 2), dtype=np.uint32)
    cell_counts = {}
    first_assigned, end_assigned = -1, 0
    first_column = 0
    for i, (end, code) in enumerate(zip(ends, codes)):
        records[i, 0] = end
        records[i, 1] = code
        end_column = int(end)
        if code:
            if first_assigned == -1:
                first_assigned = first_column
            end_assigned = end_column
            run_cell_count = end_column - first_column
            if code in cell_counts:
                cell_counts[code] += run_cell_count
            else:
                cell_counts[code] = run_cell_count
        first_column = end_column
    return records, first_assigned, end_assigned, list(cell_counts.items())


def _write_merged_run_rows(
    directory: Path | str,
    grid: Grid,
    rows: Iterable[tuple[int, np.ndarray, np.ndarray]],
    *,
    trim_empty_rows: bool,
) -> LayerReport:
    """Save row streams and count the nonzero codes as they are written.

    Args:
        directory: New directory for the streams and layer report.
        grid: Dimensions of the complete layer.
        rows: Ordered (row, ends, codes) tuples with equal neighboring codes
            already merged. The uint32 arrays cover the full row.
        trim_empty_rows: Omit rows outside the range of supplied rows.

    Returns:
        The saved layer's bounds, dimensions, run count, and counts by code.
    """
    directory = Path(directory)
    directory.mkdir()
    iterator = iter(rows)
    current = next(iterator, None)
    offsets = [0]
    counts = Counter()
    row_bounds_by_code: dict[str, list[int]] = {}
    assigned_bounds = None
    first_row = 0
    with (directory / "runs.u32le").open("xb") as output:
        y = 0
        while y < grid.height:
            if current is not None and (
                type(current[0]) is not int or not y <= current[0] < grid.height
            ):
                raise ValueError(
                    "layer rows must be ordered and unique, and inside the grid"
                )
            if trim_empty_rows:
                if current is None:
                    break
                # Each written row adds an offset after the initial zero.
                if len(offsets) == 1:
                    first_row = y = current[0]
            if current is None or current[0] > y:
                stop = grid.height if current is None else current[0]
                length = stop - y
                output.write(np.tile(np.asarray([grid.width, 0], dtype="<u4"), length))
                offsets.extend(range(offsets[-1] + 1, offsets[-1] + length + 1))
                y = stop
                continue
            _, ends, codes = current
            # Keep Python's output buffer between rows. NumPy's tofile flushes
            # the stream on each call, even for rows with only one run.
            records, left, right, row_counts = _encode_row(ends, codes)
            output.write(records.astype("<u4", copy=False))
            if row_counts:
                if assigned_bounds is None:
                    assigned_bounds = [left, right, y, y + 1]
                else:
                    assigned_bounds[0] = min(assigned_bounds[0], left)
                    assigned_bounds[1] = max(assigned_bounds[1], right)
                    assigned_bounds[3] = y + 1
                for code, count in row_counts:
                    key = str(int(code))
                    counts[key] += int(count)
                    if key in row_bounds_by_code:
                        row_bounds_by_code[key][1] = y + 1
                    else:
                        row_bounds_by_code[key] = [y, y + 1]
            offsets.append(offsets[-1] + len(ends))
            current = next(iterator, None)
            y += 1
        if current is not None:
            raise ValueError("assignment row outside the grid")
    # Reaching this limit requires writing over four billion runs, which is
    # impractical in tests.
    if offsets[-1] >= 2**32:  # pragma: no cover
        raise ValueError("run offsets exceed the u32 representation")
    write_row_index(directory, grid.height, first_row, offsets)
    report: LayerReport = {
        "directory": str(directory.resolve()),
        "assigned_bounds": assigned_bounds,
        "grid": {"width": grid.width, "height": grid.height, "step": grid.step},
        "counts": dict(counts),
        "row_bounds_by_code": row_bounds_by_code,
        "run_count": offsets[-1],
    }
    write_json(directory / "report.json", report)
    return report


@njit(cache=True)
def _nonzero_spans_in_window(values: np.ndarray, first_column: int) -> np.ndarray:
    """Collect nonzero runs in a window whose columns are in map order.

    Args:
        values: One-dimensional array of integer codes or Boolean mask values.
        first_column: Global column of the window's first cell.

    Returns:
        An array of (first column, exclusive end, code) spans.
    """
    spans = np.empty((len(values), 3), dtype=np.int64)
    count = run_start = run_code = 0
    for column, value in enumerate(values):
        if value != run_code:
            if run_code:
                spans[count] = first_column + run_start, first_column + column, run_code
                count += 1
            run_start, run_code = column, int(value)
    if run_code:
        spans[count] = first_column + run_start, first_column + len(values), run_code
        count += 1
    # A sparse row should not retain the full window allocation.
    return spans[:count].copy()


def column_spans(values: np.ndarray, first: int, end: int, width: int) -> np.ndarray:
    """Convert one possibly wrapped row of values to nonzero runs.

    Args:
        values: 1-D cell values in the window's traversal order.
        first: First unwrapped column.
        end: Exclusive end of the window.
        width: Number of columns in the full grid.

    Returns:
        Sorted (first, end, value) records with zero-valued runs omitted.
    """
    parts = []
    offset = 0
    for left, right in column_windows(first, end, width):
        stop = offset + right - left
        parts.append(_nonzero_spans_in_window(values[offset:stop], left))
        offset = stop
    # A wrapped window visits the right edge of the map first.
    return parts[0] if len(parts) == 1 else np.concatenate(parts[::-1])


def patch_rows(
    values: np.ndarray, bounds: tuple[int, int, int, int], grid: Grid
) -> Iterator[tuple[int, np.ndarray]]:
    """Convert a rectangular block of codes to sparse row spans.

    Args:
        values: Two-dimensional array of codes. Omit cells with code zero.
        bounds: (first_column, end_column, first_row, end_row). An end column
            past the grid width wraps to column zero.
        grid: Complete grid containing the patch.

    Yields:
        (row, spans) in row order. Each span is (first_column, end_column, code).

    Raises:
        ValueError: Array dimensions differ from the window dimensions.
    """
    x0, x1, y0, y1 = bounds
    if values.shape != (y1 - y0, x1 - x0):
        raise ValueError("assignment dimensions differ from its bounds")
    for y, row in enumerate(values, y0):
        records = column_spans(row, x0, x1, grid.width)
        if len(records):
            yield y, records
