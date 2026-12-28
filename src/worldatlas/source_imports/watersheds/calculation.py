"""Compute the terrain sections and check mapped rivers for a boundary recipe."""

import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import NamedTuple, NotRequired, cast

import numpy as np
import shapely
from shapely.geometry import LineString
from typing_extensions import TypedDict

from worldatlas.geodesy.wgs84 import longitude_key
from worldatlas.shared.text import NonEmptyText
from worldatlas.source_imports.boundaries.recipe import (
    BoundarySection,
    FlowConnection,
)
from worldatlas.source_imports.boundaries.sources import (
    FileSelection,
    GridReference,
    Sources,
)
from worldatlas.source_imports.watersheds.basins import Basins, OutletCoverage
from worldatlas.source_imports.watersheds.boundary import (
    Divide,
    StreamHeadConnection,
    cell_containing_point,
    connect_divide_to_stream_head,
)
from worldatlas.source_imports.watersheds.coastline import CoastalLand
from worldatlas.source_imports.watersheds.drainage import (
    compute_cell_flow,
    trace_destination_masks,
    unique_destination_labels,
)
from worldatlas.source_imports.watersheds.lakes import (
    LakeLayer,
    read_lake_destinations,
    seed_lake_outlets,
)
from worldatlas.source_imports.watersheds.terrain import (
    ElevationCrop,
    TerrainGrid,
    geographic_envelope,
    open_elevation_crops,
)
from worldatlas.source_imports.watersheds.waterways import (
    DrainageReport,
    MappedDrainage,
    RiverCrossingReport,
    WaterwayRasterReport,
    Waterways,
    rasterize_waterway_destinations,
)

LOGGER = logging.getLogger(__name__)

Bounds = tuple[float, float, float, float]


class ClosedSink(TypedDict, closed=True):
    """Stop flow at a reviewed inland location and label its destination."""

    point: GridReference
    group: int | NonEmptyText


class TerrainDomain(TypedDict):
    """Choose how much terrain to read and which part can supply the divide.

    Two crops can overlap so both have room to trace streams near their
    edges. Give each crop a smaller ``output_bounds`` to choose where it
    contributes boundary edges. Both boxes use the same coordinate system.
    """

    bounds: Bounds
    crs: NotRequired[NonEmptyText | int]
    output_bounds: NotRequired[Bounds | None]


class DrainageSettings(TypedDict):
    """Identify the basin and stream data used to label drainage destinations.

    For example, if ``basin_attribute`` is ``MAIN_BAS``, read each polygon's
    basin ID from that field. Groups ``{"3": [41, 42], "7": [99]}`` label
    water reaching basins 41 or 42 as group 3 and basin 99 as group 7.
    """

    basins: list[NonEmptyText | FileSelection]
    basin_attribute: NonEmptyText
    groups: dict[NonEmptyText, list[NonEmptyText | int]]
    waterways: NotRequired[list[NonEmptyText | FileSelection]]
    lakes: NotRequired[list[LakeLayer]]
    reverse_waterways: NotRequired[list[NonEmptyText | int]]
    waterway_groups: NotRequired[dict[NonEmptyText, list[NonEmptyText | int]]]


class TerrainSettings(TypedDict):
    """Select elevation inputs, calculation windows, and divides to extract.

    ``drainage`` names the settings for classifying where water goes.
    ``interfaces`` selects which divides to build from those groups. For
    example, ``[[3, 7]]`` selects the divide between groups 3 and 7.
    """

    domains: list[TerrainDomain]
    primary: list[NonEmptyText | FileSelection]
    drainage: NonEmptyText
    interfaces: list[tuple[int | NonEmptyText, int | NonEmptyText]]
    secondary: NotRequired[list[NonEmptyText | FileSelection]]
    height_offset: NotRequired[NonEmptyText]
    closed_sinks: NotRequired[list[ClosedSink]]
    coastal_land: NotRequired[NonEmptyText | FileSelection]


class CoastalReport(TypedDict):
    """Count ocean cells and shore outlets and record how they were labeled."""

    ocean_cells: int
    land_outlet_cells: int
    river_basin_conflicts: int
    source_coverage: NotRequired[OutletCoverage]


class CoastalStops(NamedTuple):
    """Identify ocean and shoreline flow stops within one terrain crop."""

    outlets: np.ndarray
    ocean: np.ndarray
    drainage_groups: np.ndarray
    report: CoastalReport


