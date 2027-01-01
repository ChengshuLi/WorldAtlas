# Frozen build inputs

Before calculating the map, the builder saves the geography and source file identities used by that run. [Execution records](../execution/README.md#code-snapshots) capture the code and runtime separately.

## Use

When reading from Neon, the builder freezes the requested parent divisions and their ancestors, or all divisions if none are specified. With `--selection`, it saves the entire supplied selection even if `--divide` limits which divisions run. Resume reads the run’s saved selection. See [build options](../README.md#use) to choose parents or reuse a selection, and [restore inputs](../../map_releases/README.md#restore-inputs) for older formats.

## How it works

[`selection.py`](selection.py) reads the inputs in one read-only, repeatable-read transaction. [`geography.sql`](geography.sql) selects the hierarchy, rules and links. The builder streams feature geometry separately in the same transaction and closes it before downloads or calculation. The current selection format is v4 with geography v2.

For replay, always pass `--selection` the path to `input-selection.json`. Worldwide builds store the entire selection in that file. For a local build, keep these files together in the run folder.

- `input-selection.json` holds the rules, source records, ordered feature IDs and checksums of the geometry files.
- `features-<sha256>.json.gz` files hold the corresponding feature records, including point coordinates, boundary lines and polygon outlines. [The reader](selection.py) verifies the checksums and restores the full selection automatically.

A new local build can share any unchanged group of features with a sibling run, including its own division’s geometry. The builder checks the file’s contents before creating a hard link. If no match is available or linking fails, it writes the file locally. Treat these files as immutable. Deleting a run leaves the other frozen selections readable. Disk space is reclaimed when the last link is removed.

| Neon records | What the builder reads |
| --- | --- |
| `geographic_entities`, `geographic_levels`, `map_category_bindings` | Parent and child relationships, physical eligibility and the map codes that encode ownership. |
| `geographic_rules`, `geographic_rule_features`, `geographic_rule_targets` | Each operation, the geometry it uses and its explicit child targets or face labels. |
| `source_features` | The coordinates used by the rules and, for assembled boundaries, the [section breaks](../../../../database/README.md#source-features) used by the review viewer. |
| `construction_records`, `construction_sources`, `geographic_rule_sources`, `source_assets` | How each feature was built, supporting citations and exact raw-file identities. Physical-stage source IDs also resolve through this catalog. |

The query excludes `geographic_entities.color_rgb`. See [how builds generate, reuse and save colors](../display/README.md#reuse-colors-from-an-earlier-build).

Before calculation, the builder validates geometry, rule links and map codes. Division checks reject conflicting claims.

## Code and tests

[`selection_types.py`](selection_types.py) defines the saved records. [`releases.py`](releases.py) looks up and caches the files for `worldatlas-compare`.

[`configuration.py`](configuration.py) defines what the build and physical requests accept. The loaders check the JSON fields and types before passing settings to the build. See [SourceCache](../../source_assets/README.md#how-it-works) for source file verification.

`test_selection.py` uses disposable PostgreSQL to check concurrent edits, saved replay and missing selections. Source-import integration tests also exercise the real geography queries against newly imported records.

Run the [map-building suite](../README.md#run-the-tests).
