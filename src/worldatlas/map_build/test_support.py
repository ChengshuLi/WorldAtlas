"""Small input-contract fixtures; no external sources or geographic decisions."""

import io
from contextlib import closing, contextmanager
from unittest.mock import Mock, patch

import numpy as np
import shapely as shp

from worldatlas.map_build.core.geometry import PolygonRasterizer
from worldatlas.map_build.core.rle import open_grid
from worldatlas.map_build.execution.runtime import (
    RunLock,
    open_run_attempt,
    save_attempt_code_snapshot,
)
from worldatlas.map_build.physical.land_tiles import (
    SOURCE_INDEX,
    LandSources,
    index_tile_sources,
)
from worldatlas.shared import r2
from worldatlas.shared.files import pin_file, sha256_file, write_json
from worldatlas.source_assets.cache import SourceCache


def physical_mask(grid, window, land, water=()):
    """Rasterize land and water independently of the connectivity calculation."""
    mask = PolygonRasterizer(shp.GeometryCollection(land), grid).rasterize(window)[1]
    if len(water):
        mask &= ~PolygonRasterizer(shp.GeometryCollection(water), grid).rasterize(window)[1]
    return mask


def write_test_coastline(root, grid, polygons, timing, lock):
    """Index test polygons and pin the local inputs for a parent division."""
    source = write_json(
        root / "land.geojson",
        dict(
            type="FeatureCollection",
            features=[
                dict(type="Feature", geometry=shp.geometry.mapping(p), properties={})
                for p in polygons
            ],
        ),
    )
    layers = [dict(dataset=str(source), files=[pin_file(source)], where=None)]
    settings = write_json(root / "land.json", dict(land=layers))
    config = write_json(root / "config.json", dict(source_directory=str(root)))
    water = write_json(root / "water.json", dict(files=[]))
    write_json(
        root / "report.json",
        dict(
            land_config=pin_file(settings),
            configuration=pin_file(config),
            inland_water=pin_file(water),
        ),
    )
    index = root / "components" / SOURCE_INDEX
    index_tile_sources(grid, root, index, layers, [], 1, timing, 1, lock)
    return LandSources(index, layers, None)


def r2_file_pin(path, *, key=None):
    """Describe fixture bytes as an R2 object using their actual size and hash."""
    return {
        "r2_bucket": "test-bucket",
        "r2_key": path.name if key is None else key,
        "sha256": sha256_file(path),
        "size_bytes": path.stat().st_size,
    }


def cache_fixture_file(cache_directory, path, source):
    """Populate a test's real source cache through a fake R2 response."""
    storage = Mock()
    content = path.read_bytes()
    storage.get_object.return_value = {
        "Body": io.BytesIO(content), "ContentLength": len(content)
    }
    with (
        patch.object(r2, "make_r2_client", return_value=r2.R2Client(storage)),
        closing(SourceCache(cache_directory)) as cache,
    ):
        return cache.acquire(source)


@contextmanager
def open_prepared_pipeline(runner):
    """Let tests inspect prepared state or run one stage under the run lock."""
    runner._prepare_output()
    with closing(RunLock(runner.out / "run.lock")) as run_lock:
        config_bytes, saved_identity = runner._read_build_request()
        attempt = open_run_attempt(runner.out, resume=runner.resume, run_lock=run_lock)
        runner.attempt = attempt
        with closing(attempt.timing):
            with attempt.timing.stage("setup"):
                save_attempt_code_snapshot(attempt.directory)
                runner._prepare_build_inputs(config_bytes, saved_identity)
                for receipt in attempt.completed_checkpoints:
                    attempt.checkpoints.verify_checkpoint_files(receipt)
            yield


@contextmanager
def open_test_scope_grids(directory, grid):
    """Open the three prepared row-run layers used by a scope test."""
    with (
        open_grid(directory / "physical", grid) as physical,
        open_grid(directory / "parent", grid) as parent,
        open_grid(directory / "snapshot", grid) as snapshot,
    ):
        yield physical, parent, snapshot


def selection():
    return dict(
        schema="worldatlas-input-selection-v4",
        raw_sources=[],
        construction_records=[],
        geography=dict(
            schema="worldatlas-geographic-division-v2",
            levels=[dict(id="world", parent_id=None)],
            entities=[
                dict(
                    id=0,
                    name="World",
                    level_id="world",
                    parent_id=None,
                    physical_class="mixed",
                )
            ],
            features=[],
            category_bindings=[],
            rules=[],
            rule_features=[],
            rule_targets=[],
            rule_sources=[],
            construction_sources=[],
            sources=[],
        ),
    )
