"""Generate PostgreSQL's geographic rule checks from the compiler's tables."""

import argparse
from pathlib import Path

from psycopg.sql import quote

from worldatlas.map_build.division.contracts import (
    COUNT_ROLES,
    OPERATION_REQUIREMENTS,
    ROLE_TYPES,
    LinkCount,
)


def _count_range(count: LinkCount) -> str:
    """Render an inclusive PostgreSQL range for a feature or target count.

    Args:
        count: Minimum and optional maximum number of links.

    Returns:
        An SQL expression for an int8range, matching PostgreSQL's bigint COUNT.
        For example, one required link gives ``int8range(1, 1, '[]')``.
    """
    return f"int8range({count.minimum}, {quote(count.maximum)}, '[]')"


def database_checks() -> str:
    """Generate the SQL functions that expose the geographic rule requirements.

    The functions look up allowed geometry types by feature role, required
    settings and targets by operation, and counts for feature links.

    Returns:
        SQL text for ``database/schema/geographic_rule_contracts.sql``.
    """
    operation_rows = []
    feature_rows = []
    for operation, requirements in sorted(OPERATION_REQUIREMENTS.items()):
        name = quote(operation)
        operation_rows.append(
            f"({name}, {quote(requirements.required_physical_class)},"
            f" {quote(requirements.required_unit)}, {_count_range(requirements.target_count)},"
            f" {quote(requirements.target_label_points == 'required')},"
            f" {quote(requirements.coastal_band_presence == 'required')})"
        )
        feature_rows.extend(
            f"({name}, {quote(role)}, {_count_range(count)})"
            for role, count in sorted(requirements.feature_counts.items())
        )
    operation_values = ",\n    ".join(operation_rows)
    feature_values = ",\n    ".join(feature_rows)
    count_roles = "\n    ".join(
        f"WHEN {quote(role)} THEN {quote(group)}"
        for role, group in sorted(COUNT_ROLES.items())
    )
    role_choices = "\n    ".join(
        f"WHEN {quote(role)} THEN ARRAY[{', '.join(map(quote, sorted(geometry_types)))}]"
        for role, geometry_types in sorted(ROLE_TYPES.items())
    )
    return f"""-- Generated from ROLE_TYPES and OPERATION_REQUIREMENTS in map_build.division.contracts.
CREATE FUNCTION atlas.geographic_feature_role_geometry_types(role_name text)
RETURNS text[] LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
  SELECT CASE role_name
    {role_choices}
  END;
$$;

CREATE FUNCTION atlas.geographic_feature_count_role(role_name text)
RETURNS text LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
  SELECT CASE role_name
    {count_roles}
    ELSE role_name
  END;
$$;

CREATE FUNCTION atlas.geographic_operation_requirements(operation_name text)
RETURNS TABLE (
  required_physical_class text, required_unit text,
  target_count int8range, label_points_required boolean, coastal_band_required boolean
) LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
  SELECT r.required_physical_class, r.required_unit, r.target_count,
         r.label_points_required, r.coastal_band_required
  FROM (VALUES
    {operation_values}
  ) AS r(operation, required_physical_class, required_unit, target_count,
         label_points_required, coastal_band_required)
  WHERE r.operation = operation_name;
$$;

CREATE FUNCTION atlas.geographic_operation_feature_limits(operation_name text)
RETURNS TABLE (role text, allowed_count int8range)
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
  SELECT f.role, f.allowed_count
  FROM (VALUES
    {feature_values}
  ) AS f(operation, role, allowed_count)
  WHERE f.operation = operation_name;
$$;
"""


def main() -> None:
    """Write the generated SQL, or check it against the saved file with --check."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    generated = database_checks()
    if args.check:
        if args.output.read_text() != generated:
            parser.exit(
                1, f"Geographic rule checks are stale; regenerate {args.output}\n"
            )
    else:
        args.output.write_text(generated)


if __name__ == "__main__":
    main()
