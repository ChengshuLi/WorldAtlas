# WorldAtlas website

The Cloudflare Worker serves the published map and numbered previews from R2. The browser viewer renders the map and its legend. [Viewer guide](viewer/README.md)

## Use

Use the release command to stage or publish map files. Deploy Worker code or configuration changes with `npx wrangler deploy` from the repository root. The Worker uses the `ATLAS` binding in the deployment configuration to read the `worldatlas` bucket. [Release workflow](../src/worldatlas/map_releases/README.md#use) · [Worker configuration](../wrangler.jsonc)

## How it works

| Path | Response |
| --- | --- |
| `/` or `/index.html` | The published homepage. The browser revalidates it before using a cached copy. |
| `/releases/RELEASE_ID/…` | The files for a numbered preview or official release, including its viewer, configuration, and map streams. These files can be cached for five minutes. |
| `/latest-rc` | Redirects to the highest numbered release candidate with a staged manifest and viewer. |
| `/health` | A JSON response indicating that the Worker is running. |

Publishing copies the selected release's homepage to the bucket's `index.html`. That page's base URL points the browser to the release's files. The Worker accepts `GET` and `HEAD` and serves the homepage and release paths. Raw source files stay private. [Worker routes](worker.js)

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
