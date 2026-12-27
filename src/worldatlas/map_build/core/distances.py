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


@njit(cache=True)
def _reference_candidates(
    query_latitude: float,
    first_column: int,
    end_column: int,
    runs: np.ndarray,
    grid_width: int,
    north: float,
    distance_upper_bound: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Discard reference runs beyond the current search radius in a single pass.

    Returns:
        Longitude gaps and latitudes in degrees, and the corresponding owners.
    """
    step = 360 / grid_width
    limit = distance_upper_bound + DISTANCE_BOUND_ROUNDING_METRES
    query_radians = math.radians(query_latitude)
    cos_query = math.cos(query_radians)
    sin_query = math.sin(query_radians)
    gaps = np.empty(len(runs), np.float64)
    latitudes = np.empty(len(runs), np.float64)
    owners = np.empty(len(runs), np.int64)
    n = 0
    for i in range(len(runs)):
        row, start, stop, owner = runs[i]
        if row < 0 or not 0 <= start < stop <= grid_width or not 0 < owner < 2**32:
            raise ValueError("invalid runs")
        latitude = north - (row + 0.5) * step
        if abs(latitude) > 90:
            raise ValueError("invalid latitude")
        # The latitude difference alone can already rule out this row.
        if math.radians(abs(latitude - query_latitude)) * MIN_RADIUS > limit:
            continue
        gap = (
            int(wrapped_column_gap(first_column, end_column, start, stop, grid_width))
            * step
        )
        radians = math.radians(latitude)
        cos_ref = math.cos(radians)
        sin_ref = math.sin(radians)
        arc = math.radians(gap)
        projected = cos_ref * math.cos(arc)
        east = cos_ref * math.sin(arc)
        northward = cos_query * sin_ref - sin_query * projected
        dot = sin_query * sin_ref + cos_query * projected
        angle = math.atan2(math.hypot(east, northward), dot)
        if angle * MIN_RADIUS <= limit:
            gaps[n] = gap
            latitudes[n] = latitude
            owners[n] = owner
            n += 1
    return gaps[:n], latitudes[:n], owners[:n]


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
    query_latitude = north - (query_row + 0.5) * (360 / grid_width)
    if not -90 <= query_latitude <= 90:
        raise ValueError("invalid latitude")
    gaps, latitudes, owners = _reference_candidates(
        query_latitude,
        first_column,
        end_column,
        runs.astype(np.int64, copy=False),
        grid_width,
        north,
        distance_upper_bound,
    )
    if not len(gaps):
        return None
    distances = geodesic_distances(0.0, query_latitude, gaps, latitudes)
    best_distance = float(distances.min())
    return best_distance, int(owners[distances == best_distance].min())
