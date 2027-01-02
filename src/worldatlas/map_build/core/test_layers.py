from pathlib import Path
import tempfile
import unittest

import numpy as np

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import (
    merge_rows,
    patch_rows,
    write_layer,
    write_run_rows,
)
from worldatlas.map_build.core.rle import (
    ROW_WINDOW_INDEX,
    complete_row,
    edge_contacts,
    empty_row,
    nonzero_row_spans,
    open_grid,
    open_mapped_array,
    overlay,
)


class LayersTests(unittest.TestCase):
    def test_edge_contacts_report_columns_on_the_input_side(self):
        # A claim in row 7 covers [0, 4). Column 7 touches it across 180°.
        # Two spans to the north touch it, but [4, 6) only meets a corner.
        offsets = np.array([0, 3, 5, 6], dtype=np.uint32)
        starts = np.array([0, 2, 4, 4, 7, 1], dtype=np.uint32)
        ends = np.array([1, 3, 6, 5, 8, 6], dtype=np.uint32)
        self.assertCountEqual(
            edge_contacts(7, 0, 4, 8, 6, offsets, starts, ends),
            [(4, 0, 1), (3, 3, 4), (0, 0, 1), (1, 2, 3), (5, 1, 4)],
        )

    def test_overlay_requires_complete_rows_of_equal_width(self):
        empty = np.empty(0, dtype=np.uint32)
        zero_width_row = (empty, empty)
        full_row = empty_row(8)
        for rows, message in (
            ((), "needs at least one row"),
            ((zero_width_row,), "must cover at least one column"),
            ((full_row, zero_width_row), "different widths"),
            ((full_row, empty_row(7)), "different widths"),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    overlay(*rows)

    def test_nonzero_row_spans_preserve_runs_and_skip_zero_gaps(self):
        empty = np.empty(0, dtype=np.uint32)
        self.assertEqual(nonzero_row_spans(empty, empty).shape, (0, 3))
        ends = np.array([2, 4, 6, 7, 8], dtype=np.uint32)
        codes = np.array([0, 807, 807, 0, 101], dtype=np.uint32)
        self.assertEqual(
            nonzero_row_spans(ends, codes).tolist(), [[2, 4, 807], [4, 6, 807], [7, 8, 101]]
        )

    def test_nonzero_row_spans_requires_one_code_per_end(self):
        ends = np.array([2, 6], dtype=np.uint32)
        codes = np.array([7, 8], dtype=np.uint32)
        for end_columns, values in ((ends[:1], codes), (ends, codes[:1])):
            with self.subTest(ends=end_columns, codes=values):
                with self.assertRaisesRegex(ValueError, "exactly one code"):
                    nonzero_row_spans(end_columns, values)

    def test_sparse_arrays_preserve_gaps_and_merge_adjacent_equal_values(self):
        records = np.array([[1, 3, 807], [3, 5, 807], [6, 7, 101]], dtype=np.uint32)
        ends, values = complete_row(8, records)
        self.assertEqual(ends.tolist(), [1, 5, 6, 7, 8])
        self.assertEqual(values.tolist(), [0, 807, 0, 101, 0])
        dense = np.repeat(values, np.diff(np.r_[0, ends]))
        self.assertEqual(dense.tolist(), [0, 807, 807, 807, 807, 0, 101, 0])

    def test_sparse_arrays_reject_overlap_and_out_of_range_values(self):
        with self.assertRaises(ValueError):
            complete_row(8, np.array([[0, 4, 1], [3, 5, 2]]))
        with self.assertRaises(ValueError):
            complete_row(8, np.array([[0, 1, 2**32]]))
        for invalid in (
            [(0, 1, 807)],
            np.array([[0.5, 1, 807]]),
            np.array([1, 2, 3]),
            np.empty((0, 2)),
        ):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(
                ValueError, "N-by-3 integer array"
            ):
                complete_row(8, invalid)
        ends, values = complete_row(8, np.array([[0, 8, 2**32 - 1]]))
        self.assertEqual(values.tolist(), [2**32 - 1])
        self.assertEqual(ends.tolist(), [8])

    def test_full_mask_requires_every_cell_even_with_full_bounds(self):
        grid = Grid(8, 3, 45)
        full = np.ones((3, 8), dtype=np.uint32)
        for missing in (None, (1, 3), 1, 0):
            mask = full.copy()
            if missing is not None:
                mask[missing] = 0
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as temp:
                directory = Path(temp) / "mask"
                write_layer(directory, grid, patch_rows(mask, grid.bounds, grid))
                with open_grid(directory, grid) as saved:
                    self.assertEqual(saved.is_full_mask, missing is None)

    def test_trimmed_rows_keep_global_coordinates_and_zeros(self):
        grid = Grid(16, 8, 22.5)
        records = [(2, np.array([(3, 7, 11)])), (4, np.array([(4, 8, 11), (8, 9, 12)]))]
        with tempfile.TemporaryDirectory() as directory:
            full, trimmed, empty = [Path(directory) / name for name in ("full", "trimmed", "empty")]
            write_run_rows(full, grid, [(y, *complete_row(grid.width, spans)) for y, spans in records])
            report = write_layer(trimmed, grid, records)
            self.assertEqual(report["row_bounds_by_code"], {"11": [2, 5], "12": [4, 5]})
            self.assertEqual(
                np.fromfile(trimmed / ROW_WINDOW_INDEX, dtype="<u4").tolist(),
                [2, 0, 3, 4, 8],
            )
            with open_grid(full, grid) as full_rows, open_grid(trimmed, grid) as trimmed_rows:
                self.assertEqual(trimmed_rows.stored_rows, range(2, 5))
                self.assertEqual(trimmed_rows.row_index.offsets.tolist(), [0, 3, 4, 8])
                for y in range(grid.height):
                    np.testing.assert_array_equal(
                        trimmed_rows.crop(y, 0, grid.width),
                        full_rows.crop(y, 0, grid.width),
                    )
            write_layer(empty, grid, [])
            self.assertEqual((empty / "runs.u32le").stat().st_size, 0)
            with open_grid(empty, grid) as data:
                self.assertEqual(data.row(7)[1].tolist(), [0])

    def test_malformed_row_windows_are_rejected(self):
        grid = Grid(8, 4, 45)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "window"
            write_layer(path, grid, [(2, np.array([(0, 8, 1)]))])
            index = path / ROW_WINDOW_INDEX
            for offsets, error in (
                ([2], "missing its start row or offsets"),
                ([4, 0, 1], "extends past the grid"),
            ):
                np.asarray(offsets, dtype="<u4").tofile(index)
                with self.assertRaisesRegex(ValueError, error), open_grid(path, grid):
                    self.fail("Malformed row window was accepted")

    def test_sparse_rows_keep_gaps_and_merge_adjacent_equal_codes(self):
        grid = Grid(8, 4, 45)
        records = [
            (1, np.empty((0, 3), dtype=np.uint32)),
            (2, np.array([[2, 3, 7], [3, 5, 7]])),
        ]
        with tempfile.TemporaryDirectory() as directory:
            layer = Path(directory) / "layer"
            report = write_layer(layer, grid, merge_rows([iter(records)]))
            self.assertEqual(report["counts"], {"7": 3})
            self.assertEqual(report["assigned_bounds"], [2, 5, 2, 3])
            with open_grid(layer, grid) as streams:
                ends, codes = streams.row(2)
                self.assertEqual(ends.tolist(), [2, 5, 8])
                self.assertEqual(codes.tolist(), [0, 7, 0])

    def test_writer_rejects_invalid_spans_and_extra_rows(self):
        grid = Grid(4, 1, 90)
        cases = (
            ("invalid row span", [(0, np.array([(1, 5, 7)]))]),
            ("invalid row span", [(0, np.array([(1, 2, 0)]))]),
            ("assignment row outside", [(0, np.array([(0, 4, 7)])), (1, np.array([(0, 4, 7)]))]),
        )
        with tempfile.TemporaryDirectory() as directory:
            for index, (error, records) in enumerate(cases):
                with (
                    self.subTest(records=records),
                    self.assertRaisesRegex(ValueError, error),
                ):
                    write_layer(Path(directory) / str(index), grid, records)

    def test_complete_rows_match_sparse_output_with_uint32_codes_and_gaps(self):
        grid = Grid(12, 5, 30)
        high = 2**32 - 1
        with tempfile.TemporaryDirectory() as temp:
            sparse = Path(temp) / "sparse"
            arrays = Path(temp) / "arrays"
            expected = write_run_rows(
                sparse, grid,
                [(1, *complete_row(grid.width, np.array([(2, 4, high), (4, 6, high), (8, 12, 7)])))],
            )
            result = write_run_rows(
                arrays,
                grid,
                [
                    (
                        1,
                        np.array([2, 4, 6, 8, 12], dtype="u4"),
                        np.array([0, high, high, 0, 7], dtype="u4"),
                    ),
                    (3, np.array([12], dtype="u4"), np.array([0], dtype="u4")),
                ],
            )
            self.assertEqual(result, dict(expected, directory=str(arrays.resolve())))
            self.assertEqual(result["counts"], {str(high): 4, "7": 4})
            self.assertEqual(result["assigned_bounds"], [2, 12, 1, 2])
            for name in ("rows.u32le", "runs.u32le"):
                self.assertEqual(
                    (sparse / name).read_bytes(), (arrays / name).read_bytes()
                )

    def test_patch_rejects_shape_mismatch_and_skips_empty_rows(self):
        grid = Grid(4, 2, 90)
        values = np.zeros((2, 4), dtype=np.uint32)
        self.assertEqual(list(patch_rows(values, grid.bounds, grid)), [])
        self.assertEqual(list(patch_rows(values[:, :0], (3, 3, 0, 2), grid)), [])
        with self.assertRaisesRegex(ValueError, "dimensions"):
            list(patch_rows(values, (0, 3, 0, 2), grid))

    def test_malformed_rows_and_offset_streams_are_rejected(self):
        grid = Grid(4, 2, 90)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "layer"
            write_layer(path, grid, [(0, np.array([(0, 2, 7), (2, 4, 8)])), (1, np.empty((0, 3), dtype=np.uint32))])
            np.array([2, 7, 2, 8, 4, 0], dtype="<u4").tofile(path / "runs.u32le")
            with open_grid(path, grid) as streams:
                with self.assertRaisesRegex(ValueError, "invalid row-run row"):
                    streams.row(0)
            np.array([0, 4, 3], dtype="<u4").tofile(path / "rows.u32le")
            with self.assertRaisesRegex(ValueError, "invalid row-run stream offsets"):
                with open_grid(path, grid):
                    self.fail("Unordered offsets were accepted")
            (path / "runs.u32le").write_bytes(b"short")
            with self.assertRaisesRegex(ValueError, "incomplete integer stream"):
                with open_grid(path, grid):
                    self.fail("Incomplete run was accepted")

    def test_mapped_arrays_close_and_persist_edits(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "values.u32le"
            path.write_bytes(b"\x01\x00\x00\x00")
            with open_mapped_array(path, "<u4", writable=True) as values:
                mapping = values.base
                values[0] = 513
            self.assertTrue(mapping.closed)
            self.assertEqual(path.read_bytes(), b"\x01\x02\x00\x00")

            with self.assertRaisesRegex(RuntimeError, "stop reading"):
                with open_mapped_array(path, "<u4") as values:
                    mapping = values.base
                    self.assertFalse(values.flags.writeable)
                    self.assertEqual(values[0], 513)
                    raise RuntimeError("stop reading")
            self.assertTrue(mapping.closed)

    def test_wrapped_patch_roundtrip_preserves_unrelated_zero_cells(self):
        grid = Grid(36, 18, 10.0)
        values = np.array([[4321, 4321, 902], [0, 902, 902]], dtype="u4")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "layer"
            write_layer(path, grid, patch_rows(values, (35, 38, 8, 10), grid))
            with open_grid(path, grid) as data:
                self.assertTrue(np.array_equal(data.crop(8, 35, 38), values[0]))
                self.assertTrue(np.array_equal(data.crop(9, 35, 38), values[1]))
                self.assertFalse(data.crop(0, 0, 36).any())

    def test_writer_rejects_overlaps_in_merged_windows(self):
        streams = [[(3, np.array([[3, 5, 8]]))], [(3, np.array([[1, 4, 7]]))]]
        self.assertEqual(
            [(y, s.tolist()) for y, s in merge_rows(streams)],
            [(3, [[1, 4, 7], [3, 5, 8]])],
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            self.assertRaisesRegex(ValueError, "invalid row span"),
        ):
            write_layer(Path(directory) / "layer", Grid(8, 4, 45), merge_rows(streams))

    def test_duplicate_output_rows_are_rejected(self):
        grid = Grid(36, 18, 10.0)
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "ordered and unique"):
                write_layer(
                    Path(directory) / "layer",
                    grid,
                    [(3, np.array([(1, 2, 700)])), (3, np.array([(2, 3, 700)]))],
                )
