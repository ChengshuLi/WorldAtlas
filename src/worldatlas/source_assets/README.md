# Cataloged source files

Neon records the R2 location, byte size, and SHA-256 of each raw source. The shared local cache gives source imports and map builds a verified file to read.

## Use

Use `catalog_sources(database, source_ids)` to look up raw files by ID. Create a `SourceCache(input_directory)` and pass each returned file pin to `acquire()`. Call `close()` after acquiring the files to close the cache's R2 client. A map build gets its pins from the saved input selection.

### Register a raw source

Look up the file in Neon before uploading it. Search by provider and title when you know the dataset, or by SHA-256 and byte count when you already have the file. Reuse the source ID if the bytes are already cataloged. A single source can support rules in several continents.

Put new raw files from the same dataset under one shared `sources/<provider>/<dataset>/` prefix in the `worldatlas` bucket. Use short lowercase provider and dataset names. Store each file under its full SHA-256 and keep its original basename.

```text
sources/<provider>/<dataset>/<full-sha256>/<original-filename>
```

Upload with [`R2Client.put_if_missing()`](../shared/r2.py) and verify the stored byte count and SHA-256 before registering the source. In `atlas.source_assets`, record its source ID, title, provider, original URL, license, attribution, R2 bucket and key, byte count, and SHA-256. For subdivision work on a Neon branch, add the record to that branch and include the source ID with the division's data changes so integration can use the same object.

Use the cataloged key when opening any existing source. Published release archives pin those exact keys for replay, including keys captured before this naming convention.

## How it works

Whole files are kept at `inputs/<sha256>/<filename>`. ZIP members are kept at `inputs/zip-members/<archive-sha256>/<member-path>`. Members from the same archive retain their relative paths so GDAL can find Shapefile companions. A cache instance checks the size and SHA-256 the first time it uses each file. Downloads and extractions become visible at their final paths after verification. Failed transfers leave no completed cache file.

Source imports and the map builder use the same disk cache when the import's `--work-dir` is the build workspace's `inputs/` directory. This includes the inland-water files, so a new physical build can reuse them without downloading them again.

## Code and tests

| File | Responsibility |
| --- | --- |
| [`catalog.py`](catalog.py) | Read raw file pins from Neon in one query. |
| [`cache.py`](cache.py) | Cache verified R2 objects and ZIP members. |

The Neon and R2 clients live in the shared package. [Shared project helpers](../shared/README.md)

Run from the repository root with `python .github/scripts/run_tests.py --suite source_assets`. The tests check cache reuse, failed transfers, and file verification.
