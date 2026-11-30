"""Build small grids and shore lookup tables for water assignment tests."""

import numpy as np

from worldatlas.geodesy.wgs84 import unit_sphere
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.rle import RowRunGrid, RowRunIndex
from worldatlas.map_build.division.shores import ShoreGeometry


def rle(array):
    height, width = array.shape
    rows = [0]
    runs = []
    for row in array:
        for i, x in enumerate(row):
            if i == len(row) - 1 or row[i + 1] != x:
                runs.extend((i + 1, int(x)))
        rows.append(len(runs) // 2)
    return RowRunGrid(
        Grid(width, height, 360 / width),
        RowRunIndex(0, np.array(rows, dtype="<u4")),
        np.array(runs, dtype="<u4"),
    )


def production_shore_centers(physical, land):
    geometry = ShoreGeometry(rle(physical))
    shores = geometry.label_by_land_owner(rle(land))
    return shores.shore_cell_centers()


def dense_shore_centers(physical, land):
    """Independently enumerate the shore cells in a small dense test grid."""
    height, width = physical.shape
    step = 360 / width
    cells = []
    for y in range(height):
        for x in range(width):
            owner = land[y, x]
            if physical[y, x] != 17 or owner == 0:
                continue
            neighbors = ((y, x - 1), (y, x + 1), (y - 1, x), (y + 1, x))
            if any(0 <= row < height and physical[row, col % width] == 1
                   for row, col in neighbors):
                cells.append((y, x, owner))
    y, x, entity_ids = np.asarray(cells, dtype=np.int64).reshape(-1, 3).T
    lat = 90 - (y + 0.5) * step
    lon = -180 + (x + 0.5) * step
    return {
        "unit_sphere_points": unit_sphere(lat, lon),
        "latitudes": lat,
        "longitudes": lon,
        "owner_entity_ids": entity_ids,
    }
