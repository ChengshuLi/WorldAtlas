# Source imports

An import runs a saved construction and writes its features to Neon. A map build reads those saved geometries. It does not rerun the import when a recipe changes.

## Use

### Run one construction

Use the [project environment](../../../README.md#pipeline-code) and the intended [working connection](../../../README.md#connections-and-storage). [Register or reuse the source files](../source_assets/README.md#register-a-raw-source) so your branch has the required records. Choose [recipe and feature IDs](../../../database/README.md#naming-geography-records) before saving the construction’s method, rationale (`basis`) and arguments in `atlas.construction_records`.

To list the feature IDs each recipe produces, substitute a [method name](#code-and-tests) for `METHOD`.

```sql
SELECT id, basis,
       CASE WHEN arguments ? 'selections'
            THEN jsonb_path_query_array(arguments, '$.selections[*].feature_id')
            ELSE jsonb_build_array(arguments->'feature_id')
       END AS feature_ids
FROM atlas.construction_records
WHERE method = 'METHOD'
ORDER BY id;
```

Run the construction by ID. Check the [method table](#code-and-tests) to see whether to supply the [shared input cache](../source_assets/README.md#how-it-works). Uncached files require R2 access.

```bash
worldatlas-import --recipe CONSTRUCTION_ID \
  --cache-dir /absolute/path/to/WorldAtlas-work/inputs
```

For new boundaries, follow the [source and endpoint rules](../../../docs/geography.md#build-with-production-methods).

To inspect a feature’s recipe, replace `FEATURE_ID` with its saved ID.

```sql
SELECT c.id, c.method, c.basis, c.arguments
FROM atlas.source_features AS f
JOIN atlas.construction_records AS c ON c.id = f.construction_id
WHERE f.id = 'FEATURE_ID';
```

### Changing an existing construction

Before editing a recipe, check which parents use **any** of its outputs on the branch. A single construction can supply a basin to several divisions or a point used both as a label and as a distance reference.

```sql
WITH uses AS (
    SELECT rule_id, feature_id FROM atlas.geographic_rule_features
    UNION
    SELECT rule_id, label_point_id FROM atlas.geographic_rule_targets
    WHERE label_point_id IS NOT NULL
)
SELECT r.parent_id, r.id AS rule_id, f.id AS feature_id
FROM atlas.source_features AS f
JOIN uses AS u ON u.feature_id = f.id
JOIN atlas.geographic_rules AS r ON r.id = u.rule_id
WHERE f.construction_id = 'CONSTRUCTION_ID'
ORDER BY r.parent_id, r.id, f.id;
```

For a local alternative, give the new construction and its outputs [distinct IDs](../../../database/README.md#naming-geography-records) and change only the intended links. Coordinate shared corrections with Main across affected branches.

After editing a recipe, rerun the same construction ID and check the feature IDs in the JSON result. Compare the saved geometry and section measurements with the previous outputs before rebuilding dependent divisions.

The [importer](shared/storage.py) checks the output IDs and geometries before saving the batch in a single transaction. It rejects a batch if the method or arguments changed during the run or if a feature ID belongs to another construction. A failed run leaves previous geometry intact. An output omitted from a revised recipe stays in Neon until explicitly removed.

## How it works

The [import registry](run_import.py) maps each method to a typed constructor. Imports and builds share [verified downloads](../source_assets/README.md) and [GeoJSON validation](../geodesy/README.md#validate-geojson).

Each feature links to its producing recipe by `construction_id`. For assembled boundaries, the importer also saves [section measurements](../../../database/README.md#source-features) so the review viewer can display individual sections without reconstructing the boundary. A build [freezes the selected features, recipes and raw catalog records](../map_build/inputs/README.md) together.

### Argument validation

When a recipe is saved, Neon follows every typed `SourceId` in its arguments, including nested objects and lists. It synchronizes `atlas.construction_sources` and checks each ID against the catalog by foreign key. This covers both calculation inputs and sources cited only as evidence. Argument lists preserve order. Each source links to the construction once. Descriptive JSON has no effect on these links.

On replay, constructors receive source IDs as strings. [Shared acquisition](shared/sources.py) looks up only the files needed for the calculation, closes the database connection and fetches those files through the shared cache. Evidence-only citations require no download.

Each constructor's typed keyword-only parameters define the keys in `arguments`. A parameter without a default is required. A default makes it optional. Text fields marked `NonEmptyText` use the [shared nonblank check](../shared/README.md#how-it-works). Nested `TypedDict` definitions describe feature selections. The command supplies `runtime` separately with connections, work paths and the construction ID.

[`shared/contracts.py`](shared/contracts.py) uses Pydantic to turn the signatures into JSON Schema and generates the SQL that calls `pg_jsonschema`. Neon rejects unknown methods and fields, missing required fields, and incorrect types when a recipe is saved. Constructors check source identities, coordinates, joins, and the relationships between geographic choices when the recipe runs.

After changing a signature or nested type, [regenerate the SQL and upgrade the working validator](../../../database/README.md#editing-and-replay). Recheck existing rows against the updated validator. CI compares the generated SQL with the Python declarations.

## Code and tests

| Method | Package | Purpose | Requires `--cache-dir` |
| --- | --- | --- | --- |
| `selected_vector_features` | [`vector/`](vector/README.md) | Select vector features, including OpenStreetMap nodes and [IHO S-130 sea areas](vector/README.md#iho-s-130-sea-areas). | Yes |
| `assembled_boundary` | [`boundaries/`](boundaries/README.md) | Assemble boundaries from OpenStreetMap ways and river relations, other mapped lines, contours, drainage divides and flow paths. | Yes |
| `interpreted_geometry` | [`interpreted/`](interpreted/README.md) | Save reviewed points, figure traces and polygons without changing their vertices. | No |

Tests live beside their code. `test_run_import.py` checks dispatch. The tests in `shared/` cover generated SQL and database constraints, mixed file acquisition, and atomic feature saves. `worldatlas.source_assets.test_source_assets` checks the raw-file cache. Package READMEs describe their construction tests.

After the [database test setup](../../../database/README.md#tests), run the source-import suite from the repository root.

```bash
python .github/scripts/run_tests.py --suite source_imports
```
