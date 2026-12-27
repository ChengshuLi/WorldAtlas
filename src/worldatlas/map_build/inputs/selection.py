"""Freeze working geographic decisions in one short, read-only transaction."""

import json
from collections.abc import Iterable
from datetime import datetime, timezone
from itertools import pairwise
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
from worldatlas.shared.files import read_json
from worldatlas.source_imports.shared.boundary_sections import section_breaks_digest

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


def _validate_section_breaks(selection: BuildSelection) -> None:
    """Check saved joins and connector lengths before any map calculation.

    Args:
        selection: Database snapshot or saved selection with its source pins.

    Raises:
        ValueError: A feature has missing, invalid or stale measurements.
    """
    recipes = {r["id"]: r for r in selection["construction_records"]}
    pins = {s["source_id"]: s["sha256"] for s in selection["raw_sources"]}
    for feature in selection["geography"]["features"]:
        recipe_id = feature["construction_id"]
        error = (
            f"Missing, invalid or stale section_breaks for {feature['id']}. "
            f"Reimport {recipe_id} and refresh the selection."
        )
        recipe = recipes.get(recipe_id)
        if recipe is None:
            raise ValueError(f"Missing construction {recipe_id} for {feature['id']}")
        breaks = feature.get("section_breaks")
        if recipe["method"] != "watershed_boundary":
            if breaks is not None:
                raise ValueError(error)
            continue

        args = recipe["arguments"]
        sections = args.get("sections")
        if not isinstance(sections, list) or not sections:
            raise ValueError(error)
        connectors = set()
        for index, section in enumerate(sections):
            if not isinstance(section, dict):
                raise ValueError(error)
            if "flow" in section or section.get("via"):
                connectors.add(str(index))
        if len(sections) == 1 and not connectors:
            if breaks is not None:
                raise ValueError(error)
            continue

        geometry = feature["geometry"]
        sources = args.get("sources")
        if not isinstance(breaks, dict) or not isinstance(sources, dict):
            raise ValueError(error)
        # A split at 180° contributes no edge between consecutive parts.
        if geometry["type"] == "LineString":
            edges = len(geometry["coordinates"]) - 1
        elif geometry["type"] == "MultiLineString":
            edges = sum(len(part) - 1 for part in geometry["coordinates"])
        else:
            raise ValueError(error)
        ends = breaks.get("after_edges")
        lengths = breaks.get("connector_m")
        if (
            not isinstance(ends, list)
            or len(ends) != len(sections) - 1
            or any(type(end) is not int for end in ends)
            or any(a >= b for a, b in pairwise([0, *ends, edges]))
            or not isinstance(lengths, dict)
            or lengths.keys() != connectors
            or any(
                type(m) not in (int, float) or not 0 <= m < float("inf")
                for m in lengths.values()
            )
        ):
            raise ValueError(error)
        checksums = {}
        for sid in sources.values():
            if not isinstance(sid, str) or sid not in pins:
                raise ValueError(error)
            checksums[sid] = pins[sid]
        if section_breaks_digest(
            args, checksums, geometry, ends, lengths
        ) != breaks.get("sha256"):
            raise ValueError(error)


def read_selection(
    database: Connection,
    *,
    raw_sources: Iterable[str] = (),
    parents: list[int] | None = None,
) -> BuildSelection:
    """Read the working build inputs from one consistent database snapshot.

    Args:
        database: Open PostgreSQL connection for a read-only transaction.
        raw_sources: Catalog IDs for the coastline and inland-water files selected
            in the build config.
        parents: Parent IDs to load with their ancestors, or None for all
            divisions.

    Returns:
        Selection dictionary with geographic rules, coordinates, construction
        records and source catalog entries.

    Raises:
        ValueError: A requested record is missing.
    """
    selected_at = datetime.now(timezone.utc).isoformat()
    with database.transaction():
        database.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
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
        # The query returns one row with one JSON text column. It includes rules
        # for the requested parents and their ancestors, or all rules if parents
        # is None. The object contains lists of levels, entities, map codes, rules
        # and their links, features (ID and construction ID), and source references.
        # Feature coordinates are fetched separately below.
        result_row = database.execute(
            cast(LiteralString, QUERY.read_text()), (parents, parents)
        ).fetchone()
        assert result_row is not None
        data: GeographicSelection[FeatureReference] = json.loads(result_row[0])
        feature_refs = {feature["id"]: feature for feature in data["features"]}
        features: list[GeographicFeature] = []
        with database.cursor(name="selected_features") as cursor:
            cursor.execute(
                "SELECT id,geometry::text,section_breaks FROM atlas.source_features "
                "WHERE id=ANY(%s) ORDER BY id",
                (sorted(feature_refs),),
            )
            for feature_id, geometry, breaks in cursor:
                feature: GeographicFeature = {
                    **feature_refs[feature_id],
                    "geometry": json.loads(geometry),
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


def prepare_build_selection(
    selection: BuildSelection,
    requested: Iterable[int] | None = None,
) -> dict[int, CompiledDivision]:
    """Validate geographic inputs and compile the selected divisions.

    Args:
        selection: Frozen geography, construction recipes and source checksums.
        requested: Parent IDs to divide, or None for all saved divisions.

    Returns:
        Compiled divisions keyed by parent ID, with ancestors before descendants.

    Raises:
        ValueError: Geometry, section measurements, rules or map codes are invalid.
    """
    compiled = prepare_geography(selection["geography"], requested)
    _validate_section_breaks(selection)
    return compiled


def read_saved_build_selection(selection_path: Path | str) -> BuildSelection:
    """Read a frozen map build selection from disk.

    Args:
        selection_path: Path to the selection JSON file.

    Returns:
        Saved geography, construction records, and raw source catalog entries.

    Raises:
        ValueError: The selection schema is incompatible.
    """
    saved_selection: BuildSelection = read_json(selection_path)
    if saved_selection.get("schema") != "worldatlas-input-selection-v4":
        raise ValueError(
            "this selection requires its release archive's captured implementation"
        )
    return saved_selection
