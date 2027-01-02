"""Check that connected runs cover exactly the selected physical cells."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

import numpy as np
from shapely.geometry import box, shape

from worldatlas.map_build.core.geometry import PolygonRasterizer
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import patch_rows, write_layer
from worldatlas.map_build.core.physical_codes import LAND_CELL_CODE
from worldatlas.map_build.core.rle import ROW_WINDOW_INDEX
from worldatlas.map_build.core.component_builder import (
    build_components,
    build_components_from_runs,
)
from worldatlas.map_build.core.component_grid import ComponentGrid


class ComponentFiles(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_invalid_physical_runs_are_rejected_before_writing_results(self):
        source = self.root / "physical"
        source.mkdir()
        source_rows = source / "rows.u32le"
        source_runs = source / "runs.u32le"
        for index, (offsets, runs, message) in enumerate(
            (
                ([0, 2], [4, 17], "invalid row-run stream offsets"),
                ([0, 2, 1], [4, 17], "invalid row-run stream offsets"),
                ([0, 1], [4, 99], "invalid or noncanonical physical run"),
                ([0, 2], [2, 1, 4, 1], "invalid or noncanonical physical run"),
                ([0, 1], [3, 17], "incomplete physical row"),
            )
        ):
            with self.subTest(message=message):
                output = self.root / f"components-{index}"
                np.array(offsets, dtype="<u4").tofile(source_rows)
                np.array(runs, dtype="<u4").tofile(source_runs)
                with self.assertRaisesRegex(ValueError, message):
                    build_components(
                        Grid(4, len(offsets) - 1, 90),
                        source,
                        output,
                        included_cell_code=LAND_CELL_CODE,
                    )
                self.assertFalse((output / "rows.u32le").exists())
                self.assertFalse((output / ROW_WINDOW_INDEX).exists())
                self.assertFalse((output / "runs.u32le").exists())
        source_rows.write_bytes(b"\0")
        with self.assertRaisesRegex(ValueError, "incomplete integer stream"):
            build_components(
                Grid(4, 1, 90),
                source,
                self.root / "misaligned",
                included_cell_code=LAND_CELL_CODE,
            )
        np.array([0, 1], dtype="<u4").tofile(source_rows)
        np.array([4, 17], dtype="<u4").tofile(source_runs)
        with self.assertRaisesRegex(ValueError, "physical land or water class"):
            build_components(
                Grid(4, 1, 90), source, self.root / "wrong-class", included_cell_code=42
            )

    def fixture(self):
        grid = Grid(24, 12, 15)
        physical = self.root / "physical"
        components = self.root / "components"
        codes = np.ones((grid.height, grid.width), dtype=np.uint32)
        codes[5, [0, 23]] = 17
        write_layer(physical, grid, patch_rows(codes, grid.bounds, grid))
        build_components(grid, physical, components, included_cell_code=LAND_CELL_CODE)
        return grid, components

    def test_mismatched_row_fields_are_rejected_before_writing_results(self):
        output = self.root / "components"
        rows = [(np.array([2, 4], dtype=np.uint32), np.array([17], dtype=np.uint32))]
        with self.assertRaisesRegex(ValueError, "run ends and codes differ in length"):
            build_components_from_runs(
                Grid(4, 1, 90),
                rows,
                output,
                first_row=0,
                included_cell_code=LAND_CELL_CODE,
            )
        self.assertEqual(list(output.iterdir()), [])

    def test_concurrent_readers_share_one_cell_count(self):
        grid, directory = self.fixture()
        ready = Barrier(2, timeout=5)

        def read_counts():
            ready.wait()
            return components.cell_counts_by_component

        with (
            ComponentGrid(directory, grid) as components,
            patch.object(components, "_count_cells", wraps=components._count_cells) as count,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first, second = pool.submit(read_counts), pool.submit(read_counts)
            self.assertEqual(list(first.result().values()), [2])
            self.assertIs(first.result(), second.result())
            count.assert_called_once_with()

    def test_polygon_on_both_sides_of_date_line_counts_one_component(self):
        grid, components = self.fixture()
        offsets = np.fromfile(components / ROW_WINDOW_INDEX, dtype="<u4")
        self.assertEqual(offsets.tolist(), [5, 0, 2])
        geometry = dict(
            type="MultiPolygon",
            coordinates=[
                [[[west, 0], [east, 0], [east, 15], [west, 15], [west, 0]]]
                for west, east in [(-180, -165), (165, 180)]
            ],
        )
        with ComponentGrid(components, grid) as opened:
            roots = opened.cell_counts_by_component
            self.assertEqual(list(roots.values()), [2])
            self.assertEqual(opened.row_bounds(list(roots)), (5, 6))
            self.assertEqual(opened.row(4).shape, (0, 3))
            self.assertEqual(opened.row(6).shape, (0, 3))
            self.assertEqual(opened.cell_counts_in_polygon(shape(geometry)), roots)
            partial = dict(
                type="Polygon",
                coordinates=[[[-180, 0], [-173, 0], [-173, 15], [-180, 15], [-180, 0]]],
            )
            self.assertEqual(opened.cell_counts_in_polygon(shape(partial)), {})
            self.assertEqual(opened.row_bounds([]), (0, 0))
            with self.assertRaisesRegex(ValueError, "component row outside grid"):
                opened.row(grid.height)

    def test_polygon_cell_counts_follow_gdal_for_cell_centers_on_an_edge(self):
        grid = Grid(24, 12, 15)
        physical, components = self.root / "physical", self.root / "components"
        write_layer(physical, grid, [(5, np.array([(0, 12, 1), (12, 13, 17), (13, 24, 1)]))])
        build_components(grid, physical, components, included_cell_code=LAND_CELL_CODE)
        with ComponentGrid(components, grid) as opened:
            (root,) = opened.cell_counts_by_component
            # The cell at 7.5°E is on the east edge of the first box and
            # the west edge of the second. GDAL counts it in the first box.
            self.assertEqual(
                opened.cell_counts_in_polygon(box(-30, 0, 7.5, 15)), {root: 1}
            )
            self.assertEqual(opened.cell_counts_in_polygon(box(7.5, 0, 30, 15)), {})

    def test_polygon_skips_batches_outside_component_rows(self):
        grid = Grid(360, 180, 1)
        physical, components = self.root / "physical", self.root / "components"
        write_layer(physical, grid, [(100, np.array([(180, 181, LAND_CELL_CODE)]))])
        build_components(grid, physical, components, included_cell_code=LAND_CELL_CODE)
        rasterize = PolygonRasterizer.rasterize
        with (
            ComponentGrid(components, grid) as opened,
            patch.object(
                PolygonRasterizer, "rasterize", autospec=True, side_effect=rasterize
            ) as raster,
        ):
            counts = opened.cell_counts_in_polygon(box(0, -80, 30, 80))
            self.assertEqual(counts, opened.cell_counts_by_component)
            self.assertEqual(
                [call.args[1] for call in raster.call_args_list], [(180, 210, 74, 138)]
            )
            raster.reset_mock()
            self.assertEqual(opened.cell_counts_in_polygon(box(0, -30, 30, -15)), {})
            raster.assert_not_called()

    def test_reader_rejects_invalid_component_streams(self):
        grid, components = self.fixture()
        runs = components / "runs.u32le"
        np.array([5, 0, 1], dtype="<u4").tofile(components / ROW_WINDOW_INDEX)
        with self.assertRaisesRegex(ValueError, "invalid component stream offsets"):
            ComponentGrid(components, grid)
        runs.write_bytes(b"\0")
        with self.assertRaisesRegex(ValueError, "incomplete integer stream"):
            ComponentGrid(components, grid)

    def test_writer_covers_exactly_the_selected_class(self):
        grid = Grid(6, 3, 60)
        physical = self.root / "physical"
        codes = np.array(
            [
                [17, 17, 1, 17, 0, 0],
                [0, 17, 1, 17, 0, 1],
                [0, 0, 0, 0, 0, 0],
            ],
            dtype=np.uint32,
        )
        write_layer(physical, grid, patch_rows(codes, grid.bounds, grid))

        for code in (17, 1):
            with self.subTest(code=code):
                components = self.root / f"components-{code}"
                build_components(grid, physical, components, included_cell_code=code)
                with ComponentGrid(components, grid) as opened:
                    covered = np.zeros(codes.shape, dtype=bool)
                    for y in range(grid.height):
                        for start, end, _ in opened.row(y):
                            covered[y, start:end] = True
                    np.testing.assert_array_equal(covered, codes == code)

    def test_two_separate_runs_join_through_a_contiguous_row(self):
        grid = Grid(8, 4, 45)
        physical = self.root / "joined"
        output = self.root / "components"
        classes = np.ones((grid.height, grid.width), dtype=np.uint32)
        classes[0, [2, 4]] = 17
        classes[1, 2:5] = 17
        write_layer(physical, grid, patch_rows(classes, grid.bounds, grid))
        build_components(grid, physical, output, included_cell_code=LAND_CELL_CODE)
        with ComponentGrid(output, grid) as result:
            self.assertEqual(list(result.cell_counts_by_component.values()), [5])

    def test_empty_component_grid_keeps_only_its_index_header(self):
        grid = Grid(8, 4, 45)
        physical, components = self.root / "physical", self.root / "components"
        write_layer(physical, grid, [(2, np.array([(0, grid.width, 1)]))])
        build_components(grid, physical, components, included_cell_code=LAND_CELL_CODE)
        index = np.fromfile(components / ROW_WINDOW_INDEX, dtype="<u4")
        self.assertEqual(index.tolist(), [0, 0])
        with ComponentGrid(components, grid) as result:
            self.assertEqual(result.row(2).shape, (0, 3))
            self.assertEqual(result.cell_counts_by_component, {})
