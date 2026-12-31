import assert from "node:assert/strict";
import test from "node:test";
import { cellValue, validateGrid, wrapColumn } from "../viewer/grid-data.js";
import { gridTextureWidth, renderPixels } from "../viewer/grid-renderer.js";
import { makeModeDisplay, selectionCodes } from "../viewer/legend-model.js";

const meta = {
  width: 4,
  height: 2,
  local_grid: { run_count: 4 },
  categories: [1, 2, 17, 18].map((id) => ({ id })),
};
const palette = new Map(Array.from({ length: 32 }, (_, id) => [id, [id, 0, 0]]));
const rows = Uint32Array.of(0, 2, 4);
const runs = Uint32Array.of(2, 1, 4, 17, 1, 2, 4, 18);

test("the legend sorts by name and keeps each entry's map codes and colors", () => {
  const mode = {
    legend: [
      { id: 2, name: "Asia", color: [255, 180, 80], count: 2 },
      { id: 10, name: "Arctic Ocean", color: null, count: 1 },
    ],
    entity_ids_in_map_code_order: [2, 2, 10],
    unbuilt_cells: 0,
  };
  const config = {
    categories: [
      { id: 3, physical_class: "land" },
      { id: 4, physical_class: "water" },
      { id: 16, physical_class: "water" },
    ],
    water_rgb: [60, 98, 120],
  };

  const { groups, palette } = makeModeDisplay(mode, config);
  assert.deepEqual([...groups.values()].map(({ name, codes }) => [name, codes]), [
    ["Arctic Ocean", [16]],
    ["Asia", [3, 4]],
  ]);
  assert.deepEqual(palette.get(3), mode.legend[0].color);
  assert.deepEqual(palette.get(16), config.water_rgb);
});

test("native runs pick the correct cell on each side of a run boundary and the dateline", () => {
  validateGrid(meta, rows, runs);
  const pick = (x, y) => cellValue(rows, runs, wrapColumn(x, meta.width), y);
  assert.deepEqual(
    [-1, 0, 1, 2, 3, 4].map((x) => pick(x, 0)),
    [17, 1, 1, 17, 17, 1],
  );
  assert.deepEqual(
    [0, 1, 2, 3].map((x) => pick(x, 1)),
    [2, 18, 18, 18],
  );
});

test("native rendering preserves each row of the grid", () => {
  const pixels = renderPixels({ ...meta, palette }, { rows, runs }, meta.width, meta.height, 1, 0, 0);
  assert.deepEqual([...pixels].map(pixel => pixel & 255), [1, 1, 17, 17, 2, 18, 18, 18]);
});

test("grid validation rejects malformed offsets, runs, and category codes", () => {
  assert.throws(
    () => validateGrid(meta, Uint32Array.of(1, 2, 4), runs),
    /dimensions/,
  );
  assert.throws(
    () => validateGrid(meta, Uint32Array.of(0, 0, 4), runs),
    /Empty native row/,
  );
  assert.throws(
    () => validateGrid(meta, rows, runs.subarray(0, 6)),
    /dimensions/,
  );
  for (const [index, replacement, error] of [
    [2, 2, /Invalid native run/],
    [2, 5, /Invalid native run/],
    [2, 3, /Native row is incomplete/],
    [3, 16, /Invalid native run/],
  ]) {
    const altered = runs.slice();
    altered[index] = replacement;
    assert.throws(() => validateGrid(meta, rows, altered), error);
  }
});

test("the CPU renderer repeats the map at the dateline and mutes filtered cells", () => {
  const rgb = (r, g = 0, b = 0) =>
    (0xff000000 | (b << 16) | (g << 8) | r) >>> 0;
  const pixels = (mask) => [
    ...renderPixels({ ...meta, palette }, { rows, runs }, 6, 1, 1, 1, 0, mask),
  ];
  assert.deepEqual(
    pixels(new Set()),
    [17, 1, 1, 17, 17, 1].map((id) => rgb(id)),
  );
  assert.deepEqual(
    pixels(new Set([17])),
    [17, 1, 1, 17, 17, 1].map((id) =>
      id === 17 ? rgb(id) : rgb(Math.round(id * 0.55)),
    ),
  );
});

test("grid textures use wider rows when needed to fit the GPU dimensions", () => {
  assert.equal(gridTextureWidth(4, 16, 16), 4);
  assert.equal(gridTextureWidth(4, 16, 17), 0);
  assert.equal(gridTextureWidth(4096, 54614, 54428706, 17), 0);
  assert.equal(gridTextureWidth(8192, 54614, 54428706, 17), 6645);
  assert.equal(gridTextureWidth(16384, 54614, 54428706, 17), 4096);
});

test("the outline follows selection coverage across land, water, and adjacent entities", () => {
  const data = {
    rows: Uint32Array.of(0, 4),
    runs: Uint32Array.of(1, 1, 2, 17, 3, 18, 4, 7),
  };
  const africa = new Set([1, 17]);
  const asia = 18;
  const render = (mask) =>
    renderPixels(
      { ...meta, height: 1, palette },
      data,
      8,
      1,
      2,
      0,
      0,
      mask,
      mask,
    );
  assert.equal(render(africa)[1], 0xff000001);
  assert.equal(render(africa)[3], 0xffffffff);
  assert.equal(render(new Set([...africa, asia]))[3], 0xff000011);
  assert.equal(render(new Set([...africa, asia]))[5], 0xffffffff);
});

test("sparse uint32 codes and more than 32 entities preserve independent colors and selection", () => {
  const codes = Array.from({ length: 80 }, (_, i) => 0xffffffff - i * 31);
  const categories = codes.map((id, i) => ({ id, entity_id: i + 1000 }));
  const groups = new Map(categories.map(c => [c.entity_id, { codes: [c.id] }]));
  const selected = new Set([1000, 1064]);
  const { outlineCodes: chosen, activeCodes } = selectionCodes(groups, selected, 1001);
  assert.deepEqual(activeCodes, new Set([codes[0], codes[64], codes[1]]));
  assert.deepEqual([...chosen], [codes[0], codes[64]]);
  const input = {
    width: 3,
    height: 1,
    categories,
    local_grid: { run_count: 3 },
    palette: new Map(codes.map((code) => [code, [100, 80, 60]])),
  };
  const data = {
    rows: Uint32Array.of(0, 3),
    runs: Uint32Array.of(1, codes[0], 2, codes[1], 3, codes[64]),
  };
  validateGrid(input, data.rows, data.runs);
  const pixels = renderPixels(input, data, 3, 1, 1, 0, 0, chosen);
  assert.equal(pixels[0], pixels[2]);
  assert.notEqual(pixels[0], pixels[1]);
  const bad = data.runs.slice();
  bad[1] = 123;
  assert.throws(
    () => validateGrid(input, data.rows, bad),
    /Invalid native run/,
  );
});
