# Cataloged source files

## Datasets and sources

A **dataset** is one published product, often split into files by area, level of detail or tile. A provider can publish several datasets. For example, HydroSHEDS publishes HydroBASINS for drainage basins and HydroRIVERS for river channels. Each has its own row in `atlas.source_datasets`.

A **source** is one exact raw file from a dataset. Each row in `atlas.source_assets` has its own source ID, SHA-256, byte count and R2 key. A ZIP archive counts as one source, even if it contains several files.

Both of these sources belong to the **HydroBASINS standard v1c** dataset (`hydrosheds/hydrobasins-v1c`).

| Source file | Source ID |
| --- | --- |
| `hybas_af_lev04_v1c.zip` | `hydrosheds-hydrobasins-africa-level4-standard` |
| `hybas_af_lev05_v1c.zip` | `hydrosheds-hydrobasins-africa-level5-standard` |

Use the dataset ID to register a file. Use the source ID to cite that file in a recipe.

## Use

Use `catalog_sources(database, source_ids)` to look up raw files by ID. Create a `SourceCache(input_directory)` and pass each returned file pin to `acquire()`. Call `close()` after acquiring the files to close the cache's R2 client. A map build gets its pins from the saved input selection.

### Register a raw source

Use [two connections](../../../database/README.md#geography-worker-access). Search and register files on Neon `main` through `NEON_CATALOG_URL`. The command copies the selected record to the working branch at `NEON_DATABASE_URL` so recipes can cite it there.

Read the shared dataset IDs and names once per division task. Search by ID, name or publisher URL as needed after that. If no dataset fits, [ask Main to register one](#add-a-dataset).

```sql
SELECT id, name FROM atlas.source_datasets ORDER BY id;
```

#### Find and reuse a file

Before downloading from the publisher, look up files under the dataset ID on `main`. For example, this query lists the HydroBASINS files.

```sql
SELECT id, title, filename, source_uri
FROM atlas.source_assets
WHERE dataset_id = 'hydrosheds/hydrobasins-v1c'
ORDER BY id;
```

Check the edition, coverage and level of detail. If the Africa level 4 file fits, copy its record to your branch.

```bash
worldatlas-register-source --reuse hydrosheds-hydrobasins-africa-level4-standard
```

This transfers only metadata. If you need to inspect the contents, use `SourceCache` to verify the local file or fetch it from R2.

#### Register a new file

If no file fits, download the original from the publisher and inspect it locally. Keep the original filename or use a descriptive name for an unnamed API response. Keep worker names, pass numbers and temporary labels out of IDs and filenames.

Before a saved import, including an experimental pass, provide the file and all eight arguments. Quote multiword values and URLs so the shell passes them intact.

```bash
worldatlas-register-source "$FILE" \
  --dataset-id "$DATASET_ID" \
  --id "$SOURCE_ID" \
  --title "$TITLE" \
  --provider "$PROVIDER" \
  --source-uri "$SOURCE_URI" \
  --license-name "$LICENSE_NAME" \
  --license-uri "$LICENSE_URI" \
  --attribution "$ATTRIBUTION"
```

Cite the ID printed by the command. If the bytes match an existing file, the command returns that file’s ID and skips the upload.

Neon validates the dataset and generates the key in the `worldatlas` bucket.

```text
sources/<provider>/<dataset>/<full-sha256>/<original-filename>
```

The command uploads only if absent and verifies the stored size and SHA-256 before committing to the shared catalog. Registration alone leaves the published map unchanged.

If the branch copy fails, fix the branch issue and rerun the original command. For an unchanged file, the checksum identifies the existing catalog entry and the command skips the upload.

Always open the cataloged `r2_key`. For a [historical replay](../map_releases/README.md#restore-inputs), resolve a retired key by matching both SHA-256 and byte count. Leave the release archive unchanged.

### Add a dataset

Send Main the publisher URL, the job and why the closest existing dataset falls short. A new file from an existing dataset needs only [source registration](#register-a-raw-source).

1. **Check for an existing product.** Main independently searches by publisher and product on Neon `main`. Before adding any IDs, review all IDs and names once per batch and compare likely matches against the publisher URLs.
2. **Register and synchronize.** Main uses the provider’s existing prefix and a short lowercase product ID. Run the following with the [direct owner connection and active worker list](../../../database/README.md#geography-worker-access).

```bash
worldatlas-register-dataset DATASET_ID "Dataset name" PUBLISHER_URL
```

The command saves the approved entry on `main`, fills missing dataset entries on every active worker branch and verifies that each registry matches. It leaves file records and geography untouched. If a branch is unavailable, rerun the same command after restoring access. Conflicting entries require review and are never overwritten.

## How it works

Whole files are kept at `inputs/<sha256>/<filename>`. ZIP members are kept at `inputs/zip-members/<archive-sha256>/<member-path>`. Members from the same archive retain their relative paths so GDAL can find Shapefile companions. A cache instance checks the size and SHA-256 the first time it uses each file. Downloads and extractions become visible at their final paths after verification. Failed transfers leave no completed cache file.

Pass the same `--cache-dir` to source imports and map builds to share downloaded inputs. The project examples use `WorldAtlas-work/inputs`. A physical build can also reuse the inland-water files cached there.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`datasets.py`](datasets.py) | Register an approved dataset and synchronize the registry to active branches. |
| [`register.py`](register.py) | Register or reuse a file and copy its record to the working branch. |
| [`catalog.py`](catalog.py) | Read raw file pins from Neon in one query. |
| [`cache.py`](cache.py) | Cache verified R2 objects and ZIP members. |

The Neon and R2 clients live in the shared package. [Shared project helpers](../shared/README.md)

Run from the repository root with `python .github/scripts/run_tests.py --suite source_assets`. The tests cover dataset synchronization and retries, file registration, cache reuse, failed transfers and verification.
