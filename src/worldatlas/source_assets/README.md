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

Main maintains the dataset registry. Workers register files in the shared catalog and copy the records they need to their assigned branch.

### Register a raw source

Use [two connections](../../../database/README.md#geography-worker-access). Search and register files on Neon `main` through `NEON_CATALOG_URL`. The command copies the selected record to the working branch at `NEON_DATABASE_URL` so recipes can cite it there.

Read the shared dataset IDs and names once per division task. Search by `id`, `name` or `publisher_url` as needed after that. If no dataset fits, [ask Main to register one](#add-a-dataset).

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

This copies only the catalog record. If the branch already has a different record for that ID or checksum, the command stops without overwriting it. To inspect the file, use [SourceCache](#how-it-works) to verify the local copy or fetch it from R2.

#### Register a new file

If no file fits, download the original from the publisher and inspect it locally. Keep the original filename or use a descriptive name for an unnamed API response. Keep worker names, pass numbers and temporary labels out of IDs and filenames.

Before a saved import, including an experimental pass, set `FILE` to the local path and supply all eight options. Use the registered dataset ID, a stable file ID and a title that identifies the edition and coverage. Use the publisher’s original download URL for `SOURCE_URI` and the license URL for `LICENSE_URI`.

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

Cite the ID printed by the command. If the bytes match an existing file, the command returns that file’s ID and skips the upload. If the proposed ID is taken and the checksum is new, choose a new ID.

Neon validates the dataset and generates the key in the `worldatlas` bucket.

```text
sources/<dataset_id>/<sha256>/<filename>
```

The command uploads only if absent and verifies the stored size and SHA-256 before committing to the shared catalog. Registration alone leaves the published map unchanged.

If the branch copy fails, fix the branch issue and rerun the original command. For an unchanged file, the checksum identifies the existing catalog entry and the command skips the upload.

Always open the cataloged `r2_key`. If a release references a retired key, follow the [historical replay instructions](../map_releases/README.md#restore-inputs).

### Add a dataset

Send Main the publisher URL, the job and why the closest existing dataset falls short. A new file from an existing dataset needs only [source registration](#register-a-raw-source).

1. **Check for an existing product.** Main independently searches by publisher and product on Neon `main`. Before adding any IDs, review all IDs and names once per batch and compare likely matches against the publisher URLs.
2. **Register and synchronize.** Main uses the provider’s existing prefix and a short product ID in the form `provider/product`. Each part uses lowercase letters and digits with single hyphens between words. Run the following with the [direct owner connection and active worker list](../../../database/README.md#geography-worker-access).

```bash
worldatlas-register-dataset DATASET_ID "Dataset name" PUBLISHER_URL
```

The command saves the approved entry on `main`, fills missing dataset entries on every active worker branch and verifies that each registry matches. It leaves file records and geography untouched. If a branch is unavailable, rerun the same command after restoring access. Conflicting entries require review and are never overwritten.

## How it works

Source imports use `catalog_sources(database, source_ids)` to look up each file’s R2 location, size and checksum. The map builder uses `read_source_assets()` to include attribution and licensing details in the [frozen selection](../map_build/inputs/README.md#how-it-works).

To read the files, create a `SourceCache(input_directory)`, call `acquire(pin)` for each file and call `close()` when finished.

With the shared `inputs/` directory, whole files are kept at `inputs/<sha256>/<filename>`. ZIP members are kept at `inputs/zip-members/<archive-sha256>/<member-path>`. Members from the same archive retain their relative paths so GDAL can find Shapefile companions. A cache instance checks the size and SHA-256 the first time it uses each file. Downloads and extractions become visible at their final paths after verification. Failed transfers leave no completed cache file.

Pass the same `--cache-dir` to source imports and map builds to share downloaded inputs. The project examples use `WorldAtlas-work/inputs`. A physical build can also reuse the inland-water files cached there.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`datasets.py`](datasets.py) | Register an approved dataset and synchronize the registry to active branches. |
| [`register.py`](register.py) | Register or reuse a file and copy its record to the working branch. |
| [`catalog.py`](catalog.py) | Read raw file pins from Neon in one query. |
| [`pins.py`](pins.py) | Describe the expected bytes and location of an R2 object or ZIP member. |
| [`archives.py`](archives.py) | Select a unique regular file by its exact path in a ZIP archive. |
| [`cache.py`](cache.py) | Cache verified R2 objects and ZIP members. |

The Neon and R2 clients live in the shared package. [Shared project helpers](../shared/README.md)

Run from the repository root with `python .github/scripts/run_tests.py --suite source_assets`. The tests cover dataset synchronization and retries, file registration, cache reuse, failed transfers and verification.
