"""Select WGS84 geometry by provider ID from GeoParquet files."""

import json
from collections.abc import Set
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
from pyproj import CRS
from shapely import force_2d, from_wkb
from shapely.geometry import mapping


def read_geoparquet_geometries(
    path: Path | str,
    id_field: str,
    wanted: Set[str],
    *,
    planar: bool,
) -> dict[str, dict[str, Any]]:
    """Read selected WKB features from a longitude-latitude GeoParquet file.

    Args:
        path: Verified local GeoParquet file.
        id_field: Source column containing text or integer provider IDs.
        wanted: Provider IDs as strings.
        planar: Drop height and measure coordinates.

    Returns:
        GeoJSON geometries keyed by the requested IDs.

    Raises:
        ValueError: The source metadata, geometry, or ID selection is invalid.
    """
    geometries = {}
    with pq.ParquetFile(path, pre_buffer=False) as dataset:
        schema = dataset.schema_arrow
        geo = json.loads((schema.metadata or {}).get(b"geo", b"{}"))
        geometry_column = geo.get("primary_column")
        column = geo.get("columns", {}).get(geometry_column, {})
        if geometry_column not in schema.names or column.get("encoding") != "WKB":
            raise ValueError("GeoParquet requires a primary WKB geometry column")
        if column.get("edges", "planar") != "planar":
            raise ValueError("GeoParquet requires planar edges")
        crs = column.get("crs", "OGC:CRS84")
        if crs is None or not CRS.from_user_input(crs).equals(
            CRS.from_epsg(4326), ignore_axis_order=True
        ):
            raise ValueError("GeoParquet requires a WGS84 coordinate reference")
        if id_field not in schema.names:
            raise ValueError("selected provider ID field is missing")

        for group in range(dataset.num_row_groups):
            ids = dataset.read_row_group(group, columns=[id_field])[id_field]
            matches = [
                (offset, key)
                for offset, value in enumerate(ids.to_pylist())
                if value is not None and (key := str(value)) in wanted
            ]
            if not matches:
                continue
            # Decode geometry only in row groups containing a requested ID.
            records = dataset.read_row_group(group, columns=[geometry_column])
            for offset, key in matches:
                if key in geometries:
                    raise ValueError("selected provider feature is duplicated")
                wkb = records[geometry_column][offset].as_py()
                if wkb is None:
                    raise ValueError("source feature has no geometry")
                geometry = from_wkb(wkb)
                if planar:
                    geometry = force_2d(geometry)
                geometries[key] = mapping(geometry)
    if geometries.keys() != wanted:
        raise ValueError("selected provider feature is missing")
    return geometries