class TerrainCropReport(TypedDict):
    """Describe a terrain crop's bounds, drainage counts and calculation times."""

    bounds: Bounds
    output_bounds: Bounds | None
    shape: list[int]
    bounds_crs: int | str
    secondary_cells: int
    unknown_cells: int
    shared_drainage_cells: int
    raised_cells: int
    max_raise_m: float
    seeds: WaterwayRasterReport
    terrain_seconds: float
    coast: CoastalReport | None
    seed_seconds: float
    drainage_seconds: float
    divide_seconds: float
    seconds: float


class TerrainNetworkReport(MappedDrainage):
    """Describe the part of a mapped drainage network considered for this terrain."""

    river_and_stream_ways_in_domains: int
    river_and_stream_ways_in_sources: int
    reversed_waterways: dict[str, int]


class TerrainDivideReport(TypedDict):
    """Report the crops and mapped waterways used to calculate one divide."""

    domains: list[TerrainCropReport]
    network: TerrainNetworkReport


class TerrainAnalysisReport(TerrainDivideReport):
    """Include the time to load the stream network and complete the terrain."""

    network_seconds: float
    seconds: float


class TerrainDivide(NamedTuple):
    """Bundle the calculated divide, stream-head routes and terrain report."""

    divide: Divide
    routes: dict[int, tuple[LineString, StreamHeadConnection]]
    report: TerrainDivideReport


@dataclass
class WatershedSections:
    """Collect calculated sections, their measurements and the networks to check."""

    divides: dict[str, Divide] = field(default_factory=dict)
    routes: dict[int, tuple[LineString, StreamHeadConnection]] = field(
        default_factory=dict
    )
    networks: dict[Waterways, dict[str, dict[str, int]]] = field(default_factory=dict)
    terrain: dict[str, TerrainAnalysisReport] = field(default_factory=dict)

    def check_crossings(
        self, line: LineString, followed_sources: Sequence[LineString]
    ) -> list[RiverCrossingReport]:
        """Check the finished boundary against each distinct drainage network.

        Args:
            line: Assembled line in signed longitudes.
            followed_sources: Stretches that deliberately follow published lines.

        Returns:
            River contacts and crossing checks for each network.
        """
        followed = shapely.union_all(followed_sources) if followed_sources else None
        return [
            network.check_boundary_crossings(
                line, shared_forks=forks, followed_source_line=followed
            )
            for network, forks in self.networks.items()
        ]


def calculate_watersheds(
    sources: Sources,
    lines: Mapping[str, LineString],
    sections: Sequence[BoundarySection],
    terrains: Mapping[str, TerrainSettings],
    drainage: Mapping[str, DrainageSettings],
) -> WatershedSections:
    """Build the requested divide graphs and stream-head paths.

    Args:
        sources: Resolver for the recipe's verified files.
        lines: Published lines used to locate reviewed points.
        sections: Ordered boundary sections, including flow and waypoint choices.
        terrains: Terrain settings by name.
        drainage: Drainage settings by name.

    Returns:
        Calculated paths, reports and networks for the final crossing check.

    Raises:
        ValueError: A terrain or drainage selection cannot be calculated.
    """
    result = WatershedSections()
    for name, settings in terrains.items():
        phase = time.monotonic()
        drainage_name = settings['drainage']
        if drainage_name not in drainage:
            raise ValueError(
                f'terrain {name!r} refers to unknown drainage settings {drainage_name!r}'
            )
        destination_settings = drainage[drainage_name]
        domains = settings['domains']
        if not domains:
            raise ValueError('terrain requires at least one analysis domain')

        # Drainage also samples basin and river vectors in the signed grid.
        if any(domain['bounds'][0] >= domain['bounds'][2] for domain in domains):
            raise ValueError('a native terrain divide requires increasing bounds')
        primary = [sources.resolve_raster_path(item) for item in settings['primary']]
        windows = ((domain['bounds'], domain.get('crs', 4326)) for domain in domains)
        with open_elevation_crops(primary, windows) as crops:
            terrain_drainage = _read_terrain_drainage(
                sources, settings, destination_settings, crops
            )
            shared_forks = result.networks.setdefault(terrain_drainage.network, {})
            shared_forks.update(
                _selected_shared_forks(
                    name,
                    settings['interfaces'],
                    sections,
                    sources,
                    lines,
                    terrain_drainage,
                )
            )
            network_seconds = time.monotonic() - phase
            divide, routes, terrain_report = _build_terrain_divide(
                sources, lines, name, settings, crops, terrain_drainage, sections
            )
        result.divides[name] = divide
        result.routes.update(routes)
        result.terrain[name] = {
            **terrain_report,
            'network_seconds': network_seconds,
            'seconds': time.monotonic() - phase,
        }
    return result


