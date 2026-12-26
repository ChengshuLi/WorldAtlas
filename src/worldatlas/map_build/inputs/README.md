# Frozen build inputs

The builder saves `input-selection.json` before calculating the map. It records the geography and file identities used by that run. [Execution records](../execution/README.md#code-snapshots) capture the code and runtime separately.

## Use

A fresh build freezes the selected parents and their ancestors. Resuming reads the saved selection, so later database edits cannot change its contents. See [build options](../README.md#use) to choose parents or reuse a selection, and [restore inputs](../../map_releases/README.md#restore-inputs) for older formats.

## How it works

[`selection.py`](selection.py) reads the inputs in one read-only, repeatable-read transaction. [`geography.sql`](geography.sql) selects the hierarchy, rules and links. The builder streams feature geometry separately in the same transaction and closes it before downloads or calculation. The current selection format is v4 with geography v2.

| Neon records | What the builder reads |
| --- | --- |
| `geographic_entities`, `geographic_levels`, `map_category_bindings` | Parent and child relationships, physical eligibility and the map codes that encode ownership. |
| `geographic_rules`, `geographic_rule_features`, `geographic_rule_targets` | Each operation, the geometry it uses and its explicit child targets or face labels. |
| `source_features` | The actual coordinates used by the rules. |
| `construction_records`, `construction_sources`, `geographic_rule_sources`, `source_assets` | How each feature was built, supporting citations and exact raw-file identities. Physical-stage source IDs also resolve through this catalog. |

The query excludes `geographic_entities.color_rgb`. The [display stage](../display/README.md) generates colors or reuses compatible colors from a previous build. It saves the result in `map-modes.json`.

Before calculation, the builder validates geometry, rule links and map codes. Division checks reject conflicting claims.

## Code and tests

[`selection_types.py`](selection_types.py) defines the saved records. [`releases.py`](releases.py) looks up and caches the files for `worldatlas-compare`.

[`configuration.py`](configuration.py) defines what the build and physical requests accept. The loaders check the JSON fields and types before passing settings to the build. File checksums are verified when files are opened.

`test_selection.py` uses disposable PostgreSQL to check concurrent edits, saved replay and missing selections. Source-import integration tests also exercise the real geography queries against newly imported records.

Run the [map-building suite](../README.md#code-and-tests).
