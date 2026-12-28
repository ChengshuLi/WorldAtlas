"""Prepare polygon strips and in-memory layers for GDAL."""

import struct
from typing import cast

import numpy as np
import pyarrow as pa
from osgeo import gdal, ogr, osr


def geometry_layer(
    geometry: pa.Array, srs: osr.SpatialReference | None
) -> tuple[gdal.Dataset, ogr.Layer]:
    """Load a batch of shapes into a temporary GDAL layer in memory.

    Each shape becomes one feature. For example, three river lines become
    three features that the watershed importer can use to mark elevation
    cells. The map builder uses the same layer format for water polygons.

    Args:
        geometry: Arrow array with one shape per element, encoded as WKB
            (Well-Known Binary).
        srs: Coordinate reference of the existing coordinates, or None if
            unspecified. For example, river lines use longitude and latitude.

    Returns:
        (dataset, layer). The dataset owns the temporary data and must stay
        alive while the caller uses the layer.

    Raises:
        ValueError: GDAL reports a write error or the feature count differs
            from the number of input shapes.
    """
    dataset = ogr.GetDriverByName('Memory').CreateDataSource('')
    layer = dataset.CreateLayer('geometry', srs, ogr.wkbUnknown)
    schema = pa.schema(
        [
            pa.field(
                'wkb_geometry',
                geometry.type,
                # GDAL uses this tag to recognize the bytes as shapes.
                metadata={b'ARROW:extension:name': b'ogc.wkb'},
            )
        ]
    )
    batch = pa.record_batch([geometry], schema=schema)
    if layer.WriteArrow(batch):
        raise ValueError('GDAL Arrow layer write failed')
    if layer.GetFeatureCount() != len(geometry):
        raise ValueError('GDAL Arrow layer count mismatch')
    return dataset, layer


class PolygonStrips:
    """Prepare a polygon once for rasterization in horizontal strips."""

    def __init__(self, source: ogr.Geometry) -> None:
        """Index the latitude range of each edge, keeping the original vertices.

        Args:
            source: Polygon or collection of polygons in longitude and latitude.
        """
        self._parts: list[PolygonStrips] = []
        self._rings: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
        self._kind = ogr.GT_Flatten(source.GetGeometryType())
        if self._kind not in (
            ogr.wkbPolygon,
            ogr.wkbMultiPolygon,
            ogr.wkbGeometryCollection,
        ):
            raise ValueError("unexpected strip geometry type")
        for i in range(source.GetGeometryCount()):
            part = cast(ogr.Geometry, source.GetGeometryRef(i))
            if self._kind != ogr.wkbPolygon:
                self._parts.append(PolygonStrips(part))
                continue
            values = np.asarray(part.GetPoints(2), dtype=np.float64).reshape(-1, 2)
            ys = values[:, 1]
            following = np.roll(ys, -1)
            self._rings.append(
                (values, np.minimum(ys, following), np.maximum(ys, following))
            )

    def wkb(self, top: float, bottom: float, step: float) -> bytes | None:
        """Keep the original edges needed for GDAL to fill one strip.

        Args:
            top: Northern edge in degrees.
            bottom: Southern edge in degrees.
            step: One map cell of padding in degrees.

        Returns:
            Two-dimensional polygon WKB for rasterization within these rows,
            or None when the strip misses the polygon.
        """
        if self._kind != ogr.wkbPolygon:
            parts = [
                wkb for part in self._parts if (wkb := part.wkb(top, bottom, step))
            ]
            return (
                struct.pack('<BII', 1, self._kind, len(parts)) + b''.join(parts)
                if parts
                else None
            )
        if not self._rings:
            return None
        rings = []
        for i, (values, low, high) in enumerate(self._rings):
            # Keep both ends of every visible edge. Any shortcut over skipped
            # vertices then lies entirely above or below the visible rows.
            edges = (low <= top + step) & (high >= bottom - step)
            keep = edges | np.roll(edges, 1)
            if not np.any(keep):
                if i == 0:
                    return None
                continue
            retained = values[keep]
            if not np.array_equal(retained[0], retained[-1]):
                retained = np.vstack((retained, retained[0]))
            rings.append(
                struct.pack('<I', len(retained))
                + retained.astype('<f8', copy=False).tobytes()
            )
        return struct.pack('<BII', 1, self._kind, len(rings)) + b''.join(rings)
