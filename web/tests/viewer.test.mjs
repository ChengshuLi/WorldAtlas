import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
const read = (f) =>
  fs.readFileSync(new URL("../viewer/" + f, import.meta.url), "utf8");
test("viewer controls and data credits", () => {
  const html = read("index.html");
  assert.doesNotMatch(
    html,
    /<aside|id="v2"|id="jump"|Map legend ·|Select any continents/,
  );
  assert.match(html, /aria-label="Collapse legend"/);
  assert.doesNotMatch(html, /id="startup-credit"/);
  assert.match(
    html,
    /aria-label="World assignment map\. Click a cell to inspect it and toggle its owner at the current level\."/,
  );
  assert.doesNotMatch(
    html.match(/<header>[\s\S]*?<\/header>/)[0],
    /OpenStreetMap/,
  );
  assert.match(html, /<dialog id="sources-dialog"/);
  assert.match(html, /OpenStreetMap contributors/);
  assert.doesNotMatch(html, /© OpenStreetMap/);
  assert.match(html, /id="map-release"/);
  assert.doesNotMatch(html, /<details/);
  assert.doesNotMatch(read("app.js"), /document\.addEventListener\('keydown'/);
});
test("viewer uses assets relative to its release bundle", () => {
  const html = read("index.html");
  assert.doesNotMatch(html, /location\.replace/);
  assert.match(html, /type="module" src="app\.js"/);
});
