# WorldAtlas website

The Cloudflare Worker serves the published map and numbered previews from R2. The browser viewer renders the map and its legend. [Viewer guide](viewer/README.md)

## Use

| What changed | How to deliver it |
| --- | --- |
| Map, viewer JavaScript, styles or HTML | [Stage a new candidate](../src/worldatlas/map_releases/README.md#stage-a-preview) including `web/viewer`. |
| [Worker routes](worker.js) or [configuration](../wrangler.jsonc) | Run `npx wrangler deploy` from the repository root with deployment credentials. The `ATLAS` binding reads the `worldatlas` R2 bucket. |

## How it works

| Path | Response |
| --- | --- |
| `/` or `/index.html` | The published homepage. The browser revalidates it before using a cached copy. |
| `/releases/RELEASE_ID/…` | Public release files, including the viewer, map streams, manifest and input archive. Cache lifetime is five minutes. |
| `/latest-rc` | Returns a `302` redirect to the highest version and candidate number with both `manifest.json` and `index.html` in R2, even if already published. Returns `404` if none qualify. Both responses use `Cache-Control: no-store`. |
| `/terrain/copernicus-glo30-vN/…` and `/terrain/copernicus-glo90-vN/…` | Shared WebP overview, regional and detail images. Cached as immutable for one year. |
| `/health` | Returns JSON confirming that the Worker responds. It does not contact R2 or verify a release. |

The [published homepage](../src/worldatlas/map_releases/README.md#publish-and-retire-previews) uses a base URL pointing to the selected release. The Worker accepts `GET` and `HEAD`. It does not serve raw files under `sources/`. The [release archive](../src/worldatlas/map_releases/README.md#release-files-and-input-archive) includes source references and captured build code.

## Code and tests

| Path | Responsibility |
| --- | --- |
| [`worker.js`](worker.js) | Route requests and serve release files from R2. |
| [`viewer/`](viewer/README.md) | Load the release and draw the map, legend, and controls in the browser. |
| [`tests/`](tests/) | Test Worker routes, grid loading, and desktop and mobile viewer behavior. |

From the repository root, use the Node version in [`.node-version`](../.node-version) and run the Node tests.

```bash
npm ci
npm test
```

To run the browser tests locally, install headless Chromium and run the browser suite.

```bash
npx playwright install chromium --only-shell
npm run test:browser
```

CI selects the Chrome already installed on its Linux runner with `PLAYWRIGHT_CHANNEL=chrome`. The browser suite runs the Worker and viewer against a small in-memory release. Before publishing, open the deployed homepage and preview to check them with the real release files. [CI workflow](../.github/workflows/ci.yml)
