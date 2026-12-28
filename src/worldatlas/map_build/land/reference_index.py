"""Group reference runs by tile in one sequential scratch file."""

import hashlib
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from itertools import groupby
from pathlib import Path
from typing import NamedTuple

import numpy as np

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.rle import open_mapped_array
from worldatlas.map_build.core.tiles import (
    split_runs_into_tile_columns,
    tile_order_and_splits,
)
from worldatlas.map_build.execution.control import check_cancelled


class ShoreReferenceIndex(NamedTuple):
    """Locate each occupied tile's contiguous slice of shore runs."""

    path: Path
    offsets: np.ndarray
    side: int
    digest: bytes

    @contextmanager
    def open_runs(self, grid: Grid) -> Iterator[np.ndarray]:
        """Map the verified temporary shore file for one assignment.

        Args:
            grid: Grid shared by the reference and query cells.

        Yields:
            Rows of (map row, first column, exclusive end, owner ID).

        Raises:
            ValueError: The file changed or contains cells outside the map.
        """
        with open_mapped_array(self.path, "<u4") as data:
            if hashlib.sha256(data).digest() != self.digest:
                raise ValueError("reference shore file changed")
            runs = data.reshape(-1, 4)
            if runs[:, 0].max() >= grid.height or runs[:, 2].max() > grid.width:
                raise ValueError("reference runs outside grid")
            yield runs


def build_reference_index(
    rows: Iterable[tuple[int, np.ndarray]],
    directory: Path | str,
    *,
    tile_side_cells: int = 32,
) -> ShoreReferenceIndex:
    """Write tile-ordered runs once and keep their offsets in memory.

    Args:
        rows: Increasing map rows with nonempty arrays of (first column,
            exclusive end column, owner ID) records.
        directory: New temporary directory for the duration of the search.
        tile_side_cells: Side length of a reference tile in cells.

    Returns:
        A file of uint32 runs and one start offset per tile plus the final end.

    Raises:
        ValueError: The tile size or a record is invalid, or there are no shores.
    """
    if tile_side_cells <= 0:
        raise ValueError("reference tiles need a positive side length")
    path = Path(directory) / "runs.u32le"
    path.parent.mkdir()
    digest = hashlib.sha256()
    offsets = [np.array([0], dtype=np.int64)]
    # Sort several tile rows together. End each batch at a tile boundary so
    # every run for a given tile is contiguous, even across sparse map rows.
    tile_rows_per_batch = 32
    batch_height = tile_side_cells * tile_rows_per_batch
    with path.open("wb") as stream:
        for _, batch in groupby(rows, key=lambda item: item[0] // batch_height):
            check_cancelled()
            numbers, records = zip(*batch)
            y = np.repeat(
                np.asarray(numbers, dtype=np.int64), [len(r) for r in records]
            )
            starts, ends, owners = np.concatenate(records).T
            if (
                np.any(y < 0)
                or np.any(y >= 2**32)
                or np.any(starts < 0)
                or np.any(ends > np.iinfo(np.uint32).max)
                or np.any(starts >= ends)
                or np.any(owners <= 0)
                or np.any(owners > np.iinfo(np.uint32).max)
            ):
                raise ValueError("invalid reference runs")
            pieces = split_runs_into_tile_columns(starts, ends, tile_side_cells)
            source = pieces.source_run_indices
            row = y[source]
            # Reserve the low 32 bits for the tile column so rows sort first.
            tile_rows = (row % batch_height) // tile_side_cells
            keys = (tile_rows << 32) | pieces.tile_columns
            order, splits = tile_order_and_splits(keys)
            offsets.append(offsets[-1][-1] + np.r_[splits, len(order)])
            runs = np.column_stack(
                (row, pieces.starts, pieces.ends, owners[source])
            ).astype("<u4")[order]
            digest.update(runs)
            stream.write(runs)
    if len(offsets) == 1:
        raise ValueError("reference index has no owned shore runs")
    return ShoreReferenceIndex(
        path, np.concatenate(offsets), tile_side_cells, digest.digest()
    )
