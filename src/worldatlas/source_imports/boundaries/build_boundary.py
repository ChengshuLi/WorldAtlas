"""Assemble published and calculated boundary sections and save their measurements."""

import hashlib
import platform
import time
from collections.abc import Mapping, Sequence
from importlib.metadata import version
from itertools import pairwise
from pathlib import Path
from typing import NotRequired, cast

import pyproj
import shapely
from osgeo import gdal, osr
from pyproj import datadir
from shapely.geometry import LineString
from typing_extensions import TypedDict

from worldatlas.geodesy.wgs84 import (
    geodesic,
    geodesic_distance,
    longitude_in_range,
)
from worldatlas.shared.files import JSONValue
from worldatlas.shared.text import NonEmptyText
from worldatlas.source_imports.boundaries.assembly import (
    BoundaryGeometry,
    Join,
    WaypointConnection,
    assemble_boundary_line,
    choose_intersection_join,
    continuous_longitudes,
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
)
from worldatlas.source_imports.watersheds.calculation import (
    DrainageSettings,
    TerrainAnalysisReport,
    TerrainSettings,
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
    started = time.monotonic()
    sources = Sources(files)
    lines = sources.read_source_lines(line_selections)
    details: BoundaryDetails = {
        'terrain': {},
        'connections': {},
        'source_geometry_seconds': time.monotonic() - started,
    }

    watersheds = None
    if terrains:
        watersheds = calculate_watersheds(
            sources, lines, sections, terrains, drainage or {}
        )
        details['terrain'] = watersheds.terrain
        details['connections'].update(watersheds.connections)
    phase = time.monotonic()
    geometry, followed_sources, chosen_joins = _assemble_sections(
        sources,
        lines,
        watersheds.divides if watersheds else {},
        watersheds.flow_lines if watersheds else {},
        sections,
        joins,
        start,
        end,
        details,
    )
    river_checks = (
        watersheds.check_crossings(
            LineString(geometry['coordinates']), followed_sources
        )
        if watersheds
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