@dataclass
class _TerrainDrainage:
    """Hold the shoreline, basins, and known destinations of mapped streams."""

    basins: Basins
    coastal_land: CoastalLand | None
    network: Waterways
    assigned: dict[tuple[str, str], tuple[int, ...]]
    lakes: dict[int, list[shapely.Polygon]]
    network_report: DrainageReport
    reversed_ways: list[str]


def _read_terrain_drainage(
    sources: Sources,
    terrain_settings: TerrainSettings,
    drainage_settings: DrainageSettings,
    crops: Sequence[ElevationCrop],
) -> _TerrainDrainage:
    """Load the basin map and find where each mapped stream drains.

    Args:
        sources: Verified files named by the recipe.
        terrain_settings: Terrain settings with optional land polygons.
        drainage_settings: Basin selections, stream sources, and known destinations.
        crops: Native cell windows that the drainage data must cover.

    Returns:
        Shoreline and basins covering the crops, the stream network, and known
        destinations keyed by (upstream node ID, downstream node ID).

    Raises:
        ValueError: A stream that affects a crop has an unresolved route.
    """
    # A stream in the outer part of an edge cell can seed the divide even
    # when it lies outside the requested bounds. Check each crop separately.
    geographic_bounds = [crop.geographic_bounds() for crop in crops]
    bounds = geographic_envelope(geographic_bounds)
    coastal_land = None
    if 'coastal_land' in terrain_settings:
        coastal_land = CoastalLand(
            sources.resolve_vector_path(terrain_settings['coastal_land']), bounds
        )
    reversed_ways = [
        str(ident) for ident in drainage_settings.get('reverse_waterways', [])
    ]
    network = sources.read_osm_network(
        drainage_settings.get('waterways', []),
        rivers_and_streams_only=True,
        reverse=reversed_ways,
    )
    if network.drainage_nodes:
        # A stream can cross our terrain crop and reach its outlet
        # farther away. Read the basin map far enough to find that outlet.
        bounds = (
            min(bounds[0], min(p[0] for p in network.drainage_nodes.values())),
            min(bounds[1], min(p[1] for p in network.drainage_nodes.values())),
            max(bounds[2], max(p[0] for p in network.drainage_nodes.values())),
            max(bounds[3], max(p[1] for p in network.drainage_nodes.values())),
        )
    basins = Basins(
        [sources.resolve_vector_path(source) for source in drainage_settings['basins']],
        drainage_settings['basin_attribute'],
        drainage_settings['groups'],
        bounds,
    )
    assigned, network_report = (
        network.trace_destinations_from_ways(drainage_settings['waterway_groups'])
        if 'waterway_groups' in drainage_settings
        else network.trace_destinations_from_basins(basins)
    )
    network.require_known_drainage_in_bounds(geographic_bounds, network_report)
    lakes = read_lake_destinations(
        sources,
        drainage_settings.get('lakes', []),
        network,
        assigned,
        geographic_bounds,
    )
    return _TerrainDrainage(
        basins, coastal_land, network, assigned, lakes, network_report, reversed_ways
    )


def _selected_shared_forks(
    name: str,
    interfaces: Sequence[tuple[int | str, int | str]],
    sections: Sequence[BoundarySection],
    sources: Sources,
    lines: Mapping[str, LineString],
    drainage: _TerrainDrainage,
) -> dict[str, dict[str, int]]:
    """Find reviewed divide waypoints where a stream drains to both sides.

    Args:
        name: Terrain name used to select sections that follow this divide.
        interfaces: Drainage group pairs this terrain is meant to separate.
        sections: Boundary sections, including any reviewed waypoints.
        sources: Resolver for OSM nodes named in the recipe.
        lines: Loaded source lines kept by recipe name.
        drainage: The terrain's mapped stream network and known destinations.

    Returns:
        A mapping from accepted fork node IDs to the group of each immediate
        downstream node. The final crossing check still checks their geometry.
    """
    network, assigned = drainage.network, drainage.assigned
    shared_forks = {}
    # A named fork can be a boundary waypoint if its branches drain to
    # the two groups we are separating, for example 3 and 7.
    for section in sections:
        if 'divide' not in section or section['divide'] != name:
            continue
        if 'via' not in section:
            continue
        for waypoint in section['via']:
            if 'node' not in waypoint:
                continue
            node = str(waypoint['node'])
            destinations = network.drainage_groups_by_outgoing_node(node, assigned)
            groups = set(destinations.values())
            if (
                len(groups) == 2
                and any(groups == set(map(int, pair)) for pair in interfaces)
                and longitude_key(network.drainage_nodes[node])
                == longitude_key(sources.resolve_recipe_point(waypoint, lines))
            ):
                shared_forks[node] = destinations
    return shared_forks


