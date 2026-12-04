import test from "node:test";
import assert from "node:assert/strict";
import worker from "../worker.js";

const request = (path, method = "GET", headers) =>
  new Request(`https://atlas.example${path}`, { method, headers });
const env = { ATLAS: { get: async () => null } };

test("health reports service readiness", async () => {
  const result = await worker.fetch(request("/health"), env);
  assert.equal(result.status, 200);
  assert.deepEqual(await result.json(), { project: "worldatlas", status: "ready" });
  const head = await worker.fetch(request("/health", "HEAD"), env);
  assert.equal(head.headers.get("Content-Type"), "application/json");
  assert.equal(head.body, null);
});

test("evidence and arbitrary bucket paths are not publicly routed", async () => {
  for (const path of [
    "/sources/source.zip",
    "/private",
    "/review/../evidence/source.zip",
    "/review/%2fsecret",
  ]) {
    assert.equal((await worker.fetch(request(path), env)).status, 404);
  }
});

test("release routes are read-only", async () => {
  assert.equal(
    (await worker.fetch(request("/releases/v9.0-rc.1/index.html", "POST"), env)).status,
    405,
  );
});

test("the Worker serves immutable terrain images and keeps raw sources private", async () => {
  const seen = [];
  const storage = { ATLAS: { async get(key) {
    seen.push(key);
    return {
      body: "image",
      httpEtag: '"terrain"',
      writeHttpMetadata: (headers) => headers.set("Content-Type", "image/webp"),
    };
  } } };
  const route = "/terrain/copernicus-glo90-v1";
  for (const asset of [
    `${route}/overview.webp`,
    `${route}/region/2/4.webp`,
    `${route}/detail/55/251.webp`,
    "/terrain/copernicus-glo30-v1/detail/55/251.webp",
  ]) {
    const response = await worker.fetch(request(asset), storage);
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("Cache-Control"), "public, max-age=31536000, immutable");
    assert.equal(response.headers.get("Content-Type"), "image/webp");
  }
  for (const asset of ["raw.tif", "detail/55/251.tif", "detail/%2f55/251.webp"]) {
    assert.equal((await worker.fetch(request(`${route}/${asset}`), storage)).status, 404);
  }
  assert.deepEqual(seen, [
    "terrain/copernicus-glo90-v1/overview.webp",
    "terrain/copernicus-glo90-v1/region/2/4.webp",
    "terrain/copernicus-glo90-v1/detail/55/251.webp",
    "terrain/copernicus-glo30-v1/detail/55/251.webp",
  ]);
});

test("missing index is explicitly unfinished", async () => {
  assert.match(
    await (await worker.fetch(request("/"), env)).text(),
    /no published map yet/,
  );
});

test("release assets keep their stored media type and support HEAD", async () => {
  const seen = [];
  const bound = {
    ATLAS: {
      get: async () => { throw Error("HEAD must use bucket metadata"); },
      head: async (key) => {
        seen.push(key);
        return {
          httpEtag: '"abc"',
          writeHttpMetadata: (h) => h.set("Content-Type", "application/gzip"),
        };
      },
    },
  };
  const response = await worker.fetch(
    request("/releases/v9.0-rc.1/rows.u32le.gz", "HEAD"),
    bound,
  );
  assert.deepEqual(seen, ["releases/v9.0-rc.1/rows.u32le.gz"]);
  assert.equal(response.headers.get("Content-Type"), "application/gzip");
  assert.equal(response.headers.get("Content-Encoding"), null);
  assert.equal(await response.text(), "");
});

test("release downloads revalidate cached files by ETag", async () => {
  const path = "/releases/v9.0-rc.1/runs.u32le.gz";
  const metadata = {
    httpEtag: '"current"',
    writeHttpMetadata: (h) => h.set("Content-Type", "application/gzip"),
  };
  const storage = {
    ATLAS: {
      async get(key, options) {
        if (key !== path.slice(1)) return null;
        const condition = options?.onlyIf;
        assert.equal(condition?.has("If-Match") ?? false, false);
        return condition?.get("If-None-Match") === metadata.httpEtag
          ? metadata
          : { ...metadata, body: "grid" };
      },
    },
  };
  const matches = await worker.fetch(request(path, "GET", {
    "If-None-Match": '"current"',
    "If-Match": '"ignore"',
  }), storage);
  assert.equal(matches.status, 304);
  assert.equal(matches.body, null);
  assert.equal(matches.headers.get("ETag"), '"current"');
  assert.equal(matches.headers.get("Cache-Control"), "public, max-age=300");

  const stale = await worker.fetch(request(path, "GET", { "If-None-Match": '"old"' }), storage);
  assert.equal(stale.status, 200);
  assert.equal(await stale.text(), "grid");
  const missing = await worker.fetch(request(path.replace("runs", "missing"), "GET", {
    "If-None-Match": '"current"',
  }), storage);
  assert.equal(missing.status, 404);
});

