"""Read the source's grid of heights and fill gaps from another elevation map."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from math import ulp
from pathlib import Path

import numpy as np
import shapely as shp
from osgeo import gdal, gdal_array, osr
from pyproj import CRS, Transformer
from shapely.affinity import translate
from shapely.geometry.base import BaseGeometry

from worldatlas.geodesy.wgs84 import signed_grid_shifts

gdal.UseExceptions()

type Bounds = tuple[float, float, float, float]


def geographic_envelope(geographic_bounds: Sequence[Bounds]) -> Bounds:
    """Enclose WGS84 crops with a single non-wrapping vector query.

    Args:
        geographic_bounds: West, south, east, north in degrees for each crop.

    Returns:
        The combined bounds, spanning both edges for a wrapped crop.
    """
    return (
        min(-180 if east < west else west for west, _, east, _ in geographic_bounds),
        min(bounds[1] for bounds in geographic_bounds),
        max(180 if east < west else east for west, _, east, _ in geographic_bounds),
        max(bounds[3] for bounds in geographic_bounds),
    )


@dataclass(frozen=True)
class _GridAxis:
    """Locate native cell edges along one axis with a signed cell step."""

    origin: float
    step: float

    def _registration(self) -> tuple[int, int, float] | None:
        """Identify a grid with a whole number of samples per coordinate unit.

        Returns:
            Signed sample count, first sample index and edge shift, or
            None for a grid defined by its local affine transform.
        """
        samples = round(1 / self.step)
        if not samples or 1 / samples != self.step:
            return None
        # Area tiles may start on a whole step. For point tiles GDAL
        # subtracts half a cell from each tile's first sample independently.
        for shift in (0.0, self.step / 2):
            first = round((self.origin + shift) * samples)
            if first / samples - shift == self.origin:
                return samples, first, shift
        return None

    def edge(self, index: float | np.ndarray) -> float | np.ndarray:
        """Reconstruct an edge from its native row or column number.

        Args:
            index: Native row or column, with half steps for cell centers.

        Returns:
            Coordinates measured from the grid's first edge.
        """
        registration = self._registration()
        if registration is None:
            return self.origin + index * self.step
        # Adding a tile width to an already rounded edge can miss the
        # next tile's origin. Reconstruct each edge from its own index.
        samples, first, shift = registration
        return (first + index) / samples - shift

    def index(self, coordinate: float, *, stop: bool = False) -> int:
        """Locate a cell or the exclusive end of a crop.

        Args:
            coordinate: Position in the native coordinate system.
            stop: Round outward at the far edge of a crop.

        Returns:
            The containing cell index, or the exclusive stop index.
        """
        # Division can round onto an edge from either side. Compare the
        # original coordinate to the edge before deciding which cell owns it.
        nearest = round((coordinate - self.origin) / self.step)
        delta = coordinate - float(self.edge(nearest))
        if self.step < 0:
            delta = -delta
        return nearest + int(delta > 0) if stop else nearest - int(delta < 0)

    def positions(self, coordinates: np.ndarray) -> np.ndarray:
        """Locate vertices relative to native edges before applying a crop.

        Args:
            coordinates: Projected positions along this axis.

        Returns:
            Fractional cell positions. Exact edges have integer positions.
        """
        nearest = np.rint((coordinates - self.origin) / self.step)
        delta = (coordinates - self.edge(nearest)) / self.step
        # Preserve the side of an edge even if addition rounds onto it.
        position = nearest + delta
        below = (delta < 0) & (position == nearest)
        position[below] = np.nextafter(nearest[below], -np.inf)
        return position

    def published_offset(self, start: float, step: float, count: int) -> int:
        """Check both edges of a tile against the declared grid.

        Args:
            start: First edge in the tile transform.
            step: Signed spacing in that transform.
            count: Number of columns or rows along this axis.

        Returns:
            Index of the first tile edge on the published grid.

        Raises:
            ValueError: Either edge differs by more than one floating-point
                step at the scale of the grid coordinates.
        """
        index = round((start - self.origin) / self.step)
        first = float(self.edge(index))
        last = float(self.edge(index + count))
        precision = ulp(max(abs(self.origin), abs(first), abs(last)))
        if (
            abs(start - first) > precision
            or abs(start + count * step - last) > precision
        ):
            raise ValueError('tile edges do not match the declared geographic grid')
        return index

    def tile_offset(self, start: float) -> int:
        """Find a tile's signed offset in whole native cells.

        Args:
            start: The tile's outer edge coordinate.

        Returns:
            The row or column at which the tile starts.

        Raises:
            ValueError: The tile does not begin exactly on a cell edge.
        """
        offset = round((start - self.origin) / self.step)
        # Adding a tile width can hide a shift in the reference tile.
        # Both origins must agree on the same grid registration.
        reference = self._registration()
        other = _GridAxis(start, self.step)._registration()
        if reference is None:
            aligned = other is None and self.edge(offset) == start
        else:
            samples, first, shift = reference
            aligned = other == (samples, first + offset, shift)
        if not aligned:
            raise ValueError('primary tile origins are not aligned')
        return offset


@dataclass
class TerrainGrid:
    """Keep the heights and map positions of a rectangular piece of terrain.

    Args:
        elevation: Heights in metres, indexed by row and column.
        transform: GDAL values for the crop's top-left corner and cell steps.
        crs: The map's coordinate system. It tells us what x and y mean.
        secondary_cells: Number of primary heights filled from secondary terrain.
        native_origin: The transform for the full grid, when known.
        window_offset: Row and column where this crop starts in the full grid.
    """

    elevation: np.ndarray
    transform: tuple[float, float, float, float, float, float]
    crs: str
    secondary_cells: int = 0
    native_origin: tuple[float, float, float, float, float, float] | None = None
    window_offset: tuple[int, int] = (0, 0)

    def geographic_bounds(
        self, *, force_over: bool = False
    ) -> tuple[float, float, float, float]:
        """Project the crop edges to WGS84.

        Args:
            force_over: Keep the native longitude turn when projecting the crop.

        Returns:
            West, south, east, and north in degrees.
        """
        height, width = self.elevation.shape
        left, top = self.cell_coordinates(0, 0, center=False)
        right, bottom = self.cell_coordinates(height, width, center=False)
        return _geographic_bounds(
            self.crs,
            (float(left), float(bottom), float(right), float(top)),
            force_over=force_over,
        )

    def pixel_geometries(self, shapes: Sequence[BaseGeometry]) -> np.ndarray:
        """Place continuous WGS84 features on the native pixel grid.

        Args:
            shapes: Points, stream lines or lake polygons in signed degrees.

        Returns:
            Whole features in pixel coordinates for each longitude turn
            that meets the crop. Columns come first, followed by rows.
        """
        west, _, east, _ = self.geographic_bounds(force_over=True)
        if east < west:
            east += 360
        # A cell centred on 180° extends onto the other longitude turn.
        # Shift the entire feature so its edges and holes stay connected.
        features = np.asarray(shapes, dtype=object)
        shifts = tuple(signed_grid_shifts(west, east))
        if len(shifts) > 1:
            bounds = shp.bounds(features)
            local = []
            for shift in shifts:
                hits = (bounds[:, 0] <= east + shift) & (bounds[:, 2] >= west + shift)
                for shape in features[hits]:
                    local.append(translate(shape, xoff=-shift) if shift else shape)
            features = np.asarray(local, dtype=object)
        return shp.transform(features, self._pixel_positions)

    def _pixel_positions(self, points: np.ndarray) -> np.ndarray:
        """Project WGS84 vertices onto the native grid before cropping.

        Args:
            points: N-by-2 longitude and latitude array in degrees.

        Returns:
            Fractional column and row coordinates for GDAL. Subtracting the
            origin before scaling keeps a vertex on the first edge at zero.
        """
        left, dx, _, top, _, dy = self.native_origin or self.transform
        row, column = self.window_offset
        x, y = Transformer.from_crs(
            4326, self.crs, always_xy=True, force_over=True
        ).transform(points[:, 0], points[:, 1], errcheck=True)
        return np.column_stack(
            (
                _GridAxis(left, dx).positions(x) - column,
                _GridAxis(top, dy).positions(y) - row,
            )
        )

    def cell_coordinates(
        self,
        rows: int | float | np.ndarray,
        columns: int | float | np.ndarray,
        center: bool = True,
    ) -> tuple[float | np.ndarray, float | np.ndarray]:
        """Find the map coordinates of a row and column.

        Row 0, column 0 is the first cell of the crop. Add half a cell in
        each direction to get its center instead of its top-left corner.

        Args:
            rows: Row indices, as a scalar or an array.
            columns: Column indices, with a shape compatible with rows.
            center: Whether integer indices denote cell centers or upper-left corners.

        Returns:
            The x and y coordinates in the grid's coordinate reference.
        """
        # Local (0, 0) in a crop starting at (100, 200) means full-grid
        # (100, 200). A different crop must get the same coordinates there.
        left, x_per_column, x_per_row, top, y_per_column, y_per_row = (
            self.native_origin or self.transform
        )
        rows, columns = rows + self.window_offset[0], columns + self.window_offset[1]
        if center:
            return (
                left + (columns + 0.5) * x_per_column + (rows + 0.5) * x_per_row,
                top + (columns + 0.5) * y_per_column + (rows + 0.5) * y_per_row,
            )
        return (
            _GridAxis(left, x_per_column).edge(columns) + rows * x_per_row,
            _GridAxis(top, y_per_row).edge(rows) + columns * y_per_column,
        )


def _published_grid(tile: gdal.Dataset) -> tuple[_GridAxis, _GridAxis] | None:
    """Read the global grid declaration retained in some NetCDF exports.

    Args:
        tile: WGS84 raster with optional geospatial metadata.

    Returns:
        Longitude and latitude axes, or None without a full area grid declaration.
    """
    metadata = tile.GetMetadata()
    keys = (
        'NC_GLOBAL#geospatial_lon_min',
        'NC_GLOBAL#geospatial_lat_max',
        'NC_GLOBAL#geospatial_lon_resolution',
        'NC_GLOBAL#geospatial_lat_resolution',
    )
    if metadata.get('AREA_OR_POINT') != 'Area' or not all(k in metadata for k in keys):
        return None
    left, top, width, height = (float(metadata[k]) for k in keys)
    if not np.isfinite((left, top, width, height)).all() or width <= 0 or height <= 0:
        raise ValueError('invalid geographic grid metadata')
    return _GridAxis(left, width), _GridAxis(top, -height)


def _native_grid(
    datasets: Sequence[gdal.Dataset], reference: CRS
) -> tuple[_GridAxis, _GridAxis, list[tuple[int, int]]]:
    """Locate each tile on the shared native grid before cropping.

    Args:
        datasets: Open primary rasters in compositing order.
        reference: Coordinate system of the first raster.

    Returns:
        Horizontal and vertical axes and each tile's (row, column) offset.
    """
    transforms = [tile.GetGeoTransform() for tile in datasets]
    if not np.isfinite(transforms).all() or any(
        dx <= 0 or dy >= 0 or rx or ry for _, dx, rx, _, ry, dy in transforms
    ):
        raise ValueError('a finite north-up native grid is required')
    geographic = reference.equals(CRS.from_epsg(4326), ignore_axis_order=True)
    declarations = [_published_grid(tile) if geographic else None for tile in datasets]
    # A global origin keeps all cell coordinates independent of which tiles
    # were opened. Without one, count from the mosaic's northwest corner.
    declared = next((axes for axes in declarations if axes is not None), None)
    if declared is None:
        x = _GridAxis(min(t[0] for t in transforms), transforms[0][1])
        y = _GridAxis(max(t[3] for t in transforms), transforms[0][5])
    else:
        x, y = declared

    offsets = []
    for tile, transform, axes in zip(datasets, transforms, declarations, strict=True):
        if CRS.from_user_input(tile.GetProjection()) != reference:
            raise ValueError('primary tiles must share one native grid and CRS')
        left, dx, _, top, _, dy = transform
        if axes is not None:
            if axes != declared:
                raise ValueError('primary tiles declare different geographic grids')
            column = x.published_offset(left, dx, tile.RasterXSize)
            row = y.published_offset(top, dy, tile.RasterYSize)
        else:
            if dx != x.step or dy != y.step:
                raise ValueError('primary tiles must share one native grid and CRS')
            column = x.tile_offset(left)
            row = y.tile_offset(top)
        offsets.append((row, column))
    return x, y, offsets


def _crop_window(
    x: _GridAxis,
    y: _GridAxis,
    reference: CRS,
    bounds: Bounds,
    bounds_crs: int | str | CRS,
) -> tuple[tuple[int, int], tuple[int, int], int]:
    """Locate the full native cells used by both vector queries and raster reads.

    Args:
        x: Native column axis.
        y: Native row axis.
        reference: Coordinate system of the source tiles.
        bounds: Requested west, south, east and north limits.
        bounds_crs: Coordinate system of those limits.

    Returns:
        First and exclusive stop (row, column) pairs and the column shift
        for a wrapped crop, zero otherwise.
    """
    if len(bounds) != 4 or not np.isfinite(bounds).all():
        raise ValueError('source tiles and finite analysis bounds are required')
    west, south, east, north = bounds
    bounds_crs = CRS.from_user_input(bounds_crs)
    wgs84 = CRS.from_epsg(4326)
    geographic = bounds_crs.equals(wgs84, ignore_axis_order=True)
    crosses_dateline = geographic and 0 < west < 180 and -180 < east < 0
    if south >= north or (west >= east and not crosses_dateline):
        raise ValueError('invalid analysis bounds')
    if geographic and (west < -180 or east > 180 or south < -90 or north > 90):
        raise ValueError('invalid WGS84 analysis bounds')
    period = 0
    if crosses_dateline:
        if not reference.equals(wgs84, ignore_axis_order=True):
            raise ValueError('a date-line crop requires a native WGS84 grid')
        period = round(360 / x.step)
        if not period or x.step != 360 / period:
            raise ValueError('a full longitude turn must span whole native columns')
    left, bottom, right, top = Transformer.from_crs(
        bounds_crs, reference, always_xy=True
    ).transform_bounds(*bounds, densify_pts=21, errcheck=True)
    # Adding 360 before looking up the column can round a point just beyond
    # an edge back onto it.
    return (
        (y.index(top), x.index(left)),
        (y.index(bottom, stop=True), x.index(right, stop=True) + period),
        period,
    )


def _geographic_bounds(
    crs: str | CRS, bounds: Bounds, *, force_over: bool = False
) -> Bounds:
    """Project crop edges to WGS84, accounting for curved edges between corners.

    Args:
        crs: Terrain coordinate system.
        bounds: West, south, east and north edges of the native cells.
        force_over: Preserve the native longitude turn.

    Returns:
        West, south, east and north in degrees.
    """
    return Transformer.from_crs(
        crs, 4326, always_xy=True, force_over=force_over
    ).transform_bounds(*bounds, densify_pts=21, errcheck=True)


def native_terrain_bounds(
    primary: Sequence[str | Path], domains: Iterable[tuple[Bounds, int | str]]
) -> list[Bounds]:
    """Find each crop's WGS84 bounds before loading elevation values.

    Args:
        primary: Aligned elevation tiles in compositing order.
        domains: Requested west, south, east and north limits and their CRSs.

    Returns:
        One rectangle per crop including the full edge cells.
    """
    if not primary:
        raise ValueError('source tiles and finite analysis bounds are required')
    datasets = [gdal.Open(str(path)) for path in primary]
    reference = CRS.from_user_input(datasets[0].GetProjection())
    x, y, _ = _native_grid(datasets, reference)
    crops = []
    for bounds, crs in domains:
        (r0, c0), (r1, c1), _ = _crop_window(x, y, reference, bounds, crs)
        edges = (
            float(x.edge(c0)),
            float(y.edge(r1)),
            float(x.edge(c1)),
            float(y.edge(r0)),
        )
        crops.append(_geographic_bounds(reference, edges))
    return crops


def read_native_elevation_crop(
    paths: Sequence[str | Path],
    bounds: tuple[float, float, float, float],
    *,
    bounds_crs: int | str | CRS = 4326,
) -> TerrainGrid:
    """Crop aligned source tiles without changing their cell positions or values.

    If the crop limits already use the source grid's coordinates, use
    those limits directly. In an overlap, take the last usable height in
    the tile list. For a WGS84 crop across 180°, give a positive west
    and negative east longitude. The result uses continuous longitudes
    eastward from the west edge, with no interpolation at the date line.

    Args:
        paths: Aligned primary raster dataset paths, in compositing order.
        bounds: West, south, east, and north limits in the bounds coordinate reference.
        bounds_crs: Coordinate reference of those limits, WGS84 by default.

    Returns:
        The native grid window, with missing heights represented by NaN.

    Raises:
        ValueError: The requested bounds or primary tile grid is invalid.
    """
    if not paths:
        raise ValueError('source tiles and finite analysis bounds are required')
    datasets = [gdal.Open(str(path)) for path in paths]
    crs = datasets[0].GetProjection()
    reference = CRS.from_user_input(crs)
    x, y, offsets = _native_grid(datasets, reference)
    origin = (x.origin, x.step, 0.0, y.origin, 0.0, y.step)
    (row0, col0), (row1, col1), period = _crop_window(
        x, y, reference, bounds, bounds_crs
    )
    transform = (float(x.edge(col0)), x.step, 0.0, float(y.edge(row0)), 0.0, y.step)
    elevation = np.full((row1 - row0, col1 - col0), np.nan, dtype='float64')
    for dataset, (row, column) in zip(datasets, offsets, strict=True):
        row -= row0
        column -= col0
        _copy_native_tile(dataset, row, column, elevation)
        if period:
            # A single global file can contribute to both ends of the crop.
            _copy_native_tile(dataset, row, column + period, elevation)
    return TerrainGrid(
        elevation,
        transform,
        crs,
        native_origin=origin,
        window_offset=(row0, col0),
    )


def _copy_native_tile(
    dataset: gdal.Dataset,
    row: int,
    column: int,
    elevation: np.ndarray,
) -> None:
    """Copy valid heights from one tile into the part of the crop it covers.

    Args:
        dataset: GDAL elevation raster aligned to the crop.
        row: First tile row relative to the crop.
        column: First tile column relative to the crop.
        elevation: Two-dimensional crop array to update in place.
    """
    x0, y0 = max(0, column), max(0, row)
    x1 = min(elevation.shape[1], column + dataset.RasterXSize)
    y1 = min(elevation.shape[0], row + dataset.RasterYSize)
    if x1 <= x0 or y1 <= y0:
        return
    band = dataset.GetRasterBand(1)
    values = band.ReadAsArray(x0 - column, y0 - row, x1 - x0, y1 - y0)
    usable = (
        band.GetMaskBand().ReadAsArray(x0 - column, y0 - row, x1 - x0, y1 - y0) != 0
    )
    usable &= np.isfinite(values)
    elevation[y0:y1, x0:x1][usable] = values[usable]


def wrap_array_as_raster(values: np.ndarray, grid: TerrainGrid | None) -> gdal.Dataset:
    """Let GDAL write into an existing NumPy array at known map positions.

    Args:
        values: NumPy array with the terrain grid's shape.
        grid: Terrain grid, or None for geometry already in pixel coordinates.

    Returns:
        An in-memory GDAL dataset. Changes GDAL makes appear in ``values``.
    """
    destination = gdal_array.OpenArray(values)
    if destination is None:
        raise ValueError("GDAL could not open the terrain array")
    if grid is None:
        local = osr.SpatialReference()
        local.SetLocalCS("Pixel coordinates")
        destination.SetSpatialRef(local)
        destination.SetGeoTransform((0, 1, 0, 0, 0, 1))
    else:
        destination.SetGeoTransform(grid.transform)
        destination.SetProjection(CRS.from_user_input(grid.crs).to_wkt())
    return destination


def _align_height_rasters(paths: Sequence[str | Path], grid: TerrainGrid) -> np.ndarray:
    """Interpolate heights or height offsets onto the primary grid.

    Args:
        paths: GDAL rasters of heights or height offsets in metres.
        grid: Destination grid and coordinate reference.

    Returns:
        The aligned array, with NaN where the sources provide no value.
    """
    values = np.full(grid.elevation.shape, np.nan)
    destination = wrap_array_as_raster(values, grid)
    destination.GetRasterBand(1).SetNoDataValue(np.nan)
    gdal.Warp(
        destination,
        [str(path) for path in paths],
        resampleAlg='bilinear',
        dstNodata=np.nan,
    )
    return values


def prepare_elevation_grid(
    primary: Sequence[str | Path],
    bounds: tuple[float, float, float, float],
    secondary: Sequence[str | Path] = (),
    height_offset: str | Path | None = None,
    *,
    bounds_crs: int | str | CRS = 4326,
) -> TerrainGrid:
    """Read primary terrain and fill gaps from secondary terrain.

    Two maps can measure height from different zero levels. If the second
    map says 100 m and its offset here is +3 m, the height we use is 103 m.
    Keep the primary map's heights wherever they already exist.

    Args:
        primary: Aligned native raster paths in compositing order.
        bounds: West, south, east, and north limits for the crop.
        secondary: Optional raster paths supplying missing heights.
        height_offset: Optional raster of offsets in metres to add to secondary heights.
        bounds_crs: Coordinate reference of the requested bounds.

    Returns:
        The primary grid with finite heights and a count of filled cells.

    Raises:
        ValueError: The combined terrain sources leave cells without a finite height.
    """
    grid = read_native_elevation_crop(primary, bounds, bounds_crs=bounds_crs)
    missing = ~np.isfinite(grid.elevation)
    grid.secondary_cells = int(missing.sum())
    if missing.any() and secondary:
        values = _align_height_rasters(secondary, grid)
        if height_offset is not None:
            values += _align_height_rasters([height_offset], grid)
        grid.elevation[missing] = values[missing]
    remaining = int((~np.isfinite(grid.elevation)).sum())
    if remaining:
        raise ValueError(f'elevation sources leave {remaining} missing cells')
    return grid
