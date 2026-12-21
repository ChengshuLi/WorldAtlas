"""Check narrow channels independently of map codes and line direction."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import numpy as np
import shapely as shp

from worldatlas.map_build.core.grid import Grid
from worldatlas.map_build.core.layers import write_layer
from worldatlas.map_build.core.rle import open_grid
from worldatlas.map_build.division.channels import (
    Channel,
    _nearer_bank,
    channel_banks,
    compare_banks,
)
from worldatlas.map_build.division.contracts import CompiledDivision
from worldatlas.map_build.division.engine import ParentDivision
from worldatlas.map_build.division.shores import ShoreGeometry
from worldatlas.map_build.execution.runtime import Checkpoints
from worldatlas.map_build.execution.timing import Timing
from worldatlas.map_build.physical.land_tiles import LandSources


class ChannelTests(TestCase):
    def setUp(self):
        self.grid = Grid(360, 180, 1)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        self.sources = LandSources(root / 'tiles.npz', [], None)
        np.savez(self.sources.index_path, **{'0': np.array([1])})
        self.coast = np.array([shp.box(-180, -90, 180, 90)])

    def grid_from(self, name, rows):
        write_layer(self.root / name, self.grid, iter(rows))
        return self.enterContext(open_grid(self.root / name, self.grid))

    def banks(self, physical, owners, lines, water):
        features = [
            dict(id=str(i), geometry=shp.geometry.mapping(line))
            for i, line in enumerate(lines)
        ]
        with patch.object(
            LandSources, 'polygons', return_value=(self.coast, shp.STRtree(water))
        ):
            return channel_banks(physical, owners, features, self.sources)

    def test_bank_and_cross_section_must_agree(self):
        ch = Channel(180, 89, -1, 0, 2, 1)
        west = shp.box(-1, -1, 0.4, 2)
        east = shp.box(1, -1, 2, 2)

        def prefers(*shapes):
            return _nearer_bank(self.grid, ch, np.array(shapes))

        # An island outside this section contributes an empty intersection.
        self.assertTrue(prefers(west, east, shp.box(0.6, 1, 0.7, 1.2)))
        self.assertFalse(prefers(west, east, shp.box(0.51, 0.51, 0.6, 0.6)))
        self.assertFalse(prefers(west, east, shp.box(0.6, 0, 0.8, 1)))
        self.assertFalse(prefers(west, shp.box(0.6, -1, 1, 2)))
        self.assertFalse(prefers(shp.box(-1, -1, 0, 2), east))
        self.assertFalse(prefers(shp.box(-1, -1, 0.55, 2), east))
        self.assertFalse(prefers(west.union(east).union(shp.box(-1, -1, 2, 0))))

    def test_vertical_channel_and_crossings_on_both_sides(self):
        physical = self.grid_from(
            'physical',
            [(88, [(180, 181, 17)]), (89, [(180, 181, 1)]), (90, [(180, 181, 17)])],
        )
        owners = self.grid_from('land', [(88, [(180, 181, 9)]), (90, [(180, 181, 1)])])
        river = [shp.box(-1, -0.3, 2, 0.6)]
        line = shp.LineString([(-1, 0.1), (2, 0.1)])
        expected = {89: [Channel(180, 89, 0, -1, 9, 1)]}
        self.assertEqual(self.banks(physical, owners, [line], river), expected)
        self.assertEqual(
            self.banks(physical, owners, [line.reverse()], river), expected
        )
        self.assertEqual(
            self.banks(physical, owners, [line], [shp.box(-1, 0.35, 2, 1.15)]), {}
        )
        crossing = shp.LineString([(-1, 0.7), (2, 0.7)])
        self.assertEqual(self.banks(physical, owners, [line, crossing], river), {})
        self.assertEqual(self.banks(physical, physical, [line], river), {})

    def test_masks_and_ambiguous_bends(self):
        cross = [(179, 180, 17), (180, 181, 1), (181, 182, 17)]
        physical = self.grid_from(
            'physical',
            [(0, cross), (88, [(180, 181, 17)]), (89, cross), (90, [(180, 181, 17)])],
        )
        owners = self.grid_from(
            'land',
            [
                (0, [(179, 180, 8), (181, 182, 6)]),
                (88, [(180, 181, 8)]),
                (89, [(179, 180, 8), (181, 182, 6)]),
                (90, [(180, 181, 5)]),
            ],
        )
        lines = [
            shp.LineString([(1, -1), (1, 90)]),
            shp.LineString([(0, 0.1), (2, 0.1)]),
            shp.LineString([(5, 89), (7, 89)]),
        ]
        # The northwest bank faces two different owners. Neither axis takes priority.
        river = [shp.box(0.4, -1, 1.2, 2), shp.box(-1, -0.3, 2, 0.6)]
        with patch(
            'worldatlas.map_build.division.channels._nearer_bank', return_value=True
        ):
            self.assertEqual(self.banks(physical, owners, lines, river), {})

    def test_adjacent_banks_on_either_side_of_the_longitude_seam(self):
        physical = self.grid_from(
            'physical', [(89, [(0, 1, 1), (1, 2, 17), (359, 360, 17)])]
        )
        owners = self.grid_from('land', [(89, [(1, 2, 5), (359, 360, 4)])])
        line = shp.LineString([(180, -1), (180, 2)])
        water = [shp.box(179.9, -2, 180, 3), shp.box(-180, -2, -179.4, 3)]
        self.assertEqual(
            self.banks(physical, owners, [line], water),
            {89: [Channel(0, 89, 1, 0, 5, 4)]},
        )

    def test_eligibility_and_coastal_limit(self):
        c = Channel(180, 89, -1, 0, 2, 1)
        for first, owner, ids, band, result in [
            (181, 1, [1, 2], None, 1),
            (180, 3, [1, 2, 3], None, 3),
            (180, 1, [1], None, 1),
            (180, 1, [1, 2], 10, 1),
            (180, 1, [1, 2], 120000, 2),
            (180, 1, [1, 2], None, 2),
        ]:
            arr = np.array([[owner]])
            compare_banks(self.grid, {89: [c]}, arr, first, 89, ids, band)
            self.assertEqual(arr.item(), result)

    def test_division_uses_both_banks_and_records_boundary_for_reuse(self):
        root = self.root
        grid = self.grid
        phys = self.grid_from(
            'physical',
            [
                (
                    row,
                    [
                        (0, 179, 1),
                        (179, 180, 17),
                        (180, 181, 1),
                        (181, 182, 17),
                        (182, 360, 1),
                    ]
                    if row == 89
                    else [(0, 360, 1)],
                )
                for row in range(grid.height)
            ],
        )
        self.grid_from('owners', [(89, [(179, 180, 9), (181, 182, 1)])])
        line = dict(
            id='river', geometry=shp.geometry.mapping(shp.LineString([(1, -1), (1, 2)]))
        )
        rule = dict(
            id='mainland',
            operation='divide_area',
            physical_class='land',
            unit='cell',
            features=dict(scope_landmass=[{}], boundary_line=[line]),
        )
        timing = Timing(root / 'events.jsonl')
        self.addCleanup(timing.close)
        context = ParentDivision(
            0,
            grid,
            root / 'physical',
            root / 'work',
            division_workers=1,
            compiled=CompiledDivision(
                {i: dict(physical_class='mixed') for i in (1, 9)}, [rule]
            ),
            shared_reuse_inputs={},
            saved_rule_group_receipts={},
            checkpoints=Checkpoints(root / 'checkpoints', 'test'),
            timing=timing,
            get_physical_shore_geometry=lambda: ShoreGeometry(phys),
            empty_ownership_directory=root / 'owners',
            temporary_directory=root / 'temp',
        )
        self.addCleanup(context.close)
        water = dict(
            id='water',
            operation='nearest_water',
            unit='cell',
            physical_class='water',
            unassigned_only=True,
            features={},
            targets=[],
        )
        with (
            patch.object(context, 'land_sources', return_value=self.sources),
            patch.object(
                LandSources,
                'polygons',
                return_value=(self.coast, shp.STRtree([shp.box(0.4, -2, 1.2, 3)])),
            ),
        ):
            context.run_rule_group('nearest-water', [water])
        with open_grid(context.current_ownership_directory, grid) as layer:
            self.assertEqual(layer.crop(89, 179, 182).tolist(), [9, 9, 1])
