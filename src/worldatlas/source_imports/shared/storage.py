"""Validate and save constructed features in Neon."""

import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NotRequired, TypedDict

from psycopg.types.json import Jsonb

from worldatlas.geodesy.geojson import validate_geometry
from worldatlas.shared.files import JSONValue
from worldatlas.shared.text import is_nonblank
from worldatlas.source_imports.boundaries.sections import SectionBreaks
from worldatlas.source_imports.shared.recipe_types import SourceId
from worldatlas.source_imports.shared.runtime import Runtime
from worldatlas.source_imports.shared.sources import acquire_sources


class Feature(TypedDict):
    """One construction output and its WGS84 GeoJSON."""

    feature_id: str
    geometry: Mapping[str, JSONValue]
    section_breaks: NotRequired[SectionBreaks]


class ImportTiming(TypedDict):
    """Transfer and processing durations in seconds."""

    download_seconds: float
    processing_seconds: float


class FeatureResult(TypedDict):
    """Files, saved IDs and timings reported by a feature importer."""

    feature_ids: list[str]
    source: NotRequired[str]
    timing: ImportTiming


class LineResult(TypedDict):
    """Identify a saved line and report how many vertices it contains."""

    feature_id: str
    vertices: int


def validate_features(features: Sequence[Feature]) -> list[str]:
    """Check the final batch before preview or storage.

    Args:
        features: Constructed features in WGS84 GeoJSON.

    Returns:
        Feature IDs in input order.

    Raises:
        ValueError: The batch is empty, IDs are blank or repeated, or a
            geometry is invalid.
    """
    identifiers = [feature["feature_id"] for feature in features]
    if (
        not identifiers
        or any(not is_nonblank(ident) for ident in identifiers)
        or len(set(identifiers)) != len(identifiers)
    ):
        raise ValueError("feature IDs must be nonempty and unique")
    for feature in features:
        validate_geometry(feature["geometry"])
    return identifiers


def save_features(runtime: Runtime, features: Sequence[Feature]) -> list[str]:
    """Save one construction batch while its recipe is locked for reading.

    PostgreSQL's FOR SHARE row lock prevents edits to the recipe until the
    save transaction ends. Features omitted from this batch are retained.

    Args:
        runtime: Connection factory and snapshot of the recipe used.
        features: Feature IDs, constructed geometries, and optional section breaks.
            Omitting ``section_breaks`` on reimport clears that feature's saved breaks.

    Returns:
        Saved feature IDs in input order.

    Raises:
        ValueError: The recipe changed, the batch is invalid, or a feature
            ID already belongs to another construction.
    """
    identifiers = validate_features(features)
    records = []
    for feature in features:
        breaks = feature.get("section_breaks")
        records.append(
            (
                feature["feature_id"],
                Jsonb(dict(feature["geometry"])),
                runtime.recipe_id,
                Jsonb(breaks) if breaks is not None else None,
            )
        )
    with runtime.connect() as database, database.transaction():
        row = database.execute(
            "SELECT method,arguments FROM atlas.construction_records WHERE id=%s FOR SHARE",
            (runtime.recipe_id,),
        ).fetchone()
        if row != (runtime.method, runtime.arguments):
            raise ValueError(
                "construction changed during calculation; rerun its current settings"
            )
        with database.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO atlas.source_features "
                "(id,geometry,construction_id,section_breaks) "
                "VALUES (%s,%s,%s,%s) "
                "ON CONFLICT (id) DO UPDATE SET geometry=EXCLUDED.geometry, "
                "section_breaks=EXCLUDED.section_breaks "
                "WHERE atlas.source_features.construction_id=EXCLUDED.construction_id",
                records,
            )
            if cursor.rowcount != len(records):
                raise ValueError("feature ID already belongs to another construction")
    return identifiers


def feature_result(
    feature_ids: list[str],
    elapsed: float,
    *,
    download_seconds: float = 0.0,
    source: Path | str | None = None,
) -> FeatureResult:
    """Summarize the features, files, and timings of an import.

    Args:
        feature_ids: IDs of features saved by the import.
        elapsed: Total elapsed seconds.
        download_seconds: Time spent transferring raw files.
        source: Optional local path of the raw file read by the importer.

    Returns:
        The JSON-serializable result reported by the import command.
    """
    result: FeatureResult = {
        "feature_ids": feature_ids,
        "timing": {
            "download_seconds": download_seconds,
            "processing_seconds": elapsed - download_seconds,
        },
    }
    if source is not None:
        result["source"] = str(source)
    return result


def import_features(
    runtime: Runtime, source_id: SourceId, read: Callable[[Path], list[Feature]]
) -> FeatureResult:
    """Import a batch from one verified file and report transfer and processing time.

    Args:
        runtime: Import resources and saved recipe snapshot.
        source_id: Catalog ID of the file to acquire.
        read: Construct features from the local file using the recipe's selections.

    Returns:
        Saved feature IDs, the local source path, and timings.
    """
    started, timing = time.monotonic(), {}
    (path,) = acquire_sources(runtime, [source_id], timing=timing)
    feature_ids = save_features(runtime, read(path))
    return feature_result(
        feature_ids,
        time.monotonic() - started,
        source=path,
        download_seconds=timing.get("download_seconds", 0.0),
    )
