"""Assemble published and calculated boundary sections and save their measurements."""

import platform
import time
from collections.abc import Mapping, Sequence
from importlib.metadata import version
from itertools import pairwise
from pathlib import Path
from typing import NotRequired

import pyproj
import shapely
from osgeo import gdal, osr
from pyproj import datadir
from shapely.geometry import LineString, Point
from typing_extensions import TypedDict

from worldatlas.geodesy.wgs84 import (
    geodesic,
    geodesic_distance,
    longitude_in_range,
)
from worldatlas.shared.files import JSONValue, sha256_file
from worldatlas.shared.text import NonEmptyText
from worldatlas.source_imports.boundaries.assembly import (
    AssembledLine,
    BoundaryGeometry,
    Join,
    Section,
    WaypointConnection,
    Waypoints,
    assemble_boundary_line,
    choose_intersection_join,
    continuous_longitudes,
    point_on_grid,
    signed_path,
)
from worldatlas.source_imports.boundaries.recipe import (
    BoundaryPoint,
    BoundarySection,
    JoinSelection,
)
from worldatlas.source_imports.boundaries.sections import (
    SectionBreaks,
    section_breaks_digest,
)
from worldatlas.source_imports.boundaries.sources import SourceLine, Sources
from worldatlas.source_imports.shared.recipe_types import SourceId
from worldatlas.source_imports.shared.runtime import Runtime
from worldatlas.source_imports.shared.sources import acquire_sources
from worldatlas.source_imports.shared.storage import Feature, save_features
from worldatlas.source_imports.watersheds.boundary import (
    Divide,
    StreamHeadConnection,
    retained_stream_connector,
)
from worldatlas.source_imports.watersheds.calculation import (
    DrainageSettings,
    TerrainAnalysisReport,
    TerrainSettings,
    WatershedSections,
    calculate_watersheds,
)
from worldatlas.source_imports.watersheds.waterways import RiverCrossingReport


class BoundaryRuntime(TypedDict):
    """Identify the software and projection data used for this boundary."""

    python: str
    packages: dict[str, str]
    gdal: str
    pyproj_proj: str
    gdal_proj: str
    shapely_geos: str
    proj_database_sha256: str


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


class BoundaryResult(BoundaryReport):
    """Identify the saved line and describe the inputs and runtime that built it."""

    feature_id: str
    vertices: int
    catalog_seconds: float
    source_staging_seconds: float
    download_seconds: float
    source_processing_seconds: float
    save_seconds: float
    runtime: BoundaryRuntime


