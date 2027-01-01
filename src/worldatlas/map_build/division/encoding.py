"""Encode entity ownership and physical class only when packaging a map grid."""

from collections.abc import Iterator, Mapping
from pathlib import Path

import numpy as np
from numba import njit

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import LayerReport, write_run_rows
from worldatlas.map_build.core.physical_codes import LAND_CELL_CODE
from worldatlas.map_build.core.rle import open_grid
from worldatlas.map_build.inputs.selection_types import PhysicalClass


@njit(cache=True, boundscheck=True)
def _encode_row(
    physical_ends: np.ndarray,
    physical_codes: np.ndarray,
    owner_ends: np.ndarray,
    owner_entity_ids: np.ndarray,
    sorted_entity_ids: np.ndarray,
    codes_by_class: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Walk the physical and ownership runs together and encode each overlap.

    For one owner with land code 3 and water code 4, a row of three land
    cells and two water cells has run ends [3, 5] and map codes [3, 4].

    Args:
        physical_ends: Exclusive end columns of the physical runs.
        physical_codes: Land or water code for each physical run.
        owner_ends: Exclusive end columns of the ownership runs.
        owner_entity_ids: Owner ID for each ownership run, or zero if unassigned.
        sorted_entity_ids: Owners with at least one map code.
        codes_by_class: (owners, 2) array with columns for land and water,
            in that order. A missing binding has value -1.

    Returns:
        Matching uint32 arrays of exclusive end columns and map codes.

    Raises:
        KeyError: An assigned run is missing its (owner ID, physical class) code.
    """
    # Each overlap ends at a run boundary in one or both inputs.
    capacity = len(physical_ends) + len(owner_ends)
    encoded_ends = np.empty(capacity, dtype=np.uint32)
    encoded_codes = np.empty(capacity, dtype=np.uint32)
    encoded_count = physical_run = 0
    for owner_run, entity_id in enumerate(owner_entity_ids):
        land_code = water_code = 0
        if entity_id:
            owner_index = np.searchsorted(sorted_entity_ids, entity_id)
            if (
                owner_index < len(sorted_entity_ids)
                and sorted_entity_ids[owner_index] == entity_id
            ):
                land_code, water_code = codes_by_class[owner_index]
            else:
                land_code = water_code = -1

        owner_end = owner_ends[owner_run]
        while True:
            physical_end = physical_ends[physical_run]
            is_land = physical_codes[physical_run] == LAND_CELL_CODE
            map_code = land_code if is_land else water_code
            if map_code == -1:
                raise KeyError(int(entity_id), "land" if is_land else "water")
            encoded_ends[encoded_count] = min(owner_end, physical_end)
            encoded_codes[encoded_count] = map_code
            encoded_count += 1
            if physical_end <= owner_end:
                physical_run += 1
            if owner_end <= physical_end:
                break
    return encoded_ends[:encoded_count], encoded_codes[:encoded_count]


def encode(
    grid: Grid,
    physical_directory: Path | str,
    ownership_directory: Path | str,
    map_codes_by_entity_and_class: Mapping[tuple[int, PhysicalClass], int],
    directory: Path | str,
) -> LayerReport:
    """Write the final grid of map codes from ownership and physical class.

    An unassigned cell has entity ID 0 and is written with map code 0.

    Args:
        grid: Dimensions shared by both inputs.
        physical_directory: Grid of land and water codes.
        ownership_directory: Grid of entity IDs.
        map_codes_by_entity_and_class: Map code for each (entity ID, "land" or
            "water") pair. For example, (17, "land") can map to code 80.
        directory: New directory for the encoded row-run files.

    Returns:
        Layer report with bounds, dimensions and cell counts by map code.

    Raises:
        ValueError: An assigned run has no map code for its owner and class.
    """
    entity_ids = sorted({entity_id for entity_id, _ in map_codes_by_entity_and_class})
    sorted_entity_ids = np.asarray(entity_ids, dtype=np.uint32)
    codes_by_class = np.asarray(
        [
            (
                map_codes_by_entity_and_class.get((entity_id, "land"), -1),
                map_codes_by_entity_and_class.get((entity_id, "water"), -1),
            )
            for entity_id in entity_ids
        ],
        dtype=np.int64,
    ).reshape(-1, 2)
    with (
        open_grid(physical_directory, grid) as physical,
        open_grid(ownership_directory, grid) as ownership,
    ):

        def rows() -> Iterator[tuple[int, np.ndarray, np.ndarray]]:
            """Encode matching runs of land or water and entity IDs one row at a time.

            Yields:
                (row, ends, codes) with one uint32 array for each run field.
            """
            for row_index in ownership.stored_rows:
                try:
                    run_ends, map_codes = _encode_row(
                        *physical.row(row_index),
                        *ownership.row(row_index),
                        sorted_entity_ids,
                        codes_by_class,
                    )
                except KeyError as error:
                    missing_entity_id, missing_physical_class = error.args
                    raise ValueError(
                        f"row {row_index} has no map code for entity "
                        f"{missing_entity_id} ({missing_physical_class})"
                    ) from error
                yield row_index, run_ends, map_codes

        return write_run_rows(directory, grid, rows(), trim_empty_rows=True)
