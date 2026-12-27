"""Find the files, points, and lines named in a boundary recipe."""

import json
from collections import defaultdict
from collections.abc import Iterable, Mapping
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Any, NotRequired, cast
from zipfile import ZipFile

import numpy as np
import osmium
from osmium.filter import IdFilter
from osmium.osm import NODE, Node
from pydantic import Field, FiniteFloat
from shapely import (
    get_coordinates,
    get_parts,
    get_rings,
    line_merge,
    set_coordinates,
    union_all,
)
from shapely.geometry import LineString, MultiPolygon, Polygon
from typing_extensions import TypedDict

from worldatlas.geodesy.geojson import Position, read_geometry, validate_geometry
from worldatlas.geodesy.wgs84 import (
    align_longitudes,
    fits_signed_grid,
    longitude_in_range,
)
from worldatlas.shared.files import JSONValue, read_json
from worldatlas.shared.text import NonEmptyText
from worldatlas.source_assets.archives import archive_member
from worldatlas.source_imports.boundaries.assembly import (
    choose_intersection_join,
)
from worldatlas.source_imports.boundaries.contours import (
    OceanContourSettings,
    trace_elevation_contour,
    trace_ocean_contours,
)
from worldatlas.source_imports.shared.sources import gdal_dataset_path
from worldatlas.source_imports.vector.features import (
    read_provider_geometries,
    select_vector_part,
)
from worldatlas.source_imports.watersheds.terrain import prepare_elevation_grid
from worldatlas.source_imports.watersheds.waterways import Waterways


class FileSelection(TypedDict):
    """Name a source file and optionally a file inside its ZIP.

    For example, ``{"source": "dem", "member": "north.tif"}`` selects
    north.tif inside the file named dem in the recipe.
    """

    source: NonEmptyText
    member: NotRequired[NonEmptyText]


class GeoJSONLine(FileSelection):
    """Pick a line from a GeoJSON file by its position.

    For example, ``{"source": "author", "geojson_feature": 2}`` picks the
    third feature in the file. The first feature is at position 0.
    """

    geojson_feature: Annotated[int, Field(ge=0)]


class VectorSelection(FileSelection):
    """Identify a vector dataset's provider ID field and optional layer."""

    id_field: NonEmptyText
    layer: NotRequired[NonEmptyText]


class VectorLine(VectorSelection, closed=True):
    """Pick a line, a polygon ring, or a ring arc by provider feature ID."""

    source_feature_id: NonEmptyText | int
    part: NotRequired[Annotated[int, Field(ge=0)]]
    exterior: NotRequired[bool]
    interior_ring: NotRequired[Annotated[int, Field(ge=0)]]
    arc_vertices: NotRequired[
        tuple[Annotated[int, Field(ge=0)], Annotated[int, Field(ge=0)]]
    ]


BasinIds = Annotated[list[NonEmptyText | int], Field(min_length=1)]


class SharedBasinEdge(VectorSelection, closed=True):
    """Use the shared line between two groups of whole provider polygons."""

    basin_groups: tuple[BasinIds, BasinIds]


class ElevationContourSettings(TypedDict, closed=True):
    """Trace one elevation level from native rasters in a WGS84 crop."""

    rasters: Annotated[list[NonEmptyText], Field(min_length=1)]
    bounds: tuple[FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat]
    elevation_m: FiniteFloat
    near: Position
    smoothing_sigma_cells: NotRequired[Annotated[FiniteFloat, Field(gt=0)]]


class ElevationContourLine(TypedDict, closed=True):
    """Use the connected elevation contour closest to a reviewed point."""

    contour: ElevationContourSettings


class OceanContourLine(TypedDict, closed=True):
    """Select a connected line of equal ocean measurements."""

    woa_contour: OceanContourSettings


class OsmWayLine(TypedDict):
    """Pick one OSM way, such as ``{"source": "coast", "way": 42}``.

    A way is an ordered list of saved points. Together they draw the line.
    """

    source: NonEmptyText
    way: NonEmptyText | int


class OsmRiverLine(TypedDict):
    """Pick the pieces of a river that share a role in an OSM relation.

    A relation groups related OSM objects. A recipe can select the ways
    marked ``main_stream`` to draw the main river channel.
    """

    source: NonEmptyText
    relation: NonEmptyText | int
    role: str


