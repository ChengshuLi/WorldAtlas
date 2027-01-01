# Build execution and resume

This package records what the builder ran, checks whether completed work can be reused, and helps workers stop when a run is interrupted. The full map build and the standalone physical command use the same tools. [Map build](../README.md#use) · [Standalone physical build](../physical/README.md#use)

## Use

Press Ctrl+C to stop a build. Choose the command based on what you want to preserve.

| Goal | Command |
| --- | --- |
| Continue a full build | `worldatlas-build CONFIG RUN --cache-dir CACHE --resume` |
| Continue a standalone physical build | `worldatlas-build-physical PHYSICAL_CONFIG OUTPUT --resume` |
| Apply edited rules or a new selection | Start a fresh run. Use [`--reuse-from`](../README.md#use) to reuse compatible outputs. |

Keep the original configuration path and contents, output path and input cache. A map build restores its [frozen selection](../inputs/README.md#how-it-works) and the options in `run-identity.json`. When resuming, omit the [options that would override them](../README.md#use). A standalone physical build needs `run-request.json`. If setup stopped before saving these inputs, start in a new output directory. Use the original code for older checkpoint formats.

Before reusing checkpoints, setup checks the [computational runtime](../../shared/README.md#runtime-identity) recorded in each contributing attempt’s `producer.json`. If it differs, restore the original environment or start a new run.

If a file selected for [reuse](../README.md#use) is missing or fails verification, the builder stops with an error.

## How it works

### Checkpoints and attempts

A run lock lets one build at a time use the run directory. That build's workers can write their own task outputs. Starting a build or resuming an interrupted one creates a build attempt. Within that attempt it can run many tasks, such as rasterizing a water shard or encoding the final grid.

- `attempts/{BUILD_ATTEMPT_ID}/producer.json` records the code and runtime for one invocation. For a full map build, a failure or interruption caught during setup or a later stage also writes progress and timing to `failure.json` in that directory.
- `checkpoints/encode/attempt-{TASK_ATTEMPT_ID}/admitted.json` records the inputs and expected output paths for one try at encoding the map. If the task fails, this file stays beside the traceback in `error.log`.
- `checkpoints/encode/complete.json` records the encoding result and file checksums after the task succeeds and its outputs have been checked. The builder then removes that try's `admitted.json`.

On resume, the builder verifies the inputs and outputs of completed checkpoints before reusing their results. If a recorded file has changed or gone missing, resume stops with an error.

If a full build already has a finished `report.json`, the builder checks the original configuration, the timing log, and the final map files named in the report. It returns that report without opening another attempt.

Unfinished tasks run again. Their partial outputs stay in place for inspection until the retry validates the inputs and clears those outputs. The failed task's traceback stays in its checkpoint attempt directory. For temporary division tasks, that directory is removed once the parent division succeeds. [Run directory layout](../README.md#reading-the-output)

### Stopping and measuring work

Ctrl+C and SIGTERM request cancellation and interrupt the main thread so it can run cleanup. Queued work can be cancelled, and running workers check the request between batches. A failed division rule requests cancellation for its group. When several parents run in separate processes, the build stops sibling processes on failure and retains their verified rule checkpoints. The main build process writes the timing journal. Child workers retain the same run lock if the coordinator is killed. A new attempt can acquire it after the workers exit.

Both build commands write live progress to stderr. Each stage announces when it starts and when it succeeds. Workers can also report progress during a stage, such as the number of rows rasterized. On success, stdout contains the final JSON report.

Both commands check that the input cache and output directories are separate before preparing the output and taking its lock. The full build takes `--cache-dir`. The standalone physical command reads `source_directory` from its configuration.

Before opening a resume attempt, both commands check that the configuration matches the original request and verify the portions of the timing log recorded by task checkpoints. In the timed `setup` stage, both commands save a source snapshot and verify the files from completed checkpoints. The full build saves its snapshot before reading the geographic selection, which can require a Neon query.

`timing-events.jsonl` records events as work runs. If two tasks in a stage overlap for ten seconds, those ten seconds count once. The report counts time spent only downloading separately and excludes time between attempts. `recorded_processing_elapsed_seconds` includes the time spent on work that had to be redone. If `timing_complete` is false, that total is a lower bound and the stage lists the tasks whose end times are missing. `outputs_complete` records whether the stage finished producing its files.

When resume uses a completed checkpoint, the log adds a `checkpoint-reused` event with the task ID and `completed_in_attempt`. For example, `physical/physical-shard-00000` identifies the reused result. Find `physical/rasterize-shard-00000` in the producing attempt for the rasterization time. The reuse event itself adds no timed interval.

### Code snapshots

Before the first build task, setup saves the installed WorldAtlas code, `environment.yml`, `pyproject.toml`, schema and README in `source-code.json.gz`. Keep code unchanged during the attempt. Its `producer.json` records the archive's checksum and runtime versions. After a code edit, a resume can reuse verified outputs produced by an earlier attempt and run unfinished tasks with the code available to the new attempt. Release staging keeps the snapshots for replay. [Archived release code](../../map_releases/README.md#archived-code)

## Code and tests

| File | Responsibility |
| --- | --- |
| [`runtime.py`](runtime.py) | Lock the run, record attempts, and save or verify checkpoint results. |
| [`control.py`](control.py) | Share cancellation and progress output with workers. |
| [`processes.py`](processes.py) | Run sibling divisions and inland-water shards in separate processes, relay timing events, and stop workers on failure. |
| [`timing.py`](timing.py) | Measure task intervals and summarize time by stage. |
| [`journal.py`](journal.py) | Write timing records and verify the saved parts of the log. |
| [`code_archive.py`](code_archive.py) | Capture and restore the code and setup files used by a build. |

Tests cover interrupted runs, changed files, timing across attempts, and code archive restoration. They also cover worker overlap, result order, and cancellation. [Process tests](test_processes.py) [Run the map-building tests](../README.md#run-the-tests)
