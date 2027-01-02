"""Check that map codes preserve ownership and physical class."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import write_layer
from worldatlas.map_build.core.rle import open_grid
from worldatlas.map_build.division.encoding import encode


class MapEncodingTests(unittest.TestCase):
    def test_land_and_water_need_distinct_codes_for_the_same_owner(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            grid = Grid(4, 2, 90)
            physical = root / "physical"
            owners = root / "owners"
            write_layer(physical, grid, [
                (0, np.array([(0, 2, 17), (2, 4, 1)])),
                (1, np.array([(0, 4, 1)])),
            ])
            write_layer(owners, grid, [(0, np.array([(0, 4, 17)]))])
            map_codes = {(17, "land"): 80, (17, "water"): 320}
            for invalid, missing_class in (({}, "land"), ({(17, "land"): 80}, "water")):
                with self.subTest(missing_class=missing_class):
                    output = root / f"missing-{missing_class}"
                    with self.assertRaises(ValueError) as error:
                        encode(grid, physical, owners, invalid, output)
                    self.assertEqual(
                        str(error.exception),
                        f"row 0 has no map code for entity 17 ({missing_class})",
                    )
            output = root / "final"
            self.assertEqual(
                encode(grid, physical, owners, map_codes, output)["counts"],
                {"80": 2, "320": 2},
            )
            with open_grid(output, grid) as encoded:
                self.assertEqual(encoded.stored_rows, range(1))
                np.testing.assert_array_equal(encoded.row(0)[1], [80, 320])
                np.testing.assert_array_equal(encoded.row(1)[1], [0])