SourceLine = (
    GeoJSONLine
    | VectorLine
    | SharedBasinEdge
    | ElevationContourLine
    | OceanContourLine
    | OsmWayLine
    | OsmRiverLine
)


class OsmNodePoint(TypedDict, closed=True):
    """Select a node in one OSM source."""

    source: NonEmptyText
    node: NonEmptyText | int


class LineVertexPoint(TypedDict, closed=True):
    """Select a vertex by its zero-based index on a named line."""

    line: NonEmptyText
    vertex: Annotated[int, Field(ge=0)]


class IntersectionPoint(TypedDict, closed=True):
    """Select the meeting point of two lines closest to a known location."""

    intersection: tuple[NonEmptyText, NonEmptyText]
    near: Position


type SourcePoint = OsmNodePoint | LineVertexPoint | IntersectionPoint
# Grid lookups can use a hint. Only a source selection can supply a boundary vertex.
type GridReference = Position | SourcePoint


def _aligned_polygons(
    polygons: list[Polygon | MultiPolygon],
) -> tuple[list[Polygon | MultiPolygon], int]:
    """Place all shells and holes on a common grid before planar operations.

    Args:
        polygons: Provider shapes with validated WGS84 coordinates.

    Returns:
        Aligned shapes and the longitude of the working grid's centre.

    Raises:
        ValueError: The shapes cannot be placed exactly or are invalid.
    """
    centre = 0
    if not all(map(fits_signed_grid, polygons)):
        rings = get_rings(get_parts(polygons))
        origin, offsets = align_longitudes(
            [get_coordinates(ring)[:, 0] for ring in rings]
        )
        centre = origin + 180
        xy = get_coordinates(polygons)
        shifts = np.concatenate(offsets) - centre
        # Centring at 180 keeps nearby longitudes exact on both sides.
        # A rounded vertex could manufacture a shared basin boundary.
        moved = xy[:, 0] + shifts
        if not np.array_equal(moved - shifts, xy[:, 0]):
            raise ValueError('cannot align polygon vertices exactly')
        xy[:, 0] = moved
        polygons = list(set_coordinates(polygons, xy))
    if not all(p.is_valid for p in polygons):
        raise ValueError('expected valid geometry')
    return polygons, centre


def _polygon_ring_arc(
    geometry: dict[str, Any], interior_ring: int | None, vertices: tuple[int, int]
) -> LineString:
    """Read a polygon's original vertices as an open line in provider order.

    Args:
        geometry: WGS84 provider geometry after selecting any multipart component.
        interior_ring: Zero-based hole index, or None for the exterior.
        vertices: Inclusive zero-based start and end indices. A decreasing pair
            wraps through vertex zero. The repeated closing vertex has no index.

    Returns:
        A simple open line in longitude and latitude degrees.

    Raises:
        ValueError: The selected geometry, ring, indices, or arc are invalid.
    """
    if geometry['type'] != 'Polygon':
        raise ValueError('selecting a ring requires a polygon part')
    rings = geometry['coordinates']
    if not rings:
        raise ValueError('arc_vertices requires a closed polygon ring')
    ring_index = 0
    if interior_ring is not None:
        if not 0 <= interior_ring < len(rings) - 1:
            raise ValueError('select a valid zero-based interior_ring')
        ring_index = interior_ring + 1
    ring = rings[ring_index]
    if len(ring) < 4 or ring[0] != ring[-1]:
        raise ValueError('arc_vertices requires a closed polygon ring')
    first, last = vertices
    if first == last or min(vertices) < 0 or max(vertices) >= len(ring) - 1:
        raise ValueError('arc_vertices requires two distinct zero-based ring vertices')
    # Skip the repeated closing coordinate when the arc wraps through vertex zero.
    coordinates = (
        ring[first : last + 1] if first < last else ring[first:-1] + ring[: last + 1]
    )
    line = cast(
        LineString,
        validate_geometry({'type': 'LineString', 'coordinates': coordinates}),
    )
    aligned = line
    if not fits_signed_grid(line):
        xy = get_coordinates(line)
        origin, (offsets,) = align_longitudes([xy[:, 0]])
        xy[:, 0] += offsets - (origin + 180)
        aligned = LineString(xy)
    if aligned.is_closed or not aligned.is_simple:
        raise ValueError('the selected polygon arc must be a simple open line')
    return line


