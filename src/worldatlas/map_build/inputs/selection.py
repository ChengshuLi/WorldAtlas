"""Freeze working geographic decisions in one short, read-only transaction."""

import errno
import gzip
import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import LiteralString, cast

from psycopg import Connection

from worldatlas.geodesy.geojson import validate_geometry
from worldatlas.map_build.division.contracts import CompiledDivision, RuleIndex
from worldatlas.map_build.inputs.selection_types import (
    BuildSelection,
    ConstructionRecord,
    FeatureReference,
    GeographicFeature,
    GeographicSelection,
    SourceAsset,
)
from worldatlas.shared.files import (
    compact_json_bytes,
    read_json,
    sha256_file,
    write_bytes_atomic,
)

HERE = Path(__file__).resolve().parent

QUERY = HERE / "geography.sql"


def validate_map_code_bindings(geography: GeographicSelection) -> None:
    """Check the mappings between map codes and (entity, land or water) pairs.

    Args:
        geography: Geographic entities and their code bindings.

    Raises:
        ValueError: A code or (entity, physical class) pair is invalid or duplicated.
    """
    entities = {entity["id"]: entity for entity in geography["entities"]}
    codes, pairs = set(), set()
    for binding in geography["category_bindings"]:
        code = binding.get("code")
        entity_id = binding.get("entity_id")
        physical_class = binding.get("physical_class")
        if type(code) is not int or not 0 < code < 2**32:
            raise ValueError(
                f"map code {code!r} must be an integer from 1 to {2**32 - 1}"
            )
        if type(entity_id) is not int or entity_id == 0 or entity_id not in entities:
            raise ValueError(
                f"map code {code} refers to invalid entity ID {entity_id!r}"
            )
        if physical_class not in ("land", "water"):
            raise ValueError(
                f"map code {code} has invalid physical class {physical_class!r}"
            )
        if code in codes:
            raise ValueError(f"map code {code} is used twice")
        entity = entities[entity_id]
        pair = (entity_id, physical_class)
        if pair in pairs:
            raise ValueError(f"{entity['name']} has two {physical_class} map codes")
        if entity["physical_class"] not in ("mixed", physical_class):
            raise ValueError(
                f"map code {code} assigns {physical_class} to {entity['name']}, "
                f"whose physical class is {entity['physical_class']}"
            )
        codes.add(code)
        pairs.add(pair)


def read_source_assets(database: Connection, references: set[str]) -> list[SourceAsset]:
    """Read the exact source records included in a frozen build.

    Args:
        database: Working branch or shared catalog connection.
        references: Source IDs cited by the selection.

    Returns:
        File pins and attribution in source ID order.

    Raises:
        ValueError: A referenced source is missing.
    """
    rows = database.execute(
        """SELECT to_jsonb(pin) FROM (
               SELECT id AS source_id, title, provider, source_uri, license_name,
                      license_uri, attribution, r2_bucket, r2_key, sha256, size_bytes
               FROM atlas.source_assets WHERE id=ANY(%s)
           ) pin ORDER BY source_id""",
        (sorted(references),),
    ).fetchall()
    source_assets: list[SourceAsset] = [row[0] for row in rows]
    if missing := references - {source["source_id"] for source in source_assets}:
        raise ValueError("selected raw source is missing: " + str(sorted(missing)))
    return source_assets


def read_selection(
    database: Connection,
    *,
    raw_sources: Iterable[str] = (),
    parents: list[int] | None = None,
) -> BuildSelection:
    """Read the working build inputs from one consistent database snapshot.

    Args:
        database: Open connection. When called inside a transaction, the caller
            supplies the consistent snapshot, including its own writes.
        raw_sources: Catalog IDs for the coastline and inland-water files selected
            in the build config.
        parents: Parent IDs to load with their ancestors, or None for all
            divisions.

    Returns:
        Selection dictionary with geographic rules, coordinates, construction
        records and source catalog entries.

    Raises:
        ValueError: A requested parent or raw source record is missing.
    """
    selected_at = datetime.now(timezone.utc).isoformat()
    with database.transaction() as transaction:
        if not transaction.savepoint_name:
            database.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            )
        if parents is not None:
            found = database.execute(
                """
                WITH RECURSIVE required AS (
                  SELECT id,parent_id FROM atlas.geographic_entities WHERE id=ANY(%s)
                  UNION SELECT e.id,e.parent_id FROM atlas.geographic_entities e
                    JOIN required r ON e.id=r.parent_id
                ) SELECT id FROM required
            """,
                (parents,),
            ).fetchall()
            ancestors = {r[0] for r in found}
            if set(parents) - ancestors:
                raise ValueError("requested parent does not exist")
            parents = sorted(ancestors)
        # Read feature references with the rules, then stream the large
        # geometries separately within the same snapshot.
        result_row = database.execute(
            cast(LiteralString, QUERY.read_text()), (parents, parents)
        ).fetchone()
        assert result_row is not None
        data: GeographicSelection[FeatureReference] = result_row[0]
        feature_refs = {feature["id"]: feature for feature in data["features"]}
        features: list[GeographicFeature] = []
        with database.cursor(name="selected_features") as cursor:
            cursor.execute(
                "SELECT id,geometry,section_breaks FROM atlas.source_features "
                "WHERE id=ANY(%s) ORDER BY id",
                (sorted(feature_refs),),
            )
            for feature_id, geometry, breaks in cursor:
                feature: GeographicFeature = {
                    **feature_refs[feature_id],
                    "geometry": geometry,
                }
                if breaks is not None:
                    feature["section_breaks"] = breaks
                features.append(feature)

        # data["sources"] names the files behind the saved geometry and rule
        # citations. Keep their catalog rows so we can trace those records.
        # The physical stage may download the coastline and inland-water sources
        # listed in raw_sources. Save the catalog rows for both groups here.
        references = set(raw_sources) | {
            source["source_id"] for source in data["sources"]
        }
        construction_ids = {feature["construction_id"] for feature in features}
        source_assets = read_source_assets(database, references)
        rows = database.execute(
            "SELECT id,method,arguments,basis FROM atlas.construction_records "
            "WHERE id=ANY(%s) ORDER BY id",
            (sorted(construction_ids),),
        ).fetchall()
        # The source_features foreign key guarantees these recipes in this snapshot.
        constructions: list[ConstructionRecord] = [
            {"id": ident, "method": method, "arguments": arguments, "basis": basis}
            for ident, method, arguments, basis in rows
        ]
    return {
        "schema": "worldatlas-input-selection-v4",
        "selected_at": selected_at,
        "geography": {**data, "features": features},
        "construction_records": constructions,
        "raw_sources": source_assets,
    }


