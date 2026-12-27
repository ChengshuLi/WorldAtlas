"""Build and save a boundary from the files and choices named in a recipe."""

import hashlib
import logging
import platform
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib.metadata import version
from itertools import pairwise
from pathlib import Path
from typing import NamedTuple, NotRequired, cast

import numpy as np
import pyproj
import shapely
from osgeo import gdal, osr
from pyproj import Transformer, datadir
from shapely.geometry import LineString
from typing_extensions import TypedDict

from worldatlas.geodesy.geojson import Position
from worldatlas.geodesy.wgs84 import (
    geodesic,
    geodesic_distance,
    longitude_in_range,
)
from worldatlas.shared.files import JSONValue
from worldatlas.shared.text import NonEmptyText
from worldatlas.source_imports.shared.boundary_sections import (
    SectionBreaks,
    section_breaks_digest,
)
from worldatlas.source_imports.shared.recipe_types import SourceId
from worldatlas.source_imports.shared.runtime import Runtime
from worldatlas.source_imports.shared.sources import acquire_sources
from worldatlas.source_imports.shared.storage import Feature, save_features
from worldatlas.source_imports.watersheds.basins import Basins, OutletCoverage
from worldatlas.source_imports.watersheds.boundary import (
    BoundaryGeometry,
    Divide,
    Join,
    StreamHeadConnection,
    WaypointConnection,
    assemble_boundary_line,
    cell_containing_point,
    choose_intersection_join,
    connect_divide_to_stream_head,
    continuous_longitudes,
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
from worldatlas.source_imports.watersheds.sources import (
    FileSelection,
    SourceLine,
    SourcePoint,
    Sources,
)
from worldatlas.source_imports.watersheds.terrain import (
    TerrainGrid,
    native_terrain_coverage,
    prepare_elevation_grid,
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


class DivideCorner(TypedDict, closed=True):
    """Select the divide corner closest to a reviewed source point."""

    nearest_divide: NonEmptyText
    near: SourcePoint


type BoundaryPoint = SourcePoint | DivideCorner


class SourceSection(TypedDict, closed=True):
    """Use a named line that was read from a source file."""

    line: NonEmptyText
    arc_through: NotRequired[Position]


class DivideSection(TypedDict, closed=True):
    """Use a terrain divide as calculated."""

    divide: NonEmptyText


class DivideViaPoints(TypedDict, closed=True):
    """Follow the terrain divide through reviewed source points."""

    divide: NonEmptyText
    via: list[SourcePoint]
    max_step_m: float


class FlowConnection(TypedDict, closed=True):
    """Follow drainage from a divide to the mapped head of a stream."""

    terrain: NonEmptyText
    point: SourcePoint
    inside_group: int | NonEmptyText
    outside_groups: list[int]
    max_step_m: float


class FlowSection(TypedDict, closed=True):
    """Use a calculated route to a mapped stream head."""

    flow: FlowConnection


class GeodesicConnector(TypedDict, closed=True):
    """Connect two reviewed points using short WGS84 geodesic segments."""

    start: BoundaryPoint
    end: BoundaryPoint
    max_step_m: float


class GeodesicSection(TypedDict, closed=True):
    """Use a geodesic connector between two boundary sections."""

    geodesic: GeodesicConnector


type BoundarySection = (
    SourceSection | DivideSection | DivideViaPoints | FlowSection | GeodesicSection
)


class JoinSelection(TypedDict, closed=True):
    """Choose the intersection of adjacent sections nearest this coordinate."""

    near: Position


class ClosedSink(TypedDict, closed=True):
    """Stop flow at a reviewed inland location and label its destination."""

    point: SourcePoint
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


class WatershedRuntime(TypedDict):
    """Identify the software and projection data used for this boundary."""

    python: str
    packages: dict[str, str]
    gdal: str
    pyproj_proj: str
    gdal_proj: str
    shapely_geos: str
    proj_database_sha256: str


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


class ConnectorReport(TypedDict):
    """Record a geodesic section's endpoints and length in metres."""

    start: list[float]
    end: list[float]
    length_m: float


class BoundaryDetails(TypedDict):
    """Record terrain calculations and connections used by the boundary."""

    terrain: dict[str, TerrainAnalysisReport]
    connections: dict[str, StreamHeadConnection | WaypointConnection]
    connectors: NotRequired[dict[str, ConnectorReport]]
    source_geometry_seconds: float


class BoundaryReport(BoundaryDetails):
    """Describe the chosen joins, river crossing checks and construction times."""

    river_checks: list[RiverCrossingReport]
    joins: list[list[float]]
    assembly_seconds: float
    construction_seconds: float


class WatershedResult(BoundaryReport):
    """Identify the saved line and describe the inputs and runtime that built it."""

    feature_id: str
    vertices: int
    catalog_seconds: float
    source_staging_seconds: float
    download_seconds: float
    source_processing_seconds: float
    save_seconds: float
    runtime: WatershedRuntime


def runtime_versions() -> WatershedRuntime:
    """Record which software and coordinate data produced this boundary.

    Returns:
        Versions of the Python and native libraries and the PROJ database checksum.
    """
    database = Path(datadir.get_data_dir()) / 'proj.db'
    with database.open('rb') as stream:
        database_sha256 = hashlib.file_digest(stream, 'sha256').hexdigest()
    return {
        'python': platform.python_version(),
        'packages': {
            name: version(name)
            for name in (
                'numpy',
                'pyproj',
                'shapely',
                'scipy',
                'numba',
                'llvmlite',
                'osmium',
                'boto3',
                'psycopg',
            )
        },
        'gdal': gdal.VersionInfo('RELEASE_NAME'),
        'pyproj_proj': pyproj.proj_version_str,
        'gdal_proj': '.'.join(
            map(
                str,
                (
                    osr.GetPROJVersionMajor(),
                    osr.GetPROJVersionMinor(),
                    osr.GetPROJVersionMicro(),
                ),
            )
        ),
        'shapely_geos': shapely.geos_version_string,
        'proj_database_sha256': database_sha256,
    }


def construct_boundary(
    files: Mapping[str, Path],
    *,
    line_selections: Mapping[str, SourceLine],
    sections: Sequence[BoundarySection],
    joins: Sequence[JoinSelection],
    start: BoundaryPoint,
    end: BoundaryPoint,
    terrains: Mapping[str, TerrainSettings] | None = None,
    drainage: Mapping[str, DrainageSettings] | None = None,
) -> tuple[BoundaryGeometry, BoundaryReport]:
    """Trace drainage, find the divide, and join the boundary sections.

    For a recipe with a coastline, a calculated divide, and a river,
    read the two saved lines, calculate the middle section, then join
    the three at their chosen intersections.

    Args:
        files: Verified local paths keyed by the recipe's source aliases.
        line_selections: Provider feature selections keyed by line name.
        sections: Ordered source lines, divides, flow paths, or connectors.
        joins: Coordinates near the intended meeting point of each pair
            of neighboring sections.
        start: Selection for the first point of the boundary.
        end: Selection for the last point of the boundary.
        terrains: Elevation inputs and analysis domains keyed by terrain name.
        drainage: Basin and stream settings keyed by the names used by terrains.

    Returns:
        The final GeoJSON boundary and a report of inputs, checks, and timings.

    Raises:
        ValueError: The evidence or recipe does not produce a valid connected boundary.
    """
    started = time.monotonic()
    sources = Sources(files)
    lines = sources.read_source_lines(line_selections)
    details: BoundaryDetails = {
        'terrain': {},
        'connections': {},
        'source_geometry_seconds': time.monotonic() - started,
    }
    divides, connections, networks = {}, {}, {}
    drainage_by_name = drainage or {}
    for name, settings in (terrains or {}).items():
        phase = time.monotonic()
        drainage_name = settings['drainage']
        if drainage_name not in drainage_by_name:
            raise ValueError(
                f'terrain {name!r} refers to unknown drainage settings {drainage_name!r}'
            )
        destination_settings = drainage_by_name[drainage_name]
        domains = settings['domains']
        if not domains:
            raise ValueError('terrain requires at least one analysis domain')

        terrain_drainage = _read_terrain_drainage(
            sources, settings, destination_settings
        )
        shared_forks = networks.setdefault(terrain_drainage.network, {})
        shared_forks.update(
            _selected_shared_forks(
                name, settings['interfaces'], sections, sources, lines, terrain_drainage
            )
        )
        network_seconds = time.monotonic() - phase
        divide, routes, terrain_report = _build_terrain_divide(
            sources, lines, name, settings, terrain_drainage, sections
        )
        divides[name] = divide
        for index, (curve, receipt) in routes.items():
            connections[index] = curve
            details['connections'][str(index)] = receipt
        details['terrain'][name] = {
            **terrain_report,
            'network_seconds': network_seconds,
            'seconds': time.monotonic() - phase,
        }
    phase = time.monotonic()
    geometry, followed_sources, chosen_joins = _assemble_sections(
        sources,
        lines,
        divides,
        connections,
        sections,
        joins,
        start,
        end,
        details,
    )
    followed_source_line = (
        shapely.union_all(followed_sources) if followed_sources else None
    )
    river_checks = [
        network.check_boundary_crossings(
            LineString(geometry['coordinates']),
            shared_forks=forks,
            followed_source_line=followed_source_line,
        )
        for network, forks in networks.items()
    ]
    return geometry, {
        **details,
        'river_checks': river_checks,
        'joins': [
            [longitude_in_range(x, -180), y]
            for x, y in (join.point for join in chosen_joins)
        ],
        'assembly_seconds': time.monotonic() - phase,
        'construction_seconds': time.monotonic() - started,
    }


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
) -> _TerrainDrainage:
    """Load the basin map and find where each mapped stream drains.

    Args:
        sources: Verified files named by the recipe.
        terrain_settings: Elevation sources, domains, and optional land polygons.
        drainage_settings: Basin selections, stream sources, and known destinations.

    Returns:
        Shoreline and basins covering the crops, the stream network, and known
        destinations keyed by (upstream node ID, downstream node ID).

    Raises:
        ValueError: A stream that affects a crop has an unresolved route.
    """
    domains = terrain_settings['domains']
    # Drainage also samples basin and river vectors in the signed grid.
    if any(domain['bounds'][0] >= domain['bounds'][2] for domain in domains):
        raise ValueError('a native terrain divide requires increasing bounds')
    geographic_bounds = [
        Transformer.from_crs(
            domain.get('crs', 4326), 4326, always_xy=True
        ).transform_bounds(*domain['bounds'], densify_pts=21, errcheck=True)
        for domain in domains
    ]
    bounds = [
        min(b[0] for b in geographic_bounds),
        min(b[1] for b in geographic_bounds),
        max(b[2] for b in geographic_bounds),
        max(b[3] for b in geographic_bounds),
    ]
    coastal_land = None
    if 'coastal_land' in terrain_settings:
        coastal_land = CoastalLand(
            sources.resolve_vector_path(terrain_settings['coastal_land']),
            native_terrain_coverage(
                [
                    sources.resolve_raster_path(item)
                    for item in terrain_settings['primary']
                ],
                ((domain['bounds'], domain.get('crs', 4326)) for domain in domains),
            ),
        )
    reversed_ways = [
        str(ident) for ident in drainage_settings.get('reverse_waterways', [])
    ]
    network = sources.read_osm_network(
        drainage_settings.get('waterways', []),
        rivers_and_streams_only=True,
        reverse=reversed_ways,
    )
    if network.nodes:
        # A stream can cross our terrain crop and reach its outlet
        # farther away. Read the basin map far enough to find that outlet.
        bounds = [
            min(bounds[0], min(p[0] for p in network.nodes.values())),
            min(bounds[1], min(p[1] for p in network.nodes.values())),
            max(bounds[2], max(p[0] for p in network.nodes.values())),
            max(bounds[3], max(p[1] for p in network.nodes.values())),
        ]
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
                and network.nodes[node] == sources.resolve_recipe_point(waypoint, lines)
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
    grid = prepare_elevation_grid(
        [sources.resolve_raster_path(item) for item in settings['primary']],
        bounds,
        [sources.resolve_raster_path(item) for item in settings.get('secondary', [])],
        sources.resolve_raster_path(settings['height_offset'])
        if 'height_offset' in settings
        else None,
        bounds_crs=bounds_crs,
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
    drainage: _TerrainDrainage,
    sections: Sequence[BoundarySection],
) -> TerrainDivide:
    """Combine edges from one terrain's crops into the divide used by its sections.

    Args:
        sources: Resolver for verified raster inputs and points.
        lines: Loaded source lines used to locate intersection points.
        name: Terrain name referred to by boundary sections.
        settings: Terrain crops, group pairs, and optional stopping points.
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
        (sources.resolve_recipe_point(sink['point'], lines), int(sink['group']))
        for sink in settings.get('closed_sinks', [])
    ]
    if any(group < 0 for _, group in sinks):
        raise ValueError('closed drainage destinations require known group IDs')
    covered_sinks = set()

    connections = {}
    for domain in settings['domains']:
        crop_report, ways, covered, routes = _add_domain_divide(
            sources,
            lines,
            settings,
            domain,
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


def _assemble_sections(
    sources: Sources,
    lines: Mapping[str, LineString],
    divides: Mapping[str, Divide],
    connections: Mapping[int, LineString],
    sections: Sequence[BoundarySection],
    joins: Sequence[JoinSelection],
    start: BoundaryPoint,
    end: BoundaryPoint,
    report: BoundaryDetails,
) -> tuple[BoundaryGeometry, list[LineString], list[Join]]:
    """Resolve the sections and joins, then cut and connect the selected lines.

    Args:
        sources: Resolver for points named in the recipe.
        lines: Complete source lines by recipe name.
        divides: Eligible terrain edges by terrain name.
        connections: Stream-head routes by section index.
        sections: Ordered recipe selections for the boundary.
        joins: One coordinate hint per adjacent pair of sections.
        start: Selection for the first boundary point.
        end: Selection for the last boundary point.
        report: Report holding stream-head details and receiving geodesic details.

    Returns:
        The joined GeoJSON line, stretches that follow a source line, and
        chosen joins in section order.

    Raises:
        ValueError: The selected sections cannot form one boundary.
    """
    lines_and_divides: dict[str, LineString | Divide] = {**divides, **lines}

    def resolve_section_point(
        specification: BoundaryPoint, *, retain_join: bool = False
    ) -> Join | tuple[float, ...]:
        """Find the point at which to start or end a boundary section.

        Args:
            specification: Source point, line or divide intersection, or nearest
                divide corner.
            retain_join: Keep the edge needed to route along the divide.

        Returns:
            (longitude, latitude), or a Join with the supporting divide edge.
        """
        if 'nearest_divide' in specification:
            target = sources.resolve_recipe_point(specification['near'], lines)
            join = divides[specification['nearest_divide']].join_at_nearest_corner(
                target
            )
        elif 'intersection' in specification and any(
            name not in lines for name in specification['intersection']
        ):
            # Keep the divide edge with the endpoint so it can split that edge.
            first, second = specification['intersection']
            join = choose_intersection_join(
                lines_and_divides[first],
                lines_and_divides[second],
                specification['near'],
            )
        else:
            return sources.resolve_recipe_point(specification, lines)
        # A connector needs only the coordinate. Routing along the divide
        # also needs to know which edge contains it.
        return join if retain_join else join.point

    section_lines, waypoints, arc_points = [], {}, {}
    for index, section in enumerate(sections):
        if 'line' in section:
            section_lines.append(lines[section['line']])
            if 'arc_through' in section:
                arc_points[index] = section['arc_through']
        elif 'divide' in section:
            section_lines.append(divides[section['divide']])
            if 'via' in section and section['via']:
                waypoints[index] = {
                    'points': [
                        sources.resolve_recipe_point(p, lines) for p in section['via']
                    ],
                    'max_step_m': section['max_step_m'],
                }
        elif 'flow' in section:
            section_lines.append(connections[index])
        elif 'geodesic' in section:
            choice = section['geodesic']
            first = cast(tuple[float, float], resolve_section_point(choice['start']))
            last = cast(tuple[float, float], resolve_section_point(choice['end']))
            section_lines.append(
                LineString(geodesic(first, last, choice['max_step_m']))
            )
            report.setdefault('connectors', {})[str(index)] = {
                'start': list(first),
                'end': list(last),
                'length_m': geodesic_distance(first, last),
            }
        else:
            raise ValueError('unknown boundary section type')
    if len(joins) != len(section_lines) - 1:
        raise ValueError(
            'one geographic join selection is required between adjacent sections'
        )
    continuous, longitude_origin = continuous_longitudes(section_lines)
    if longitude_origin == 0 and divides:
        raise ValueError('terrain drainage checks require signed longitudes')
    # Turn each nearby hint into a real intersection before trimming the lines.
    chosen_joins = [
        choose_intersection_join(a, b, choice['near'])
        for (a, b), choice in zip(pairwise(continuous), joins, strict=True)
    ]
    geometry, followed_sources = assemble_boundary_line(
        continuous,
        chosen_joins,
        resolve_section_point(start, retain_join=True),
        resolve_section_point(end, retain_join=True),
        waypoints=waypoints,
        arc_points=arc_points,
        connections=report['connections'],
        longitude_origin=longitude_origin,
        source_sections={
            index for index, section in enumerate(sections) if 'line' in section
        },
    )
    return geometry, followed_sources, chosen_joins


def section_breaks(
    geometry: BoundaryGeometry,
    report: BoundaryReport,
    arguments: dict[str, JSONValue],
    checksums: dict[str, str],
) -> SectionBreaks:
    """Locate each calculated join in the final geometry for offline review.

    Args:
        geometry: Assembled line after removing duplicates and splitting at 180°.
        report: Joins and connection measurements from this construction.
        arguments: Saved recipe arguments.
        checksums: Verified SHA-256 by source ID.

    Returns:
        Cumulative edge counts, connector lengths and their input fingerprint.

    Raises:
        ValueError: A join is missing or leaves a section without edges.
    """
    parts = (
        [geometry["coordinates"]]
        if geometry["type"] == "LineString"
        else geometry["coordinates"]
    )
    joins = report['joins']
    ends: list[int] = []
    offset = 0
    for part in parts:
        # At the date line the next part starts with the same vertex. Count
        # only real edges, so a split there belongs to one join exactly once.
        for i in range(1, len(part)):
            if len(ends) == len(joins):
                break
            x, y = part[i]
            lon, lat = joins[len(ends)]
            if y == lat and (x == lon or abs(x) == abs(lon) == 180):
                ends.append(offset + i)
        offset += len(part) - 1
    if len(ends) != len(joins) or (ends and ends[-1] == offset):
        raise ValueError('Boundary joins must be interior vertices in section order')
    lengths = {
        index: connection['point_snap_m']
        if 'point_snap_m' in connection
        else sum(w['length_m'] for w in connection['waypoints'])
        for index, connection in report['connections'].items()
    }
    digest = section_breaks_digest(arguments, checksums, geometry, ends, lengths)
    return SectionBreaks(after_edges=ends, connector_m=lengths, sha256=digest)


def watershed_boundary(
    runtime: Runtime,
    *,
    feature_id: NonEmptyText,
    sources: dict[NonEmptyText, SourceId],
    lines: dict[NonEmptyText, SourceLine],
    sections: list[BoundarySection],
    joins: list[JoinSelection],
    start: BoundaryPoint,
    end: BoundaryPoint,
    terrains: dict[NonEmptyText, TerrainSettings] | None = None,
    drainage: dict[NonEmptyText, DrainageSettings] | None = None,
    evidence_sources: list[SourceId] | None = None,
) -> WatershedResult:
    """Read the recipe's files, build the boundary, and save it to Neon.

    Args:
        runtime: Import resources and saved recipe snapshot.
        feature_id: Output boundary ID in Neon.
        sources: File names used in the recipe, mapped to catalog source IDs.
        lines: Provider feature selections keyed by line name.
        sections: Ordered source lines, divides, flow paths, or connectors.
        joins: Geographic anchors for intersections between adjacent sections.
        start: Selection for the first point of the boundary.
        end: Selection for the last point of the boundary.
        terrains: Optional elevation inputs and analysis domains.
        drainage: Named basin and stream settings referenced by the terrains.
        evidence_sources: Additional catalog IDs to cite, such as a study
            supporting the location of a stream fork.

    Returns:
        Saved boundary identity, vertex count, and construction report.

    Raises:
        ValueError: Source acquisition, boundary construction, or save validation fails.
    """
    # Neon checks the evidence links when the recipe is saved. Only calculation
    # inputs go through the file cache.
    acquisition = {}
    checksums: dict[str, str] = {}
    paths = acquire_sources(
        runtime,
        list(sources.values()),
        timing=acquisition,
        checksums=checksums,
    )
    # Turn the downloaded paths back into the file names the recipe uses.
    files = dict(zip(sources, paths, strict=True))
    geometry, report = construct_boundary(
        files,
        line_selections=lines,
        sections=sections,
        joins=joins,
        start=start,
        end=end,
        terrains=terrains,
        drainage=drainage,
    )
    versions = runtime_versions()
    started = time.monotonic()
    # Save only after the complete line passes the drainage and crossing checks.
    feature: Feature = {"feature_id": feature_id, "geometry": geometry}
    if report['joins'] or report['connections']:
        feature['section_breaks'] = section_breaks(
            geometry, report, runtime.arguments, checksums
        )
    save_features(runtime, [feature])
    staging_seconds = acquisition['source_staging_seconds']
    download_seconds = acquisition.get('download_seconds', 0.0)
    return {
        **report,
        'feature_id': feature_id,
        'vertices': len(geometry['coordinates'])
        if geometry['type'] == 'LineString'
        else sum(map(len, geometry['coordinates'])),
        'catalog_seconds': acquisition['catalog_seconds'],
        'source_staging_seconds': staging_seconds,
        'download_seconds': download_seconds,
        'source_processing_seconds': staging_seconds - download_seconds,
        'save_seconds': time.monotonic() - started,
        'runtime': versions,
    }