def _select_vector_line(geometry: dict[str, Any], selection: VectorLine) -> LineString:
    """Extract the selected line, ring, or ring arc from a provider geometry.

    Args:
        geometry: Original provider geometry in WGS84.
        selection: Settings for choosing a multipart component, ring or arc.
            Interior rings are numbered from zero in the selected polygon's
            provider order, excluding its exterior.

    Returns:
        The selected line in WGS84 degrees. Whole polygon rings are closed,
        and selected arcs are open.

    Raises:
        ValueError: The feature or part cannot be selected as one line.
    """
    geometry = select_vector_part(geometry, selection.get('part'))
    exterior = selection.get('exterior', False)
    interior_ring = selection.get('interior_ring')
    if exterior and interior_ring is not None:
        raise ValueError('select either exterior or interior_ring')
    if 'arc_vertices' in selection:
        if not exterior and interior_ring is None:
            raise ValueError('arc_vertices requires exterior or interior_ring')
        # Validate the extracted line. A crossing elsewhere in the polygon can
        # leave this arc intact.
        return _polygon_ring_arc(geometry, interior_ring, selection['arc_vertices'])
    # Whole-ring selection still requires a valid polygon.
    if exterior or interior_ring is not None:
        shape = read_geometry(geometry)
        if not isinstance(shape, Polygon):
            raise ValueError('selecting a ring requires a polygon part')
        _aligned_polygons([shape])
        if interior_ring is None:
            return LineString(shape.exterior.coords)
        if not 0 <= interior_ring < len(shape.interiors):
            raise ValueError('select a valid zero-based interior_ring')
        return LineString(shape.interiors[interior_ring].coords)
    shape = validate_geometry(geometry)
    if not isinstance(shape, LineString):
        raise ValueError('select a vector line or set exterior or interior_ring')
    return shape


def _shared_basin_edge(
    geometries: Mapping[str, Mapping[str, JSONValue]],
    basin_groups: tuple[BasinIds, BasinIds],
) -> LineString:
    """Find one shared line between two groups of published basins.

    Args:
        geometries: Original WGS84 provider geometries keyed by feature ID.
        basin_groups: Provider polygon IDs for the two sides of the divide.

    Returns:
        The continuous shared line in WGS84 longitude and latitude.

    Raises:
        ValueError: A selected feature is invalid, the sides overlap in area,
            or the groups do not share one continuous, unbranched line.
    """
    groups = [sorted(set(map(str, group))) for group in basin_groups]
    polygons: list[Polygon | MultiPolygon] = []
    for group in groups:
        for feature_id in group:
            shape = read_geometry(geometries[feature_id])
            if not isinstance(shape, (Polygon, MultiPolygon)):
                raise ValueError(
                    'basin groups require Polygon or MultiPolygon features'
                )
            polygons.append(shape)
    aligned, centre = _aligned_polygons(polygons)
    split = len(groups[0])
    first, second = union_all(aligned[:split]), union_all(aligned[split:])
    shared = first.intersection(second)
    if shared.area > 0:
        raise ValueError('basin groups must not overlap in area')
    edge = line_merge(shared)
    if not isinstance(edge, LineString):
        raise ValueError('basin groups must share one continuous, unbranched line')
    if centre:
        xy = get_coordinates(edge)
        xy[:, 0] += np.where(xy[:, 0] > 0, -180, 180)
        return LineString(xy)
    return edge


def _read_pbf_node(path: Path, node_id: int) -> tuple[float, float]:
    """Read one node from a PBF file, including a node that no way uses.

    Args:
        path: Local OSM PBF file.
        node_id: Numeric OSM ID of the point to read.

    Returns:
        Longitude and latitude in WGS84 degrees.

    Raises:
        ValueError: The file has no matching node, has duplicates, or has
            invalid coordinates for the node.
    """
    reader = osmium.FileProcessor(path, NODE).with_filter(IdFilter([node_id]))
    selected = []
    for entry in reader:
        # Only nodes were requested. Copy the coordinates before the reader
        # advances because the OSM object is valid only during this iteration.
        location = cast(Node, entry).location
        if not location.valid():
            raise ValueError('invalid OSM node coordinates')
        selected.append((location.lon, location.lat))
    if len(selected) != 1:
        raise ValueError('selected OSM node is missing or duplicated')
    return selected[0]


