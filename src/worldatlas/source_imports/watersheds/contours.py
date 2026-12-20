"""Trace connected contours on elevation rasters and World Ocean Atlas grids."""

import gzip
import math
from functools import partial
from pathlib import Path
from typing import Annotated, NotRequired

import numpy as np
from osgeo import gdal, ogr
from pydantic import Field, FiniteFloat
from pyproj import Transformer
from scipy.ndimage import gaussian_filter
from shapely.geometry import LineString, Point
from typing_extensions import TypedDict

from worldatlas.geodesy.geojson import Position
from worldatlas.geodesy.wgs84 import LongitudeOrigin, longitude_in_range
from worldatlas.shared.text import NonEmptyText
from worldatlas.source_imports.watersheds.terrain import (
    TerrainGrid,
    wrap_array_as_raster,
)


class OceanContourSettings(TypedDict, closed=True):
    """Select a value at one published depth of a World Ocean Atlas field."""

    source: NonEmptyText
    depth_m: Annotated[int, Field(ge=0)]
    level: FiniteFloat
    near: Position
    longitude_origin: LongitudeOrigin
    smoothing_sigma_cells: NotRequired[Annotated[FiniteFloat, Field(gt=0)]]


def _nearest_contour(
    raster: gdal.Dataset, level: float, hint: Point, *, unit: str = ''
) -> LineString:
    """Trace one level and select its connected line nearest the hint.

    Args:
        raster: Single-band grid with an affine transform and optional nodata.
        level: Value in the band's native units.
        hint: Selection point in the raster coordinate system.
        unit: Unit to display if the selected level is absent.

    Returns:
        The selected line in raster coordinates.
    """
    band = raster.GetRasterBand(1)
    options = [f'FIXED_LEVELS={level}']
    if (missing := band.GetNoDataValue()) is not None:
        options.append(f'NODATA={missing}')
    vectors = ogr.GetDriverByName('Memory').CreateDataSource('')
    layer = vectors.CreateLayer('contours', geom_type=ogr.wkbLineString)
    gdal.ContourGenerateEx(band, layer, options)
    contours = (LineString(feature.GetGeometryRef().GetPoints()) for feature in layer)
    contour = min(contours, key=hint.distance, default=None)
    if contour is None:
        raise ValueError(f'no contour at {level:g} {unit}'.rstrip())
    return contour


def trace_elevation_contour(
    grid: TerrainGrid,
    elevation_m: float,
    near: Position,
    smoothing_sigma_cells: float | None,
) -> LineString:
    """Trace the connected contour nearest a point in a native elevation crop.

    Args:
        grid: Native terrain crop with finite elevations in metres.
        elevation_m: Elevation to trace, in metres.
        near: WGS84 longitude and latitude used to select one contour.
        smoothing_sigma_cells: Optional Gaussian standard deviation in raster
            cells, applied to the heights before contouring.

    Returns:
        The selected line in WGS84 longitude and latitude.

    Raises:
        ValueError: The crop contains no contour at the requested elevation.
    """
    heights = grid.elevation
    if smoothing_sigma_cells is not None:
        heights = gaussian_filter(heights, smoothing_sigma_cells)
    raster = wrap_array_as_raster(heights, grid)
    from_wgs84 = Transformer.from_crs(4326, grid.crs, always_xy=True)
    lon, lat = near
    # Choose the longitude before projecting into native raster units.
    lon = longitude_in_range(lon, grid.longitude_origin)
    hint = Point(from_wgs84.transform(lon, lat, errcheck=True))
    contour = _nearest_contour(raster, elevation_m, hint, unit='m')
    to_wgs84 = Transformer.from_crs(grid.crs, 4326, always_xy=True)
    x, y = contour.xy
    longitude, latitude = to_wgs84.transform(x, y, errcheck=True)
    return LineString(zip(longitude, latitude, strict=True))


