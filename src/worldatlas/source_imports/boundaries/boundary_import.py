"""Assemble published and calculated boundary sections and save their measurements."""

import time
from collections.abc import Mapping, Sequence
from itertools import pairwise
from pathlib import Path
from typing import NotRequired

from shapely.geometry import LineString
from typing_extensions import TypedDict

from worldatlas.geodesy.geojson import GeoJSONLineString
from worldatlas.geodesy.wgs84 import geodesic_path_length, sample_geodesic
from worldatlas.shared.files import JSONValue
from worldatlas.shared.runtime import RuntimeIdentity, runtime_identity
from worldatlas.shared.text import NonEmptyText
from worldatlas.source_imports.boundaries.assembly import (
    Join,
    ResolvedSection,
    first_stream_contact,
    select_intersection,
    trim_and_join,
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


class ConnectorReport(TypedDict):
    """Record a geodesic section's endpoints and length in metres."""

    start: list[float]
    end: list[float]
    length_m: float


class ConstructionReport(TypedDict):
    """Describe the retained sections, river crossing checks and construction times."""

    terrain: dict[str, TerrainAnalysisReport]
    flow_paths: dict[str, FlowPathReport]
    connectors: NotRequired[dict[str, ConnectorReport]]
    source_geometry_seconds: float
    river_checks: list[RiverCrossingReport]
    joins: list[list[float]]
    after_edges: list[int]
    assembly_seconds: float
    construction_seconds: float


class BoundaryResult(ConstructionReport):
    """Identify the saved line and describe the inputs and runtime that built it."""

    feature_id: str
    vertices: int
    catalog_seconds: float
    source_staging_seconds: float
    download_seconds: float
    source_processing_seconds: float
    save_seconds: float
    runtime: RuntimeIdentity


def calculate_boundary(
    files: Mapping[str, Path],
    *,
    line_selections: Mapping[str, SourceLine],
    sections: Sequence[BoundarySection],
    joins: Sequence[JoinSelection],
    start: BoundaryPoint,
    end: BoundaryPoint,
    terrains: Mapping[str, TerrainSettings] | None = None,
    drainage: Mapping[str, DrainageSettings] | None = None,
) -> tuple[GeoJSONLineString, ConstructionReport]:
    """Calculate geometry and a report from local files without saving the result.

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
    assembly_started = time.monotonic()
    paths, cuts = _resolve_sections(
        sources, lines, watersheds, sections, joins, start, end
    )
    assembled = trim_and_join(paths, cuts, for_drainage=bool(watersheds.networks))
    river_checks = watersheds.check_crossings(assembled) if watersheds.networks else []

    # Measure only the part of each explicit connector retained after trimming.
    points = assembled.geometry['coordinates']
    ends = [0, *assembled.after_edges, len(points) - 1]
    connectors: dict[str, ConnectorReport] = {}
    for index, section in enumerate(sections):
        if 'geodesic' in section:
            first, last = ends[index : index + 2]
            connectors[str(index)] = {
                'start': points[first],
                'end': points[last],
                'length_m': geodesic_path_length(points[first : last + 1]),
            }

    report: ConstructionReport = {
        'source_geometry_seconds': source_seconds,
        'terrain': watersheds.terrain,
        'flow_paths': {str(i): info for i, (_, info) in watersheds.routes.items()},
        'river_checks': river_checks,
        'after_edges': assembled.after_edges,
        'joins': [points[i] for i in assembled.after_edges],
        'assembly_seconds': time.monotonic() - assembly_started,
        'construction_seconds': time.monotonic() - started,
    }
    if connectors:
        report['connectors'] = connectors
    return assembled.geometry, report


def _resolve_sections(
    sources: Sources,
    lines: Mapping[str, LineString],
    watersheds: WatershedSections,
    sections: Sequence[BoundarySection],
    joins: Sequence[JoinSelection],
    start: BoundaryPoint,
    end: BoundaryPoint,
) -> tuple[list[ResolvedSection], list[Join]]:
    """Resolve the recipe into untrimmed paths and the cuts between them.

    Args:
        sources: Resolver for points named in the recipe.
        lines: Complete source lines by recipe name.
        watersheds: Named divides and flow paths by section index.
        sections: Ordered recipe selections for the boundary.
        joins: One coordinate hint per adjacent pair of sections.
        start: Selection for the first boundary point.
        end: Selection for the last boundary point.

    Returns:
        Ordered paths and their cuts, including the first and last endpoints.

    Raises:
        ValueError: A source selection or intersection cannot be resolved.
    """
    divides = watersheds.divides
    lines_and_divides: dict[str, LineString | Divide] = {**divides, **lines}

    def resolve_endpoint(
        specification: BoundaryPoint, selected: ResolvedSection | None = None
    ) -> Join:
        """Locate an endpoint and retain any divide edge needed for routing.

        Args:
            specification: Source selection or divide corner.
            selected: Section to trim. Omit it when defining a geodesic.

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
            return select_intersection(
                ResolvedSection(lines_and_divides[first]),
                ResolvedSection(lines_and_divides[second]),
                specification['near'],
            )
        point = sources.resolve_recipe_point(specification, lines)
        # A ring's first and last vertices coincide. Keep the requested index
        # only on that same source and only when no arc hint chooses the route.
        if (
            'line' in specification
            and selected is not None
            and specification['line'] == selected.source
            and selected.arc_through is None
        ):
            return Join(point, vertex=specification['vertex'])
        return Join(point)

    paths: list[ResolvedSection] = []
    for index, section in enumerate(sections):
        if 'line' in section:
            name = section['line']
            path = ResolvedSection(
                lines[name], source=name, arc_through=section.get('arc_through')
            )
        elif 'divide' in section:
            path = ResolvedSection(divides[section['divide']])
        elif 'flow' in section:
            path = ResolvedSection(watersheds.routes[index][0])
        else:
            choice = section['geodesic']
            first = resolve_endpoint(choice['start']).point
            last = resolve_endpoint(choice['end']).point
            path = ResolvedSection(
                LineString(sample_geodesic(first, last, choice['max_step_m']))
            )
        paths.append(path)

    cuts = [resolve_endpoint(start, paths[0])]
    for i, (left, right) in enumerate(pairwise(paths)):
        # A flow meets its stream at the first downstream contact, even
        # when the recipe traverses the boundary in the opposite direction.
        if i in watersheds.routes and right.source is not None:
            join = first_stream_contact(left, right)
        elif i + 1 in watersheds.routes and left.source is not None:
            join = first_stream_contact(right, left)
        else:
            join = select_intersection(left, right, joins[i]['near'])
        cuts.append(join)
    cuts.append(resolve_endpoint(end, paths[-1]))
    return paths, cuts


def make_section_breaks(
    geometry: GeoJSONLineString,
    report: ConstructionReport,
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
    geometry, report = calculate_boundary(
        files,
        line_selections=lines,
        sections=sections,
        joins=joins,
        start=start,
        end=end,
        terrains=terrains,
        drainage=drainage,
    )
    identity = runtime_identity()
    started = time.monotonic()
    # Save only after the complete line passes the drainage and crossing checks.
    feature: Feature = {
        "feature_id": feature_id,
        "geometry": geometry,
        "section_breaks": make_section_breaks(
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
        'runtime': identity,
    }
