# Map viewer

The WorldAtlas viewer draws an official map or numbered preview and shows the selected entities and their cell counts.

## Use

Open the [published map](https://worldatlas.chengshu-li-web.workers.dev/) or a numbered preview. Follow the [release workflow](../../src/worldatlas/map_releases/README.md#stage-a-preview) to package the viewer with a completed build.

Selecting entries keeps their fills at full brightness and dims the other colors. A white outline surrounds the combined selected land and water, with no line between adjacent selected entities. Hovering another legend entry temporarily brightens it while preserving the selection outline.

Click a map cell and press **Ctrl+C** or **Command+C** to copy its full readout from the bottom of the viewer.

On a touchscreen, tap to inspect a cell, drag with one finger to pan, and pinch with two fingers to zoom around their midpoint.

Some numbered previews offer an on/off **Terrain** toggle. The viewer loads the Copernicus world overview when you turn terrain on. Highlights and shadows show relief while flat areas keep their map colors. As you zoom, the viewer loads regional images, native 90 m tiles, and native 30 m tiles for the visible area. Cell selection and assignment counts use the same map grid.

## How it works

Release packaging generates one `config.json` with the map version, grid dimensions, file paths, checksums, category bindings, and all geographic modes. It gets the legend colors from the completed map build and the water and unbuilt land colors from that build's saved configuration.

The displayed combined SHA-256 is calculated over the decompressed little-endian u32 row-offset bytes followed immediately by the decompressed little-endian u32 run bytes. The client verifies the row and run hashes before use.

The viewer sizes WebGL textures to fit the device and uploads the grid in batches to reduce temporary memory. When the grid exceeds those limits, graphics setup fails, or the browser loses WebGL after loading, Canvas draws from the same verified grid already in memory.

The Data sources dialog shows OpenStreetMap, Overture Maps, and IHO attributions over the map. For release paths and Worker routing, see the [website guide](../README.md#how-it-works).

The config lists modes in hierarchy order. Each mode supplies names, colors, and cell counts, plus `entity_ids_in_map_code_order`. This list has one entry per map code in the order of the config’s categories. Each entry gives the owner in that mode, or `null` when the code has no owner at that level. The viewer downloads the config once. Switching levels updates the legend and colors from memory and keeps the grid and viewport in place.

The legend counts land and water once per entity. Land without an assignment at the selected level uses a neutral fill and contributes to the unbuilt count. Water stays blue and can still be selected and outlined by its owner. The switcher appears only when the release has more than one geographic level with assignments.

The same legend panel can later show themes such as religion. Geographic modes count map cells. Counting locations will depend on the completed location boundaries.

## Code and tests

[`app.js`](app.js) connects the interface to the grid and legend. [`grid-data.js`](grid-data.js) loads and verifies streams. [`grid-renderer.js`](grid-renderer.js) draws the map. [`legend-model.js`](legend-model.js) reads and checks the legend.

The browser suite checks desktop WebGL, mobile touch and the Canvas fallback, separate homepage and preview files, the sources dialog, keyboard navigation, legend totals, and changing modes without reloading the map. It also checks errors for missing configuration or map data and corrupted grid checksums. [Run the website tests](../README.md#code-and-tests)
