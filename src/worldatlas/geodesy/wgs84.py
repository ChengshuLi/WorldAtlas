"""Measure and sample WGS84 geodesics and convert surface points to ECEF coordinates."""

import math
from collections.abc import Sequence

import numpy as np
from numpy.typing import ArrayLike, NDArray
from pyproj import Geod, Transformer

_GEOD = Geod(ellps="WGS84")
_TO_ECEF = Transformer.from_crs(4979, 4978, always_xy=True)
MIN_RADIUS = _GEOD.a * (1 - _GEOD.f * (2 - _GEOD.f))
MAX_RADIUS = _GEOD.a / (1 - _GEOD.f)


def ecef_points(longitudes: ArrayLike, latitudes: ArrayLike) -> NDArray[np.float64]:
    """Convert WGS84 surface points to Earth-centred, Earth-fixed (ECEF) coordinates.

    Args:
        longitudes: N longitudes in degrees.
        latitudes: N matching geodetic latitudes in degrees.

    Returns:
        An N-by-3 array of (x, y, z) positions in metres at zero ellipsoidal height.
    """
    heights = np.zeros_like(latitudes, dtype=np.float64)
    return np.column_stack(_TO_ECEF.transform(longitudes, latitudes, heights))


def geodesic_distance(first: Sequence[float], second: Sequence[float]) -> float:
    """Measure the shortest distance along the WGS84 surface.

    Args:
        first: First point as (longitude, latitude) in degrees.
        second: Second point in the same format.

    Returns:
        Distance in metres. Coincident points are zero metres apart.

    Raises:
        ValueError: The coordinates do not yield a finite distance.
    """
    lon1, lat1 = first
    lon2, lat2 = second
    value = _GEOD.inv(lon1, lat1, lon2, lat2)[2]
    if not math.isfinite(value):
        raise ValueError("invalid WGS84 coordinates")
    return value


def geodesic_path_length(points: Sequence[Sequence[float]]) -> float:
    """Measure a path on WGS84, including each intermediate vertex.

    Args:
        points: Ordered longitude and latitude pairs in degrees.

    Returns:
        Total geodesic length of the consecutive edges in metres.
    """
    lon, lat = np.asarray(points, dtype=np.float64).T
    return float(_GEOD.line_length(lon, lat))


def geodesic_distances(
    lon1: ArrayLike, lat1: ArrayLike, lon2: ArrayLike, lat2: ArrayLike
) -> NDArray[np.float64]:
    """Measure WGS84 surface distances for pairs of points.

    Args:
        lon1: Starting longitudes in degrees.
        lat1: Starting latitudes in degrees.
        lon2: Ending longitudes in degrees.
        lat2: Ending latitudes in degrees.

    Returns:
        A float64 array of distances in metres, in the common broadcast shape
        of the four inputs. For example, length-N starting arrays and scalar
        ending coordinates give N distances to the same point.

    Raises:
        ValueError: The inputs cannot be broadcast to a common shape or a
            pair of coordinates does not yield a finite distance.
    """
    lon1, lat1, lon2, lat2 = np.broadcast_arrays(lon1, lat1, lon2, lat2)
    distances = np.asarray(_GEOD.inv(lon1, lat1, lon2, lat2)[2], dtype=np.float64)
    if not np.isfinite(distances).all():
        raise ValueError("invalid WGS84 coordinates")
    return distances


def sample_geodesic(
    first: Sequence[float],
    last: Sequence[float],
    max_step_m: float,
) -> list[tuple[float, float]]:
    """Sample points along a shortest path on the WGS84 surface.

    Args:
        first: Starting (longitude, latitude) in degrees.
        last: Ending (longitude, latitude) in degrees.
        max_step_m: Largest distance allowed between adjacent points, in metres.

    Returns:
        (longitude, latitude) pairs in path order, including both endpoints.

    Raises:
        ValueError: Spacing is nonpositive or nonfinite, or the endpoints
            coincide or do not define a finite path.
    """
    if not math.isfinite(max_step_m) or max_step_m <= 0:
        raise ValueError("positive geodesic spacing is required")
    lon1, lat1 = first
    lon2, lat2 = last
    azimuth, _, length = _GEOD.inv(lon1, lat1, lon2, lat2)
    if not math.isfinite(length) or length == 0:
        raise ValueError("distinct finite connector endpoints are required")
    count = max(1, math.ceil(length / max_step_m))
    return (
        [(lon1, lat1)]
        + [
            _GEOD.fwd(lon1, lat1, azimuth, length * i / count)[:2]
            for i in range(1, count)
        ]
        + [(lon2, lat2)]
    )