def _seed_reviewed_destinations(
    grid: TerrainGrid,
    seeds: dict[int, np.ndarray],
    sources: Sources,
    lines: Mapping[str, LineString],
    sinks: Sequence[tuple[tuple[float, float], int]],
    stream_head_sections: Sequence[tuple[int, FlowConnection]],
) -> tuple[list[tuple[int, int]], set[int]]:
    """Mark the groups of stream heads and inland outlets named in the recipe.

    Args:
        grid: Crop where the points are located.
        seeds: Boolean grids by destination group, updated in place.
        sources: Resolver for reviewed stream-head points.
        lines: Named source lines used to locate intersections.
        sinks: Reviewed inland points paired with their destination group.
        stream_head_sections: Section indices and stream-head settings.

    Returns:
        Local (row, column) pairs where flow stops inland and the indices of
        the recipe's inland outlets that this crop covered.

    Raises:
        ValueError: A reviewed point disagrees with mapped stream drainage.
    """

    def seed_point(row: int, column: int, group: int, message: str) -> None:
        """Mark a cell as draining to the specified group.

        Args:
            row: Terrain row of the selected point.
            column: Terrain column of the selected point.
            group: Known destination ID.
            message: Error message if a mapped stream disagrees.

        Raises:
            ValueError: The cell already has a different known destination.
        """
        present = {g for g, cells in seeds.items() if cells[row, column]}
        # If the river at this cell says group 3, an explicit point
        # cannot overwrite it with group 7.
        if present and present != {group}:
            raise ValueError(message)
        if group not in seeds:
            seeds[group] = np.zeros(grid.elevation.shape, dtype=bool)
        seeds[group][row, column] = True

    for _, flow_settings in stream_head_sections:
        point = sources.resolve_recipe_point(flow_settings['point'], lines)
        row, column = cast(tuple[int, int], cell_containing_point(grid, point))
        group = int(flow_settings['inside_group'])
        seed_point(
            row,
            column,
            group,
            'source stream head conflicts with a mapped drainage group',
        )
    closed_cells, covered_sinks = [], set()
    for index, (point, group) in enumerate(sinks):
        cell = cell_containing_point(grid, point, required=False)
        if cell is None:
            continue
        row, column = cell
        seed_point(
            row,
            column,
            group,
            'closed drainage destination conflicts with a mapped group',
        )
        closed_cells.append((row, column))
        covered_sinks.add(index)
    return closed_cells, covered_sinks


def _classify_shore(
    grid: TerrainGrid,
    coastal_land: CoastalLand,
    basins: Basins,
    seeds: Mapping[int, np.ndarray],
) -> CoastalStops:
    """Locate ocean and shoreline stops and label them from known destinations.

    Args:
        grid: Terrain crop to classify.
        coastal_land: Polygon coverage of land in this drainage area.
        basins: Basin map for labeling shoreline outlets.
        seeds: Boolean masks of known stream destinations by group.

    Returns:
        Boolean grids for all stops and for ocean cells, a grid of group
        labels (-1 means unknown), and counts for the coastal report.
    """
    ocean = coastal_land.ocean_cells(grid)
    outlets, coastal_labels = basins.classify_coastal_outlets(grid, ocean)
    unique_seeds = unique_destination_labels(seeds, grid.elevation.shape)
    conflict = (
        (unique_seeds >= 0) & (coastal_labels >= 0) & (unique_seeds != coastal_labels)
    )
    # At the shore, a river with a known route can give a
    # better answer than the basin outline. Count disagreements.
    coastal_labels[unique_seeds >= 0] = unique_seeds[unique_seeds >= 0]
    coast_report: CoastalReport = {
        'ocean_cells': int(ocean.sum()),
        'land_outlet_cells': int((outlets & ~ocean).sum()),
        'river_basin_conflicts': int(conflict.sum()),
    }
    return CoastalStops(outlets, ocean, coastal_labels, coast_report)


