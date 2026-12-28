"""Import reviewed points, lines and polygons from cataloged sources."""

import time
from itertools import pairwise

import numpy as np
from typing_extensions import TypedDict

from worldatlas.geodesy.geojson import GeoJSONLineString, Point, Polygon, Position
from worldatlas.geodesy.topology import line_topology
from worldatlas.geodesy.wgs84 import geodesic_distance
from worldatlas.shared.text import NonEmptyText
from worldatlas.source_imports.shared.recipe_types import SourceId
from worldatlas.source_imports.shared.runtime import Runtime
from worldatlas.source_imports.shared.storage import (
    Feature,
    FeatureResult,
    feature_result,
    save_features,
)


class Selection(TypedDict):
    """Name an output feature and supply its reviewed geometry."""

    feature_id: NonEmptyText
    geometry: Point | GeoJSONLineString[Position] | Polygon


def interpreted_geometry(
    runtime: Runtime,
    *,
    source_ids: list[SourceId],
    selections: list[Selection],
) -> FeatureResult:
    """Save the reviewed coordinates in the recipe without interpolation.

    Args:
        runtime: Import resources and saved recipe snapshot.
        source_ids: Distinct catalog IDs for the supporting evidence.
        selections: Output IDs and their explicit WGS84 geometry.

    Returns:
        Saved feature IDs and timings.

    Raises:
        ValueError: The recipe has invalid sources or selections, or its
            features cannot be saved for the current recipe.
    """
    if not source_ids or len(set(source_ids)) != len(source_ids):
        raise ValueError(
            "interpreted geometry needs a nonempty list of distinct source IDs"
        )

    started = time.monotonic()
    features: list[Feature] = []
    for selection in selections:
        geometry = selection["geometry"]
        if geometry["type"] == "LineString":
            # A valid GeoJSON line can still retrace itself or repeat a vertex.
            points = geometry["coordinates"]
            if any(geodesic_distance(a, b) == 0 for a, b in pairwise(points)):
                raise ValueError("consecutive trace points must be distinct")
            if not line_topology(np.asarray(points, dtype=float)).is_simple:
                raise ValueError("a figure trace must not cross or retrace itself")
        features.append({"feature_id": selection["feature_id"], "geometry": geometry})
    feature_ids = save_features(runtime, features)
    return feature_result(feature_ids, time.monotonic() - started)
