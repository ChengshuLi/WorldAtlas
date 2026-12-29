"""Write a combined division to an RC or copy an approved RC to main."""

import os
from collections.abc import Callable

from psycopg import Connection, Copy, sql
from psycopg.conninfo import conninfo_to_dict

from worldatlas.map_build.inputs.selection import (
    read_geographic_references,
    read_selected_records,
)
from worldatlas.map_build.inputs.selection_types import BuildSelection
from worldatlas.shared.database import connect_neon, neon_connection_url


def rc_connection_url() -> str:
    """Read the separate candidate connection used for integration and publication.

    Returns:
        The candidate's connection string.

    Raises:
        ValueError: The RC is missing or points to the main database.
    """
    url = os.environ.get("NEON_RC_URL", "").strip()
    if not url:
        raise ValueError("set NEON_RC_URL to the candidate branch")
    main = conninfo_to_dict(neon_connection_url(direct=True))
    rc = conninfo_to_dict(url)
    host = str(rc.get("host", "")).replace("-pooler.", ".")
    if not host or (
        host == main.get("host") and rc.get("dbname") == main.get("dbname")
    ):
        raise ValueError("the candidate and main must be separate databases")
    return url


def _restart_identity(db: Connection, table: str) -> None:
    """Allocate future IDs above the explicit IDs in the table.

    Args:
        db: Locked destination transaction.
        table: Entity or map binding table with an identity column.
    """
    name = sql.Identifier("atlas", table)
    row = db.execute(
        sql.SQL("SELECT coalesce(max(id),0)+1 FROM {}").format(name)
    ).fetchone()
    assert row is not None
    # RESTART rolls back with the transaction, unlike setval().
    db.execute(
        sql.SQL("ALTER SEQUENCE {} RESTART WITH {}").format(
            sql.Identifier("atlas", f"{table}_id_seq"), sql.Literal(row[0])
        )
    )


def replace_geography(db: Connection, load: Callable[[str, Copy], None]) -> None:
    """Apply a complete division inside the caller's transaction.

    Args:
        db: RC during integration or main during publication.
        load: Write the named table's rows into the supplied PostgreSQL COPY stream.
    """
    db.execute("""
        LOCK TABLE atlas.geographic_levels, atlas.geographic_entities,
            atlas.map_category_bindings, atlas.geographic_rules,
            atlas.geographic_rule_features, atlas.geographic_rule_targets,
            atlas.geographic_rule_sources, atlas.source_features,
            atlas.construction_records, atlas.construction_sources, atlas.source_assets
        IN SHARE ROW EXCLUSIVE MODE
    """)
    # Only these tables need a merge. Rules and map codes belong to the
    # complete division and can be copied directly after replacing the entities.
    with db.cursor() as cursor:
        for table in ("geographic_entities", "construction_records", "source_features"):
            name = sql.Identifier(table)
            cursor.execute(
                sql.SQL("CREATE TEMP TABLE {} (LIKE atlas.{}) ON COMMIT DROP").format(
                    name, name
                )
            )
            with cursor.copy(
                sql.SQL("COPY pg_temp.{} FROM STDIN").format(name)
            ) as dest:
                load(table, dest)

        # Deleting rules also removes their links. The entity trigger allocates
        # temporary map codes, so make its first allocation transactional too.
        db.execute("DELETE FROM atlas.geographic_rules")
        _restart_identity(db, "map_category_bindings")
        db.execute("""
            MERGE INTO atlas.geographic_entities e
            USING pg_temp.geographic_entities s ON e.id = s.id
            WHEN MATCHED AND (e.name,e.level_id,e.parent_id,e.physical_class)
                IS DISTINCT FROM (s.name,s.level_id,s.parent_id,s.physical_class)
            THEN UPDATE SET name=s.name, level_id=s.level_id,
                parent_id=s.parent_id, physical_class=s.physical_class,
                color_rgb=CASE WHEN s.physical_class <> 'water' THEN e.color_rgb END
            WHEN NOT MATCHED THEN INSERT (id,name,level_id,parent_id,physical_class,color_rgb)
                VALUES (s.id,s.name,s.level_id,s.parent_id,s.physical_class,s.color_rgb)
            WHEN NOT MATCHED BY SOURCE THEN DELETE;

            INSERT INTO atlas.construction_records AS c
            SELECT * FROM pg_temp.construction_records
            ON CONFLICT (id) DO UPDATE SET method=excluded.method,
                arguments=excluded.arguments, basis=excluded.basis
            WHERE c IS DISTINCT FROM excluded;

            INSERT INTO atlas.source_features AS f
            SELECT * FROM pg_temp.source_features
            ON CONFLICT (id) DO UPDATE SET geometry=excluded.geometry,
                construction_id=excluded.construction_id, section_breaks=excluded.section_breaks
            WHERE f IS DISTINCT FROM excluded;

            DELETE FROM atlas.map_category_bindings;
        """)
        for table in (
            "map_category_bindings",
            "geographic_rules",
            "geographic_rule_features",
            "geographic_rule_targets",
            "geographic_rule_sources",
        ):
            with cursor.copy(
                sql.SQL("COPY atlas.{} FROM STDIN").format(sql.Identifier(table))
            ) as dest:
                load(table, dest)
    _restart_identity(db, "geographic_entities")
    _restart_identity(db, "map_category_bindings")


def install_geography(
    db: Connection, selection: BuildSelection, physical_sources: set[str]
) -> None:
    """Copy one consistent RC snapshot and verify it against the approved build.

    Args:
        db: Main connection inside the transaction selecting the official release.
        selection: Frozen build inputs used only for comparison.
        physical_sources: Catalog IDs for the candidate's physical grid.
    """
    with connect_neon(url=rc_connection_url()) as rc:
        rc.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        active = read_geographic_references(rc)
        if not active["rules"]:
            raise ValueError("cannot publish an empty division")
        entities = [e["id"] for e in active["entities"]]
        features = active["features"]
        filters = {
            "geographic_entities": ("id", entities),
            "map_category_bindings": ("entity_id", entities),
            "source_features": ("id", [f["id"] for f in features]),
            "construction_records": (
                "id",
                sorted({f["construction_id"] for f in features}),
            ),
        }

        def transfer(table: str, destination: Copy) -> None:
            """Stream only records used by this division, including label features.

            Args:
                table: Name of the source table in the RC.
                destination: Open COPY stream on main.
            """
            query = sql.SQL("SELECT * FROM atlas.{}").format(sql.Identifier(table))
            if table in filters:
                column, ids = filters[table]
                query += sql.SQL(" WHERE {} = ANY({})").format(
                    sql.Identifier(column), sql.Literal(ids)
                )
            with rc.cursor().copy(
                sql.SQL("COPY ({}) TO STDOUT").format(query)
            ) as source:
                for block in source:
                    destination.write(block)

        replace_geography(db, transfer)
    actual = read_selected_records(db, physical_sources)
    # Both reads use the builder's deterministic ordering. Only the time varies.
    if actual != {**selection, "selected_at": actual["selected_at"]}:
        raise ValueError("published geography differs from the approved build")
