-- Run once on main. This login registers raw files for all geography workers.
BEGIN;
CREATE ROLE worldatlas_catalog LOGIN;
GRANT USAGE ON SCHEMA atlas TO worldatlas_catalog;
GRANT SELECT ON atlas.source_datasets, atlas.source_assets TO worldatlas_catalog;
GRANT INSERT (id, dataset_id, filename, sha256, size_bytes, title, provider,
              source_uri, license_name, license_uri, attribution)
ON atlas.source_assets TO worldatlas_catalog;
COMMIT;