def prepare_geography(
    domain: GeographicSelection,
    requested: Iterable[int] | None = None,
) -> dict[int, CompiledDivision]:
    """Compile selected divisions and check their geometry and map codes.

    Args:
        domain: Geographic part of a frozen selection.
        requested: Parent IDs to divide, or None for all saved divisions.

    Returns:
        Compiled divisions keyed by parent ID, with ancestors before descendants.

    Raises:
        ValueError: The saved geography or a selected rule is invalid.
    """
    if domain.get("schema") != "worldatlas-geographic-division-v2":
        raise ValueError(
            "unsupported geographic selection; restore the release's captured code"
        )
    for feature in domain["features"]:
        validate_geometry(feature["geometry"])
    compiled = RuleIndex(domain).compile_divisions(requested)
    validate_map_code_bindings(domain)
    return compiled


def _save_feature_group(
    directory: Path, path: Path, group: dict[str, GeographicFeature]
) -> str:
    """Save one division's immutable features under a shared and a local name.

    Args:
        directory: Shared feature cache.
        path: New file in this build.
        group: Features keyed by ID.

    Returns:
        Checksum of the saved bytes.
    """
    data = gzip.compress(compact_json_bytes(group), compresslevel=1, mtime=0)
    digest = hashlib.sha256(data).hexdigest()
    source = directory / digest
    if not source.exists():
        # Two workers can publish identical inputs concurrently.
        with suppress(FileExistsError):
            write_bytes_atomic(source, data)
    try:
        path.hardlink_to(source)
    except OSError as error:
        if error.errno not in (errno.EXDEV, errno.EMLINK):
            raise
        write_bytes_atomic(path, data)
    else:
        if sha256_file(path) != digest:
            raise ValueError(f"shared feature hash mismatch: {source}")
    return digest


def save_scoped_selection(path: Path, selection: BuildSelection, cache: Path) -> None:
    """Share each division's compressed geometry across worker passes.

    Args:
        path: New input-selection.json inside the build directory.
        selection: Complete frozen selection in original feature order.
        cache: Shared build input cache.
    """
    geography = selection["geography"]
    parents = {rule["id"]: rule["parent_id"] for rule in geography["rules"]}
    # Keep shared features in the first division that references them. Labels
    # linked only through targets share a group of their own.
    by_feature: dict[str, int] = {}
    for link in geography["rule_features"]:
        by_feature.setdefault(link["feature_id"], parents[link["rule_id"]])
    groups: dict[int | None, dict[str, GeographicFeature]] = defaultdict(dict)
    for feature in geography["features"]:
        key = feature["id"]
        groups[by_feature.get(key)][key] = feature

    directory = cache / "division-features"
    directory.mkdir(parents=True, exist_ok=True)
    hashes = [
        _save_feature_group(
            directory, path.with_name(f"features-{index}.json.gz"), group
        )
        for index, group in enumerate(groups.values())
    ]
    snapshot = {
        **selection,
        "schema": "worldatlas-scoped-selection-v1",
        "geography": {
            **geography,
            "features": [f["id"] for f in geography["features"]],
        },
        "feature_files": hashes,
    }
    write_bytes_atomic(path, compact_json_bytes(snapshot))


def read_saved_build_selection(selection_path: Path | str) -> BuildSelection:
    """Read a frozen map build selection from disk.

    Args:
        selection_path: Path to the selection JSON file.

    Returns:
        Saved geography, construction records, and raw source catalog entries.

    Raises:
        ValueError: The schema is incompatible or shared features changed.
        OSError: A required file is missing or unreadable.
    """
    path = Path(selection_path)
    saved_selection = read_json(path)
    if saved_selection.get("schema") == "worldatlas-scoped-selection-v1":
        shared: dict[str, GeographicFeature] = {}
        for index, digest in enumerate(saved_selection.pop("feature_files")):
            data = path.with_name(f"features-{index}.json.gz").read_bytes()
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError(f"feature file {index} hash mismatch")
            shared.update(json.loads(gzip.decompress(data)))
        geography = saved_selection["geography"]
        geography["features"] = [shared[row] for row in geography["features"]]
        saved_selection["schema"] = "worldatlas-input-selection-v4"
    if saved_selection.get("schema") != "worldatlas-input-selection-v4":
        raise ValueError(
            "this selection requires its release archive's captured implementation"
        )
    return saved_selection
