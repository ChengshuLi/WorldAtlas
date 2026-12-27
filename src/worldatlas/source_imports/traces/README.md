# Boundaries traced from source figures

[`geodesic.py`](geodesic.py) uses the [WGS84 sampler](../../geodesy/wgs84.py) to join consecutive `points`. It preserves every control point and limits the distance between successive vertices to `max_step_metres`.

## Use

Replay `geodesic_trace` using the [common import command](../README.md#run-one-construction).

A standalone trace reconstructs a reviewed interpretation of a source figure. A [connector](../watersheds/README.md#boundary-assembly) joins sections of a constructed boundary. Count them separately in [division review](../../../../docs/geography.md#what-the-division-viewer-should-show). For new boundaries, use [source-derived coordinates](../../../../docs/geography.md#build-with-production-methods).

## How it works

### Construction record

[Neon checks the arguments and evidence IDs](../README.md#argument-validation) when the recipe is saved. The constructor checks the geometry on replay.

Set `method` to `geodesic_trace` on the construction row. Use `basis` to record the figure and page references, how the points were chosen, and any inferred connections. Store the settings below in the `arguments` column.

| Field | Meaning |
| --- | --- |
| `source_ids` | The contributing raw sources in Neon's catalog; a nonempty list without duplicates |
| `feature_id` | The output line in `atlas.source_features` |
| `points` | At least two `[longitude, latitude]` control points in boundary order |
| `max_step_metres` | Maximum distance in metres between successive vertices along each geodesic. Must be finite and positive. |

The path may run in any direction. Consecutive points must be distinct, and the boundary must not cross or retrace itself. The constructor produces one LineString and rejects paths that cross the antimeridian. Invalid coordinates or sampling settings stop before saving.

The original figure stays in R2. To revise its interpretation, update the control points in `arguments` and the rationale in `basis`, then rerun the same construction ID.

## Code and tests

[`test_geodesic.py`](test_geodesic.py) checks the sampled paths and rejects invalid geometry. [`test_trace_import.py`](test_trace_import.py) uses disposable PostgreSQL to check repeat imports, preserved links, and rejected edits.

[Run the source-import tests](../README.md#code-and-tests).
