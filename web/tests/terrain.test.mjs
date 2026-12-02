import assert from "node:assert/strict";
import test from "node:test";
import { visibleTerrainTiles } from "../viewer/terrain.js";

test("terrain columns wrap across the antimeridian at the same screen positions", () => {
  const tiles = visibleTerrainTiles({
    ox: -35950, oy: -50, pixelsPerDegree: 100, width: 100, height: 50,
  });
  assert.deepEqual(tiles, [
    { column: 359, wrappedColumn: 359, row: 0, key: 359 },
    { column: 360, wrappedColumn: 0, row: 0, key: 0 },
  ]);
});

test("the terrain window stops at the north and south poles", () => {
  assert.deepEqual(
    visibleTerrainTiles({ ox: 0, oy: 20, pixelsPerDegree: 100, width: 50, height: 60 }),
    [{ column: 0, wrappedColumn: 0, row: 0, key: 0 }],
  );
  assert.deepEqual(
    visibleTerrainTiles({ ox: 0, oy: -17950, pixelsPerDegree: 100, width: 50, height: 120 }),
    [{ column: 0, wrappedColumn: 0, row: 179, key: 64440 }],
  );
});

test("regional tiles wrap using four-degree footprints", () => {
  assert.deepEqual(
    visibleTerrainTiles({ ox: -35950, oy: -50, pixelsPerDegree: 100, width: 100, height: 50 }, 4),
    [
      { column: 89, wrappedColumn: 89, row: 0, key: 89 },
      { column: 90, wrappedColumn: 0, row: 0, key: 0 },
    ],
  );
});