test("numbered candidates stay separate from the published homepage", async () => {
  const requested = [];
  function read(key) {
    requested.push(key);
    if (key === "index.html") return { body: "V8" };
    if (key === "releases/v9.0-rc.1/index.html" || key === "releases/v9.0-rc.2/index.html") {
      return { body: key.includes("rc.1") ? "First candidate" : "Second candidate",
        httpEtag: '"candidate"', writeHttpMetadata: h => h.set("Content-Type", "text/html") };
    }
    return null;
  }
  const storage = { ATLAS: { get: read, head: read } };
  assert.equal(await (await worker.fetch(request("/"), storage)).text(), "V8");
  assert.equal((await worker.fetch(request("/", "HEAD"), storage)).body, null);
  assert.equal(await (await worker.fetch(request("/releases/v9.0-rc.1/index.html"), storage)).text(), "First candidate");
  assert.equal(await (await worker.fetch(request("/releases/v9.0-rc.2/index.html"), storage)).text(), "Second candidate");
  assert.equal(await (await worker.fetch(request("/releases/v9.0-rc.1/index.html", "HEAD"), storage)).text(), "");
  assert.equal((await worker.fetch(request("/v9.0-rc"), storage)).status, 404);
  assert.equal((await worker.fetch(request("/releases/v9.0-rc.3/index.html"), storage)).status, 404);
  const missingHead = await worker.fetch(request("/releases/v9.0-rc.3/index.html", "HEAD"), storage);
  assert.equal(missingHead.status, 404);
  assert.equal(missingHead.body, null);
  assert.deepEqual(requested, [
    "index.html",
    "index.html",
    "releases/v9.0-rc.1/index.html",
    "releases/v9.0-rc.2/index.html",
    "releases/v9.0-rc.1/index.html",
    "releases/v9.0-rc.3/index.html",
    "releases/v9.0-rc.3/index.html",
  ]);
});

test("latest RC follows numeric version order and skips partial uploads", async () => {
  const assets = new Set([
    "releases/v9.10-rc.3/manifest.json",
    "releases/v9.10-rc.3/index.html",
    "releases/v9.10-rc.5/manifest.json",
  ]);
  const storage = { ATLAS: {
    async list(options) {
      assert.equal(options.prefix, "releases/");
      assert.equal(options.delimiter, "/");
      if (!options.cursor) {
        return {
          delimitedPrefixes: ["releases/v9.9-rc.21/", "releases/v9.10-rc.3/"],
          truncated: true,
          cursor: "next",
        };
      }
      assert.equal(options.cursor, "next");
      return {
        delimitedPrefixes: ["releases/v9.10-rc.5/", "releases/v9.10-rc.12/", "releases/v10.0/"],
        truncated: false,
      };
    },
    head: async key => assets.has(key) ? {} : null,
  } };
  assets.add("releases/v9.9-rc.21/index.html");
  assets.add("releases/v9.9-rc.21/manifest.json");
  for (const method of ["GET", "HEAD"]) {
    const response = await worker.fetch(request("/latest-rc", method), storage);
    assert.equal(response.status, 302);
    assert.equal(response.headers.get("Location"), "/releases/v9.10-rc.3/index.html");
    assert.equal(response.headers.get("Cache-Control"), "no-store");
  }
  assets.clear();
  const response = await worker.fetch(request("/latest-rc"), storage);
  assert.equal(response.status, 404);
  assert.equal(await response.text(), "No release candidate is available.");
});

test("retired review and version shortcuts are not routed", async () => {
  for (const path of ["/review/index.html", "/review/releases/v8.2-rc.5/index.html",
                      "/review/v8.0/sources.html", "/v8.0/sources", "/v8.0/sources.html"])
    assert.equal((await worker.fetch(request(path), env)).status, 404);
});
