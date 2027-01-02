"""Exercise source cuts, island references and inherited parent footprints."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

import numpy as np
import shapely as shp

from worldatlas.map_build.core.component_grid import ComponentGrid
from worldatlas.map_build.core.grid import Grid, GridWindow
from worldatlas.map_build.core.layers import patch_rows, write_layer
from worldatlas.map_build.core.partition import split_grid_line
from worldatlas.map_build.core.rle import open_grid
from worldatlas.map_build.division.contracts import CompiledDivision
from worldatlas.map_build.division.engine import ParentDivision, execute_rule
from worldatlas.map_build.division.land_faces import (
    LandCut,
    _parent_area,
    _parent_land,
    _parent_tile_bands,
    cut_landmasses,
    label_faces,
    marine_cell_rows,
    scoped_components,
)
from worldatlas.map_build.division.scope import Scope
from worldatlas.map_build.division.shores import ShoreGeometry
from worldatlas.map_build.execution.runtime import Checkpoints, RunLock
from worldatlas.map_build.execution.timing import Timing
from worldatlas.map_build.physical.components import pack_tiles
from worldatlas.map_build.physical.land_tiles import (
    LANDMASS_ARCHIVE,
    SOURCE_INDEX,
    LandSources,
    _TileReader,
    index_tile_sources,
    save_tile,
)
from worldatlas.map_build.physical.land_topology import Borders, LandTile, WindowIndex, label_land
from worldatlas.map_build.test_support import physical_mask, write_test_coastline
from worldatlas.shared.files import pin_file


def feature(geometry):
    return dict(id="source", geometry=shp.geometry.mapping(geometry))


def sample_cut(cut, land, grid, tile):
    parts, contacts, ties = cut(land, grid, tile)
    mask = physical_mask(grid, tile, [land])
    return parts, contacts, label_land(parts, grid, tile, mask, ties)


class LandFacesTests(TestCase):
    def setUp(self):
        self.grid = grid = Grid(360, 180, 1)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name)
        # A river cuts a single landmass in two, plus a separate islet.
        self.land = land = [shp.box(-60, -4, -44, 6), shp.box(-42, -2, -41, -1)]
        river = shp.box(-56, -5, -55, 7)
        self.tile = tile = grid.bounds
        for name, holes in (('landmass', []), ('dry-land', [river])):
            labels, count, borders = LandTile(grid, tile, shp.STRtree(land)).components(
                shp.STRtree(holes), mask=physical_mask(grid, tile, land, holes)
            )
            save_tile(root / f'{name}-0.npz', labels, count, borders)
        (root / 'components').mkdir()
        pack_tiles(root, [0], root / 'components')
        physical = np.where(labels, 17, 1)
        write_layer(root / 'physical', grid, patch_rows(physical, grid.bounds, grid))
        write_layer(root / 'empty', grid, ())
        self.timing = timing = Timing(root / 'timing.jsonl')
        self.addCleanup(timing.close)
        self.lock = RunLock(root / 'lock')
        self.addCleanup(self.lock.close)
        self.sources = write_test_coastline(root, grid, land, timing, self.lock)
        work = root / 'work'
        work.mkdir()
        checkpoints = Checkpoints(root / 'checkpoints', 'test')
        checkpoints.source_checks.mkdir(parents=True)
        self.context = ParentDivision(
            0,
            grid,
            root / 'physical',
            work,
            rule_workers=1,
            tile_workers=1,
            compiled=CompiledDivision(
                {i: dict(physical_class='land') for i in (11, 12)}, []
            ),
            shared_reuse_inputs={'land_owner_order': [11, 12]},
            saved_rule_group_receipts={},
            checkpoints=checkpoints,
            timing=timing,
            get_physical_shore_geometry=lambda: ShoreGeometry(
                self.context.full_physical_grid
            ),
            empty_ownership_directory=root / 'empty',
            temporary_directory=root / 'temp',
        )
        self.addCleanup(self.context.close)
        self.left = feature(shp.Point(-59.5, 1.5))
        self.right = feature(shp.Point(-45.5, 1.5))
        self.rule = dict(
            id='cut',
            operation='divide_area',
            unit='cell',
            unassigned_only=False,
            physical_class='land',
            features=dict(
                scope_landmass=[self.left],
                boundary_line=[feature(shp.LineString([(-52, -5), (-52, 7)]))],
            ),
            targets=[
                dict(entity_id=i, point=f['geometry'])
                for i, f in [(11, self.left), (12, self.right)]
            ],
        )

    def test_merge_rejects_a_snapshot_changed_after_the_land_cut(self):
        prepare = self.context.prepare_group_claims

        def change_snapshot(*args, **kwargs):
            claims = prepare(*args, **kwargs)
            # Replace the empty grid with a valid one that already owns the islet.
            snapshot = self.context.current_ownership_directory
            snapshot.rename(self.root / "original")
            write_layer(snapshot, self.grid, [(91, np.array([(138, 139, 11)]))])
            return claims

        with (
            patch.object(self.context, "prepare_group_claims", change_snapshot),
            self.assertRaisesRegex(ValueError, "checkpoint/input hash mismatch"),
        ):
            self.context.run_rule_group("explicit", [self.rule])

    def test_cut_on_tile_edge_and_use_both_shores(self):
        root = self.root
        result = execute_rule(self.context, self.rule, root / 'empty', root / 'cut')
        with open_grid(result['directory'], self.grid) as owned:
            self.assertEqual(
                owned.crop(88, 120, 137).tolist(),
                [11] * 4 + [0] + [11] * 3 + [12] * 8 + [0],
            )
            self.assertEqual(owned.crop(91, 138, 139).tolist(), [0])
        nearest = dict(
            id='nearest',
            operation='nearest_land',
            physical_class='land',
            unit='component',
            unassigned_only=True,
            targets=[],
        )
        # The same western point selects only the west bank as a component.
        # As a landmass it also includes the east bank, closer to the islet.
        for role, owner in (("reference_component", 11), ("reference_landmass", 12)):
            with self.subTest(role=role):
                claim = execute_rule(
                    self.context, dict(nearest, features={role: [self.left]}),
                    result['directory'], root / role,
                )
                with open_grid(claim['directory'], self.grid) as owned:
                    self.assertEqual(owned.crop(91, 138, 139).tolist(), [owner])

    def test_component_majority_uses_the_same_cut_across_a_river(self):
        # The west label reaches six of the east bank's eleven columns
        # across the river. Only the final assignment depends on the unit.
        features = dict(
            scope_component=[self.left, self.right],
            boundary_line=[feature(shp.LineString([(-49, -5), (-49, 7)]))],
        )
        for unit, east in [('cell', [11] * 6 + [12] * 5), ('component', [11] * 11)]:
            with self.subTest(unit=unit):
                rule = dict(self.rule, features=features, unit=unit)
                result = execute_rule(
                    self.context, rule, self.root / 'empty', self.root / unit
                )
                with open_grid(result['directory'], self.grid) as owned:
                    self.assertEqual(
                        owned.crop(88, 120, 136).tolist(), [11] * 4 + [0] + east
                    )

    def test_cut_preserves_a_shore_centre_away_from_the_dividing_line(self):
        # A new vertex where the cut meets the coast changes the rounding
        # of the diagonal edge through cell (42, 82), several cells away.
        triangle = shp.Polygon([(-82, 66), (-156, -12), (-169, 54)])
        source = self.root / 'land.geojson'
        geo = json.loads(source.read_text())
        geo['features'][0]['geometry'] = shp.geometry.mapping(triangle)
        source.write_text(json.dumps(geo))
        land = [triangle, self.land[1]]
        labels, count, edges = LandTile(
            self.grid, self.tile, shp.STRtree(land)
        ).components(None, mask=physical_mask(self.grid, self.tile, land))
        self.assertTrue(labels[82, 42])
        save_tile(self.root / '0.npz', labels, count, edges)
        with ZipFile(self.root / 'components/landmass.zip', 'w') as archive:
            archive.write(self.root / '0.npz', '0.npz')
        line = feature(shp.LineString([(-139, -40), (-130, 84)]))
        cut_landmasses(
            self.grid,
            self.sources,
            self.context.membership_grid,
            [line],
            [],
            self.root / 'faces',
            components=self.root / 'components',
        )
        with ComponentGrid(self.root / 'faces', self.grid) as faces:
            west = faces.component_id_at_cell(41, 82)
            self.assertIsNotNone(west)
            self.assertEqual(faces.component_id_at_cell(42, 82), west)
            self.assertNotEqual(faces.component_id_at_cell(53, 55), west)

    def test_short_date_line_crossing_never_cuts_distant_land(self):
        for key, path in [
            ("east", shp.LineString([(179, 0), (-179, 0)])),
            ("west", shp.LineString([(-179, 0), (179, 0)])),
            (
                "split",
                shp.MultiLineString([[(179, 0), (180, 0)], [(-180, 0), (-179, 0)]]),
            ),
        ]:
            with self.subTest(direction=key):
                features = self.rule["features"]
                lines = [*features["boundary_line"], feature(path)]
                rule = dict(self.rule, features=dict(features, boundary_line=lines))
                result = execute_rule(
                    self.context, rule, self.root / "empty", self.root / key
                )
                with open_grid(result["directory"], self.grid) as owned:
                    self.assertEqual(
                        owned.crop(91, 120, 136).tolist(),
                        [11] * 4 + [0] + [11] * 3 + [12] * 8,
                    )

    def test_diagonal_centre_hit_survives_a_rounded_date_line_crossing(self):
        # The line hits (-179.5, 0.5) exactly. Its crossing at 180 degrees
        # has latitude -20/3, which cannot be represented exactly as a float.
        path = [(179, -21), (-178, 22)]
        land = shp.box(-180, -20, -160, 20)
        for points in (path, path[::-1]):
            lines = split_grid_line(shp.LineString(points), self.grid)
            cut = LandCut(self.grid, np.array(lines), [], self.root)
            _, _, labels = sample_cut(cut, land, self.grid, self.tile)
            # The segment slopes east going north. Immediately south of the
            # centre is the eastern face, even when the path is reversed.
            self.assertEqual(labels[89, 0], labels[89, 1])
            self.assertNotEqual(labels[89, 0], labels[88, 0])

    def test_date_line_split_keeps_existing_centre_vertices_once(self):
        path = [(178, -2), (179.5, -1.5), (-179.5, 0.5)]
        parts = split_grid_line(shp.LineString(path), self.grid)
        self.assertEqual(
            [list(line.coords) for line in parts],
            [path[:2] + [(180, -0.5)], [(-180, -0.5), path[-1]]],
        )

    def test_water_row_can_connect_landmass_above_all_dry_components(self):
        # The river separates two dry pieces. The cut stops just below
        # the lake, leaving a connection across the top of the landmass.
        river = shp.box(-56, -5, -55, 7)
        lake = shp.box(-60, 5, -44, 6)
        labels, count, edges = LandTile(
            self.grid, self.tile, shp.STRtree(self.land)
        ).components(
            shp.STRtree([river, lake]),
            mask=physical_mask(self.grid, self.tile, self.land, [river, lake]),
        )
        save_tile(self.root / "0.npz", labels, count, edges)
        with ZipFile(self.root / "components/dry-land.zip", "w") as archive:
            archive.write(self.root / "0.npz", "0.npz")
        rule = dict(
            self.rule,
            unit="component",
            features=dict(
                scope_landmass=[self.left],
                boundary_line=[feature(shp.LineString([(-55.5, -5), (-55.5, 5)]))],
            ),
            targets=[self.rule["targets"][0]],
        )
        result = execute_rule(
            self.context, rule, self.root / "empty", self.root / "lake"
        )
        with open_grid(result["directory"], self.grid) as owned:
            self.assertEqual(owned.crop(84, 120, 136).tolist(), [0] * 16)
            self.assertEqual(
                owned.crop(85, 120, 136).tolist(), [11] * 4 + [0] + [11] * 11
            )

    def test_each_parent_strip_skips_gaps_and_recognizes_complete_edge_tiles(self):
        grid = Grid(10, 5, 36)
        mask = np.zeros((5, 10), np.uint32)
        mask[:2, 1:] = 1
        mask[-1, 8:] = 1
        directory = self.root / "strips"
        write_layer(directory, grid, patch_rows(mask, grid.bounds, grid))
        windows = list(grid.bounds.tiles(2))
        with (
            open_grid(directory, grid) as parent,
            patch("worldatlas.map_build.division.land_faces.TILE_SIDE", 2),
        ):
            bands = list(_parent_tile_bands(parent, {0, 1, 3, 5, 14}, windows))
        self.assertEqual([rows for rows, _ in bands], [[0, 1], [2, 3], [4]])
        self.assertEqual([list(tiles) for _, tiles in bands], [[0, 1, 3], [], [14]])
        tiles = {key: spans for _, band in bands for key, spans in band.items()}
        np.testing.assert_array_equal(tiles[0], [[0, 1], [1, 1], [2, 2]])
        for key in (1, 3, 14):
            self.assertIsNone(tiles[key])

    def test_marine_mask_uses_only_original_land_cells_inside_parent(self):
        grid = Grid(12, 6, 30)
        member = np.zeros((6, 12), np.uint32)
        member[0, 1:7] = 1
        # The middle band has no land tiles, including at the date line.
        member[2:, [0, 11]] = 1
        directory = self.root / "marine-parent"
        write_layer(directory, grid, patch_rows(member, grid.bounds, grid))
        archive = self.root / LANDMASS_ARCHIVE
        with ZipFile(archive, "w") as saved:
            for key in (0, 1, 3, 12):
                path = self.root / f"{key}.npz"
                save_tile(path, np.array([[1, 0], [0, 0]], np.uint32),
                          1, Borders([], [], [], []))
                saved.write(path, path.name)
        with (
            open_grid(directory, grid) as parent,
            patch("worldatlas.map_build.division.land_faces.TILE_SIDE", 2),
        ):
            actual = np.zeros_like(member)
            for y, ends, codes in marine_cell_rows(parent, archive):
                actual[y] = np.repeat(codes, np.diff(np.r_[0, ends]))
        member[0, [2, 6]] = 0
        member[4, 0] = 0
        np.testing.assert_array_equal(actual, member)

    def test_parent_rectangles_never_fill_a_gap_or_join_separate_spans(self):
        spans = np.array([[86, 87, 89, 89], [120, 120, 120, 124], [123, 123, 123, 126]])
        expected = shp.union_all(
            [shp.box(-60, 2, -57, 4), shp.box(-60, 0, -57, 1), shp.box(-56, 0, -54, 1)]
        )
        self.assertTrue(_parent_area(self.grid, spans).equals(expected))

    def test_offshore_parent_edge_reuses_river_banks_but_still_cuts_land(self):
        mask = np.zeros((180, 360), np.uint32)
        mask[80:100, 110:150] = 1
        write_layer(
            self.root / 'parent',
            self.grid,
            patch_rows(mask, self.grid.bounds, self.grid),
        )
        dry = self.root / 'dry'
        coast = self.root / 'coast'
        with open_grid(self.root / 'parent', self.grid) as parent:
            with patch.object(_TileReader, 'water_index', side_effect=AssertionError):
                scoped_components(
                    self.grid, self.sources._replace(water=self.fail), parent, dry
                )
                scoped_components(self.grid, self.sources, parent, coast)
            self.assertEqual(list((dry / 'clipped').iterdir()), [])
            with ComponentGrid(dry, self.grid) as components:
                self.assertEqual(
                    sorted(components.cell_counts_by_component.values()), [1, 40, 110]
                )
                self.assertIsNone(components.component_id_at_cell(124, 86))
            cut_landmasses(
                self.grid,
                self.sources,
                parent,
                [feature(shp.LineString([(-52, -5), (-52, 7)]))],
                [],
                self.root / 'inland',
                components=coast,
            )
        with ComponentGrid(self.root / 'inland', self.grid) as faces:
            self.assertEqual(
                sorted(faces.cell_counts_by_component.values()), [1, 80, 80]
            )

    def test_parent_edge_can_cut_a_bridge_without_excluding_any_land_centre(self):
        # The bridge in row 89 is north of the row's cell centres.
        bridge = shp.union_all(
            [
                shp.box(-60, 0, -57, 3),
                shp.box(-57, 0.7, -54, 0.8),
                shp.box(-54, 0, -51, 3),
            ]
        )
        mask = np.ones((180, 360), np.uint32)
        mask[89, 124] = 0
        write_layer(
            self.root / 'gap', self.grid, patch_rows(mask, self.tile, self.grid)
        )
        labels, count, borders = LandTile(
            self.grid, self.tile, shp.STRtree([bridge])
        ).components(None, mask=physical_mask(self.grid, self.tile, [bridge]))
        self.assertEqual(count, 1)
        self.assertEqual(labels[89, 124], 0)
        save_tile(self.root / 'bridge.npz', labels, count, borders)
        with ZipFile(self.root / 'components' / 'landmass.zip', 'w') as archive:
            archive.write(self.root / 'bridge.npz', '0.npz')
        with (
            open_grid(self.root / 'gap', self.grid) as parent,
            patch.object(
                _TileReader, 'coastline_polygons', return_value=np.array([bridge])
            ),
        ):
            scoped_components(self.grid, self.sources, parent, self.root / 'banks')
        with ComponentGrid(self.root / 'banks', self.grid) as components:
            self.assertEqual(
                sorted(components.cell_counts_by_component.values()), [9, 9]
            )

    def test_water_only_part_of_a_coastal_tile_drops_all_land(self):
        mask = np.zeros((180, 360), np.uint32)
        mask[10:20, 10:20] = 1
        write_layer(
            self.root / 'sea', self.grid, patch_rows(mask, self.grid.bounds, self.grid)
        )
        with open_grid(self.root / 'sea', self.grid) as parent:
            scoped_components(self.grid, self.sources, parent, self.root / 'offshore')
        with ComponentGrid(self.root / 'offshore', self.grid) as components:
            self.assertEqual(components.cell_counts_by_component, {})

    def test_parent_mask_keeps_both_banks_only_inside_parent(self):
        tile = GridWindow(120, 126, 85, 87)
        # A narrow river separates components 1 and 2 without a water cell.
        labels = np.array([[1, 1, 2, 0, 3, 3], [1, 0, 2, 0, 0, 3]])
        save_tile(self.root / '7.npz', labels, 3, Borders([], [], [], []))
        path = self.root / 'tiles.zip'
        with ZipFile(path, 'w') as archive:
            archive.write(self.root / '7.npz', '7.npz')
        membership = np.array([[0, 1, 1, 1, 1, 1], [0, 0, 0, 0, 0, 0]], np.uint32)
        spans = np.array([[85], [121], [126]])
        with ZipFile(path) as archive:
            mask, _ = _parent_land(archive, 7, tile, spans)
            expanded, _ = _parent_land(
                archive, None, tile, spans, np.ones_like(labels, dtype=bool)
            )
            np.testing.assert_array_equal(expanded, membership)
        self.assertEqual(mask.tolist(), [[0, 1, 1, 0, 1, 1], [0, 0, 0, 0, 0, 0]])

    def test_parent_removes_bridge_outside_two_whole_windows(self):
        grid = self.grid
        tile = GridWindow(0, 300, 80, 85)
        # The top and bottom bars join only within the middle window.
        bridge = shp.union_all([
            shp.box(-180, 9, 120, 10), shp.box(-180, 5, 120, 6),
            shp.box(-41, 5, -40, 10),
        ])
        coast = shp.STRtree([bridge])
        record = WindowIndex(tile)
        result = LandTile(grid, tile, coast).components(
            None, mask=physical_mask(grid, tile, [bridge]), record=record
        )
        self.assertEqual(result[1], 1)
        save_tile(self.root / '0.npz', *result, record)
        # The top bar crosses three windows but belongs to one tile component.
        with np.load(self.root / '0.npz') as saved:
            rows, starts, ends, tile_ids = saved['runs']
            top = rows == 0
            np.testing.assert_array_equal(starts[top], [0, 128, 256])
            np.testing.assert_array_equal(ends[top], [128, 256, 300])
            self.assertEqual(len(np.unique(saved['window_ids'][top])), 3)
            self.assertEqual(len(np.unique(tile_ids[top])), 1)
        path = self.root / 'tiles.zip'
        with ZipFile(path, 'w') as archive:
            archive.write(self.root / '0.npz', '0.npz')
        spans = np.array([(row, x, r) for row in range(80, 85)
                          for x, r in [(0, 139), (140, 300)]]).T
        with ZipFile(path) as archive:
            mask, reuse = _parent_land(archive, 0, tile, spans)
        self.assertEqual(list(reuse), list(tile.tiles(128))[::2])
        clipped = shp.STRtree(shp.get_parts(bridge.intersection(_parent_area(grid, spans))))
        labels, count, edges = LandTile(grid, tile, clipped, reuse=reuse).components(
            None, mask=mask
        )
        self.assertEqual(count, 4)
        self.assertEqual(len(set(labels[[0, 4]][:, [0, -1]].flat)), 4)
        self.assertFalse(labels[:, 139].any())
        self.assertEqual(len(edges.west), 2)
        self.assertEqual(len(edges.east), 2)

    def test_parallel_scope_tiles_agree_across_the_seam_and_skip_empty_tiles(self):
        # Only the two ends of this strip are selected. Their shared seam
        # connects them even when different workers rasterize their polygons.
        grid = Grid(12, 3, 30)
        areas = [feature(shp.box(x, 0, x + 60, 60)) for x in (-180, 120)]
        index = self.root / SOURCE_INDEX
        np.savez(index)
        with ZipFile(self.root / "landmass.zip", "w"):
            pass
        sources = LandSources(index, [], None)
        mask = self.root / "full"
        write_layer(mask, grid, [(y, np.array([(0, grid.width, 1)])) for y in range(grid.height)])
        with (
            open_grid(mask, grid) as parent,
            patch("worldatlas.map_build.division.land_faces.TILE_SIDE", 3),
            patch("worldatlas.map_build.physical.components.TILE_SIDE", 3),
        ):
            windows = list(grid.bounds.tiles(3))
            [(_, tiles)] = _parent_tile_bands(parent, {3, 0, 2}, windows)
            self.assertEqual(list(tiles.items()), [(0, None), (2, None), (3, None)])
            for workers in (1, 2):
                out = self.root / f"tiles-{workers}"
                cut_landmasses(
                    grid,
                    sources,
                    parent,
                    [],
                    areas,
                    out,
                    components=self.root / "components",
                    workers=workers,
                )
                with ComponentGrid(out, grid) as faces:
                    self.assertEqual(faces.cell_counts_by_component, {0: 8})
                    self.assertEqual(faces.component_id_at_cell(11, 2), 0)
                    self.assertEqual(faces.component_id_at_cell(0, 2), 0)
                    self.assertIsNone(faces.component_id_at_cell(6, 2))

    def test_scope_polygon_can_extend_the_cut_beyond_the_coast(self):
        area = feature(shp.box(-64, 0, -59, 3))
        cut_landmasses(
            self.grid,
            self.sources,
            self.context.membership_grid,
            [],
            [area],
            self.root / 'extended',
            components=self.root / 'components',
        )
        with ComponentGrid(self.root / 'extended', self.grid) as faces:
            face = faces.component_id_at_cell(120, 88)
            self.assertIsNotNone(face)
            self.assertEqual(faces.component_id_at_cell(116, 88), face)
            self.assertIsNone(faces.component_id_at_cell(115, 88))

    def test_on_one_global_landmass_a_path_outside_the_parent_cannot_link_faces(self):
        root = self.root
        # The parent owns only the two arms of a U. Another parent owns the bend.
        land = shp.union_all(
            [shp.box(-60, 0, -57, 5), shp.box(-47, 0, -44, 5), shp.box(-60, -3, -44, 0)]
        )
        mask = np.zeros((180, 360), np.uint32)
        mask[85:90, 120:123] = 1
        mask[85:90, 133:136] = 1
        write_layer(
            root / 'parent', self.grid, patch_rows(mask, self.grid.bounds, self.grid)
        )
        with open_grid(root / 'parent', self.grid) as parent:
            [(_, tiles)] = _parent_tile_bands(parent, {0}, [self.tile])
            clipped = land.intersection(_parent_area(self.grid, tiles[0]))
            self.assertEqual(shp.get_num_geometries(land), 1)
            self.assertEqual(shp.get_num_geometries(clipped), 2)
            sources = self.context.land_sources(dry_land=False)
            scoped_components(self.grid, sources, parent, root / 'scoped')
            cut_landmasses(
                self.grid,
                sources,
                parent,
                [feature(shp.LineString([(-54, 0), (-54, 6)]))],
                [feature(shp.box(-61, 2, -59, 3))],
                root / 'faces',
                components=root / 'scoped',
            )
            with patch(
                "worldatlas.map_build.division.land_faces._parent_area",
                side_effect=AssertionError,
            ):
                cut_landmasses(
                    self.grid,
                    sources,
                    parent,
                    [],
                    [],
                    root / 'uncut',
                    components=root / 'scoped',
                )
        with ComponentGrid(root / 'uncut', self.grid) as retained:
            self.assertIsNone(retained.component_id_at_cell(121, 91))
            self.assertNotEqual(
                retained.component_id_at_cell(121, 88),
                retained.component_id_at_cell(134, 88),
            )
        with ComponentGrid(root / 'faces', self.grid) as faces:
            self.assertIsNone(faces.component_id_at_cell(121, 91))
            self.assertNotEqual(
                faces.component_id_at_cell(121, 88), faces.component_id_at_cell(134, 88)
            )
            with self.assertRaisesRegex(ValueError, 'conflicting land labels'):
                label_faces(faces, [(11, 121, 88), (12, 122, 88)])
            with self.assertRaisesRegex(ValueError, 'outside'):
                label_faces(faces, [(11, 121, 91)])

    def test_only_a_source_crossing_can_finish_a_cut_at_the_coast(self):
        # Move the shore into the next cell without covering its centre.
        # Both endpoints lie in that water cell, but only one reaches the sea.
        land = [shp.box(-60, -4, -43.75, 6), self.land[1]]
        coast = self.root / "coast"
        (coast / "components").mkdir(parents=True)
        sources = write_test_coastline(coast, self.grid, land, self.timing, self.lock)
        (coast / "components" / LANDMASS_ARCHIVE).hardlink_to(
            self.root / "components" / LANDMASS_ARCHIVE
        )
        for end, crosses in [(-43.8, False), (-43.7, True)]:
            out = self.root / str(end)
            cut_landmasses(
                self.grid, sources, self.context.membership_grid,
                [feature(shp.LineString([(-61, 0.3), (end, 0.3)]))],
                [], out, components=self.root / 'components',
            )
            with ComponentGrid(out, self.grid) as faces:
                labels = [(11, 121, 88), (12, 121, 91)]
                if crosses:
                    self.assertEqual(set(label_faces(faces, labels).values()), {11, 12})
                else:
                    with self.assertRaisesRegex(ValueError, 'conflicting land labels'):
                        label_faces(faces, labels)

    def test_world_joins_saved_land_tiles_without_clipping(self):
        # The tile join itself needs neither the source index nor raw polygons.
        self.sources.source_index.unlink()
        landmass = self.context.physical_component_grid("landmass")
        dry_land = self.context.physical_component_grid("land")
        # Opposite sides of the river share a landmass but are separate dry pieces.
        for layer, together in ((landmass, True), (dry_land, False)):
            west = layer.component_id_at_cell(123, 88)
            east = layer.component_id_at_cell(125, 88)
            self.assertIsNotNone(west)
            self.assertIsNotNone(east)
            self.assertEqual(west == east, together)

    def test_opening_component_grids_does_not_count_cells(self):
        with patch.object(ComponentGrid, "_count_cells") as count:
            for kind in ("landmass", "land", "water"):
                self.context.physical_component_grid(kind)
            count.assert_not_called()

    def test_unknown_component_class_cannot_select_a_landmass(self):
        with self.assertRaisesRegex(KeyError, "mixed"):
            self.context.physical_component_grid("mixed")

    def test_landmass_point_selects_both_banks_and_must_be_on_dry_land(self):
        context = self.context
        with open_grid(self.root / 'empty', self.grid) as start:
            area = Scope(
                self.rule,
                self.grid,
                context.full_physical_grid,
                context.membership_grid,
                start,
                context.physical_component_grid,
            )
            self.assertEqual(
                area.geographic_scope_spans_for_row(88), [(120, 124), (125, 136)]
            )
            self.assertEqual(len(area.components_on_landmasses([self.left])), 2)
            with self.assertRaisesRegex(ValueError, 'identify parent land'):
                area.components_on_landmasses([feature(shp.Point(-55.5, 0.5))])
            with self.assertRaisesRegex(ValueError, 'outside the grid'):
                area.components_on_landmasses([feature(shp.Point(0, -90))])

    def test_scope_polygon_adds_an_islet_without_limiting_the_landmass(self):
        for unit in ('cell', 'component'):
            rule = dict(
                self.rule,
                operation='assign_area',
                unit=unit,
                features=dict(
                    scope_landmass=[self.left], scope_area=[feature(self.land[1])]
                ),
                targets=[dict(entity_id=11, point=None)],
            )
            result = execute_rule(
                self.context, rule, self.root / 'empty', self.root / unit
            )
            with (
                self.subTest(unit=unit),
                open_grid(result['directory'], self.grid) as owned,
            ):
                self.assertEqual(
                    owned.crop(88, 120, 136).tolist(), [11] * 4 + [0] + [11] * 11
                )
                self.assertEqual(owned.crop(91, 138, 139).tolist(), [11])

    def test_cut_through_cell_centres_keeps_west_and_south_when_reversed(self):
        window = GridWindow(100, 115, 95, 108)
        coast = shp.STRtree([shp.box(-81, -21, -60, -1)])
        for line, same, other in [
            ([(-71.5, -3), (-71.5, -21)], (3, 7), (3, 9)),
            ([(-80, -8.5), (-62, -8.5)], (4, 8), (2, 8)),
        ]:
            for endpoints in (line, line[::-1]):
                cut = LandCut(self.grid, shp.linestrings([endpoints]), [], self.root)
                labels, count, _ = LandTile(self.grid, window, coast).components(
                    None,
                    mask=physical_mask(self.grid, window, coast.geometries),
                    cut=cut,
                )
                self.assertEqual(count, 2)
                self.assertEqual(labels[3, 8], labels[same])
                self.assertNotEqual(labels[3, 8], labels[other])

    def test_a_cut_one_float_either_side_of_a_centre_is_not_a_tie(self):
        window = GridWindow(170, 190, 80, 100)
        land = shp.box(-9, -9, 9, 9)
        centre = shp.Point(0.5, 0.5)
        for direction in (-np.inf, np.inf):
            p = np.nextafter(0.5, direction)
            for path in (
                [(-10, p), (10, p)],
                [(p, -10), (p, 10)],
                [(-10, -10), (p, 0.5), (10, 10)],
            ):
                for points in (path, path[::-1]):
                    with self.subTest(points=points):
                        cut = LandCut(
                            self.grid, shp.linestrings([points]), [], self.root
                        )
                        parts, _, labels = sample_cut(cut, land, self.grid, window)
                        label = labels[9, 10]
                        self.assertGreater(label, 0)
                        self.assertTrue(parts[label - 1].contains(centre))

    def test_clipping_keeps_a_diagonal_near_miss_on_its_original_side(self):
        grid = Grid(131072, 54613, 360 / 131072)
        x, y = grid.longitude(75600), grid.latitude(22000)
        window = GridWindow(75595, 75606, 21995, 22006)
        land = window.polygon(grid)
        for dx, dy in [(8, 127), (127, 8)]:
            for direction in (-np.inf, np.inf):
                # The midpoint is just above or below the centre. Clipping
                # both ends to the window can erase that difference.
                a = (x - dx * grid.step, np.nextafter(y - dy * grid.step, direction))
                b = (x + dx * grid.step, y + dy * grid.step)
                for path in ([a, b], [b, a]):
                    cut = LandCut(grid, shp.linestrings([path]), [], self.root)
                    parts, _, labels = sample_cut(cut, land, grid, window)
                    self.assertEqual(len(parts), 2)
                    self.assertNotEqual(labels[4, 5], labels[6, 5])
                    self.assertEqual(labels[5, 5], labels[6 if direction > 0 else 4, 5])

    def test_thin_face_touching_the_coast_keeps_its_full_extent(self):
        window = GridWindow(170, 190, 80, 100)
        land = shp.Polygon(
            shp.box(-9, -9, 9, 9).exterior, [shp.box(-3, -4, 3, -2).exterior]
        )
        # No float fits between these cuts. They touch only at the east end.
        y = np.nextafter(0.5, np.inf)
        paths = [[(-9, y), (9, y)], [(-9, 0.5), (9, y)]]
        for lines in (paths, paths[::-1]):
            cut = LandCut(self.grid, shp.linestrings(lines), [], self.root)
            parts, _, labels = sample_cut(cut, land, self.grid, window)
            self.assertEqual(len(parts), 3)
            self.assertEqual(min(shp.area(parts)), 9 * (y - 0.5))
            self.assertEqual(labels[12, 10], 0)

    def test_diagonal_ties_do_not_depend_on_window_edges_or_direction(self):
        land = shp.box(-179, -83, 75, 89)
        for start, end in [(-53, -28), (-32, -147), (-2, -177)]:
            points = [(start, 90), (end, -85)]
            for left in [0, 32]:
                window = GridWindow(left, 256, 0, 175)
                for path in [points, points[::-1]]:
                    line = shp.LineString(path)
                    labels, count, _ = LandTile(
                        self.grid, window, shp.STRtree([land])
                    ).components(
                        None,
                        mask=physical_mask(self.grid, window, [land]),
                        cut=LandCut(self.grid, np.array([line]), [], self.root),
                    )
                    self.assertEqual(count, 2)
                    # Evaluate the original line at half-integer centres
                    # with integers. A tie takes the side immediately south.
                    y, x = np.nonzero(labels)
                    a = (2 * (x + left) + 1 - 2 * (start + 180)) * 175
                    b = (end - start) * (2 * y + 1)
                    west = (a < b) | ((a == b) & (end > start))
                    np.testing.assert_array_equal(labels[y, x] == labels[1, 1], west)

    def test_centre_ties_when_no_float_fits_between_two_cuts(self):
        window = GridWindow(170, 190, 80, 100)
        land = shp.box(-9, -9, 9, 9)
        below = np.nextafter(0.5, -np.inf)
        # The gap widens away from the centre. Each test point is well
        # inside the middle face, even at the narrowest spacing.
        paths = np.array([
            [(-10, 0.5), (0.5, 0.5), (10, 0.5)],
            [(-10, -5), (0.5, below), (10, -5)],
        ])
        for lines, interior in ((paths, (4, 0)), (paths[:, :, ::-1], (0, 4))):
            for ordered in (lines, lines[::-1, ::-1]):
                cut = LandCut(self.grid, shp.linestrings(ordered), [], self.root)
                parts, _, labels = sample_cut(cut, land, self.grid, window)
                self.assertEqual(len(parts), 3)
                self.assertTrue(parts[labels[9, 10] - 1].contains(shp.Point(interior)))

    def test_a_converging_cut_cannot_hide_the_face_just_south_of_a_centre(self):
        # The sloping edge approaches the horizontal cut from below. At
        # (0.5, 0.5) its latitude rounds to 0.5, but it meets the cut only
        # at x = 1.5. A probe between the two edges would skip this wedge.
        paths = [
            [(-10, 0.5), (10, 0.5)],
            [(-10, -6), (-0.5, np.nextafter(0.5, -np.inf)), (1.5, 0.5)],
        ]
        window = GridWindow(170, 190, 80, 100)
        for lines in (paths, [p[::-1] for p in reversed(paths)]):
            cuts = np.array([shp.LineString(p) for p in lines])
            cut = LandCut(self.grid, cuts, [], self.root)
            _, _, labels = sample_cut(cut, shp.box(-9, -9, 9, 9), self.grid, window)
            self.assertEqual(labels[9, 10], labels[10, 3])
            self.assertNotEqual(labels[9, 10], labels[10, 10])

    def test_centre_tie_at_the_edge_of_a_hole(self):
        window = GridWindow(170, 190, 80, 100)
        # The outer face also surrounds the centre. Its hole must cancel
        # that crossing so only the narrow band between the rings wins.
        outer = shp.box(-5, -5, 5, 0.5).exterior
        inner = shp.box(-2, -2, 2, np.nextafter(0.5, -np.inf)).exterior
        cut = LandCut(self.grid, np.array([outer, inner]), [], self.root)
        parts, _, labels = sample_cut(cut, shp.box(-9, -9, 9, 9), self.grid, window)
        self.assertEqual(len(parts), 3)
        self.assertTrue(parts[labels[9, 10] - 1].contains(shp.Point(3, 0)))

    def test_centre_at_junction_stays_within_the_nearest_faces(self):
        window = GridWindow(170, 190, 80, 100)
        # The diagonal meets a vertical boundary at (0.5, 0.5). Nearby
        # cuts limit how far south and west the selected face extends.
        paths = [
            [(-10, -10), (10, 10)],
            [(0.5, 0.5), (0.5, -10)],
            [(-10, 0.4), (10, 0.4)],
            [(0.3, -10), (0.3, 10)],
        ]
        cut = LandCut(self.grid, shp.linestrings(paths), [], self.root)
        land = shp.box(-9, -9, 9, 9)
        parts, _, labels = sample_cut(cut, land, self.grid, window)
        self.assertTrue(parts[labels[9, 10] - 1].contains(shp.Point(0.48, 0.45)))

    def test_crossing_cuts_match_the_sides_of_the_original_lines(self):
        # Straight cuts across a rectangle put two cells together exactly
        # when their centres lie on the same side of every line.
        land = shp.box(-53, -49, -33, -33)
        paths = [
            [(-60, -47), (-26, -35)],
            [(-55, -30), (-31, -52)],
            [(-43.5, -25), (-43.5, -55)],
            [(-53, -40.5), (-33, -40.5)],
        ]
        # Shift the window origin so the same land spans one or four tiles.
        for window in (GridWindow(124, 147, 120, 139), GridWindow(8, 147, 4, 139)):
            mask = physical_mask(self.grid, window, [land])
            rows, cols = np.nonzero(mask)
            x = self.grid.longitude(window.left + cols)
            y = self.grid.latitude(window.top + rows)
            together = np.ones((len(x), len(x)), dtype=bool)
            for (x0, y0), (x1, y1) in paths:
                dx, dy = x1 - x0, y1 - y0
                cross = dx * (y - y0) - dy * (x - x0)
                # A centre on a line takes the side to the south, then west.
                side = (cross > 0) | ((cross == 0) & (dx < 0 or dx == 0 and dy > 0))
                together &= side[:, None] == side
            for lines in (paths, [path[::-1] for path in reversed(paths)]):
                labels, _, _ = LandTile(
                    self.grid, window, shp.STRtree([land])
                ).components(
                    None,
                    mask=mask,
                    cut=LandCut(self.grid, shp.linestrings(lines), [], self.root),
                )
                ids = labels[rows, cols]
                self.assertTrue(np.all(ids > 0))
                np.testing.assert_array_equal(ids[:, None] == ids, together)

    def test_lake_on_tile_edge_leaves_two_separate_land_polygons_to_cut(self):
        # The clipped lake leaves a line along the south edge from x=2
        # to x=3. The two land polygons touch only at the corner (3, 2).
        coast = shp.Polygon(
            [(0, 0), (0, 3), (3, 3), (3, 2), (6, 2), (6, 0)],
            [[(2, 1), (3, 1), (3, 2), (2, 2)]],
        )
        window = GridWindow(181, 185, 85, 89)
        lines = shp.linestrings([[(4, 0), (4, 3)]])
        labels, count, _ = LandTile(
            self.grid, window, shp.STRtree([coast])
        ).components(
            None,
            mask=physical_mask(self.grid, window, [coast]),
            cut=LandCut(self.grid, lines, [], self.root),
        )
        self.assertEqual(count, 3)
        west, lake, left, right = labels[-1]
        self.assertEqual(lake, 0)
        self.assertEqual(len({0, west, left, right}), 4)
        np.testing.assert_array_equal(labels[-2], [west, west, 0, 0])

    def test_intersecting_cuts_do_not_reconnect_across_a_tile_edge(self):
        # The two windows meet at longitude zero. Only the western window
        # sees the second cut. Both must split their shared edge at (0, 0).
        window = GridWindow(52, 185, 84, 94)
        coast = shp.STRtree([shp.box(-5, -4, 5, 6)])
        paths = [[(-6, -1), (6, 1)], [(-3, 7), (-2, -5)]]
        for lines in (paths, [path[::-1] for path in reversed(paths)]):
            labels, count, _ = LandTile(self.grid, window, coast).components(
                None,
                mask=physical_mask(self.grid, window, coast.geometries),
                cut=LandCut(self.grid, shp.linestrings(lines), [], self.root),
            )
            self.assertEqual(count, 4)
            # Each side continues into the next window, separately.
            np.testing.assert_array_equal(labels[5:7, 127], labels[5:7, 128])
            self.assertNotEqual(labels[5, 128], labels[6, 128])

    def test_near_centre_vertex_keeps_the_same_crossing_in_both_windows(self):
        # Only the eastern window contains the near miss at (0.5, 0.5).
        west = GridWindow(172, 180, 82, 98)
        east = GridWindow(180, 188, 82, 98)
        path = [(-8.5, np.nextafter(-0.5, np.inf)), (9.5, 1.5)]
        cut = LandCut(self.grid, shp.linestrings([path]), [], self.root)
        _, left, _ = cut(west.polygon(self.grid), self.grid, west)
        _, right, _ = cut(east.polygon(self.grid), self.grid, east)
        self.assertEqual(len(left.east), 2)
        self.assertEqual(
            [(a, b) for a, b, _ in left.east],
            [(a, b) for a, b, _ in right.west],
        )

    def test_tile_edge_with_invisible_bridge_and_closed_borders(self):
        land = shp.union_all(
            [
                shp.box(-60, 0, -58, 5),
                shp.box(-47, 0, -45, 5),
                shp.box(-59, 1.1, -46, 1.2),
            ]
        )
        # A cut just to the west of the bridge must not disconnect the bridge itself.
        lines = np.asarray([shp.LineString([(-59.1, -1), (-59.1, 6)])])
        labels, _, _ = LandTile(self.grid, self.tile, shp.STRtree([land])).components(
            None,
            mask=physical_mask(self.grid, self.tile, [land]),
            cut=LandCut(self.grid, lines, [], self.root),
        )
        self.assertEqual(labels[88, 121], labels[88, 134])
        self.assertNotEqual(labels[88, 120], labels[88, 121])
        self.assertFalse(labels[88, 122:133].any())

    def test_bridge_only_connects_the_dry_pieces_while_it_remains_inside_parent(self):
        # The strip from x=-60 to -43 lies below all map cell centres on its row.
        # Changing ownership of one water map cell severs the only path.
        import pyarrow as pa
        import pyarrow.parquet as pq

        root = self.root
        grid = self.grid
        mask = np.ones((grid.height, grid.width), np.uint32)
        waters = [shp.box(-57, -6, -46, 1.1), shp.box(-57, 1.2, -46, 7)]
        water = root / 'inland.parquet'
        pq.write_table(
            pa.table({'geometry': shp.to_wkb(waters), 'subtype': ['lake', 'river']}),
            water,
        )
        bins = root / 'inland'
        bins.mkdir()
        sources = self.sources._replace(water=[water].__getitem__)
        index_tile_sources(
            grid,
            bins,
            sources.source_index,
            sources.coastline,
            [water],
            1,
            self.timing,
            1,
            self.lock,
        )
        for name, holes in [('dry-land', waters), ('landmass', [])]:
            result = LandTile(grid, self.tile, shp.STRtree(self.land)).components(
                shp.STRtree(holes),
                mask=physical_mask(grid, self.tile, self.land, holes),
            )
            save_tile(bins / f'{name}-0.npz', *result)
        pack_tiles(bins, [0], root / 'components')
        for included in [True, False]:
            d = root / str(included)
            mask[88, 127] = int(included)
            path = root / f'parent-{included}'
            write_layer(path, grid, patch_rows(mask, grid.bounds, grid))
            with open_grid(path, grid) as parent:
                scoped_components(grid, sources, parent, d)
            with ComponentGrid(d, grid) as land:
                a, b = [land.component_id_at_cell(x, 88) for x in [121, 135]]
                self.assertIsNotNone(a)
                self.assertIsNotNone(b)
                self.assertEqual(a == b, included)
                self.assertIsNone(land.component_id_at_cell(127, 88))
        water_components = self.context.physical_component_grid('water')
        self.assertIsNotNone(water_components.component_id_at_cell(110, 82))
        self.assertIsNone(water_components.component_id_at_cell(121, 88))

    def test_distant_anchor_does_not_change_the_mainland_cut(self):
        # A river separates the left label from three cells of its region.
        # The boundary lies farther east. Both banks are explicitly selected.
        root = self.root
        rule = self.rule
        features = rule["features"]
        del features["scope_landmass"]
        features["scope_component"] = [self.left, self.right]
        island = feature(shp.Point(-41.5, -1.5))
        for name in ("mainland", "with-island"):
            if name == "with-island":
                features["scope_landmass"] = [island]
                rule["targets"].append(dict(entity_id=11, point=island["geometry"]))
            result = execute_rule(self.context, rule, root / "empty", root / name)
            with open_grid(result["directory"], self.grid) as owned:
                self.assertEqual(
                    owned.crop(88, 120, 136).tolist(),
                    [11] * 4 + [0] + [11] * 3 + [12] * 8,
                )
                self.assertEqual(
                    owned.crop(91, 138, 139).tolist(),
                    [11 if name == "with-island" else 0],
                )

    def test_only_the_selected_dry_bank_receives_the_cut(self):
        rule = self.rule
        del rule["features"]["scope_landmass"]
        rule["features"]["scope_component"] = [self.right]
        rule["targets"][0]["point"] = feature(shp.Point(-54.5, 1.5))["geometry"]
        result = execute_rule(
            self.context, rule, self.root / "empty", self.root / "bank"
        )
        with open_grid(result["directory"], self.grid) as owned:
            self.assertEqual(
                owned.crop(88, 120, 136).tolist(), [0] * 5 + [11] * 3 + [12] * 8
            )

    def test_dry_components_use_inland_water(self):

        import pyarrow as pa
        import pyarrow.parquet as pq

        from worldatlas.shared import r2

        root = self.root
        src = root / 'rivers.parquet'
        pq.write_table(
            pa.table(dict(geometry=[shp.box(-56, -5, -55, 7).wkb], subtype=['river'])),
            src,
        )
        digest = pin_file(src)['sha256']
        asset = dict(
            sha256=digest,
            r2_bucket='worldatlas',
            r2_key='inputs/rivers.parquet',
            size_bytes=src.stat().st_size,
        )
        (root / digest).mkdir()
        src.rename(root / digest / src.name)
        water = root / 'water.json'
        water.write_text(json.dumps(dict(files=[asset])))
        report = root / 'report.json'
        data = json.loads(report.read_text())
        config = root / 'config.json'
        config.write_text(json.dumps(dict(source_directory=str(root), inland_water=dict(files=[asset]))))
        data["configuration"] = pin_file(config)
        data["inland_water"] = pin_file(water)
        report.write_text(json.dumps(data))
        bins = root / 'dry-tiles'
        bins.mkdir()
        index_tile_sources(
            self.grid,
            bins,
            self.sources.source_index,
            self.sources.coastline,
            [root / digest / src.name],
            1,
            self.timing,
            1,
            self.lock,
        )
        rule = self.rule
        with patch.object(r2, 'make_r2_client'):
            sources = self.context.land_sources(dry_land=True)
            self.assertIs(sources, self.context.land_sources(dry_land=True))
            mask = np.zeros((180, 360), np.uint32)
            mask[85:92, 121:133] = 1
            write_layer(
                root / 'parent',
                self.grid,
                patch_rows(mask, self.grid.bounds, self.grid),
            )
            with open_grid(root / 'parent', self.grid) as parent:
                scoped_components(self.grid, sources, parent, root / 'scoped-dry-land')
            with ComponentGrid(root / 'scoped-dry-land', self.grid) as g:
                self.assertIsNone(g.component_id_at_cell(120, 88))
                self.assertIsNone(g.component_id_at_cell(124, 88))
                west = g.component_id_at_cell(123, 88)
                east = g.component_id_at_cell(125, 88)
                self.assertIsNotNone(west)
                self.assertIsNotNone(east)
                self.assertNotEqual(west, east)
            rule['features'] = dict(
                scope_component=[self.left, self.right],
                boundary_line=[feature(shp.LineString([(-55.5, -5), (-55.5, 7)]))],
            )
            result = execute_rule(self.context, rule, root / 'empty', root / 'dry-cut')
            with open_grid(result['directory'], self.grid) as owned:
                self.assertEqual(
                    owned.crop(88, 120, 136).tolist(), [11] * 4 + [0] + [12] * 11
                )