class Sources:
    """Look up the local files and map features a recipe names.

    Args:
        files: Verified local files by recipe name. For example, the name
            ``dem`` might refer to the local file ``elevation.tif``.
    """

    def __init__(self, files: Mapping[str, Path]) -> None:
        """Store the verified local files and prepare the lookup caches.

        Args:
            files: Recipe file names mapped to local paths.
        """
        self.files = files
        # Reuse an OSM network or a PBF point if another step asks for it again.
        self.networks = {}
        self.points = {}

    def resolve_raster_path(self, specification: str | FileSelection) -> str | Path:
        """Tell GDAL where to open an elevation file.

        Args:
            specification: A recipe file name, or a ``source`` and ``member``
                selecting one file inside a ZIP.

        Returns:
            The local path or an address GDAL uses to open a file inside a ZIP.
            For example, ``/vsizip/{/data/dem.zip}/north.tif`` names north.tif
            inside dem.zip.

        Raises:
            ValueError: The selected file inside the archive is invalid or missing.
        """
        if isinstance(specification, str):
            return self.files[specification]
        path = self.files[specification['source']]
        return (
            gdal_dataset_path(path, specification['member'])
            if 'member' in specification
            else path
        )

    def resolve_vector_path(self, selection: str | FileSelection) -> str:
        """Tell GDAL where to open the file that contains the basin shapes.

        Args:
            selection: A recipe file name such as ``"basins"``, or a selection
                like ``{"source": "basins", "member": "north.shp"}``.

        Returns:
            The local path or an address GDAL can open inside a ZIP. Given
            only the ZIP source, select its sole Shapefile.

        Raises:
            ValueError: The requested archive file is invalid, missing, or ambiguous.
        """
        if isinstance(selection, str):
            return gdal_dataset_path(self.files[selection])
        return gdal_dataset_path(
            self.files[selection['source']], selection.get('member')
        )

    def read_osm_network(
        self,
        sources: Iterable[str | FileSelection],
        *,
        rivers_and_streams_only: bool = False,
        reverse: Iterable[int | str] = (),
    ) -> Waterways:
        """Read the OSM files and remember the result for later lookups.

        Args:
            sources: Recipe file names or selections of files inside ZIPs.
            rivers_and_streams_only: Whether to retain only ways tagged as rivers or streams.
            reverse: IDs of streams whose saved point order needs reversing
                so it follows the known direction of flow.

        Returns:
            A Waterways object for the selected files and options. Repeated
            requests with those same settings reuse the object.

        Raises:
            ValueError: The OSM data is inconsistent or a stream to reverse is missing.
        """
        paths = []
        for selection in sources:
            if isinstance(selection, str):
                paths.append(self.files[selection])
            else:
                path = self.files[selection['source']]
                paths.append(
                    (path, selection['member']) if 'member' in selection else path
                )
        # Way 42 and way "42" refer to the same stream. Sort and remove
        # duplicates so lists with the same corrections share one read.
        reverse = tuple(sorted(set(map(str, reverse))))
        # A coastline lookup may need every way. A drainage lookup may keep
        # only rivers and streams and reverse some. Cache those reads separately.
        key = tuple(paths), rivers_and_streams_only, reverse
        if key not in self.networks:
            self.networks[key] = Waterways(
                paths, rivers_and_streams_only=rivers_and_streams_only, reverse=reverse
            )
        return self.networks[key]

    def resolve_grid_reference(
        self, reference: GridReference, lines: Mapping[str, LineString]
    ) -> tuple[float, float]:
        """Locate a terrain cell or corner using a hint or a source point.

        Args:
            reference: WGS84 coordinate hint or named point selection.
            lines: Source lines available to the selection.

        Returns:
            Longitude and latitude used to select a grid location.
        """
        if isinstance(reference, dict):
            return self.resolve_recipe_point(reference, lines)
        longitude, latitude = reference
        return longitude, latitude

    def resolve_recipe_point(
        self, specification: SourcePoint, lines: Mapping[str, LineString]
    ) -> tuple[float, float]:
        """Find the longitude and latitude of a point named in the recipe.

        Args:
            specification: An OSM node, a named line and zero-based vertex
                index, or an intersection of two lines.
            lines: Resolved lines by recipe name, before boundary clipping.

        Returns:
            The selected longitude and latitude in degrees.

        Raises:
            ValueError: A PBF point is missing, duplicated, or invalid, a vertex
                reference is invalid, or the selected lines never meet.
        """
        if 'vertex' in specification:
            name = specification['line']
            line = lines.get(name)
            if line is None:
                raise ValueError(f'unknown line {name!r} for vertex selection')
            coordinates = line.coords
            vertex = specification['vertex']
            if not 0 <= vertex < len(coordinates):
                raise ValueError(f'vertex {vertex} is out of range for line {name!r}')
            longitude, latitude = coordinates[vertex]
            return longitude_in_range(longitude, -180), latitude
        if 'node' in specification:
            source, node = specification['source'], str(specification['node'])
            path = self.files[source]
            # The general OSM reader handles standalone files and archives.
            # For a .pbf file, scan for just this node to avoid storing a whole network.
            if path.suffix != '.pbf':
                return self.read_osm_network([source]).nodes[node]
            key = source, node
            if key not in self.points:
                self.points[key] = _read_pbf_node(path, int(node))
            return self.points[key]
        first, second = specification['intersection']
        # When a river meets a coastline twice, near tells us which
        # of the two meeting points the recipe intends to use.
        longitude, latitude = choose_intersection_join(
            lines[first], lines[second], specification['near']
        ).point
        return longitude_in_range(longitude, -180), latitude

    def read_source_lines(
        self, selections: Mapping[str, SourceLine]
    ) -> dict[str, LineString]:
        """Load the named lines, scanning each vector layer once per ID field.

        Args:
            selections: Source selectors keyed by the recipe's line names.

        Returns:
            WGS84 lines keyed by name in the recipe's order.

        Raises:
            ValueError: A source or selected line is invalid.
        """
        lines: dict[str, LineString] = {}
        vector_selections_by_dataset: defaultdict[
            tuple[Path, str | None, str | None, str],
            dict[str, VectorLine | SharedBasinEdge],
        ] = defaultdict(dict)
        ocean_files: defaultdict[Path, dict[str, OceanContourSettings]] = defaultdict(
            dict
        )
        for name, selection in selections.items():
            if 'woa_contour' in selection:
                field = selection['woa_contour']
                ocean_files[self.files[field['source']]][name] = field
            elif 'source_feature_id' in selection or 'basin_groups' in selection:
                dataset = (
                    self.files[selection['source']],
                    selection.get('member'),
                    selection.get('layer'),
                    selection['id_field'],
                )
                vector_selections_by_dataset[dataset][name] = selection
            else:
                lines[name] = self._read_individual_line(selection)

        for path, fields in ocean_files.items():
            lines.update(trace_ocean_contours(path, fields))

        for dataset, named_vectors in vector_selections_by_dataset.items():
            path, member, layer, id_field = dataset
            feature_ids: set[str | int] = set()
            for selection in named_vectors.values():
                if 'basin_groups' in selection:
                    for group in selection['basin_groups']:
                        feature_ids.update(group)
                else:
                    feature_ids.add(selection['source_feature_id'])
            geometries = read_provider_geometries(
                path,
                id_field=id_field,
                source_feature_ids=feature_ids,
                member=member,
                layer=layer,
                horizontal_only=True,
            )
            for name, selection in named_vectors.items():
                if 'basin_groups' in selection:
                    lines[name] = _shared_basin_edge(
                        geometries, selection['basin_groups']
                    )
                else:
                    geometry = geometries[str(selection['source_feature_id'])]
                    lines[name] = _select_vector_line(geometry, selection)
        return {name: lines[name] for name in selections}

    def _read_individual_line(
        self, part: ElevationContourLine | GeoJSONLine | OsmWayLine | OsmRiverLine
    ) -> LineString:
        """Read a contour, positional GeoJSON line, or OSM line.

        Args:
            part: Selector for one complete source line.

        Returns:
            The line in WGS84 longitude and latitude.

        Raises:
            ValueError: The selector is unsupported or the line has invalid coordinates.
        """
        if 'contour' in part:
            contour = part['contour']
            grid = prepare_elevation_grid(
                [self.files[raster] for raster in contour['rasters']],
                contour['bounds'],
            )
            return trace_elevation_contour(
                grid,
                contour['elevation_m'],
                contour['near'],
                contour.get('smoothing_sigma_cells'),
            )
        if 'way' in part:  # An OsmWayLine selects one OSM way.
            # A recipe can draw the boundary along a coastline, so keep ways
            # with any tag for this lookup.
            points = list(
                self.read_osm_network([part['source']]).way_line(part['way']).coords
            )
        elif 'relation' in part:  # An OsmRiverLine joins selected relation members.
            points = self.join_river_relation_ways(part)
        elif 'geojson_feature' in part:  # A GeoJSONLine selects a feature by position.
            path = self.files[part['source']]
            if 'member' in part:
                with (
                    ZipFile(path) as archive,
                    archive.open(archive_member(archive, part['member'])) as stream,
                ):
                    document = json.load(stream)
            else:
                document = read_json(path)
            index = part['geojson_feature']
            if not 0 <= index < len(document['features']):
                raise ValueError('GeoJSON feature position is outside the source')
            geometry = document['features'][index]['geometry']
            if geometry['type'] != 'LineString':
                raise ValueError('selected GeoJSON feature must be a line')
            points = geometry['coordinates']
        else:
            raise ValueError('unsupported source line selection')
        if len(points) < 2:
            raise ValueError('source line needs at least two selected points')
        # These readers must give us one longitude and one latitude per
        # point. For example, [10, 95] fails because latitude stops at 90°.
        try:
            line = validate_geometry({'type': 'LineString', 'coordinates': points})
        except ValueError as error:
            raise ValueError(
                'source line requires finite WGS84 longitude/latitude pairs'
            ) from error
        return cast(LineString, line)

    def join_river_relation_ways(
        self, specification: OsmRiverLine
    ) -> list[tuple[float, float]]:
        """Join the selected pieces of a river at their shared OSM points.

        Args:
            specification: The recipe file name, OSM relation ID, and role
                of the pieces to keep, such as ``main_stream``.

        Returns:
            Longitude and latitude pairs in line order. Start at the end
            with the smaller OSM node ID so the result is repeatable. The
            boundary recipe supplies the locations where its own line stops.

        Raises:
            ValueError: The selected members do not form one open, connected chain.
        """
        network = self.read_osm_network([specification['source']])
        _, members = network.relations[str(specification['relation'])]
        # If the pieces are 20–30 and 10–20, node 20 has neighbors 10 and 30.
        # Save both directions so we can walk the same line from either end.
        adjacent = {}
        for kind, reference, role in members:
            if kind == 'way' and role == specification['role']:
                nodes = network.ways[reference].nodes
                for first, last in pairwise(nodes):
                    adjacent.setdefault(first, set()).add(last)
                    adjacent.setdefault(last, set()).add(first)
        # In 10–20–30, nodes 10 and 30 each have one neighbor, so they
        # are the ends. A node with three neighbors would be a fork.
        endpoints = [
            node for node, neighbors in adjacent.items() if len(neighbors) == 1
        ]
        if len(endpoints) != 2 or any(
            len(neighbors) > 2 for neighbors in adjacent.values()
        ):
            raise ValueError('selected river members do not form an unbranched chain')
        node = min(endpoints, key=int)
        order, seen = [node], {node}
        # After walking from 10 to 20, skip the point we came from and go to 30.
        while adjacent[order[-1]] - seen:
            (following,) = adjacent[order[-1]] - seen
            order.append(following)
            seen.add(following)
        # A separate loop can leave us with two ends but still leave points unvisited.
        if len(seen) != len(adjacent):
            raise ValueError('selected river chain is disconnected or closed')
        return [network.nodes[node] for node in order]
