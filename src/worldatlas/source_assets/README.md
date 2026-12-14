# Cataloged source files

Neon records the R2 location, byte size, and SHA-256 of each raw source. The shared local cache gives source imports and map builds a verified file to read.

## Use

Use `catalog_sources(database, source_ids)` to look up raw files by ID. Create a `SourceCache(input_directory)` and pass each returned file pin to `acquire()`. Call `close()` after acquiring the files to close the cache's R2 client. A map build gets its pins from the saved input selection.

### Register a raw source

1. **Find the dataset.** Search `atlas.source_datasets` on your [working branch](../../../database/README.md#geography-worker-access) by ID, name or publisher URL. For example, searching the name for `OpenStreetMap` finds `osm/nominatim`. The ID is the approved `<provider>/<dataset>` prefix. Different layers, geographic extracts and tiles of one dataset share it. Search `atlas.source_assets` by dataset, title or SHA-256 before downloading anything.
2. **Reuse existing bytes.** If the file exists, cite its ID. If a record is missing on your branch, ask Main to check the current catalog and copy the record. Check the checksum and byte count. Do not re-upload the file or assign a second ID.
3. **Register a new file.** Save the publisher’s original basename. For an API response without a filename, use a stable name describing the selection and format. Keep worker names, pass numbers and temporary labels out of IDs and filenames. Run the command against the working branch with the project’s Neon and R2 credentials.

```bash
worldatlas-register-source metadata.json /path/to/original-file
```

The JSON object requires `dataset_id`, `id` (a descriptive source ID), `title`, `provider`, `source_uri`, `license_name`, `license_uri` and `attribution`. Use the ID printed by the command. The command reuses identical bytes. For a new file, Neon validates the dataset ID and generates the R2 key. The command uploads to that key only if absent, then checks the stored size and SHA-256 before committing. The key in the `worldatlas` bucket has this form

```text
sources/<provider>/<dataset>/<full-sha256>/<original-filename>
```

### Add a dataset

Only Main adds dataset IDs. Request one with the publisher URL, the job and the closest existing dataset. Main checks the publisher and product across existing names, chooses a short lowercase ID under the existing provider, and registers `id`, `name` and `publisher_url` in `atlas.source_datasets` on `main`. Main copies that row to each earlier worker branch that needs it. A branch has its own snapshot of the registry.

Always open the cataloged `r2_key`. For a [historical replay](../map_releases/README.md#restore-inputs), resolve a retired key by matching both SHA-256 and byte count. Leave the release archive unchanged.

## How it works

Whole files are kept at `inputs/<sha256>/<filename>`. ZIP members are kept at `inputs/zip-members/<archive-sha256>/<member-path>`. Members from the same archive retain their relative paths so GDAL can find Shapefile companions. A cache instance checks the size and SHA-256 the first time it uses each file. Downloads and extractions become visible at their final paths after verification. Failed transfers leave no completed cache file.

Pass the same `--cache-dir` to source imports and map builds to share downloaded inputs. The project examples use `WorldAtlas-work/inputs`. A physical build can also reuse the inland-water files cached there.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`register.py`](register.py) | Register and verify a raw file under an existing dataset. |
| [`catalog.py`](catalog.py) | Read raw file pins from Neon in one query. |
| [`cache.py`](cache.py) | Cache verified R2 objects and ZIP members. |

The Neon and R2 clients live in the shared package. [Shared project helpers](../shared/README.md)

Run from the repository root with `python .github/scripts/run_tests.py --suite source_assets`. The tests check registration, cache reuse, failed transfers, and file verification.
