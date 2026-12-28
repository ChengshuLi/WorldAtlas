"""Read selected vector features from pinned provider files."""

import json
import re
import time
from collections.abc import Iterable, Set
from pathlib import Path
from typing import Annotated, Any, NotRequired
from zipfile import ZipFile

from osgeo import gdal, ogr, osr
from pydantic import Field
from shapely import from_wkb, get_parts, to_geojson, union_all
from shapely.geometry import MultiPolygon, Polygon, mapping
from shapely.geometry.base import BaseGeometry
from typing_extensions import TypedDict

from worldatlas.geodesy.geojson import Polygon as GeoJSONPolygon
from worldatlas.geodesy.geojson import validate_geometry
from worldatlas.shared.files import read_json
from worldatlas.shared.text import NonEmptyText
from worldatlas.source_assets.archives import archive_member
from worldatlas.source_imports.shared.recipe_types import SourceId, integer_id_pattern
from worldatlas.source_imports.shared.runtime import Runtime
from worldatlas.source_imports.shared.sources import acquire_sources, gdal_dataset_path
from worldatlas.source_imports.shared.storage import (
    Feature,
    FeatureResult,
    feature_result,
    save_features,
    validate_features,
)
from worldatlas.source_imports.vector.geoparquet import read_geoparquet_geometries
from worldatlas.source_imports.vector.osm_nodes import read_osm_nodes
from worldatlas.source_imports.vector.s130 import read_s130_geometries

_NATIVE_FID = re.compile(integer_id_pattern(signed=True))


class PolygonInteriorPoint(TypedDict, closed=True):
    """Derive a point from one polygon, with a part index for multipart sources."""

    part: NotRequired[Annotated[int, Field(ge=0)]]


class EnclosedLandPoint(TypedDict, closed=True):
    """Select land enclosed by polygonal water features on one layer."""

    feature_id: NonEmptyText
    enclosed_by: Annotated[list[NonEmptyText | int], Field(min_length=1)]
    land_containing: tuple[float, float]


class UnionInteriorPoint(TypedDict, closed=True):
    """Label the combined area of several provider polygons."""

    feature_id: NonEmptyText
    interior_point_of: Annotated[list[NonEmptyText | int], Field(min_length=2)]


class VectorSelection(TypedDict, closed=True):
    """Select a provider geometry and optionally refine it or derive a point."""

    feature_id: NonEmptyText
    source_feature_id: NonEmptyText | int
    expected_tags: NotRequired[dict[str, str]]
    polygon_containing: NotRequired[tuple[float, float]]
    fill_holes: NotRequired[bool]
    interior_point: NotRequired[PolygonInteriorPoint]


type Selection = VectorSelection | EnclosedLandPoint | UnionInteriorPoint


def native_geojson_geometry(
    feature: ogr.Feature, path: Path | str, member: str | None
) -> dict[str, Any]:
    """Read original coordinates for the feature GDAL selected.

    Args:
        feature: Feature from a GeoJSON dataset opened with native data enabled.
        path: Local GeoJSON file or ZIP archive.
        member: GeoJSON member name for archived inputs.

    Returns:
        The original geometry dictionary for this feature.
    """
    native = feature.GetNativeData()
    if native is not None:
        return json.loads(native)["geometry"]

    # For a file containing just a geometry, GDAL supplies a feature with no
    # native data. The entire original JSON document is the selected geometry.
    path = Path(path)
    if member is not None:
        with ZipFile(path) as archive:
            return json.loads(archive.read(archive_member(archive, member)))
    return read_json(path)


def select_vector_part(geometry: dict[str, Any], part: int | None) -> dict[str, Any]:
    """Select a polygon or line part in the original provider order.

    Args:
        geometry: Provider GeoJSON, before geometric validation.
        part: Zero-based index for a multipart feature, otherwise None.

    Returns:
        One geometry in the provider's original coordinates.

    Raises:
        ValueError: A multipart feature needs a valid part index, or a part was
            supplied for a single geometry.
    """
    geometry_type = geometry["type"]
    if geometry_type in ("MultiLineString", "MultiPolygon"):
        # Validate only the selected part so an invalid sibling cannot block it.
        parts = geometry["coordinates"]
        if part is None or not 0 <= part < len(parts):
            raise ValueError("select a valid zero-based vector part")
        return {
            "type": geometry_type.removeprefix("Multi"),
            "coordinates": parts[part],
        }
    if part is not None:
        raise ValueError("part selects a component of a multipart vector feature")
    return geometry


