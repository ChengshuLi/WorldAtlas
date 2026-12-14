-- Run once on a new isolated geography branch. Main sets the login password separately.
BEGIN;
CREATE ROLE worldatlas_worker LOGIN;
GRANT USAGE ON SCHEMA atlas TO worldatlas_worker;
GRANT SELECT ON atlas.source_datasets TO worldatlas_worker;
GRANT SELECT, INSERT ON atlas.source_assets TO worldatlas_worker;

-- Construction and geography triggers maintain source links and map bindings.
GRANT SELECT, INSERT, UPDATE, DELETE ON
    atlas.construction_records, atlas.construction_sources, atlas.source_features,
    atlas.geographic_levels, atlas.geographic_entities, atlas.map_category_bindings,
    atlas.geographic_rules, atlas.geographic_rule_features,
    atlas.geographic_rule_targets, atlas.geographic_rule_sources
TO worldatlas_worker;
COMMIT;
