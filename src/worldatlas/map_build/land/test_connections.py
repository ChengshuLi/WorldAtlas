import tempfile
import unittest
from pathlib import Path

import numpy as np

from worldatlas.map_build.core.component_builder import build_components
from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import patch_rows, write_layer
from worldatlas.map_build.core.rle import open_grid
from worldatlas.map_build.land.connections import (
    assign_connected_components,
    connected_queries,
)
from worldatlas.map_build.land.reference_index import build_reference_index


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        grid = Grid(36, 18, 10.0)
        codes = np.ones((18, 36), dtype=np.uint32)
        codes[8, [1, 3, 5, 7, 9, 11]] = 17
        starting = np.zeros_like(codes)
        starting[8, 1] = 81
        starting[8, 11] = 42
        member = np.ones_like(codes)
        member[8, 6] = 0
        for name, arr in [
            ('physical', codes),
            ('starting', starting),
            ('member', member),
        ]:
            write_layer(root / name, grid, patch_rows(arr, grid.bounds, grid))
        build_components(
            grid, root / 'physical', root / 'components', included_cell_code=17
        )
        self.cg = self.enterContext(ComponentGrid(root / 'components', grid))
        self.keys = [self.cg.component_id_at_cell(x, 8) for x in (3, 5, 7, 9)]
        self.start = self.enterContext(open_grid(root / 'starting', grid))
        self.member = self.enterContext(open_grid(root / 'member', grid))
        self.index = build_reference_index(
            [(8, np.array([[1, 2, 81], [11, 12, 42]], dtype='u4'))],
            root / 'index',
            tile_side_cells=8,
        )

    def test_search_full_group_and_keep_original_ids(self):
        links = np.array([[5, 8, 7, 8], [7, 8, 9, 8]], dtype='u4')
        links = np.vstack([links, links[:, [2, 3, 0, 1]]])
        original = self.cg.runs.copy()
        ids, owners = assign_connected_components(
            self.cg, self.index, set(self.keys), links, None, self.start
        )
        self.assertEqual(ids.tolist(), self.keys)
        self.assertEqual(owners.tolist(), [81, 42, 42, 42])
        np.testing.assert_array_equal(original, self.cg.runs)
        # A link through another parent's gap cannot group the two sides.
        ids, owners = assign_connected_components(
            self.cg, self.index, set(self.keys), links, self.member, self.start
        )
        self.assertEqual(owners.tolist(), [81, 81, 42, 42])

    def test_one_known_bank_and_conflicting_banks(self):
        links = np.array([[x, 8, x + 2, 8] for x in (1, 3, 5, 7, 9)], dtype='u4')
        links = np.vstack(
            [links[0, [2, 3, 0, 1]], links[1:-1], links[1:-1, [2, 3, 0, 1]], links[-1]]
        )
        _, owners = assign_connected_components(
            self.cg, self.index, set(self.keys), links[:-1], None, self.start
        )
        self.assertEqual(owners.tolist(), [81] * 4)
        _, owners = assign_connected_components(
            self.cg, self.index, set(self.keys), links, None, self.start
        )
        self.assertEqual(owners.tolist(), [81, 81, 42, 42])
        groups, banks, follows = connected_queries(
            self.cg, links[1:], None, self.start, set(self.keys)
        )
        self.assertFalse(follows)
        self.assertFalse(groups)
        self.assertEqual(banks, dict.fromkeys(self.keys, 42))

    def test_tip_follows_mixed_island_without_changing_its_search(self):
        links = np.array([[3, 8, 5, 8], [5, 8, 3, 8], [5, 8, 7, 8]], dtype='u4')
        _, owners = assign_connected_components(
            self.cg, self.index, set(self.keys), links, None, self.start
        )
        self.assertEqual(owners.tolist(), [42, 42, 42, 42])
        # An independent attachment at the other end contradicts that choice.
        _, owners = assign_connected_components(
            self.cg,
            self.index,
            set(self.keys),
            np.vstack([links, [3, 8, 1, 8]]),
            None,
            self.start,
        )
        self.assertEqual(owners.tolist(), [81, 81, 42, 42])

    def test_missing_assignments_and_unrelated_links(self):
        query = self.keys[0]
        links = np.array(
            [
                [0, 8, 1, 8],
                [3, 8, 3, 8],
                [7, 8, 9, 8],
                [3, 8, 5, 8],
                [3, 8, 4, 8],
                [1, 20, 3, 20],
            ],
            dtype='u4',
        )
        groups, banks, follows = connected_queries(
            self.cg, links, self.member, self.start, {query}
        )
        self.assertEqual(groups, {query: query})
        self.assertEqual(banks, {})
        self.assertFalse(follows)
