"""Compare mapped banks in channels only one water cell wide."""

from collections import defaultdict
from collections.abc import Collection, Iterator, Sequence
from typing import NamedTuple

import numpy as np
import shapely as shp
from shapely.affinity import translate

from worldatlas.geodesy.wgs84 import geodesic_distance
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.partition import geographic_cuts
from worldatlas.map_build.core.physical_codes import LAND_CELL_CODE, WATER_CELL_CODE
from worldatlas.map_build.core.rle import RowRunGrid
from worldatlas.map_build.division.contracts import CompiledFeature
from worldatlas.map_build.execution.control import check_cancelled
from worldatlas.map_build.physical.land_tiles import TILE_SIDE, LandSources
from worldatlas.map_build.physical.land_topology import Window, _coverage


class Channel(NamedTuple):
    """Two opposing land centres with one intervening water centre.

    The step (dx, dy) points from water to the bank on the same side
    of the geographic divide. The opposite bank lies across the line.
    """

    x: int
    y: int
    dx: int
    dy: int
    near: int
    far: int


def _channels(
    physical: RowRunGrid, owners: RowRunGrid, boundaries: Sequence[CompiledFeature]
) -> Iterator[Channel]:
    """Find water cells separated from exactly one bank by a land division.

    Yields:
        Cross sections with two different land owners in the parent.
    """
    grid = physical.grid
    cuts = geographic_cuts((dict(f['geometry']) for f in boundaries), grid)
    for y in cuts.wrap:
        cuts.horizontal[y].add(grid.width - 1)
    for dx, dy, edges in ((1, 0, cuts.horizontal), (0, 1, cuts.vertical)):
        for row, columns in edges.items():
            for column in columns:
                # A cut can have water on either side. A second cut
                # between the water and the other bank is ambiguous.
                for sign in (1, -1):
                    x = (column + max(sign, 0) * dx) % grid.width
                    y = row + max(sign, 0) * dy
                    i, j = sign * dx, sign * dy
                    if y < dy or y + dy >= grid.height:
                        continue
                    other_edge = (column + i) % grid.width
                    other_row = row + j
                    if other_edge in edges.get(other_row, ()):
                        continue
                    if physical.crop(y, x, x + 1)[0] != WATER_CELL_CODE:
                        continue
                    if any(
                        physical.crop(y + k * j, x + k * i, x + k * i + 1)[0]
                        != LAND_CELL_CODE
                        for k in (-1, 1)
                    ):
                        continue
                    a, b = (
                        int(owners.crop(y + k * j, x + k * i, x + k * i + 1)[0])
                        for k in (1, -1)
                    )
                    if a and b and a != b:
                        yield Channel(x, y, i, j, a, b)


def _nearer_bank(grid: Grid, channel: Channel, land: np.ndarray) -> bool:
    """Require the cross section and the surrounding shoreline to agree.

    Returns:
        True when a single open channel separates two distinct banks and
        both measurements favor the bank on the same side of the divide.
    """
    x, y, dx, dy, _, _ = channel
    origin = np.array([grid.longitude(x), grid.latitude(y)])
    offset = grid.step * np.array([dx, -dy])
    a, b = shp.Point(origin + offset), shp.Point(origin - offset)
    span = shp.LineString([a, b])
    sections = shp.get_parts(shp.intersection(land, span))
    sections = sections[~shp.is_empty(sections)]
    if len(sections) != 2:
        return False
    first, second = sorted(sections, key=a.distance)
    if not first.covers(a) or not second.covers(b):
        return False
    pt = shp.Point(origin)
    if first.distance(pt) >= second.distance(pt) or first.covers(pt):
        return False
    # A bend or a third island can be nearer than either crossing.
    # Scale this three-cell window by local WGS84 spacing. The nearest
    # point must be inside the circle inscribed in the window.
    step = np.array(
        [
            geodesic_distance(origin.tolist(), (origin + d).tolist())
            for d in np.array([[1, 0], [0, -1]]) * grid.step
        ]
    )
    metric = shp.transform(land, lambda points: (points - origin) * step / grid.step)
    distances = shp.distance(metric, shp.Point(0, 0))
    closest = land[distances == distances.min()]
    return (
        len(closest) == 1
        and closest[0].contains(a)
        and not closest[0].contains(b)
        and 0 < float(distances.min()) < 1.5 * float(step.min())
    )