def _add_domain_divide(
    sources: Sources,
    lines: Mapping[str, LineString],
    settings: TerrainSettings,
    domain: TerrainDomain,
    crop: ElevationCrop,
    drainage: _TerrainDrainage,
    sinks: Sequence[tuple[tuple[float, float], int]],
    stream_head_sections: Sequence[tuple[int, FlowConnection]],
    divide: Divide,
) -> tuple[
    TerrainCropReport,
    list[str],
    set[int],
    dict[int, tuple[LineString, StreamHeadConnection]],
]:
    """Find the divide edges and any stream-head routes inside one terrain crop.

    Args:
        sources: Resolver for terrain rasters and recipe points.
        lines: Loaded source lines used to resolve intersection points.
        settings: Terrain inputs and group pairs.
        domain: The crop bounds and optional smaller bounds for output edges.
        crop: The native cell window for this domain.
        drainage: Basin and stream destinations used to label where cells drain.
        sinks: Reviewed (longitude, latitude) pairs with known group IDs.
        stream_head_sections: Section index and recipe for each stream-head route.
        divide: Graph to receive the selected edges from this crop.

    Returns:
        Crop report, OSM ways read in the crop, indices of inland sinks
        covered by it, and finished stream-head routes keyed by section index.
    """
    basins, network, assigned = drainage.basins, drainage.network, drainage.assigned
    connections = {}
    # Read heights, mark where mapped rivers drain, then trace the
    # other cells downhill to those rivers or to known outlets.
    bounds = domain['bounds']
    output_bounds = domain.get('output_bounds')
    bounds_crs = domain.get('crs', 4326)
    tick = time.monotonic()
    grid = crop.read(
        [sources.resolve_raster_path(item) for item in settings.get('secondary', [])],
        sources.resolve_raster_path(settings['height_offset'])
        if 'height_offset' in settings
        else None,
    )
    terrain_seconds = time.monotonic() - tick
    step = time.monotonic()
    seeds, seed_report, way_ids = rasterize_waterway_destinations(
        network, assigned, grid
    )

    closed_cells, covered_sinks = _seed_reviewed_destinations(
        grid, seeds, sources, lines, sinks, stream_head_sections
    )
    outlets, coastal_labels, ocean = None, None, None
    coast_report: CoastalReport | None = None
    if drainage.coastal_land is not None:
        outlets, ocean, coastal_labels, coast_report = _classify_shore(
            grid, drainage.coastal_land, basins, seeds
        )
    flow_outlets = seed_lake_outlets(grid, drainage.lakes, seeds, outlets)
    seed_seconds = time.monotonic() - step
    step = time.monotonic()
    filled_elevation, flow = compute_cell_flow(grid, closed_cells, outlets=flow_outlets)
    terminals = basins.classify_crop_exits(grid, flow)
    if coastal_labels is not None and coast_report is not None:
        assert outlets is not None and ocean is not None
        coastal_labels, coverage_report = basins.classify_uncovered_outlets(
            grid, flow, outlets & ~ocean, coastal_labels, seeds
        )
        coast_report['source_coverage'] = coverage_report
        # At ocean and shore stops, use the shoreline results in
        # place of the crop-edge lookup, even if the group is unknown.
        terminals[outlets] = coastal_labels[outlets]
    labels = trace_destination_masks(flow, seeds, terminals)
    drainage_seconds = time.monotonic() - step
    step = time.monotonic()
    divide.add_catchment_edges(
        grid,
        labels,
        settings['interfaces'],
        output_bounds,
        bounds_crs=bounds_crs,
    )
    for index, flow_settings in stream_head_sections:
        curve, receipt = connect_divide_to_stream_head(
            grid,
            flow,
            unique_destination_labels(labels, flow.shape),
            sources.resolve_recipe_point(flow_settings['point'], lines),
            int(flow_settings['inside_group']),
            flow_settings['outside_groups'],
            flow_settings['max_step_m'],
        )
        connections[index] = curve, receipt
    destination_count = np.zeros(flow.shape, dtype='int64')
    for cells in labels.values():
        destination_count += cells
    report: TerrainCropReport = {
        'bounds': bounds,
        'output_bounds': output_bounds,
        'shape': list(flow.shape),
        'bounds_crs': bounds_crs,
        'secondary_cells': grid.secondary_cells,
        'unknown_cells': int((destination_count == 0).sum()),
        'shared_drainage_cells': int((destination_count > 1).sum()),
        'raised_cells': int((filled_elevation > grid.elevation).sum()),
        'max_raise_m': float((filled_elevation - grid.elevation).max()),
        'seeds': seed_report,
        'terrain_seconds': terrain_seconds,
        'coast': coast_report,
        'seed_seconds': seed_seconds,
        'drainage_seconds': drainage_seconds,
        'divide_seconds': time.monotonic() - step,
        'seconds': time.monotonic() - tick,
    }
    return report, way_ids, covered_sinks, connections


