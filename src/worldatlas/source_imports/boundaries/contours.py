"""Trace connected contours on elevation rasters and World Ocean Atlas grids."""

import gzip
import math
from functools import partial
from pathlib import Path
from typing import Annotated, NotRequired

import numpy as np
from osgeo import gdal, gdal_array, ogr
from pydantic import Field, FiniteFloat
from pyproj import CRS, Transformer
from scipy.ndimage import gaussian_filter
from shapely.geometry import LineString
from typing_extensions import TypedDict

from worldatlas.geodesy.geojson import Position
from worldatlas.geodesy.longitude import (
    ExactPoint,
    LongitudeOrigin,
    exact_point,
    hint_longitudes_for_crop,
    hint_point_copies,
)
from worldatlas.shared.text import NonEmptyText
from worldatlas.source_imports.boundaries.proximity import PlanarPath, nearest_line
from worldatlas.source_imports.shared.recipe_types import PositiveFiniteFloat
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
    smoothing_sigma_cells: NotRequired[PositiveFiniteFloat]


def _nearest_contour(
    raster: gdal.Dataset, level: float, hints: tuple[ExactPoint, ...], *, unit: str = ''
) -> LineString:
    """Trace one level and select its connected line nearest the hint.

    Args:
        raster: Single-band grid with an affine transform and optional nodata.
        level: Value in the band's native units.
        hints: Equivalent selection points in the raster's native units.
        unit: Unit to display if the selected level is absent.

    Returns:
        The selected line in raster coordinates.

    Raises:
        ValueError: No line exists at this level or the nearest lines tie.
    """
    band = raster.GetRasterBand(1)
    options = [f'FIXED_LEVELS={level}']
    if (missing := band.GetNoDataValue()) is not None:
        options.append(f'NODATA={missing}')
    vectors = ogr.GetDriverByName('Memory').CreateDataSource('')
    layer = vectors.CreateLayer('contours', geom_type=ogr.wkbLineString)
    gdal.ContourGenerateEx(band, layer, options)
    contours = (
        PlanarPath(np.asarray(feature.GetGeometryRef().GetPoints()))
        for feature in layer
    )
    return LineString(
        nearest_line(contours, hints, f'contour at {level:g} {unit}'.rstrip()).xy
    )


def _contour_hints(grid: TerrainGrid, near: Position) -> tuple[ExactPoint, ...]:
    """Place equivalent longitude hints in the terrain grid's coordinates.

    Args:
        grid: Native elevation crop.
        near: WGS84 longitude and latitude in degrees.

    Returns:
        Equivalent positions to compare with the contours in native units.
    """
    crs = CRS.from_user_input(grid.crs)
    from_wgs84 = Transformer.from_crs(4326, crs, always_xy=True, force_over=True)
    if crs.is_geographic:
        native = from_wgs84.transform(*near, errcheck=True)
        period = math.tau / crs.axis_info[0].unit_conversion_factor
        return hint_point_copies(native, period=period)

    # A full turn has no fixed length in metres. Shift the longitude before
    # projecting each copy that can be nearest to the crop.
    west, _, east, _ = grid.geographic_bounds(force_over=True)
    return tuple(
        exact_point(from_wgs84.transform(x, near[1], errcheck=True))
        for x in hint_longitudes_for_crop(near, west, east)
    )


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
        ValueError: The hint does not select a unique contour at this elevation.
    """
    heights = grid.elevation
    if smoothing_sigma_cells is not None:
        heights = gaussian_filter(heights, smoothing_sigma_cells)
    raster = wrap_array_as_raster(heights, grid)
    hints = _contour_hints(grid, near)
    contour = _nearest_contour(raster, elevation_m, hints, unit='m')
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
        raster = gdal_array.OpenArray(values)
        if raster is None:
            raise ValueError('GDAL could not open the ocean grid')
        raster.SetGeoTransform((west, step, 0, 90, 0, -step))
        raster.GetRasterBand(1).SetNoDataValue(np.nan)
        hints = hint_point_copies(item['near'])
        lines[name] = _nearest_contour(raster, item['level'], hints)
    return lines
