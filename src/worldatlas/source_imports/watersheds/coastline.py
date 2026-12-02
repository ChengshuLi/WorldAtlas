"""Find the ocean side of a coastline on the native terrain grid."""

from collections.abc import Sequence
from pathlib import Path

import numpy as np
from pyproj import Transformer
from shapely import STRtree, intersects_xy, prepare, union_all
from shapely.geometry import MultiPolygon, Polygon, box

from worldatlas.source_imports.shared.sources import read_vector_features
from worldatlas.source_imports.watersheds.terrain import TerrainGrid


class CoastalLand:
    """Index the land polygons covering a terrain's drainage domains."""

    def __init__(self, path: Path | str, bounds: Sequence[float]) -> None:
        """Read the relevant part of a coastline-based land polygon layer.

        Args:
            path: GDAL vector path for the land coverage, including islands.
            bounds: West, south, east, and north limits in WGS84 degrees.

        Raises:
            ValueError: The source contains a non-polygon feature in the area.
        """
        polygons = []
        for polygon, _ in read_vector_features(path, bounds):
            if not isinstance(polygon, (Polygon, MultiPolygon)):
                raise ValueError('coastal land source must contain polygons')
            polygons.append(polygon)
        self._land_polygon_index = STRtree(polygons)

    def ocean_cells(self, grid: TerrainGrid) -> np.ndarray:
        """Mark terrain cell centers outside the coastline's land polygons.

        Args:
            grid: Native terrain crop to classify.

        Returns:
            A Boolean array with the terrain's height and width. True marks
            ocean. A center on the coastline belongs to land.
        """
        west, south, east, north = grid.geographic_bounds()
        if east < west:
            west, east = -180, 180
        extent = box(west, south, east, north)
        matches = self._land_polygon_index.query(extent)
        land = union_all(self._land_polygon_index.geometries[matches])
        # Most drainage crops are inland. Skip the per-cell projection there.
        if land.covers(extent):
            return np.zeros(grid.elevation.shape, dtype=bool)
        height, width = grid.elevation.shape
        x, y = grid.cell_coordinates(
            np.arange(height)[:, None], np.arange(width)[None, :]
        )
        lon, lat = Transformer.from_crs(grid.crs, 4326, always_xy=True).transform(
            np.broadcast_to(x, (height, width)), np.broadcast_to(y, (height, width))
        )
        prepare(land)
        return ~intersects_xy(land, lon, lat)
