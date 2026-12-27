"""Find the shortest WGS84 distance between horizontal runs of cells.

The calculation compares possible column gaps, which avoids walking every
pair of cells. Longitude wraps at the edges of the grid.
"""

import math

import numpy as np
from numba import njit

from worldatlas.geodesy.wgs84 import MIN_RADIUS, geodesic_distances
from worldatlas.map_build.core.grid import Grid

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


def measure_run_pairs(
    grid: Grid,
    rows: np.ndarray,
    left: np.ndarray,
    right: np.ndarray,
    references: np.ndarray,
    limits: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Measure every run pair that can still improve or tie a distance.

    Args:
        grid: Shared physical grid.
        rows: Map row of each query run.
        left: Inclusive start column of each query run.
        right: Exclusive end column of each query run.
        references: Matching reference runs (row, start, end, owner).
        limits: Upper distance bound in metres for each pair.

    Returns:
        Positions of surviving pairs and their exact WGS84 distances in metres.
    """
    # At fixed latitudes the closest cells have the smallest wrapped gap.
    # Use signed columns because the gap calculation subtracts either endpoint.
    other, x, end, _ = references.T
    gap = wrapped_column_gap(
        left, right, x.astype(np.int64), end.astype(np.int64), grid.width
    )
    latitudes = np.asarray(grid.latitude(rows))
    reference_latitudes = np.asarray(grid.latitude(other))
    # A spherical chord, scaled by the minimum radius of curvature, is
    # a lower bound. The haversine avoids cancellation across short gaps.
    half_step = math.radians(grid.step) / 2
    chord_squared = 4 * (
        np.sin((rows.astype(np.int64) - other) * half_step) ** 2
        + np.cos(np.deg2rad(latitudes))
        * np.cos(np.deg2rad(reference_latitudes))
        * np.sin(gap * half_step) ** 2
    )
    max_chord = (limits + DISTANCE_BOUND_ROUNDING_METRES) / MIN_RADIUS
    keep = np.flatnonzero(chord_squared <= max_chord**2)
    return keep, geodesic_distances(
        0.0,
        latitudes[keep],
        np.asarray(gap)[keep] * grid.step,
        reference_latitudes[keep],
    )
