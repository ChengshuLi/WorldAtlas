# Database

Neon stores editable geography and construction settings, raw-file identities, and release pointers. Each build freezes its selected records and coordinates before computation. The website reads published files in R2.

## Use

Initialize an empty PostgreSQL database with `psql -X "$NEW_DATABASE_URL" -f database/schema.sql` from the repository root. The script creates the `atlas` schema and installs the available `pg_jsonschema` extension. For an existing database, follow the [upgrade instructions](#editing-and-replay).

### Naming geography records

Choose permanent text IDs when you first save a record, including during an experiment. Use lowercase words separated by hyphens. Name the geography and the record’s purpose. Include enough context to distinguish it across worker branches, since each table has a single ID space at integration.

| Table | What the ID identifies | South Atlantic example |
| --- | --- | --- |
| `construction_records` | The recipe that produces one or more features | `south-atlantic-walvis-construction` |
| `source_features` | One geometry produced by the recipe | `south-atlantic-walvis` |
| `geographic_rules` | The division or assignment within a parent | `south-atlantic-seafloor-regions` |
| `geographic_rule_targets` | The child within a rule, plus the place if several labels select that child | `south-atlantic-angola-seafloor-target` |

- **Keep work history out of IDs.** Use pass numbers in run directories and handoffs. Omit worker names, branch names, release tags such as `v91` and `rc3`, and temporary labels such as `trial`, `pilot`, `round3` and `recheck`. Keep meaningful numbers such as `18s` for 18°S.
- **Reuse records for the same purpose.** Check [which recipe produces each feature](../src/worldatlas/source_imports/README.md#run-one-construction). Keep the recipe and feature IDs when refining the same boundary. If one rule follows a river’s main channel and another follows its north bank, give the two lines distinct feature IDs. A recipe can produce several features, but each feature belongs to one recipe.

Use the separate conventions for [dataset and raw source IDs](../src/worldatlas/source_assets/README.md#datasets-and-sources) and [geographic display names](../docs/geography.md#name-the-divisions).

### Editing and replay

Use [source registration](../src/worldatlas/source_assets/README.md#register-a-raw-source) to add or reuse files.

Raw identity, storage location, size, checksum and capture time are immutable; correctable descriptive metadata remains editable. Changed source bytes require a new source ID. Construction settings, geometry and geographic rules are editable. Released input archives retain their exact earlier values and code.

Each construction must cite at least one raw source. The [import contracts](../src/worldatlas/source_imports/README.md#argument-validation) define how Neon validates the arguments and maintains source links. Regenerate the SQL when the registered methods, recipe argument schemas, source ID paths or shared nonblank check change. Changes to the calculation alone do not require regeneration.

```bash
python -m worldatlas.source_imports.shared.contracts database/schema/construction_contracts.sql
```

The map compiler's [rule requirements](../src/worldatlas/map_build/division/contracts.py) also define the database checks for feature roles and their geometry types, link and target counts, label points, physical class, and unit. Regenerate the geographic rule checks after editing those tables:

```bash
python -m worldatlas.map_build.division.database_contracts database/schema/geographic_rule_contracts.sql
```

After a schema or validator change merges, Main applies and verifies the upgrade on Neon `main` and every [active worker branch](#geography-worker-access). Geography workers cannot update the schema with their restricted logins.

Back up each database and rehearse the upgrade locally before applying it in one transaction per branch. Keep one-off transition scripts with the maintenance backup. Keep the authoritative schema in the files above.

### Geography worker access

Main sets up two restricted logins and assigns each a unique password over a verified TLS connection. Keep the database owner's credentials with Main.

| Connection | Setup by Main | Worker access |
| --- | --- | --- |
| `NEON_CATALOG_URL` | Run [`catalog.sql`](schema/catalog.sql) once on Neon `main` for `worldatlas_catalog`. | Read the dataset registry and file catalog. Register new files. |
| `NEON_DATABASE_URL` | Run [`worker.sql`](schema/worker.sql) on each new isolated branch for `worldatlas_worker`. | Read the branch registry, copy file records and edit geography. |

A new branch inherits a snapshot of the dataset registry (`source_datasets`) and file catalog (`source_assets`). Main keeps the active worker list in `~/.config/worldatlas/worker-endpoints.json`. The worker launcher and dataset command share this list. Add a scope and its direct Neon endpoint ID when activating a worker, remove it when retiring the worker and use `{}` when none are active.

```json
{"north": "ep-example-north", "south": "ep-example-south"}
```

On the configured workstation, Main stores the restricted catalog URL in `~/.config/worldatlas/catalog-connection` and the working URL for each scope in `~/.config/worldatlas/workers/<scope>`. The launcher also uses the [project R2 profile](../README.md#connections-and-storage).

From the repository root, use the project Python environment to list the configured scopes.

```bash
python ../WorldAtlas-work/analysis/tools/run-worker.py --help
```

For a worker command, replace `--help` with the scope key from the list (for example, `asia`) followed by the command and its arguments. The launcher checks the endpoint and login, supplies both connections and grants temporary R2 access under `sources/`. It runs the command from the WorldAtlas checkout, so relative paths start there.

Main uses the [dataset command](../src/worldatlas/source_assets/README.md#add-a-dataset) with the direct owner connection on `main`. It connects to each worker endpoint with the same login and host suffix. Workers use [source registration](../src/worldatlas/source_assets/README.md#register-a-raw-source) for individual files. Use the shared catalog on `main` as the reference for [handoff checks](../docs/geography.md#report-and-hand-off-the-division).

## How it works

### Schema

[`schema.sql`](schema.sql) loads these definitions into the connected database in dependency order.

| File | Tables and responsibilities |
| --- | --- |
| [`construction_contracts.sql`](schema/construction_contracts.sql) | Generated nonblank check, construction argument validation, and source-reference extraction. |
| [`sources.sql`](schema/sources.sql) | `source_datasets`: approved provider and dataset prefixes. `source_assets`: one immutable raw-file capture per SHA-256. `construction_records`: typed editable import settings; `construction_sources`: generated raw-source links. |
| [`geographic_entities.sql`](schema/geographic_entities.sql) | Hierarchy levels, geographic entities and entity/physical-class map codes. |
| [`source_features.sql`](schema/source_features.sql) | Imported geometry and its producing construction. |
| [`geographic_rule_contracts.sql`](schema/geographic_rule_contracts.sql) | Generated geometry types by feature role, and settings and link limits by operation. |
| [`geographic_rules.sql`](schema/geographic_rules.sql) | Parent-division rules and their feature, child-target and supporting-source links. |
| [`releases.sql`](schema/releases.sql) | Immutable R2 bundle identity and publication-state flags. |

A feature stores geometry; its construction describes how raw sources produce it. A rule explains how geometry assigns parent cells to children. Category bindings encode the resulting owner and physical class; display colors do not determine ownership.

Required text uses the [shared nonblank check](../src/worldatlas/shared/README.md#how-it-works).

### Source features

`source_features` has three required columns: `id`, `geometry`, `construction_id`. Geometry is GeoJSON using WGS84 longitude first, latitude second, in degrees. Database checks validate types, nesting, coordinate ranges and polygon closure. Importers also check geometric validity. Provider feature selectors remain in construction settings rather than being copied into output rows.

`section_breaks` is an optional JSONB column. For every `assembled_boundary`, the importer saves it in the same transaction as the geometry. Other features leave it `NULL`.

| Field | Meaning |
| --- | --- |
| `after_edges` | Zero-based indices of the join vertices in the saved `LineString`. For example, `[3, 8]` places the first join after three edges and the second five edges later. A single section has `[]`. Crossing the date line adds no join. |
| `sha256` | Fingerprint of the calculation arguments, input file checksums, geometry and join indices, even for a single section. |

The fingerprint excludes `evidence_sources`, so citation-only edits appear in the next selection without reimporting the boundary. It treats coordinate `-0.0` as `0.0` to match PostgreSQL JSONB and preserves every other coordinate exactly.

Map builds preserve these measurements in the frozen selection. Missing or stale measurements do not block map calculation. Before displaying sections, the review viewer checks them against the saved recipe, source checksums and geometry. If measurements are missing, invalid or stale, [reimport the affected construction](../src/worldatlas/source_imports/README.md#run-one-construction) and build a fresh selection.

### Entities and rules

`geographic_levels` describes the hierarchy. `geographic_entities` links each entity to its level and parent and records its physical class. Deferred constraints validate the final state of a transaction, including edits involving a parent and its children. Independent families do not require a database-wide entity lock.

World is the root entity with ID `0` and has no map code. `map_category_bindings` assigns positive codes to every other entity, one per supported physical class. A mixed child has two codes. Edit the entity to change its supported classes. The database preserves codes for retained classes and removes an entity's codes on deletion. Release bundles keep the mappings used by their grids. See [how builds save land colors](../src/worldatlas/map_build/display/README.md#reuse-colors-from-an-earlier-build) for the separate `geographic_entities.color_rgb` field.

`geographic_rules` stores the operation, settings and rationale. `geographic_rule_features` links features to their [roles in a division](../src/worldatlas/map_build/division/README.md#how-it-works). `geographic_rule_targets` identifies direct children and, for `divide_area`, their label points. Foreign keys and deferred checks enforce valid targets, geometry types and permitted or required roles. `geographic_rule_sources` records the cited section and interpretation for each supporting raw source.

Add a rule citation when it helps a reviewer understand a current decision beyond what the feature's construction already documents. Keep the decision in `rationale` and use each citation's `interpretation` to state what that source establishes. Review the citations alongside the rule when changing its scope.

`map_releases` allows one permanent official bundle per version and at most one current bundle overall. See [release storage and publication state](../src/worldatlas/map_releases/README.md#release-files-and-input-archive) for the relationship between Neon and R2.

## Code and tests

### Tests

Put the PostgreSQL 17 or 18 installation you intend to test first on `PATH`. Check that `pg_config --bindir` points to the directory containing the `initdb`, `pg_ctl` and `psql` commands you will run. Install `pg_jsonschema` once for that installation. On macOS, the install command builds the native extension using the Xcode command-line tools and Rust's `cargo`. On Debian and Ubuntu, it extracts the matching upstream package using `dpkg-deb`. You can also pass the path to a different installation's `pg_config`. If that installation already has a different `pg_jsonschema` version, use the project PostgreSQL environment.

```bash
bash database/tests/install_pg_jsonschema.sh
python .github/scripts/run_tests.py --suite database
```

The runner starts a disposable native PostgreSQL server and gives each database-using suite its own database. SQL checks cover raw immutability, generated construction contracts, geometry, hierarchy, geographic rule relationships and release-state constraints. Python integration tests cover atomic imports, consistent snapshots, concurrent edits, run reuse and release file verification. Tests never use the working Neon database.