def _polygon_interior_point(
    geometry: dict[str, Any], part_index: int | None
) -> dict[str, Any]:
    """Compute a point strictly inside the selected source polygon.

    Args:
        geometry: Provider GeoJSON in WGS84.
        part_index: Zero-based polygon part for a multipart source.

    Returns:
        WGS84 Point geometry with longitude and latitude in degrees.

    Raises:
        ValueError: The selection is invalid, the polygon is invalid, or no
            interior point can be represented.
    """
    part = select_vector_part(geometry, part_index)
    polygon = validate_geometry(part)
    if not isinstance(polygon, Polygon):
        raise ValueError("interior_point requires a polygon source")
    return _interior_point(polygon)


def _interior_point(polygon: BaseGeometry) -> dict[str, Any]:
    """Return a verified GeoJSON label inside the polygon.

    Args:
        polygon: Selected polygon or multipolygon, including its holes.

    Returns:
        A point strictly inside the polygon.
    """
    point = polygon.representative_point()
    if not polygon.contains(point):
        raise ValueError("cannot represent a point strictly inside the source polygon")
    return {"type": "Point", "coordinates": [point.x, point.y]}


def _fill_holes(shape: BaseGeometry) -> BaseGeometry:
    """Fill holes and merge any polygon parts that now overlap.

    Args:
        shape: A validated polygon or multipolygon.

    Returns:
        The union of its exterior shells.
    """
    return union_all([Polygon(part.exterior) for part in get_parts(shape)])


def _polygon_union(
    ids: Set[str], geometries: dict[str, dict[str, Any]]
) -> BaseGeometry:
    """Combine the selected areas in stable provider ID order.

    Args:
        ids: Polygon IDs from a single source layer.
        geometries: Provider geometries indexed by string ID.

    Returns:
        The union of the selected polygons, including any remaining holes.
    """
    areas = [validate_geometry(geometries[key]) for key in sorted(ids)]
    if not all(isinstance(area, (Polygon, MultiPolygon)) for area in areas):
        raise ValueError("an area union requires polygon sources")
    return union_all(areas)


def _enclosed_land_point(
    merged: BaseGeometry, land_containing: tuple[float, float]
) -> dict[str, Any]:
    """Label one bounded dry area inside the selected water.

    Args:
        merged: Union of the water polygons.
        land_containing: Longitude and latitude inside the intended land.

    Returns:
        A point computed from the enclosed polygon, independent of the hint.

    Raises:
        ValueError: The hint is outside enclosed land.
    """
    hint = validate_geometry({"type": "Point", "coordinates": land_containing})
    # Filling adds only enclosed land. Subtract all water again to keep
    # lakes inside the island out of the label calculation.
    enclosed = _fill_holes(merged).difference(merged)
    for land in get_parts(enclosed):
        if land.contains(hint):
            return _interior_point(land)
    raise ValueError("land_containing must lie strictly inside enclosed land")


def polygon_containing(
    geometry: dict[str, Any],
    shape: BaseGeometry,
    coordinates: list[float] | tuple[float, float],
) -> tuple[GeoJSONPolygon[list[float]], Polygon]:
    """Select an original polygon part by an interior WGS84 point.

    Args:
        geometry: Polygon or multipolygon to search.
        shape: The already validated Shapely geometry with the same rings.
        coordinates: Longitude and latitude of the selection point.

    Returns:
        The original polygon GeoJSON and its matching Shapely polygon.

    Raises:
        ValueError: The point is invalid or falls inside anything other
            than one polygon interior.
    """
    point = validate_geometry({"type": "Point", "coordinates": coordinates})
    if isinstance(shape, Polygon):
        polygons, rings = [shape], [geometry["coordinates"]]
    elif isinstance(shape, MultiPolygon):
        polygons, rings = list(shape.geoms), geometry["coordinates"]
    else:
        raise ValueError("polygon_containing needs polygon geometry")
    selected = [
        (part_rings, polygon)
        for part_rings, polygon in zip(rings, polygons, strict=True)
        if polygon.contains(point)
    ]
    if len(selected) != 1:
        raise ValueError("selection point must be strictly inside one source polygon")
    original_rings, polygon = selected[0]
    return {"type": "Polygon", "coordinates": original_rings}, polygon


