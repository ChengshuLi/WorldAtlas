"""Apply an approved map to the editable geography in the release transaction."""

from collections import Counter

from psycopg import Connection, sql
from psycopg.types.json import Jsonb

from worldatlas.map_build.inputs.selection import read_selected_records
from worldatlas.map_build.inputs.selection_types import (
    BuildSelection,
    GeographicSelection,
)
from worldatlas.shared.files import compact_json_bytes


def _restart_identity(db: Connection, table: str) -> None:
    """Allocate future IDs above the explicit IDs in the table.

    Args:
        db: Locked publication transaction.
        table: Entity or map binding table with an identity column.
    """
    next_id = db.execute(
        sql.SQL("SELECT coalesce(max(id),0)+1 FROM atlas.{}").format(
            sql.Identifier(table)
        )
    ).fetchone()
    assert next_id is not None
    # RESTART rolls back with the publication, unlike setval().
    db.execute(
        sql.SQL("ALTER SEQUENCE atlas.{} RESTART WITH {}").format(
            sql.Identifier(f"{table}_id_seq"), sql.Literal(next_id[0])
        )
    )


def _replace_hierarchy(db: Connection, geography: GeographicSelection) -> None:
    """Install the archived entity IDs and map codes.

    Args:
        db: Locked publication transaction.
        geography: Complete hierarchy and code assignments from the approved build.
    """
    # The entity trigger allocates codes. Restart before its first nextval so
    # even those allocations are transactional if a later check fails.
    _restart_identity(db, "map_category_bindings")
    db.execute(
        """
        MERGE INTO atlas.geographic_entities e
        USING jsonb_populate_recordset(NULL::atlas.geographic_entities, %s) s
        ON e.id = s.id
        WHEN MATCHED AND (e.name,e.level_id,e.parent_id,e.physical_class)
            IS DISTINCT FROM (s.name,s.level_id,s.parent_id,s.physical_class)
        THEN UPDATE SET name=s.name, level_id=s.level_id,
            parent_id=s.parent_id, physical_class=s.physical_class,
            color_rgb=CASE WHEN s.physical_class <> 'water' THEN e.color_rgb END
        WHEN NOT MATCHED THEN INSERT (id,name,level_id,parent_id,physical_class)
            VALUES (s.id,s.name,s.level_id,s.parent_id,s.physical_class)
        WHEN NOT MATCHED BY SOURCE THEN DELETE
        """,
        (Jsonb(geography["entities"]),),
    )
    # Replace generated codes with the exact IDs used by the published grid.
    db.execute("DELETE FROM atlas.map_category_bindings")
    db.execute(
        """
        INSERT INTO atlas.map_category_bindings (id, entity_id, physical_class)
        SELECT code, entity_id, physical_class FROM jsonb_to_recordset(%s)
            AS b(code bigint, entity_id bigint, physical_class text)
        """,
        (Jsonb(geography["category_bindings"]),),
    )
    _restart_identity(db, "geographic_entities")
    _restart_identity(db, "map_category_bindings")


def _store_sources(db: Connection, selection: BuildSelection) -> None:
    """Update only the constructions and features used by this release.

    Args:
        db: Locked publication transaction.
        selection: Frozen records, including the exact imported geometries.
    """
    # The database derives construction_sources from each recipe's arguments.
    db.execute(
        """
        INSERT INTO atlas.construction_records AS c
        SELECT * FROM jsonb_populate_recordset(NULL::atlas.construction_records, %s)
        ON CONFLICT (id) DO UPDATE SET method=excluded.method,
            arguments=excluded.arguments, basis=excluded.basis
        WHERE c IS DISTINCT FROM excluded
        """,
        (Jsonb(selection["construction_records"]),),
    )
    # Send one geometry per parameter. A whole map can exceed the size of
    # a single PostgreSQL JSONB value.
    with db.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO atlas.source_features AS f
            SELECT * FROM jsonb_populate_record(NULL::atlas.source_features, %s)
            ON CONFLICT (id) DO UPDATE SET geometry=excluded.geometry,
                construction_id=excluded.construction_id,
                section_breaks=excluded.section_breaks
            WHERE f IS DISTINCT FROM excluded
            """,
            ((Jsonb(row),) for row in selection["geography"]["features"]),
        )


def _verify_selection(expected: BuildSelection, actual: BuildSelection) -> None:
    """Compare tables independently of row order and the snapshot timestamp.

    Args:
        expected: Approved archive selection.
        actual: Full builder selection after the edits.
    """
    for before, after in (
        (expected, actual),
        (expected["geography"], actual["geography"]),
    ):
        for group, current in after.items():
            if group in {"selected_at", "geography"}:
                continue
            saved = before.get(group)
            if current == saved:
                continue
            # Ignore table order, but preserve vertex and section order inside rows.
            if isinstance(saved, list) and isinstance(current, list):
                if Counter(map(compact_json_bytes, saved)) == Counter(
                    map(compact_json_bytes, current)
                ):
                    continue
            raise ValueError(f"published geography differs from the archive in {group}")


def install_geography(
    db: Connection, selection: BuildSelection, physical_sources: set[str]
) -> None:
    """Replace the working division and verify it before marking it official.

    Args:
        db: Connection inside the transaction that selects the official release.
        selection: Approved candidate's complete frozen selection.
        physical_sources: Catalog IDs for the candidate's physical grid.
    """
    geography = selection["geography"]
    if not geography["rules"]:
        raise ValueError("cannot publish an empty division")
    db.execute(
        """
        LOCK TABLE atlas.geographic_levels, atlas.geographic_entities,
            atlas.map_category_bindings, atlas.geographic_rules,
            atlas.geographic_rule_features, atlas.geographic_rule_targets,
            atlas.geographic_rule_sources, atlas.source_features,
            atlas.construction_records, atlas.construction_sources, atlas.source_assets
        IN SHARE ROW EXCLUSIVE MODE
        """
    )
    # The rule links cascade. Keep the shared source catalog and unused imports.
    db.execute("DELETE FROM atlas.geographic_rules")
    _replace_hierarchy(db, geography)
    _store_sources(db, selection)
    for table, rows in (
        ("geographic_rules", geography["rules"]),
        ("geographic_rule_features", geography["rule_features"]),
        ("geographic_rule_targets", geography["rule_targets"]),
        ("geographic_rule_sources", geography["rule_sources"]),
    ):
        db.execute(
            sql.SQL(
                "INSERT INTO {table} SELECT * FROM jsonb_populate_recordset(NULL::{table}, %s)"
            ).format(table=sql.Identifier("atlas", table)),
            (Jsonb(rows),),
        )
    _verify_selection(selection, read_selected_records(db, physical_sources))