def _read_profiles(path: Path, depths: set[int]) -> dict[int, np.ndarray]:
    """Read all requested depths in one scan of a WOA23 climatology.

    Args:
        path: Original gzipped NOAA CSV with one profile per sampled cell.
        depths: Depths in metres, as listed in the second header row.

    Returns:
        North-first global grids by depth, with NaN for missing observations.
    """
    with gzip.open(path, 'rt', encoding='ascii') as stream:
        title = stream.readline()
        header, _, columns = stream.readline().partition(':')
        if not title.startswith('#WOA23 ') or header != (
            '#COMMA SEPARATED LATITUDE, LONGITUDE, AND VALUES AT DEPTHS (M)'
        ):
            raise ValueError('expected a World Ocean Atlas 2023 profile CSV')
        if title.startswith('#WOA23 1/4 degree '):
            scale = 4
        elif title.startswith('#WOA23 one-degree '):
            scale = 1
        else:
            raise ValueError('unsupported World Ocean Atlas resolution')
        levels = [int(value) for value in columns.split(',')]
        if len(set(levels)) != len(levels):
            raise ValueError('duplicate World Ocean Atlas depth')
        if not depths.issubset(levels):
            raise ValueError('requested depth is missing from the World Ocean Atlas')
        fields = {depth: levels.index(depth) + 2 for depth in depths}
        # Avoid parsing deeper columns that no selector requested.
        limit = max(fields.values()) + 1
        seen = np.zeros((180 * scale, 360 * scale), dtype=bool)
        grids = {depth: np.full(seen.shape, np.nan) for depth in depths}
        for row in stream:
            cells = row.split(',', limit)
            lat, lon = map(float, cells[:2])
            y, x = (90 - lat) * scale - 0.5, (lon + 180) * scale - 0.5
            if not (
                y.is_integer()
                and x.is_integer()
                and -90 < lat < 90
                and -180 < lon < 180
            ):
                raise ValueError('expected a World Ocean Atlas cell center')
            i, j = int(y), int(x)
            if seen[i, j]:
                raise ValueError('duplicate World Ocean Atlas cell')
            seen[i, j] = True
            for depth, index in fields.items():
                if index < len(cells) and cells[index].strip():
                    value = float(cells[index])
                    if not math.isfinite(value):
                        raise ValueError('invalid World Ocean Atlas measurement')
                    grids[depth][i, j] = value
    return grids


def _smooth_ocean_grid(values: np.ndarray, sigma: float) -> np.ndarray:
    """Smooth over longitude periodically and stop at the poles.

    Args:
        values: Global grid (latitude rows, longitude columns) with NaN gaps.
        sigma: Gaussian standard deviation in native cells.

    Returns:
        Weighted means where observed cells contribute over 10% of the kernel.
    """
    # SciPy accepts a mode per axis, though Pyright infers a single string
    # from the default. Only longitude wraps.
    blur = partial(
        gaussian_filter,
        sigma=sigma,
        mode=('nearest', 'wrap'),  # pyright: ignore[reportArgumentType]
    )
    # A gap contributes neither a measurement nor a weight.
    weights = blur(np.isfinite(values).astype(float))
    sums = blur(np.nan_to_num(values))
    return np.divide(
        sums, weights, out=np.full_like(values, np.nan), where=weights > 0.1
    )


def trace_ocean_contours(
    path: Path, selections: dict[str, OceanContourSettings]
) -> dict[str, LineString]:
    """Trace selected lines from one World Ocean Atlas file.

    Args:
        path: Verified publisher CSV.gz file.
        selections: Named contours sharing the same source.

    Returns:
        Lines in degrees, starting the longitude grid at the requested meridian.
    """
    profiles = _read_profiles(path, {item['depth_m'] for item in selections.values()})
    lines = {}
    for name, item in selections.items():
        values = profiles[item['depth_m']]
        west = item['longitude_origin']
        rows, columns = values.shape
        step = 180 / rows
        if west == 0:
            values = np.roll(values, columns // 2, axis=1)
        if 'smoothing_sigma_cells' in item:
            values = _smooth_ocean_grid(values, item['smoothing_sigma_cells'])
        if not np.isfinite(values).any():
            raise ValueError('no measurements at the requested depth')
        raster = gdal.GetDriverByName('MEM').Create(
            '', columns, rows, 1, gdal.GDT_Float64
        )
        raster.SetGeoTransform((west, step, 0, 90, 0, -step))
        band = raster.GetRasterBand(1)
        band.SetNoDataValue(np.nan)
        band.WriteArray(values)
        lon, lat = item['near']
        hint = Point(longitude_in_range(lon, west), lat)
        lines[name] = _nearest_contour(raster, item['level'], hint)
    return lines