def read_provider_geometries(
    path: Path | str,
    *,
    id_field: str,
    source_feature_ids: Iterable[str | int],
    member: str | None = None,
    layer: str | None = None,
    horizontal_only: bool = False,
) -> dict[str, dict[str, Any]]:
    """Choose a vector reader and return WGS84 geometry by provider ID.

    Args:
        path: Verified local vector dataset or archive.
        id_field: Provider attribute, native ``@fid`` or IHO ``@s130_mrn``.
        source_feature_ids: Provider IDs to read.
        member: Optional dataset member inside a ZIP archive.
        layer: Optional dataset layer name.
        horizontal_only: Keep only longitude and latitude in each position.

    Returns:
        GeoJSON geometry dictionaries keyed by stringified provider IDs.

    Raises:
        ValueError: A dataset, selection, CRS, or geometry is invalid.
    """
    provider_ids = dict.fromkeys(map(str, source_feature_ids)).keys()
    if id_field == "@s130_mrn":
        if member is None or layer is not None:
            raise ValueError("S-130 requires a GML archive member and no layer")
        return read_s130_geometries(path, member, provider_ids)
    if Path(path).suffix.lower() == ".parquet":
        if member is not None or layer is not None or id_field == "@fid":
            raise ValueError(
                "GeoParquet selection requires a provider ID column and a standalone file"
            )
        return read_geoparquet_geometries(
            path, id_field, provider_ids, horizontal_only=horizontal_only
        )
    return _read_gdal_geometries(
        path,
        id_field=id_field,
        provider_ids=provider_ids,
        member=member,
        layer=layer,
        horizontal_only=horizontal_only,
    )


