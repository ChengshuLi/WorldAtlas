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

At the start of each division task, read the shared dataset IDs and names once.

```sql
SELECT id, name FROM atlas.source_datasets ORDER BY id;
```

1. **Find the dataset.** Search by ID, name or publisher URL as needed. Layers, extracts and tiles of the same dataset share one `<provider>/<dataset>` ID. If the dataset is missing on `main`, [ask Main to register it](#add-a-dataset).
2. **Reuse existing files.** Search the shared `atlas.source_assets` by dataset, title or SHA-256 before downloading. Use `worldatlas-register-source --reuse SOURCE_ID` to copy an existing record without transferring the file.
3. **Register new files.** Inspect candidates locally. Before a saved import, including an experimental pass, register the original file. Keep the publisher’s filename or use a stable descriptive name for an unnamed API response. Keep worker names, pass numbers and temporary labels out of IDs and filenames.

```bash
worldatlas-register-source metadata.json /path/to/original-file
```

The metadata requires `dataset_id`, `id` (a descriptive source ID), `title`, `provider`, `source_uri`, `license_name`, `license_uri` and `attribution`. Cite the ID printed by the command. Concurrent registrations of identical bytes share one ID and one R2 object.

Neon validates the dataset and generates the key in the `worldatlas` bucket.

```text
sources/<provider>/<dataset>/<full-sha256>/<original-filename>
```

The command uploads only if absent and verifies the stored size and SHA-256 before committing to the shared catalog. If the branch copy fails, correct the branch issue and retry with `--reuse SOURCE_ID`. Registration alone leaves the published map unchanged.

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
