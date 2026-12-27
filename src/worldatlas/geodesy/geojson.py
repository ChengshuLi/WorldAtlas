"""Validate the WGS84 GeoJSON used by source imports and map builds."""

import hashlib
import math
from collections.abc import Mapping
from typing import Annotated, Literal

from pydantic import AfterValidator, BeforeValidator, Field, TypeAdapter
from shapely.geometry import shape
from shapely.geometry.base import BaseGeometry
from typing_extensions import TypedDict

from worldatlas.shared.files import JSONValue, Sha256Digest, compact_json_bytes


def _coordinate_array(value: JSONValue) -> list[JSONValue] | tuple[JSONValue, ...]:
    """Require an ordered array of coordinates.

    Args:
        value: Coordinate input. JSON arrays are lists, and Python importers
            can also supply tuples.

    Returns:
        The input list or tuple.

    Raises:
        ValueError: The input is neither a list nor a tuple.
    """
    if not isinstance(value, (list, tuple)):
        raise ValueError("expected a coordinate array")
    return value


type Coordinates[Item] = Annotated[
    list[Item], BeforeValidator(_coordinate_array), Field(min_length=1)
]
type Longitude = Annotated[float, Field(strict=True, ge=-180, le=180)]
type Latitude = Annotated[float, Field(strict=True, ge=-90, le=90)]
type Position = Annotated[
    tuple[Longitude, Latitude], BeforeValidator(_coordinate_array)
]


def _closed_ring[PointCoordinates](
    points: list[PointCoordinates],
) -> list[PointCoordinates]:
    """Check that the ring includes its closing vertex.

    Args:
        points: Positions in ring order, including the repeated first point.

    Returns:
        The same list of positions.

    Raises:
        ValueError: The first and last positions differ.
    """
    if points[0] != points[-1]:
        raise ValueError("polygon rings must be closed")
    return points


type Ring[PointCoordinates] = Annotated[
    Coordinates[PointCoordinates], Field(min_length=4), AfterValidator(_closed_ring)
]


def _normalize_coordinate_zeros(value: JSONValue) -> JSONValue:
    """Replace negative float zeros in nested coordinate arrays.

    Args:
        value: A coordinate array or one of its ordinates.

    Returns:
        Coordinates with only the arrays containing changes copied.
    """
    if not isinstance(value, (list, tuple)):
        if isinstance(value, float) and value == 0 and math.copysign(1, value) < 0:
            return 0.0
        return value

    result = None
    for index, child in enumerate(value):
        normalized = _normalize_coordinate_zeros(child)
        if normalized is not child:
            if result is None:
                result = list(value)
            result[index] = normalized
    return value if result is None else result


def geometry_for_fingerprint(geometry: Mapping[str, JSONValue]) -> dict[str, JSONValue]:
    """Match PostgreSQL JSONB's representation of signed coordinate zeros.

    Args:
        geometry: GeoJSON geometry before or after storage.

    Returns:
        A shallow copy with negative coordinate zeros normalized for hashing.
    """
    return {
        **geometry,
        "coordinates": _normalize_coordinate_zeros(geometry["coordinates"]),
    }


class SectionBreaks(TypedDict):
    """Index the joins of an assembled line by cumulative edge count.

    Only edges within a GeoJSON part count. Connector lengths in metres use
    zero-based section numbers. The digest binds both to the imported line,
    recipe and file hashes.
    """

    after_edges: list[int]
    connector_m: dict[str, float]
    sha256: Sha256Digest


def section_breaks_digest(
    arguments: Mapping[str, JSONValue],
    checksums: dict[str, str],
    geometry: Mapping[str, JSONValue],
    ends: list[int],
    lengths: dict[str, float],
) -> Sha256Digest:
    """Fingerprint section measurements and their calculation inputs.

    Args:
        arguments: Saved construction arguments, including any review citations.
        checksums: SHA-256 by calculation source ID.
        geometry: Imported GeoJSON line.
        ends: Cumulative edge counts at each join.
        lengths: Connector lengths in metres by section index.

    Returns:
        The lowercase hexadecimal SHA-256 used at import and build time.
    """
    # Evidence files are cited for review and never enter the calculation.
    inputs = dict(arguments)
    inputs.pop("evidence_sources", None)
    data = compact_json_bytes(
        [inputs, checksums, geometry_for_fingerprint(geometry), ends, lengths]
    )
    return hashlib.sha256(data).hexdigest()


class Geometry[Kind: str, Coordinates](TypedDict, closed=True):
    """Record the GeoJSON type and coordinate arrays for one geometry."""

    type: Kind
    coordinates: Coordinates


type Point[PointCoordinates = Position] = Geometry[Literal["Point"], PointCoordinates]
type GeoJSONLineString[PointCoordinates = list[float]] = Geometry[
    Literal["LineString"], Coordinates[PointCoordinates]
]
type Polygon[PointCoordinates = Position] = Geometry[
    Literal["Polygon"], Coordinates[Ring[PointCoordinates]]
]

type GeoJSONGeometry[PointCoordinates = list[float]] = Annotated[
    Point[PointCoordinates]
    | Geometry[Literal["MultiPoint", "LineString"], Coordinates[PointCoordinates]]
    | Geometry[Literal["MultiLineString"], Coordinates[Coordinates[PointCoordinates]]]
    | Polygon[PointCoordinates]
    | Geometry[
        Literal["MultiPolygon"], Coordinates[Coordinates[Ring[PointCoordinates]]]
    ],
    Field(discriminator="type"),
]

_GEOMETRY = TypeAdapter(GeoJSONGeometry[Position])


def validate_geometry(geometry: Mapping[str, JSONValue]) -> BaseGeometry:
    """Read two-dimensional WGS84 GeoJSON and check the resulting shape.

    Args:
        geometry: Dictionary with "type" and "coordinates". Each coordinate pair
            is (longitude, latitude) in degrees.

    Returns:
        The validated Shapely geometry.

    Raises:
        ValueError: The input fields, coordinates, or geometry are invalid.
    """
    result = shape(dict(_GEOMETRY.validate_python(geometry)))
    if not result.is_valid:
        raise ValueError("expected valid geometry")
    return result