def _read_gdal_geometries(
    path: Path | str,
    *,
    id_field: str,
    provider_ids: Set[str],
    member: str | None,
    layer: str | None,
    horizontal_only: bool,
) -> dict[str, dict[str, Any]]:
    """Select features through GDAL and convert their coordinates to WGS84.

    Args:
        path: Verified local vector dataset or archive.
        id_field: Provider ID attribute or ``@fid`` for the native feature ID.
        provider_ids: Requested provider IDs as strings.
        member: Optional dataset member inside a ZIP archive.
        layer: Optional dataset layer name.
        horizontal_only: Keep only longitude and latitude in each position.

    Returns:
        GeoJSON geometries keyed by provider ID.

    Raises:
        ValueError: GDAL cannot open the dataset or read the requested features.
    """
    # Request each GeoJSON feature's original JSON. The @ makes the option
    # optional for drivers that do not support it.
    # Use return codes here regardless of GDAL's exception setting elsewhere.
    with gdal.ExceptionMgr(useExceptions=False):
        source = gdal.OpenEx(
            gdal_dataset_path(path, member),
            gdal.OF_VECTOR,
            open_options=["@NATIVE_DATA=YES"],
        )
    if source is None:
        raise ValueError(f"source vector dataset cannot be opened by GDAL: {path}")
    if layer is None and source.GetLayerCount() != 1:
        raise ValueError("select one source vector layer")
    source_layer = source.GetLayerByName(layer) if layer else source.GetLayer(0)
    if source_layer is None:
        raise ValueError("selected vector layer is missing")
    if id_field == "@fid":
        if not all(map(_NATIVE_FID.fullmatch, provider_ids)):
            raise ValueError("@fid requires an integer in canonical decimal form")
        fids = {key: int(key) for key in provider_ids}
    else:
        if source_layer.GetLayerDefn().GetFieldIndex(id_field) < 0:
            raise ValueError("selected provider ID field is missing")
        # Match the requested attribute values exactly, then ask GDAL for
        # geometry only when fetching the matched records by their native IDs.
        source_layer.SetIgnoredFields(["OGR_GEOMETRY"])
        fids = {}
        for row in source_layer:
            value = row.GetField(id_field)
            if value is not None and (key := str(value)) in provider_ids:
                if key in fids:
                    raise ValueError("selected provider feature is duplicated")
                fids[key] = row.GetFID()
        source_layer.SetIgnoredFields([])
    if fids.keys() != provider_ids:
        raise ValueError("selected provider feature is missing")
    original = source_layer.GetSpatialRef()
    if original is None:
        raise ValueError("vector source has no coordinate reference")
    original = original.Clone()
    # GeoJSON requires longitude first even when a CRS declares latitude first.
    original.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    target = osr.SpatialReference()
    reference = "OGC:CRS84"
    with osr.ExceptionMgr(useExceptions=False):
        status = target.SetFromUserInput(reference)
    if status != 0:
        raise ValueError("unsupported output coordinate reference")
    target.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    is_geojson = source.GetDriver().ShortName == "GeoJSON"
    # Skip coordinate conversion when the source already has the required values.
    use_native_coordinates = is_geojson and original.IsSame(
        target, ["IGNORE_DATA_AXIS_TO_SRS_AXIS_MAPPING=YES"]
    )
    conversion = None
    if not use_native_coordinates:
        with osr.ExceptionMgr(useExceptions=False):
            conversion = osr.CreateCoordinateTransformation(original, target)
        if conversion is None:
            raise ValueError("source coordinate reference cannot be converted to WGS84")
    export_options = ["SIGNIFICANT_FIGURES=17"] if is_geojson else []

    result = {}
    for source_feature_id in provider_ids:
        row = source_layer.GetFeature(fids[source_feature_id])
        if row is None:
            raise ValueError("selected provider feature is missing")
        geometry = row.GetGeometryRef()
        if geometry is None:
            raise ValueError("source feature has no geometry")
        drop_dimensions = horizontal_only and (geometry.Is3D() or geometry.IsMeasured())
        if conversion is None and not drop_dimensions:
            value = native_geojson_geometry(row, path, member)
        else:
            geometry = geometry.Clone()
            if drop_dimensions:
                geometry.FlattenTo2D()
            if conversion is not None:
                with ogr.ExceptionMgr(useExceptions=False):
                    status = geometry.Transform(conversion)
                if status != 0:
                    raise ValueError("source geometry coordinate conversion failed")
            if horizontal_only:
                # The binary geometry keeps the exact doubles used to join lines
                # at source vertices, even when a JSON export would round them.
                value = mapping(from_wkb(bytes(geometry.ExportToWkb())))
            else:
                value = json.loads(geometry.ExportToJson(options=export_options))
        result[source_feature_id] = value
    return result


def _select_geometry(
    selection: VectorSelection, value: dict[str, Any]
) -> dict[str, Any]:
    """Apply a selection to a single provider record.

    Args:
        selection: Requested part, hole handling or label.
        value: Original provider geometry.

    Returns:
        Original geometry or the requested polygon or point.
    """
    fill_holes = selection.get("fill_holes", False)
    if "interior_point" in selection:
        if "polygon_containing" in selection or fill_holes:
            raise ValueError(
                "interior_point cannot be combined with polygon_containing or fill_holes"
            )
        return _polygon_interior_point(value, selection["interior_point"].get("part"))
    if "polygon_containing" not in selection and not fill_holes:
        return value
    shape = validate_geometry(value)
    # Test containment against the original holes before filling any of them.
    if "polygon_containing" in selection:
        part, shape = polygon_containing(value, shape, selection["polygon_containing"])
        value = dict(part)
    if fill_holes:
        if not isinstance(shape, (Polygon, MultiPolygon)):
            raise ValueError("fill_holes requires a polygon source")
        return json.loads(to_geojson(_fill_holes(shape)))
    return value


