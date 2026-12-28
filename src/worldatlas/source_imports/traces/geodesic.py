"""Connect reviewed source-figure points with WGS84 geodesics."""

import math
from collections.abc import Sequence
from itertools import pairwise

from worldatlas.geodesy.geojson import GeoJSONLineString, validate_geometry
from worldatlas.geodesy.longitude import edge_longitude_offset
from worldatlas.geodesy.wgs84 import sample_geodesic
from worldatlas.shared.text import NonEmptyText
from worldatlas.source_imports.shared.recipe_types import PositiveFiniteFloat, SourceId
from worldatlas.source_imports.shared.runtime import Runtime
from worldatlas.source_imports.shared.storage import LineResult, save_features


def construct(
    points: Sequence[Sequence[float]], max_step_metres: float
) -> GeoJSONLineString:
    """Sample the geodesic segments connecting consecutive control points.

    Args:
        points: Ordered WGS84 longitude and latitude pairs.
        max_step_metres: Maximum spacing between adjacent output vertices.

    Returns:
        A GeoJSON LineString that includes every supplied control point.

    Raises:
        ValueError: The points or spacing do not define a valid simple trace.
    """
    if (
        type(max_step_metres) not in (int, float)
        or not math.isfinite(max_step_metres)
        or max_step_metres <= 0
    ):
        raise ValueError("max_step_metres must be a finite positive number")
    if not isinstance(points, list) or len(points) < 2:
        raise ValueError("at least two control points are required")
    # Validate the control coordinates before sampling. The crossing check
    # belongs on the sampled line because geodesics can curve in longitude
    # and latitude.
    validate_geometry({"type": "LineString", "coordinates": points})
    coordinates = []
    seen_segments = set()
    for first, last in pairwise(points):
        # Sampling the same geodesic in reverse can differ by floating-point
        # roundoff. Check the unordered endpoints to catch an exact retrace.
        endpoints = frozenset((tuple(first), tuple(last)))
        if endpoints in seen_segments:
            raise ValueError("boundary trace must not cross or retrace itself")
        seen_segments.add(endpoints)
        segment = sample_geodesic(first, last, max_step_metres)
        coordinates.extend(segment if not coordinates else segment[1:])
    if any(edge_longitude_offset(a[0], b[0]) for a, b in pairwise(coordinates)):
        raise ValueError("longitude-seam crossings need split source geometry")
    geometry: GeoJSONLineString = {
        "type": "LineString",
        "coordinates": [list(p) for p in coordinates],
    }
    if not validate_geometry(geometry).is_simple:
        raise ValueError("boundary trace must not cross or retrace itself")
    return geometry


def geodesic_trace(
    runtime: Runtime,
    *,
    source_ids: list[SourceId],
    feature_id: NonEmptyText,
    points: list[tuple[float, float]],
    max_step_metres: PositiveFiniteFloat,
) -> LineResult:
    """Save the WGS84 trace of reviewed source-figure control points.

    Args:
        runtime: Import resources and saved recipe snapshot.
        source_ids: Distinct catalog IDs for the supporting source figures.
        feature_id: Output feature ID in Neon.
        points: Ordered WGS84 longitude and latitude pairs.
        max_step_metres: Maximum spacing between adjacent output vertices.

    Returns:
        Saved feature ID and vertex count.

    Raises:
        ValueError: The trace is invalid, a cited source is repeated, or the geometry cannot be saved for the current recipe.
    """
    if not source_ids or len(set(source_ids)) != len(source_ids):
        raise ValueError("trace sources must be nonempty and distinct")
    geometry = construct(points, max_step_metres)
    save_features(runtime, [{"feature_id": feature_id, "geometry": geometry}])
    return {'feature_id': feature_id, 'vertices': len(geometry['coordinates'])}