def _build_terrain_divide(
    sources: Sources,
    lines: Mapping[str, LineString],
    name: str,
    settings: TerrainSettings,
    crops: Sequence[ElevationCrop],
    drainage: _TerrainDrainage,
    sections: Sequence[BoundarySection],
) -> TerrainDivide:
    """Combine edges from one terrain's crops into the divide used by its sections.

    Args:
        sources: Resolver for verified raster inputs and points.
        lines: Loaded source lines used to locate intersection points.
        name: Terrain name referred to by boundary sections.
        settings: Terrain crops, group pairs, and optional stopping points.
        crops: Native cell windows in domain order.
        drainage: Basin coverage and mapped stream destinations.
        sections: Boundary sections using this terrain or another source.

    Returns:
        The graph of eligible edges, stream-head routes by section index,
        and a report of the crops and mapped streams.

    Raises:
        ValueError: A reviewed sink falls outside all crops, or a stream-head
            route lacks one continuous analysis crop.
    """
    stream_head_sections = [
        (i, section['flow'])
        for i, section in enumerate(sections)
        if 'flow' in section and section['flow']['terrain'] == name
    ]
    if stream_head_sections and len(settings['domains']) != 1:
        raise ValueError(
            'a stream-head connection requires one continuous terrain domain'
        )
    divide, domain_reports, relevant_ways = Divide(), [], set()
    sinks = [
        (sources.resolve_grid_reference(sink['point'], lines), int(sink['group']))
        for sink in settings.get('closed_sinks', [])
    ]
    if any(group < 0 for _, group in sinks):
        raise ValueError('closed drainage destinations require known group IDs')
    covered_sinks = set()

    connections = {}
    for domain, crop in zip(settings['domains'], crops, strict=True):
        crop_report, ways, covered, routes = _add_domain_divide(
            sources,
            lines,
            settings,
            domain,
            crop,
            drainage,
            sinks,
            stream_head_sections,
            divide,
        )
        domain_reports.append(crop_report)
        relevant_ways.update(ways)
        covered_sinks.update(covered)
        connections.update(routes)
        LOGGER.info(
            '%s: %s cells, %.2f seconds',
            name,
            tuple(crop_report['shape']),
            crop_report['seconds'],
        )
    if len(covered_sinks) != len(sinks):
        raise ValueError('closed drainage destination is outside every analysis domain')
    # Report only the drainage checks that apply to this terrain. Unresolved
    # routes within the crops have already been rejected before terrain work.
    traced = drainage.network_report
    network_report: TerrainNetworkReport = {
        'ambiguous': [way for way in traced['ambiguous'] if way in relevant_ways],
        'unassigned': [way for way in traced['unassigned'] if way in relevant_ways],
        'incomplete': traced['incomplete'],
        'shared_sections': [
            section
            for section in traced['shared_sections']
            if any(way in relevant_ways for way, _, _ in section['source_segments'])
        ],
        'river_and_stream_ways_in_domains': len(relevant_ways),
        'river_and_stream_ways_in_sources': len(drainage.network.river_and_stream_ids),
        'reversed_waterways': {
            ident: drainage.network.ways[ident].version
            for ident in drainage.reversed_ways
        },
    }
    if 'basin_exit_before_way_endpoint' in traced:
        network_report['basin_exit_before_way_endpoint'] = traced[
            'basin_exit_before_way_endpoint'
        ]
    return TerrainDivide(
        divide, connections, {'domains': domain_reports, 'network': network_report}
    )