def read_features(
    path: Path | str,
    *,
    id_field: str,
    selections: list[Selection],
    member: str | None = None,
    layer: str | None = None,
) -> list[Feature]:
    """Extract, validate and name selected vector features in WGS84.

    Args:
        path: Verified local vector dataset or archive.
        id_field: Provider attribute, native ``@fid`` or IHO ``@s130_mrn``.
        selections: Output feature IDs paired with provider records and options.
        member: Optional dataset member inside a ZIP archive.
        layer: Optional dataset layer name.

    Returns:
        Selected features with their output IDs and GeoJSON geometries.

    Raises:
        ValueError: A dataset, selection, CRS, or geometry is invalid.
    """
    features = _select_features(path, id_field, selections, member, layer)
    validate_features(features)
    return features


def _select_features(
    path: Path | str,
    id_field: str,
    selections: list[Selection],
    member: str | None,
    layer: str | None,
) -> list[Feature]:
    """Construct the batch shared by previews and imports.

    Check inputs before geometry operations. The preview or save step validates
    the final batch, including geometries passed through unchanged.

    Args:
        path: Local dataset or archive.
        id_field: Provider ID attribute.
        selections: Records and operations requested by the recipe.
        member: Archive member, if specified.
        layer: Dataset layer, if specified.

    Returns:
        Constructed features in selection order.
    """
    # Read the source in one batch, then build the outputs in recipe order.
    source_feature_ids: list[str | int] = []
    for item in selections:
        if "enclosed_by" in item:
            source_feature_ids.extend(item["enclosed_by"])
        elif "interior_point_of" in item:
            source_feature_ids.extend(item["interior_point_of"])
        else:
            source_feature_ids.append(item["source_feature_id"])
    if Path(path).suffix.lower() in {".osm", ".pbf"}:
        if id_field != "osm_id" or member is not None or layer is not None:
            raise ValueError("raw OSM nodes require osm_id and a standalone file")
        nodes = read_osm_nodes(path, set(map(str, source_feature_ids)))
        geometries = {
            key: {"type": "Point", "coordinates": list(node.position)}
            for key, node in nodes.items()
        }
    else:
        nodes = {}
        geometries = read_provider_geometries(
            path,
            id_field=id_field,
            source_feature_ids=source_feature_ids,
            member=member,
            layer=layer,
        )
    result = []
    for selection in selections:
        if "enclosed_by" in selection:
            ids = set(map(str, selection["enclosed_by"]))
            water = _polygon_union(ids, geometries)
            value = _enclosed_land_point(water, selection["land_containing"])
        elif "interior_point_of" in selection:
            ids = set(map(str, selection["interior_point_of"]))
            if len(ids) < 2:
                raise ValueError(
                    "interior_point_of needs at least two distinct polygons"
                )
            value = _interior_point(_polygon_union(ids, geometries))
        else:
            key = str(selection["source_feature_id"])
            if "expected_tags" in selection:
                if key not in nodes:
                    raise ValueError("expected_tags requires raw OSM nodes")
                if selection["expected_tags"].items() - nodes[key].tags.items():
                    raise ValueError(f"selected OSM node {key} has different tags")
            value = _select_geometry(selection, geometries[key])
        result.append({"feature_id": selection["feature_id"], "geometry": value})
    return result


def selected_vector_features(
    runtime: Runtime,
    *,
    source_id: SourceId,
    id_field: NonEmptyText,
    selections: list[Selection],
    member: NonEmptyText | None = None,
    layer: NonEmptyText | None = None,
) -> FeatureResult:
    """Import selected vector features as WGS84 GeoJSON.

    Args:
        runtime: Import resources and saved recipe snapshot.
        source_id: Catalog ID of the vector source.
        id_field: Provider attribute, ``osm_id``, ``@fid`` or ``@s130_mrn``.
        selections: Provider features and their output IDs and options.
        member: Optional dataset member inside a ZIP archive.
        layer: Optional dataset layer name.

    Returns:
        Saved feature IDs, the local source path, and timings.
    """
    started, timing = time.monotonic(), {}
    (path,) = acquire_sources(runtime, [source_id], timing=timing)
    features = _select_features(path, id_field, selections, member, layer)
    feature_ids = save_features(runtime, features)
    return feature_result(
        feature_ids,
        time.monotonic() - started,
        source=path,
        download_seconds=timing.get("download_seconds", 0.0),
    )
