"""Find the shortest WGS84 distance between horizontal runs of cells.

The calculation compares possible column gaps, which avoids walking every
pair of cells. Longitude wraps at the edges of the grid.
"""

import math

import numpy as np
from numba import njit
from numpy.typing import ArrayLike

from worldatlas.geodesy.wgs84 import MIN_RADIUS, geodesic_distances

# At 20,000 km, one float64 step is about 4 nm. PROJ documents geodesic
# errors under 15 nm (https://proj.org/en/stable/geodesic.html#background).
# One millimetre also leaves room for rounding in the coordinate and
# spherical-bound calculations. This margin only widens the search.
DISTANCE_BOUND_ROUNDING_METRES = 0.001

# Near opposite points, a longer arc barely increases the straight-line gap.
# Use 32 floating-point steps at the maximum chord length of 2 as a rounding
# margin. This only keeps extra candidates for the WGS84 distance check.
CHORD_BOUND_ROUNDING = 32 * math.ulp(2.0)


@njit(cache=True)
def wrapped_column_gap(
    first_start: int | np.ndarray,
    first_end: int | np.ndarray,
    second_start: int | np.ndarray,
    second_end: int | np.ndarray,
    width: int,
) -> int | np.ndarray:
    """Find the smallest column gap between the cell centers in two runs.

    Args:
        first_start: Inclusive start column of the first run.
        first_end: Exclusive end column of the first run.
        second_start: Inclusive start column of the second run.
        second_end: Exclusive end column of the second run.
        width: Number of columns in one full turn. The ends of each run
            are within that turn. Columns can also be matching signed arrays.

    Returns:
        The shortest gap in columns, wrapping at the seam. Overlapping runs
        have a gap of zero. Runs [0, 2) and [7, 8) on an 8-column grid have
        a gap of one because columns 0 and 7 are next to each other.
    """
    second_after_first = second_start - (first_end - 1)
    first_after_second = first_start - (second_end - 1)
    direct = np.maximum(0, np.maximum(second_after_first, first_after_second))
    wrapped = width + np.minimum(second_after_first, first_after_second)
    return np.minimum(direct, wrapped)


def best_reference_run_match(
    query_row: int,
    first_column: int,
    end_column: int,
    reference_runs: ArrayLike,
    grid_width: int,
    north: float = 90.0,
    *,
    distance_upper_bound: float,
) -> tuple[float, int] | None:
    """Find the closest measured shore match for one query run.

    For fixed latitudes, reducing the wrapped longitude gap cannot lengthen
    the shortest path. Each reference run therefore needs only its smallest
    possible gap. A lower bound skips runs that cannot improve the result.

    Args:
        query_row: Map row of the query run.
        first_column: Inclusive start column of the query run.
        end_column: Exclusive end column of the query run.
        reference_runs: N-by-4 array of (row, start column, exclusive end
            column, owner entity ID).
        grid_width: Number of columns in one full turn.
        north: Latitude of the grid's top edge in degrees.
        distance_upper_bound: Finite distance bound in metres used for pruning.

    Returns:
        The closest measured (distance in metres, owner entity ID), or None
        when no runs need measuring. The lower owner ID wins an exact tie.

    Raises:
        ValueError: A run, record shape, latitude, or distance is invalid.
    """
    if not (
        type(grid_width) is int
        and grid_width >= 2
        and all(type(index) is int for index in (query_row, first_column, end_column))
        and 0 <= first_column < end_column <= grid_width
        and query_row >= 0
        and math.isfinite(distance_upper_bound)
        and distance_upper_bound >= 0
    ):
        raise ValueError("invalid runs")
    runs = np.asarray(reference_runs)
    if not len(runs):
        return None
    if runs.ndim != 2 or runs.shape[1] != 4:
        raise ValueError("invalid records")
    reference_rows, reference_starts, reference_ends, owner_entity_ids = runs.astype(
        np.int64
    ).T
    if (
        np.any(reference_rows < 0)
        or np.any(reference_starts < 0)
        or np.any(reference_starts >= reference_ends)
        or np.any(reference_ends > grid_width)
        or np.any((owner_entity_ids <= 0) | (owner_entity_ids >= 2**32))
    ):
        raise ValueError("invalid runs")
    step = 360 / grid_width
    query_latitude = north - (query_row + 0.5) * step
    reference_latitudes = north - (reference_rows + 0.5) * step
    if abs(query_latitude) > 90 or np.any(np.abs(reference_latitudes) > 90):
        raise ValueError("invalid latitude")
    column_gaps = np.asarray(
        wrapped_column_gap(
            first_column, end_column, reference_starts, reference_ends, grid_width
        )
    )
    longitude_gaps = np.deg2rad(column_gaps * step)
    query_latitude_radians = math.radians(query_latitude)
    reference_latitudes_radians = np.deg2rad(reference_latitudes)
    cos_query = math.cos(query_latitude_radians)
    sin_query = math.sin(query_latitude_radians)
    cos_reference = np.cos(reference_latitudes_radians)
    sin_reference = np.sin(reference_latitudes_radians)
    cos_gap = np.cos(longitude_gaps)
    east = cos_reference * np.sin(longitude_gaps)
    northward = cos_query * sin_reference - sin_query * cos_reference * cos_gap
    dot_product = sin_query * sin_reference + cos_query * cos_reference * cos_gap
    angles = np.arctan2(np.hypot(east, northward), dot_product)
    runs_to_measure = np.flatnonzero(
        angles * MIN_RADIUS <= distance_upper_bound + DISTANCE_BOUND_ROUNDING_METRES
    )
    if not len(runs_to_measure):
        return None
    distances = geodesic_distances(
        0.0,
        query_latitude,
        column_gaps[runs_to_measure] * step,
        reference_latitudes[runs_to_measure],
    )
    best_distance = float(distances.min())
    tied_owners = owner_entity_ids[runs_to_measure[distances == best_distance]]
    return best_distance, int(tied_owners.min())
