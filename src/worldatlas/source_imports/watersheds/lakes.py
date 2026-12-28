"""Connect selected lake polygons to their mapped downstream drainage."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Annotated

import numpy as np
from pydantic import Field
from shapely.geometry import LineString, Point, Polygon

from worldatlas.geodesy.geojson import read_geometry
from worldatlas.geodesy.longitude import (
    align_polygon_to_signed_grid,
    rectangles_from_wgs84_bounds,
)
from worldatlas.shared.text import NonEmptyText
from worldatlas.source_imports.boundaries.sources import Sources, VectorSelection
from worldatlas.source_imports.vector.features import read_provider_geometries
from worldatlas.source_imports.watersheds.terrain import TerrainGrid
from worldatlas.source_imports.watersheds.waterways import (
    Waterways,
    rasterize_waterways,
)


class LakeLayer(VectorSelection, closed=True):
    """Map provider lake IDs in one layer to their outgoing OSM way IDs."""

    outlets: Annotated[dict[NonEmptyText, NonEmptyText | int], Field(min_length=1)]


def _outlet_group(
    copies: Sequence[Polygon],
    outlet: str,
    network: Waterways,
    assigned: Mapping[tuple[str, str], tuple[int, ...]],
) -> int:
    """Check the flow direction and destination at every mapped lake contact.

    Args:
        copies: All longitude copies of the lake, including its island holes.
        outlet: Expected outgoing OSM way ID.
        network: Directed rivers and streams, after any reviewed reversals.
        assigned: Downstream groups by directed edge in the network.

    Returns:
        The single destination shared by the lake's tributaries and outlet.

    Raises:
        ValueError: The outlet is missing, ambiguous or has conflicting drainage.
    """
    exits = set()
    groups = set()
    contacts = (
        (query, way) for query, ways in network.stream_contacts(copies) for way in ways
    )
    for water, way in contacts:
        line = network.way_line(way)
        wet = line.intersection(water)
        # A way can start on shore or pass through the lake. A grazing
        # contact, a shared bank or repeated crossings cannot prove an exit.
        if (
            not line.is_simple
            or not isinstance(wet, (Point, LineString))
            or line.intersection(water.boundary).length > 0
            or (isinstance(wet, Point) and not line.boundary.covers(wet))
        ):
            raise ValueError(f'ambiguous lake contact on OSM way {way}')
        end_point = Point(line.coords[-1])
        if not water.covers(end_point):
            if Polygon(water.exterior).covers(end_point):
                raise ValueError(f'OSM way {way} ends on a lake island')
            exits.add(way)
        for (start, first), (end, last) in network.iter_way_connection_pairs(way):
            if not network.way_line(way, start, end).intersects(water):
                continue
            destinations = assigned.get((first, last), ())
            if len(destinations) != 1:
                raise ValueError(f'OSM way {way} needs one known drainage group')
            groups.add(destinations[0])
    # Multiple outlets are compatible with a divide only if they all drain
    # to the same side. The named way must itself carry water out of the lake.
    if outlet not in exits:
        raise ValueError(f'expected outlet {outlet}, found {sorted(exits)}')
    if len(groups) != 1:
        raise ValueError(f'conflicting drainage groups at lake outlet {outlet}')
    return groups.pop()


def read_lake_destinations(
    sources: Sources,
    layers: Sequence[LakeLayer],
    network: Waterways,
    assigned: Mapping[tuple[str, str], tuple[int, ...]],
    bounds: Sequence[tuple[float, float, float, float]],
) -> dict[int, list[Polygon]]:
    """Load reviewed lake outlines once for all terrain crops.

    Args:
        sources: Files keyed by recipe alias.
        layers: Selected polygons and the OSM ways that drain them.
        network: Directed river and stream network.
        assigned: Downstream groups by directed edge.
        bounds: West, south, east and north of each crop in WGS84 degrees.

    Returns:
        Water polygons grouped by their verified drainage destination.

    Raises:
        ValueError: A selection lacks a usable polygon or a clear downstream destination.
    """
    if not layers:
        return {}
    crops = [area for crop in bounds for area in rectangles_from_wgs84_bounds(crop)]
    lakes = defaultdict(list)
    for layer in layers:
        geometries = read_provider_geometries(
            sources.files[layer['source']],
            id_field=layer['id_field'],
            source_feature_ids=layer['outlets'],
            member=layer.get('member'),
            layer=layer.get('layer'),
            horizontal_only=True,
        )
        for key, way in layer['outlets'].items():
            shape = read_geometry(geometries[key])
            if not isinstance(shape, Polygon):
                raise ValueError(f'lake {key} must be one polygon in the terrain')
            copies = list(align_polygon_to_signed_grid(shape))
            if not all(part.is_valid for part in copies):
                raise ValueError('expected valid geometry')
            local = [
                part for part in copies if any(part.intersects(crop) for crop in crops)
            ]
            if not local:
                raise ValueError(f'lake {key} must be one polygon in the terrain')
            # The outlet may be on the opposite side of 180° from the terrain.
            group = _outlet_group(copies, str(way), network, assigned)
            lakes[group].extend(local)
    return dict(lakes)


def seed_lake_outlets(
    grid: TerrainGrid,
    lakes: Mapping[int, list[Polygon]],
    seeds: dict[int, np.ndarray],
    coast: np.ndarray | None,
) -> np.ndarray | None:
    """Stop terrain flow at lake water and mark it with its downstream group.

    Args:
        grid: Native terrain crop.
        lakes: Water polygons by downstream group.
        seeds: Stream destination masks, updated in place.
        coast: Optional coastal stops, kept separate for shoreline classification.

    Returns:
        Combined outlet mask for filling depressions and routing flow.

    Raises:
        ValueError: A terrain cell belongs to conflicting drainage destinations.
    """
    if not lakes:
        return coast
    # A divide can span many crops. Allocate masks only where a lake meets the crop.
    areas = rectangles_from_wgs84_bounds(grid.geographic_bounds())
    stops = coast
    for group, polygons in lakes.items():
        local = [p for p in polygons if any(p.intersects(area) for area in areas)]
        if not local:
            continue
        water = rasterize_waterways(local, grid)
        if any((water & cells).any() for g, cells in seeds.items() if g != group):
            raise ValueError('lake cells conflict with another drainage group')
        if coast is not None and (water & coast).any():
            raise ValueError('inland lake overlaps coastal outlets')
        seeds[group] |= water
        # Reuse this group's scratch mask without modifying the coastal stops.
        if stops is not None:
            water |= stops
        stops = water
    return stops