def channel_banks(
    physical: RowRunGrid,
    owners: RowRunGrid,
    boundaries: Sequence[CompiledFeature],
    sources: LandSources,
) -> dict[int, list[Channel]]:
    """Measure competing banks once per parent from the pinned source polygons.

    Returns:
        Row to unambiguous crossings supported by the mapped shores.
    """
    grid = physical.grid
    columns = (grid.width + TILE_SIDE - 1) // TILE_SIDE
    groups: dict[tuple[int, ...], list[Channel]] = defaultdict(list)
    for ch in _channels(physical, owners, boundaries):
        x, y = ch.x, ch.y
        if y == 0 or y == grid.height - 1:
            continue
        # A source tile may end between the centre and one of its banks.
        tile_columns = sorted({k % grid.width // TILE_SIDE for k in (x - 1, x, x + 1)})
        keys = tuple(
            j * columns + i
            for j in range((y - 1) // TILE_SIDE, (y + 1) // TILE_SIDE + 1)
            for i in tile_columns
        )
        groups[keys].append(ch)
    by_cell: dict[tuple[int, int], list[Channel]] = defaultdict(list)
    with np.load(sources.index_path) as index:
        for keys, group in groups.items():
            check_cancelled()
            trees = [
                (shp.STRtree(c), w)
                for c, w in (
                    sources.polygons(index[str(k)]) for k in keys if str(k) in index
                )
            ]
            for ch in group:
                x, y = ch.x, ch.y
                box = Window(x - 1, x + 2, y - 1, y + 2).polygon(grid)
                coast = shp.union_all([_coverage(c, box) for c, _ in trees])
                water = shp.union_all([_coverage(w, box) for _, w in trees])
                land = coast - water
                if x in (0, grid.width - 1):
                    offset = 360 if x == 0 else -360
                    other = translate(box, xoff=offset)
                    west = shp.union_all([_coverage(c, other) for c, _ in trees])
                    holes = shp.union_all([_coverage(w, other) for _, w in trees])
                    land = land.union(translate(west - holes, xoff=-offset))
                if _nearer_bank(grid, ch, shp.get_parts(land)):
                    by_cell[x, y].append(ch)
    by_row: dict[int, list[Channel]] = defaultdict(list)
    for (_, y), crossings in by_cell.items():
        # At a bend both axes may cross. Never let processing order
        # decide between different pairs of owners.
        if len({(c.near, c.far) for c in crossings}) == 1:
            by_row[y].extend(crossings)
    return dict(by_row)


def compare_banks(
    grid: Grid,
    channels: dict[int, list[Channel]],
    owners: np.ndarray,
    first_column: int,
    first_row: int,
    participants: Collection[int],
    limit: float | None,
) -> None:
    """Use the mapped banks for competing shores inside one search window.

    Only a claim for the opposite bank can change. A third owner, a cell
    outside the rule, or a bank ineligible for this basin cannot compete.
    The coastal cutoff still measures WGS84 distance to a land cell centre.
    """
    for y in range(first_row, first_row + len(owners)):
        for ch in channels.get(y, ()):
            i, j = y - first_row, ch.x - first_column
            if (
                not 0 <= j < owners.shape[1]
                or owners[i, j] != ch.far
                or ch.near not in participants
            ):
                continue
            if (
                limit is not None
                and geodesic_distance(
                    (float(grid.longitude(ch.x)), float(grid.latitude(y))),
                    (
                        float(grid.longitude(ch.x + ch.dx)),
                        float(grid.latitude(y + ch.dy)),
                    ),
                )
                > limit
            ):
                continue
            owners[i, j] = ch.near