def runtime_versions() -> BoundaryRuntime:
    """Record which software and coordinate data produced this boundary.

    Returns:
        Versions of the Python and native libraries and the PROJ database checksum.
    """
    database = Path(datadir.get_data_dir()) / 'proj.db'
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
        'proj_database_sha256': sha256_file(database),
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
    """Join boundary sections, calculating terrain routes only when requested.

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
    if len(joins) != len(sections) - 1:
        raise ValueError(
            'one geographic join selection is required between adjacent sections'
        )
    started = time.monotonic()
    sources = Sources(files)
    lines = sources.read_source_lines(line_selections)
    details: BoundaryDetails = {
        'terrain': {},
        'connections': {},
        'source_geometry_seconds': time.monotonic() - started,
    }

    watersheds = (
        calculate_watersheds(sources, lines, sections, terrains, drainage or {})
        if terrains
        else WatershedSections()
    )
    details['terrain'] = watersheds.terrain
    phase = time.monotonic()
    assembled, chosen_joins, connectors = _assemble_sections(
        sources, lines, watersheds, sections, joins, start, end
    )
    geometry = assembled.geometry
    details['connections'].update(watersheds.connections)
    details['connections'].update(assembled.connections)
    if connectors:
        details['connectors'] = connectors
    river_checks = (
        watersheds.check_crossings(
            LineString(geometry['coordinates']), assembled.followed_sources
        )
        if watersheds.networks
        else []
    )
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


def _assemble_sections(
    sources: Sources,
    lines: Mapping[str, LineString],
    watersheds: WatershedSections,
    sections: Sequence[BoundarySection],
    joins: Sequence[JoinSelection],
    start: BoundaryPoint,
    end: BoundaryPoint,
) -> tuple[AssembledLine, list[Join], dict[str, ConnectorReport]]:
    """Resolve the sections and joins, then cut and connect the selected lines.

    Args:
        sources: Resolver for points named in the recipe.
        lines: Complete source lines by recipe name.
        watersheds: Divide graphs and flow paths. Update their connector
            measurements to describe the retained sections.
        sections: Ordered recipe selections for the boundary.
        joins: One coordinate hint per adjacent pair of sections.
        start: Selection for the first boundary point.
        end: Selection for the last boundary point.

    Returns:
        The assembled line, selected joins and geodesic connector measurements.

    Raises:
        ValueError: The selected sections cannot form one boundary.
    """
    divides = watersheds.divides
    lines_and_divides: dict[str, LineString | Divide] = {**divides, **lines}

    def resolve_section_point(specification: BoundaryPoint) -> Join:
        """Locate an endpoint and retain any divide edge needed for routing.

        Args:
            specification: Source selection or divide corner.

        Returns:
            A coordinate and any supporting divide edges.
        """
        if 'nearest_divide' in specification:
            target = sources.resolve_grid_reference(specification['near'], lines)
            return divides[specification['nearest_divide']].join_at_nearest_corner(
                target
            )
        if 'intersection' in specification:
            first, second = specification['intersection']
            return choose_intersection_join(
                lines_and_divides[first],
                lines_and_divides[second],
                specification['near'],
            )
        return Join(sources.resolve_recipe_point(specification, lines))

    resolved: list[Section] = []
    for index, section in enumerate(sections):
        if 'line' in section:
            name = section['line']
            resolved.append(
                Section(
                    lines[name], source=name, arc_through=section.get('arc_through')
                )
            )
        elif 'divide' in section:
            via = None
            if 'via' in section and section['via']:
                via = Waypoints(
                    [sources.resolve_recipe_point(p, lines) for p in section['via']],
                    section['max_step_m'],
                )
            resolved.append(Section(divides[section['divide']], waypoints=via))
        elif 'flow' in section:
            resolved.append(Section(watersheds.flow_lines[index]))
        else:
            choice = section['geodesic']
            first = resolve_section_point(choice['start']).point
            last = resolve_section_point(choice['end']).point
            resolved.append(
                Section(LineString(geodesic(first, last, choice['max_step_m'])))
            )
    continuous, longitude_origin = continuous_longitudes([s.path for s in resolved])
    if longitude_origin == 0 and divides:
        raise ValueError('terrain drainage checks require signed longitudes')
    # Turn each nearby hint into a real intersection before trimming the lines.
    chosen_joins = [
        choose_intersection_join(a, b, choice['near'])
        for (a, b), choice in zip(
            pairwise(s.path for s in resolved), joins, strict=True
        )
    ]
    for selected, path in zip(resolved, continuous, strict=True):
        if longitude_origin == 0 and isinstance(selected.path, LineString):
            selected.original = selected.path
        selected.path = path

    def endpoint(specification: BoundaryPoint, selected: Section) -> Join:
        """Require an independently selected endpoint to lie on the path it cuts.

        Args:
            specification: Selection for the first or last boundary point.
            selected: Section being trimmed on the common longitude grid.

        Returns:
            The original endpoint with any supporting divide edges.

        Raises:
            ValueError: The point would create a segment outside the selected path.
        """
        join = resolve_section_point(specification)
        path = selected.path
        # GEOS can round an intersection off its input line. The intersection
        # itself establishes membership when that line supplied the crossing.
        if 'line' in specification and specification['line'] == selected.source:
            join.vertex = specification['vertex']
        elif isinstance(path, LineString) and not (
            'intersection' in specification
            and selected.source in specification['intersection']
        ):
            if selected.original is not None and abs(join.point[0]) != 180:
                on_path = signed_path(selected.original).covers(Point(join.point))
            else:
                point = point_on_grid(join.point, path, longitude_origin)
                on_path = path.covers(Point(point))
            if not on_path:
                raise ValueError('boundary endpoint is not on its selected section')
        return join

    first_join = endpoint(start, resolved[0])
    last_join = endpoint(end, resolved[-1])
    assembled = assemble_boundary_line(
        resolved,
        chosen_joins,
        first_join,
        last_join,
        longitude_origin,
    )
    # Only the retained span belongs in the report and saved measurements.
    connectors: dict[str, ConnectorReport] = {}
    ends = [first_join, *chosen_joins, last_join]
    for index, section in enumerate(sections):
        first_point, last_point = ends[index].point, ends[index + 1].point
        if 'geodesic' in section:
            connectors[str(index)] = {
                'start': list(first_point),
                'end': list(last_point),
                'length_m': geodesic_distance(first_point, last_point),
            }
        elif 'flow' in section:
            report = watersheds.connections[str(index)]
            report['point_snap_m'] = retained_stream_connector(
                watersheds.flow_lines[index],
                report['flow_cells'],
                first_point,
                last_point,
            )
    return assembled, chosen_joins, connectors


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


def assembled_boundary(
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
) -> BoundaryResult:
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
    feature: Feature = {
        "feature_id": feature_id,
        "geometry": geometry,
        "section_breaks": section_breaks(
            geometry, report, runtime.arguments, checksums
        ),
    }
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
