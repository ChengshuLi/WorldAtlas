# Map viewer

The WorldAtlas viewer draws an official map or numbered preview and shows the selected entities and their cell counts.

## Use

Open the [published map](https://worldatlas.chengshu-li-web.workers.dev/) or a numbered preview. Follow the [release workflow](../../src/worldatlas/map_releases/README.md#stage-a-preview) to package the viewer with a completed build.

The legend lists entities alphabetically by display name. Selecting entries keeps their fills at full brightness and dims the other colors. A white outline surrounds the combined selected land and water, with no line between adjacent selected entities. Hovering another legend entry temporarily brightens it while preserving the selection outline.

Click a map cell and press **Ctrl+C** or **Command+C** while the map has focus to copy the bottom readout. If you have selected text on the page, the browser copies that text instead.

On a touchscreen, tap to inspect a cell, drag with one finger to pan, and pinch with two fingers to zoom around their midpoint.

The **Terrain** toggle appears on release pages under `/releases/` when the bundle includes a terrain manifest. The viewer loads the Copernicus world overview when you turn terrain on. Highlights and shadows show relief while flat areas keep their map colors. As you zoom, the viewer loads regional images, native 90 m tiles, and native 30 m tiles for the visible area. Cell selection and assignment counts use the same map grid.

## How it works

The viewer reads grid dimensions, file paths, checksums and geographic modes from the [release configuration](../../src/worldatlas/map_releases/README.md#release-files-and-input-archive).

The viewer verifies the SHA-256 of each decompressed stream before using the grid. The release label shows the first 12 characters of the combined hash supplied by the release configuration. Its tooltip shows the full hash. [How release packaging calculates these hashes](../../src/worldatlas/map_releases/README.md#release-files-and-input-archive)

The viewer sizes WebGL textures to fit the device and uploads the grid in batches to reduce temporary memory. When the grid exceeds those limits, graphics setup fails, or the browser loses WebGL after loading, Canvas draws from the same verified grid already in memory.

The Data sources dialog shows OpenStreetMap, Overture Maps, and IHO attributions over the map. For release paths and Worker routing, see the [website guide](../README.md#how-it-works).

The switcher appears when the release has multiple [geographic modes](../../src/worldatlas/map_build/display/README.md#one-grid-several-views). Switching levels updates the legend and colors from memory and keeps the grid and viewport in place. Land without an assignment at the selected level uses a neutral fill. Water stays blue and can be selected and outlined when it has an owner at that level.

## Code and tests

[`app.js`](app.js) connects the interface to the grid and legend. [`grid-data.js`](grid-data.js) loads and verifies streams. [`grid-renderer.js`](grid-renderer.js) draws the map. [`legend-model.js`](legend-model.js) reads and sorts the legend. [`terrain.js`](terrain.js) loads and draws the optional relief overlay.

The browser suite checks desktop WebGL, mobile touch and the Canvas fallback, separate homepage and preview files, the sources dialog, keyboard navigation, legend totals, and changing modes without reloading the map. It also checks errors for missing configuration or map data and corrupted grid checksums. [Run the website tests](../README.md#code-and-tests)
