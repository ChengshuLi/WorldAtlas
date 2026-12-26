# Preview, publish and restore a map

Stage a [completed build](../map_build/README.md#use), review the numbered candidate and publish those same files after approval. Staging and publishing use a shared session lock and require a direct [Neon connection and R2 access](../../../README.md#connections-and-storage). The Worker serves the `worldatlas` bucket.

A **version** such as `v9.0` identifies the official selection once published. A **candidate ID** such as `v9.0-rc.1` identifies one specific bundle, even after publication. Use a new, unused ID for a new candidate.

## Use

### Stage a preview

From the repository root, set `CANDIDATE` to the full candidate ID and use the directory produced by the build.

```bash
work=/absolute/path/to/WorldAtlas-work
worldatlas-release stage "$CANDIDATE" "$work/runs/preview" --viewer web/viewer
```

Staging verifies the uploaded files, writes and verifies the manifest, then registers it in Neon. The homepage stays on the published version. Review the exact path printed by the command, such as `/releases/v9.0-rc.1/index.html`. Changed contents require a new candidate number. Once a version is official, stage further changes under a new version.

Pass `--terrain-manifest /path/to/terrain.json` to add Copernicus relief to the preview. The file contains a `coverage` array of native tile IDs, each computed as `row * 360 + column` in the one-degree grid starting at 90°N, 180°W. Staging includes the coverage file. The overview, regional, 90 m and 30 m images must already be available at the [shared terrain paths](../../../web/README.md#how-it-works).

### Publish and retire previews

After approval, confirm that `CANDIDATE` still names the reviewed bundle.

```bash
worldatlas-release publish "$CANDIDATE"
```

Publishing a preview for the first time requires a higher version than the current release recorded in Neon. Publication verifies the files, commits the approved release in Neon and updates the homepage. The command prints `Published` as soon as the homepage update succeeds. It then removes the other candidate folders and rows for that version, including partial uploads that stopped before registration, and reports when cleanup finishes. Candidates of a version still under development stay available. Shared raw sources under `sources/` require a separate dependency check.

Publishing serves the existing grid and legend. Retry an interrupted publication or candidate cleanup with the same command. If Neon has since selected a different release for the homepage, retrying the older official release only cleans up its remaining previews. Published versions remain available at their original candidate URLs. [Website routes and Worker deployment](../../../web/README.md)

### Restore inputs

**1. Extract the archived inputs.** Use the exact candidate ID or an official version. This step needs read access to the release catalog and R2. A pooled Neon connection works for restoration. `restore-inputs` verifies the manifest and `inputs.json.gz` and writes `configuration.json`, `selection.json`, `run.json`, `report.json` and the captured code into a new directory.

```bash
worldatlas-release restore-inputs v9.0-rc.1 /absolute/path/to/restored-inputs
```

**2. Install the captured code and its environment.** `run.json` lists the code ID for each attempt as that attempt's `source_archive.sha256`. Use the snapshot for the attempt you want to replay. Follow its archived map-building README for the recorded native GDAL setup.

Use a separate environment for the replay so installing the captured package leaves the working installation intact.

```bash
cd /absolute/path/to/restored-inputs/code/CODE_ID
micromamba create -n worldatlas-replay -f environment.yml
micromamba run -n worldatlas-replay python -m pip install --no-deps .
micromamba run -n worldatlas-replay bash
```

**3. Rebuild from the saved selection.** The build reads the archived geographic records and coordinates without querying Neon. It fetches uncached coastline and inland-water inputs from R2.

Check the archived builder’s `--help` and the `divide` field in `run.json` before running the command. For a list of parent IDs, append one `--divide` option per ID. For example, `[0, 12]` requires `--divide 0 --divide 12`. Older releases take `--work-dir "$work"` and append `inputs/` themselves.

```bash
work=/absolute/path/to/WorldAtlas-work
mkdir -p "$work/runs"
worldatlas-build /absolute/path/to/restored-inputs/configuration.json \
  "$work/runs/replay" --cache-dir "$work/inputs" \
  --selection /absolute/path/to/restored-inputs/selection.json
```

**4. Check the result.** Compare the SHA-256 values for `final/rows.u32le` and `final/runs.u32le` with `rows` and `runs` in the release manifest’s `decoded_sha256`. Use [`worldatlas-compare`](../map_build/README.md#compare-a-finished-build) to locate changed assignments.

If a pinned R2 key is missing, look up the source in Neon's `atlas.source_assets` table. Use the current key in a working copy of the restored inputs only if the byte count and SHA-256 match the archive. Preserve the original archive.

For older archives that predate complete build and code snapshots, use the release tooling from the corresponding revision.

## How it works

### Release files and input archive

Each release has one R2 folder, `releases/RELEASE_ID/`, containing its viewer, compressed map streams, generated `config.json` with all geographic modes, and `inputs.json.gz`. The `rows` stream stores row offsets, and `runs` stores run endpoints and category codes. The manifest records checksums for both the stored files and the decoded streams.

Each release serves one grid of the deepest assigned owners. Packaging verifies the completed build's `map-modes.json` and copies its colors, legend counts, and category lookups into the release's `config.json`. The reserved colors for water and unbuilt land come from the same build's saved request. This keeps the displayed colors paired with the boundaries used to generate them. [Build coloring step](../map_build/README.md#coloring-the-finished-map)

The archive holds the saved configuration, geographic selection, construction settings, source catalog references, run identity and build report. The run identity records the inputs and options needed to resume. Packaging reads the saved run, never today's editable geography in Neon.

Raw files remain under `sources/`, shared across releases. Staging checks `build-config.json` against the original request checksum. The archive includes [physical input references](../map_build/README.md#physical-grid) so a new machine can fetch the same bytes. Before removing a raw object or catalog entry, check the working inputs and all retained release archives.

Neon's `map_releases` row contains the bundle ID, R2 bucket, manifest checksum and publication-state flags. The release command derives the folder path from the bundle ID. The folder's `manifest.json` lists file locations, sizes, checksums and media types. Neon pins the manifest, and the manifest pins the files.

`is_official` records the permanent selection of a release for a version. Neon prevents demoting or deleting an official release. `is_current` identifies the official release selected for the homepage. Publication commits this choice in Neon, then updates R2's `index.html`. The homepage can still show the previous release if the R2 update fails. Staging sets both flags to false.

### Archived code

Staging requires the [code snapshot](../map_build/execution/README.md#code-snapshots) for each recorded build attempt. It stores identical snapshots once in `inputs.json.gz`. If a resume used different code, the archive keeps both versions. You can [restore the captured code](#restore-inputs) independently of Git history.

## Code and tests

[`bundle.py`](bundle.py) prepares the local bundle from a completed build. [`manage_release.py`](manage_release.py) drives staging and publication. [`catalog.py`](catalog.py) resolves bundle identities and verifies manifests. [`inputs.py`](inputs.py) creates and restores the input archive. Tests cover packaging, restoration and interruption cases.

Run tests with `python .github/scripts/run_tests.py --suite map_releases`.
