"""Read, complete and align rows in little-endian row-run grids."""

from __future__ import annotations

from collections.abc import Generator, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import accumulate
from mmap import ACCESS_READ, ACCESS_WRITE, mmap
from os import fstat
from pathlib import Path
from typing import Literal

import numpy as np
from numba import njit
from numba.extending import register_jitable
from numpy.typing import ArrayLike

from worldatlas.map_build.core.grid import Grid

ROW_WINDOW_INDEX = "row-window.u32le"


def concatenate_uint32_parts(parts: Sequence[np.ndarray]) -> np.ndarray:
    """Join the arrays that make up one run field.

    Args:
        parts: One-dimensional integer arrays in output order.

    Returns:
        One uint32 array, empty if there are no parts.
    """
    if not parts:
        return np.empty(0, dtype=np.uint32)
    return np.concatenate(parts, dtype=np.uint32)


def dense_run_ends(values: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Find runs of equal values in a two-dimensional grid block.

    Returns:
        Row and exclusive end column for every run in row-major order.
    """
    last = np.empty(values.shape, dtype=bool)
    last[:, -1] = True
    np.not_equal(values[:, :-1], values[:, 1:], out=last[:, :-1])
    # Scan contiguous bytes and calculate coordinates only at run ends.
    rows, columns = np.unravel_index(np.flatnonzero(last), last.shape)
    return rows, columns + 1


def merge_adjacent_runs(
    ends: np.ndarray, codes: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Represent adjacent runs with the same code as one run.

    Args:
        ends: One-dimensional array of exclusive run end columns.
        codes: Matching one-dimensional array of codes. The row has at least one run.

    Returns:
        Two arrays with only the last end for each consecutive code.
    """
    last_in_run = np.empty(len(codes), dtype=bool)
    last_in_run[:-1] = codes[:-1] != codes[1:]
    last_in_run[-1] = True
    return ends[last_in_run], codes[last_in_run]


@njit(cache=True)
def nonzero_row_spans(run_ends: np.ndarray, run_values: np.ndarray) -> np.ndarray:
    """Convert a full row to spans with the zero gaps omitted.

    Args:
        run_ends: One-dimensional array of exclusive end columns. The first
            run starts at column zero.
        run_values: Matching one-dimensional array of codes.

    Returns:
        An N-by-3 uint32 array of (first column, exclusive end, code) in
        column order. Ends [2, 6, 8] and codes [0, 7, 0] give [[2, 6, 7]].

    Raises:
        ValueError: The number of run ends differs from the number of codes.
    """
    if len(run_ends) != len(run_values):
        raise ValueError("each run end must have exactly one code")
    spans = np.empty((np.count_nonzero(run_values), 3), dtype=np.uint32)
    start = index = 0
    for end, code in zip(run_ends, run_values):
        if code:
            spans[index, 0] = start
            spans[index, 1] = end
            spans[index, 2] = code
            index += 1
        start = end
    return spans


@register_jitable
def edge_contacts(
    row: int,
    first: int,
    stop: int,
    width: int,
    first_row: int,
    offsets: np.ndarray,
    starts: np.ndarray,
    ends: np.ndarray,
) -> Iterator[tuple[int, int, int]]:
    """Find indexed runs that share an edge with one horizontal span.

    Args:
        row: Global row of the span.
        first: First column of the span.
        stop: Exclusive end column of the span.
        width: Number of columns around the world.
        first_row: First global row of the indexed runs.
        offsets: Run offsets per indexed row, including the final stop.
        starts: First columns of the indexed runs in map order.
        ends: Exclusive end columns of those runs.

    Yields:
        Neighbour run index and the touching columns [start, end) on the
        input span. Each shared edge counts once, including across 180°.
    """
    west = (first - 1) % width
    east = stop % width
    # Translate the neighbour's columns back to the input side of the edge.
    for y, left, right, shift in (
        (row, west, west + 1, first - west),
        (row, east, east + 1, stop - 1 - east),
        (row - 1, first, stop, 0),
        (row + 1, first, stop, 0),
    ):
        index = y - first_row
        if index < 0 or index + 1 >= len(offsets):
            continue
        begin = np.int64(offsets[index])
        limit = np.int64(offsets[index + 1])
        run = begin + np.searchsorted(ends[begin:limit], left, side="right")
        while run < limit and starts[run] < right:
            yield (
                int(run),
                max(left, starts[run]) + shift,
                min(right, ends[run]) + shift,
            )
            run += 1


def rows_from_spans(spans: np.ndarray) -> Iterator[tuple[int, np.ndarray]]:
    """Group ordered spans without copying their cell data.

    Args:
        spans: An N-by-4 array of (row, start, exclusive end, code) in map order.

    Yields:
        Each occupied row number and its (start, exclusive end, code) spans.
    """
    if not len(spans):
        return
    rows = spans[:, 0]
    for group in np.split(spans, np.flatnonzero(rows[1:] != rows[:-1]) + 1):
        yield int(group[0, 0]), group[:, 1:]


def row_intervals(rows: Iterable[tuple[int, np.ndarray]]) -> np.ndarray:
    """Collect the positions of sparse runs across rows.

    Args:
        rows: Row numbers paired with arrays of (start, exclusive end, code).

    Returns:
        An N-by-3 array of (row, start, exclusive end) in input order.
        Signed indices allow looking up neighbors left of column zero.
    """
    parts = list(rows)
    intervals = np.empty((sum(len(spans) for _, spans in parts), 3), dtype=np.int64)
    first = 0
    for y, spans in parts:
        stop = first + len(spans)
        intervals[first:stop, 0] = y
        intervals[first:stop, 1:] = spans[:, :2]
        first = stop
    return intervals


@njit(cache=True, inline="always")
def _append_row_run(
    ends: np.ndarray,
    codes: np.ndarray,
    run_count: int,
    end_column: int,
    code: int,
) -> int:
    """Append a run or extend the previous run when it has the same code.

    Args:
        ends: Output array for exclusive end columns.
        codes: Output array for matching cell codes.
        run_count: Number of runs already written.
        end_column: Exclusive end of the run to add.
        code: Cell code for the run to add.

    Returns:
        Number of runs after the update.
    """
    if run_count and codes[run_count - 1] == code:
        ends[run_count - 1] = end_column
        return run_count
    ends[run_count] = end_column
    codes[run_count] = code
    return run_count + 1


@njit(cache=True, boundscheck=True)
def _complete_row_from_records(
    width: int, records: np.ndarray, minimum_code: int
) -> tuple[np.ndarray, np.ndarray]:
    """Check each span and append the intervening gaps and runs in order.

    Args:
        width: Number of columns in the row.
        records: (N, 3) array of (start column, exclusive end column, code).
        minimum_code: Minimum code permitted in the supplied spans.

    Returns:
        Matching uint32 arrays of exclusive end columns and codes.

    Raises:
        ValueError: A span is out of order or has invalid columns or code.
    """
    # At most one gap comes before each span, plus a trailing gap.
    ends = np.empty(2 * len(records) + 1, dtype=np.uint32)
    codes = np.empty_like(ends)
    run_count = column = 0
    for start, end, code in records:
        if (
            start < column
            or start >= end
            or end > width
            or not minimum_code <= code < 2**32
        ):
            raise ValueError("invalid row span order, column bounds or code")
        if start > column:
            run_count = _append_row_run(ends, codes, run_count, start, 0)
        run_count = _append_row_run(ends, codes, run_count, end, code)
        column = end
    if column < width:
        run_count = _append_row_run(ends, codes, run_count, width, 0)
    return ends[:run_count], codes[:run_count]


def empty_row(width: int) -> tuple[np.ndarray, np.ndarray]:
    """Represent an unassigned row with a single zero run.

    Args:
        width: Number of columns in the row.

    Returns:
        One exclusive end column and its zero code as uint32 arrays.
    """
    return np.array([width], dtype=np.uint32), np.array([0], dtype=np.uint32)


def complete_row(
    width: int,
    spans: np.ndarray,
    *,
    minimum_code: Literal[0, 1] = 0,
) -> tuple[np.ndarray, np.ndarray]:
    """Fill uncovered columns with zero and merge adjacent equal codes.

    Args:
        width: Number of columns in the row.
        spans: Ordered N-by-3 array of (first column, exclusive end, code).
        minimum_code: Use 0 when spans can carry code zero or 1 when
            each supplied span must claim cells. Gaps always get code zero.

    Returns:
        Two one-dimensional uint32 arrays of exclusive run ends and codes.
        For width 6, spans (1, 3, 7) and (3, 5, 7) give ends [1, 5, 6]
        with codes [0, 7, 0].

    Raises:
        ValueError: Spans are malformed, overlap, are out of order, extend past
            the row, or contain a code outside the permitted uint32 range.
    """
    if (
        not isinstance(spans, np.ndarray)
        or spans.ndim != 2
        or spans.shape[1] != 3
        or not np.issubdtype(spans.dtype, np.integer)
    ):
        raise ValueError("row spans must be an N-by-3 integer array")
    return _complete_row_from_records(width, spans, minimum_code)


@dataclass(frozen=True)
class RowRunGrid:
    """Read cell values such as land, water, or owner IDs from saved rows.

    ``grid`` describes where the cells sit on the map. ``row_index`` locates
    each saved row in ``runs``, where each run holds one value for a stretch
    of columns. Use full-map row and column numbers to read the values.
    Rows outside the saved window read as zeros.
    """

    grid: Grid
    row_index: RowRunIndex
    runs: np.ndarray

    @property
    def stored_rows(self) -> range:
        """Return the global row range covered by the saved offsets."""
        return range(self.row_index.first_row, self.row_index.end_row)

    @property
    def is_full_mask(self) -> bool:
        """Check whether a binary membership mask includes every map cell.

        Saved rows merge adjacent equal values and each stored row has at
        least one run. A full mask has one run of ones per grid row.
        """
        return (
            self.stored_rows == range(self.grid.height)
            and self.runs.size == 2 * self.grid.height
            and bool(np.all(self.runs[::2] == self.grid.width))
            and bool(np.all(self.runs[1::2] == 1))
        )

    def row(self, y: int) -> tuple[np.ndarray, np.ndarray]:
        """Read one row's runs, using zero for rows outside the saved window.

        Args:
            y: Global row number within the grid.

        Returns:
            Matching 1-D uint32 arrays of exclusive end columns and codes.
            For example, ([3, 5], [17, 1]) gives three cells with code 17
            followed by two cells with code 1.

        Raises:
            ValueError: Run ends are out of order or fail to cover the row.
        """
        stored_runs = self.row_index.run_slice(y)
        if stored_runs.start == stored_runs.stop:
            return empty_row(self.grid.width)
        first, stop = 2 * stored_runs.start, 2 * stored_runs.stop
        ends = self.runs[first:stop:2]
        codes = self.runs[first + 1 : stop : 2]
        if ends[0] <= 0 or ends[-1] != self.grid.width or np.any(ends[1:] <= ends[:-1]):
            raise ValueError("invalid row-run row")
        return ends, codes

    def crop(self, y: int, x0: int, x1: int) -> np.ndarray:
        """Expand part of one row to a code per cell.

        Args:
            y: Global row number.
            x0: First unwrapped column.
            x1: Exclusive end column. It may cross the longitude seam.

        Returns:
            A uint32 array with x1 - x0 codes in column order.

        Raises:
            ValueError: The window or row-run records are invalid.
        """
        width = self.grid.width
        if not (0 <= y < self.grid.height and 0 < x1 - x0 <= width):
            raise ValueError("invalid crop")
        return expand_run_window(self.row(y), x0, x1, width)


@njit(cache=True, boundscheck=True)
def expand_run_window(
    row_runs: tuple[np.ndarray, np.ndarray],
    first_column: int,
    end_column: int,
    width: int,
) -> np.ndarray:
    """Expand a window of an already-read row of runs to one value per cell.

    Args:
        row_runs: Exclusive run end columns and matching uint32 values.
        first_column: First unwrapped column.
        end_column: Exclusive end column. The window is at most one map row wide.
        width: Full row width in cells.

    Returns:
        A uint32 array of length end_column - first_column in window order.
        For width 8, the window [7, 10) reads columns 7, 0, and 1, in order.
    """
    run_ends, run_values = row_runs
    values = np.empty(end_column - first_column, dtype=np.uint32)
    column = first_column % width
    run = np.searchsorted(run_ends, column, side="right")
    written = 0
    while written < len(values):
        count = min(int(run_ends[run]) - column, len(values) - written)
        values[written : written + count] = run_values[run]
        written += count
        column += count
        if column == width:
            # Keep filling the window from the first run after the longitude seam.
            column = run = 0
        else:
            run += 1
    return values


@njit(cache=True, boundscheck=True)
def _union_run_ends(
    packed_ends: np.ndarray, row_offsets: np.ndarray, width: int
) -> np.ndarray:
    """Merge the sorted end columns from every row into one set of cuts.

    Args:
        packed_ends: End columns from all rows, concatenated in input order.
        row_offsets: Index of each row's first run, followed by the total.
        width: Number of columns in every row.

    Returns:
        Sorted unique int64 columns, including column zero and width.
        For packed ends [2, 5, 3, 5] with offsets [0, 2, 4], return
        [0, 2, 3, 5].
    """
    merged_ends = np.empty(len(packed_ends) + 1, dtype=np.int64)
    next_ends = np.empty_like(merged_ends)
    merged_ends[0], merged_ends[1] = 0, width
    merged_end_count = 2
    for first_run, end_run in zip(row_offsets[:-1], row_offsets[1:]):
        if end_run - first_run == 1:
            # A row with one run has no interior boundaries.
            continue
        merged_end_index = next_end_count = 0
        for end_column in packed_ends[first_run:end_run]:
            # Copy earlier boundaries, then write the new boundary once even
            # if a previous row already supplied it.
            while (
                merged_end_index < merged_end_count
                and merged_ends[merged_end_index] < end_column
            ):
                next_ends[next_end_count] = merged_ends[merged_end_index]
                next_end_count += 1
                merged_end_index += 1
            next_ends[next_end_count] = end_column
            next_end_count += 1
            if (
                merged_end_index < merged_end_count
                and merged_ends[merged_end_index] == end_column
            ):
                merged_end_index += 1
        # Every row ends at width, so we've reached the end of both lists.
        merged_ends, next_ends = next_ends, merged_ends
        merged_end_count = next_end_count
    return merged_ends[:merged_end_count]


@njit(cache=True, boundscheck=True)
def _align_row_codes(
    interval_starts: np.ndarray, run_ends: np.ndarray, codes: np.ndarray
) -> np.ndarray:
    """Read each shared interval's code from one original row.

    Args:
        interval_starts: Sorted start columns of the shared intervals.
        run_ends: Sorted exclusive end columns of the original row's runs.
        codes: One code per run in the original row.

    Returns:
        Codes in shared interval order, with the original codes' dtype.
    """
    aligned = np.empty(len(interval_starts), dtype=codes.dtype)
    run = 0
    for interval, start_column in enumerate(interval_starts):
        while run_ends[run] <= start_column:
            run += 1
        aligned[interval] = codes[run]
    return aligned


def overlay(
    *rows: tuple[np.ndarray, np.ndarray],
) -> tuple[np.ndarray, np.ndarray, list[np.ndarray]]:
    """Split rows wherever any input changes value.

    Args:
        rows: One or more full rows as (strictly increasing exclusive end
            columns, values) arrays.

    Returns:
        (starts, ends, aligned_values). Each input gets a value per shared
        interval. For example, runs ending at [2, 5] and [3, 5] produce
        [0, 2), [2, 3), and [3, 5).

    Raises:
        ValueError: There are no input rows or their widths differ.
    """
    if not rows:
        raise ValueError("an overlay needs at least one row")
    if not len(rows[0][0]):
        raise ValueError("overlay rows must cover at least one column")
    width = int(rows[0][0][-1])
    if any(not len(ends) or int(ends[-1]) != width for ends, _ in rows):
        raise ValueError("overlay rows have different widths")
    # Offsets let the compiled merge find each row inside one flat array.
    packed_ends = np.concatenate([ends for ends, _ in rows], dtype=np.int64)
    row_offsets = np.fromiter(
        accumulate((len(ends) for ends, _ in rows), initial=0), dtype=np.intp
    )
    cuts = _union_run_ends(packed_ends, row_offsets, width)
    starts, ends = cuts[:-1], cuts[1:]
    values = [_align_row_codes(starts, stops, codes) for stops, codes in rows]
    return starts, ends, values


@contextmanager
def open_mapped_array(
    path: Path, dtype: Literal["<u4", "<u8"], *, writable: bool = False
) -> Generator[np.ndarray]:
    """Open a file as an array of little-endian unsigned integers.

    Args:
        path: File containing the integers.
        dtype: NumPy format for 4-byte or 8-byte integers.
        writable: Allow edits and flush them to the file on successful exit.

    Yields:
        A 1-D NumPy array backed by the file, or an empty array for an empty
        file. Use the array and any slices only within the context.

    Raises:
        ValueError: The file ends partway through an integer.
    """
    with path.open("r+b" if writable else "rb") as stream:
        size = fstat(stream.fileno()).st_size
        count, remainder = divmod(size, np.dtype(dtype).itemsize)
        if remainder:
            raise ValueError(f"incomplete integer stream: {path}")
        if not count:
            # The operating system cannot map a zero-length file.
            empty = np.empty(0, dtype=dtype)
            empty.setflags(write=writable)
            yield empty
            return
        with mmap(
            stream.fileno(), size, access=ACCESS_WRITE if writable else ACCESS_READ
        ) as mapping:
            yield np.ndarray((count,), dtype=dtype, buffer=mapping)
            if writable:
                mapping.flush()


def row_index_path(directory: Path | str) -> Path:
    """Find the row index for a full layer or a saved window of rows.

    Args:
        directory: Directory containing the layer's row-run files.

    Returns:
        Path to the full or windowed row index.
    """
    directory = Path(directory)
    window = directory / ROW_WINDOW_INDEX
    return window if window.is_file() else directory / "rows.u32le"


@dataclass(frozen=True)
class RowRunIndex:
    """Locate row runs using a saved range of global rows."""

    first_row: int
    offsets: np.ndarray

    def trimmed(self) -> RowRunIndex:
        """Keep offsets only from the first occupied row through the last.

        Returns:
            A row index in global coordinates. Equal adjacent offsets mark
            empty rows. An empty grid has one offset and starts at row zero.
        """
        run_count = int(self.offsets[-1])
        if run_count == 0:
            return RowRunIndex(0, self.offsets[:1].copy())
        first = int(np.searchsorted(self.offsets, 0, side="right")) - 1
        last = int(np.searchsorted(self.offsets, run_count))
        return RowRunIndex(
            self.first_row + first, self.offsets[first : last + 1].copy()
        )

    @property
    def end_row(self) -> int:
        """Return the exclusive global end row of the saved range."""
        return self.first_row + len(self.offsets) - 1

    def run_slice(self, row: int) -> slice:
        """Return the run indices for one global row.

        Args:
            row: Global row number.

        Returns:
            Slice into the run array. Omitted rows return an empty slice.
        """
        local_row = row - self.first_row
        if not 0 <= local_row < len(self.offsets) - 1:
            return slice(0, 0)
        return slice(int(self.offsets[local_row]), int(self.offsets[local_row + 1]))

    def rows_for_runs(self, run_indices: ArrayLike) -> np.ndarray:
        """Translate run indices to global row numbers.

        Args:
            run_indices: Run positions in the file as a scalar or array.

        Returns:
            Integer array of row numbers with the same shape as the input.
        """
        return np.asarray(
            np.searchsorted(self.offsets, run_indices, side="right")
            + (self.first_row - 1)
        )


def write_row_index(
    directory: Path, grid_height: int, first_row: int, offsets: ArrayLike
) -> None:
    """Save row offsets and include the first row when saving a window.

    Args:
        directory: Existing output directory.
        grid_height: Height of the whole grid.
        first_row: Global number of the first saved row.
        offsets: First run per saved row, plus the final run count.
    """
    row_offsets = np.asarray(offsets, dtype="<u4")
    if first_row or len(row_offsets) != grid_height + 1:
        np.concatenate((np.array([first_row], dtype="<u4"), row_offsets)).tofile(
            directory / ROW_WINDOW_INDEX
        )
    else:
        row_offsets.tofile(directory / "rows.u32le")


@contextmanager
def open_row_index(directory: Path, grid_height: int) -> Generator[RowRunIndex]:
    """Map the row index and recover the first saved global row.

    Args:
        directory: Layer directory containing the row index.
        grid_height: Height of the whole grid.

    Yields:
        First row and mapped offsets. Read the offsets while the context is open.

    Raises:
        ValueError: The index is incomplete or the saved range is outside the grid.
    """
    path = row_index_path(directory)
    with open_mapped_array(path, "<u4") as offsets:
        first_row = 0
        if path.name == ROW_WINDOW_INDEX:
            if len(offsets) < 2:
                raise ValueError("row window is missing its start row or offsets")
            first_row, offsets = int(offsets[0]), offsets[1:]
        elif len(offsets) != grid_height + 1:
            raise ValueError("row-run stream row count does not match the grid")
        index = RowRunIndex(first_row, offsets)
        if index.end_row > grid_height:
            raise ValueError("row window extends past the grid")
        yield index


@contextmanager
def open_grid(directory: Path | str, grid: Grid) -> Generator[RowRunGrid]:
    """Open a global grid or a saved window in global row coordinates.

    For example, a compact index containing [3, 0, 2, 3, 5] starts at
    global row 3. The four offsets give rows 3, 4, and 5 two, one, and
    two runs, respectively. The runs stay in the separate runs.u32le file.

    Args:
        directory: Layer directory with a row index and runs.u32le.
        grid: Dimensions of the complete grid.

    Yields:
        A row-run grid backed by the saved uint32 offsets and runs. Use
        it only while the context is open. Omitted rows read as zero.

    Raises:
        ValueError: The streams have incomplete values or invalid offsets.
    """
    directory = Path(directory)
    with (
        open_row_index(directory, grid.height) as index,
        open_mapped_array(directory / "runs.u32le", "<u4") as runs,
    ):
        rows = index.offsets
        if (
            len(runs) % 2
            or rows[0] != 0
            or int(rows[-1]) != len(runs) // 2
            or np.any(rows[1:] <= rows[:-1])
        ):
            raise ValueError('invalid row-run stream offsets')
        yield RowRunGrid(grid, index, runs)
