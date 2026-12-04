// Adapt the Worker's native R2 binding to the data the routes need.
async function readAsset(bucket, key, { head, etag, includeMetadata = false }) {
  const options = etag ? { onlyIf: new Headers({ "If-None-Match": etag }) } : undefined;
  const object = await (head ? bucket.head(key) : bucket.get(key, options));
  if (!object) return null;
  const headers = includeMetadata ? new Headers() : null;
  if (headers) {
    object.writeHttpMetadata(headers);
    headers.set("ETag", object.httpEtag);
  }
  return {
    body: head ? null : object.body,
    notModified: !head && !("body" in object),
    headers,
  };
}

async function latestReleaseCandidate(bucket) {
  const prefixes = [];
  let cursor;
  do {
    const page = await bucket.list({ prefix: "releases/", delimiter: "/", cursor });
    prefixes.push(...page.delimitedPrefixes);
    cursor = page.truncated ? page.cursor : undefined;
  } while (cursor);

  const versionOrder = new Intl.Collator("en", { numeric: true });
  const candidates = prefixes
    .filter(prefix => /^releases\/v[0-9]+\.[0-9]+-rc\.[1-9][0-9]*\/$/.test(prefix))
    .sort((a, b) => versionOrder.compare(b, a));
  for (const prefix of candidates) {
    // Staging writes the manifest after verifying the candidate's files.
    if (await bucket.head(`${prefix}manifest.json`) && await bucket.head(`${prefix}index.html`)) {
      return `/${prefix}index.html`;
    }
  }
  return null;
}

// Serve release files only. Raw sources remain private.
export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const head = request.method === "HEAD";
    if (!["GET", "HEAD"].includes(request.method)) {
      return new Response("Method not allowed", {
        status: 405,
        headers: { Allow: "GET, HEAD" },
      });
    }
    if (url.pathname === "/health") {
      if (head) {
        return new Response(null, { headers: { "Content-Type": "application/json" } });
      }
      return Response.json({
        project: "worldatlas",
        status: "ready",
      });
    }
    if (url.pathname === "/latest-rc") {
      const location = await latestReleaseCandidate(env.ATLAS);
      const headers = { "Cache-Control": "no-store" };
      if (location) {
        return new Response(null, { status: 302, headers: { ...headers, Location: location } });
      }
      return new Response(head ? null : "No release candidate is available.", { status: 404, headers });
    }
    if (["/", "/index.html"].includes(url.pathname)) {
      const index = await readAsset(env.ATLAS, "index.html", { head });
      if (!index) {
        return new Response(
          head ? null : "WorldAtlas has no published map yet.",
          {
            headers: {
              "Content-Type": "text/plain; charset=utf-8",
              "Cache-Control": "no-store",
            },
          },
        );
      }
      return new Response(index.body, {
        headers: {
          "Content-Type": "text/html; charset=utf-8",
          "Cache-Control": "no-cache",
        },
      });
    }
    const key = url.pathname.slice(1);
    const terrain = /^terrain\/copernicus-glo(?:30|90)-v[1-9][0-9]*\/(?:overview\.webp|(?:detail|region)\/[0-9]{1,3}\/[0-9]{1,3}\.webp)$/.test(key);
    if (!(terrain || /^releases\/v[0-9]+\.[0-9]+(?:-rc\.[1-9][0-9]*)?\/[A-Za-z0-9_.\/-]+$/.test(key))
        || key.split("/").some(part => part === "." || part === "..")) {
      return new Response(head ? null : "Not found", { status: 404 });
    }
    const etag = request.headers.get("If-None-Match");
    const asset = await readAsset(env.ATLAS, key, { head, etag, includeMetadata: true });
    if (!asset) return new Response(head ? null : "Not found", { status: 404 });
    asset.headers.set("X-Content-Type-Options", "nosniff");
    asset.headers.set("Cache-Control", terrain ? "public, max-age=31536000, immutable" : "public, max-age=300");
    return new Response(asset.body, {
      status: asset.notModified ? 304 : 200,
      headers: asset.headers,
    });
  },
};
