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
from shapely.geometry import LineString
from typing_extensions import TypedDict

from worldatlas.geodesy.geojson import GeoJSONLineString
from worldatlas.geodesy.wgs84 import geodesic_path_length, sample_geodesic
from worldatlas.shared.files import JSONValue, sha256_file
from worldatlas.shared.text import NonEmptyText
from worldatlas.source_imports.boundaries.assembly import (
    AssembledLine,
    Join,
    Section,
    assemble_boundary_line,
    first_stream_contact,
    section_join,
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
    FlowPathReport,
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
    flow_paths: dict[str, FlowPathReport]
    connectors: NotRequired[dict[str, ConnectorReport]]
    source_geometry_seconds: float


class BoundaryReport(BoundaryDetails):
    """Describe the chosen joins, river crossing checks and construction times."""

    river_checks: list[RiverCrossingReport]
    joins: list[list[float]]
    after_edges: list[int]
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
) -> tuple[GeoJSONLineString, BoundaryReport]:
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
    # An intersection can name either kind of path in the same pair.
    if terrains and (conflicts := terrains.keys() & line_selections.keys()):
        raise ValueError(f'line and divide names must be distinct: {sorted(conflicts)}')
    started = time.monotonic()
    sources = Sources(files)
    lines = sources.read_source_lines(line_selections)
    source_seconds = time.monotonic() - started
    watersheds = (
        calculate_watersheds(sources, lines, sections, terrains, drainage or {})
        if terrains
        else WatershedSections()
    )
    phase = time.monotonic()
    assembled, connectors = _assemble_sections(
        sources, lines, watersheds, sections, joins, start, end
    )
    geometry = assembled.geometry
    details: BoundaryDetails = {
        'source_geometry_seconds': source_seconds,
        'terrain': watersheds.terrain,
        'flow_paths': {str(i): info for i, (_, info) in watersheds.routes.items()},
    }
    if connectors:
        details['connectors'] = connectors
    river_checks = watersheds.check_crossings(assembled) if watersheds.networks else []
    return geometry, {
        **details,
        'river_checks': river_checks,
        'after_edges': assembled.after_edges,
        'joins': [geometry['coordinates'][i] for i in assembled.after_edges],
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
) -> tuple[AssembledLine, dict[str, ConnectorReport]]:
    """Resolve the sections and joins, then cut and connect the selected lines.

    Args:
        sources: Resolver for points named in the recipe.
        lines: Complete source lines by recipe name.
        watersheds: Named divides and flow paths by section index.
        sections: Ordered recipe selections for the boundary.
        joins: One coordinate hint per adjacent pair of sections.
        start: Selection for the first boundary point.
        end: Selection for the last boundary point.

    Returns:
        The assembled line and geodesic connector measurements.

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
            return section_join(
                Section(lines_and_divides[first]),
                Section(lines_and_divides[second]),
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
            resolved.append(Section(divides[section['divide']]))
        elif 'flow' in section:
            resolved.append(Section(watersheds.routes[index][0]))
        else:
            choice = section['geodesic']
            first = resolve_section_point(choice['start']).point
            last = resolve_section_point(choice['end']).point
            resolved.append(
                Section(
                    LineString(sample_geodesic(first, last, choice['max_step_m'])),
                )
            )
    chosen_joins = []
    for i, ((a, b), choice) in enumerate(zip(pairwise(resolved), joins, strict=True)):
        if i in watersheds.routes and b.source is not None:
            join = first_stream_contact(a, b)
        elif i + 1 in watersheds.routes and a.source is not None:
            join = first_stream_contact(b, a)
        else:
            join = section_join(a, b, choice['near'])
        chosen_joins.append(join)

    def endpoint(specification: BoundaryPoint, selected: Section) -> Join:
        """Preserve an explicit endpoint index on the selected source.

        Args:
            specification: First or last boundary point.
            selected: Section being trimmed.

        Returns:
            The resolved endpoint with any supporting edge or vertex.
        """
        join = resolve_section_point(specification)
        if 'line' in specification and specification['line'] == selected.source:
            # With an arc hint the first and closing vertices are the same
            # location. The hint chooses which way around the ring to go.
            if selected.arc_through is None:
                join.vertex = specification['vertex']
        return join

    first_join = endpoint(start, resolved[0])
    last_join = endpoint(end, resolved[-1])
    assembled = assemble_boundary_line(
        resolved,
        chosen_joins,
        first_join,
        last_join,
        for_drainage=bool(watersheds.networks),
    )
    # Only the retained span belongs in the report and saved measurements.
    connectors: dict[str, ConnectorReport] = {}
    points = assembled.geometry["coordinates"]
    ends = [0, *assembled.after_edges, len(points) - 1]
    for index, section in enumerate(sections):
        if 'geodesic' in section:
            a, b = ends[index : index + 2]
            connectors[str(index)] = {
                'start': points[a],
                'end': points[b],
                'length_m': geodesic_path_length(points[a : b + 1]),
            }
    return assembled, connectors


def section_breaks(
    geometry: GeoJSONLineString,
    report: BoundaryReport,
    arguments: dict[str, JSONValue],
    checksums: dict[str, str],
) -> SectionBreaks:
    """Fingerprint the section indices recorded during assembly.

    Args:
        geometry: Ordered, unsplit vertices of the assembled line.
        report: Joins from this construction.
        arguments: Saved recipe arguments.
        checksums: Verified SHA-256 by source ID.

    Returns:
        Cumulative edge counts and their input fingerprint.
    """
    ends = report['after_edges']
    digest = section_breaks_digest(arguments, checksums, geometry, ends)
    return SectionBreaks(after_edges=ends, sha256=digest)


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
        'vertices': len(geometry['coordinates']),
        'catalog_seconds': acquisition['catalog_seconds'],
        'source_staging_seconds': staging_seconds,
        'download_seconds': download_seconds,
        'source_processing_seconds': staging_seconds - download_seconds,
        'save_seconds': time.monotonic() - started,
        'runtime': versions,
    }
