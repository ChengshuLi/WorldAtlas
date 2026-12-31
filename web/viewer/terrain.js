import { wrapColumn } from "./grid-data.js";
import { renderLandMask } from "./grid-renderer.js";

const WORLD_COLUMNS = 360;
const WORLD_ROWS = 180;
const GLO90_URL = "/terrain/copernicus-glo90-v4/";
const GLO30_URL = "/terrain/copernicus-glo30-v2/";
const REGIONAL_TILE_DEGREES = 4;
// Use CSS pixels so the same map view requests the same tiles on any display.
const REGIONAL_PIXELS_PER_DEGREE = 55;
const DETAIL_PIXELS_PER_DEGREE = 175;
// At this scale the viewer can display more detail than the 90 m tile contains.
const CLOSE_DETAIL_PIXELS_PER_DEGREE = 1600;

// Each placement keeps its screen column and the wrapped source column.
export function visibleTerrainTiles({ ox, oy, pixelsPerDegree, width, height }, tileDegrees = 1) {
  const pixelsPerTile = pixelsPerDegree * tileDegrees;
  const worldColumns = WORLD_COLUMNS / tileDegrees;
  const worldRows = WORLD_ROWS / tileDegrees;
  const firstColumn = Math.floor((0 - ox) / pixelsPerTile);
  const endColumn = Math.ceil((width - ox) / pixelsPerTile);
  const firstRow = Math.max(0, Math.floor(-oy / pixelsPerTile));
  const endRow = Math.min(worldRows, Math.ceil((height - oy) / pixelsPerTile));
  const visible = [];
  for (let row = firstRow; row < endRow; row++) {
    for (let column = firstColumn; column < endColumn; column++) {
      const wrappedColumn = wrapColumn(column, worldColumns);
      visible.push({ column, row, wrappedColumn, key: row * worldColumns + wrappedColumn });
    }
  }
  return visible;
}

async function loadImage(url, signal) {
  const response = await fetch(url, { signal });
  if (!response.ok) throw new Error("Terrain image could not load");
  return createImageBitmap(await response.blob());
}

export function createTerrainOverlay(canvas, control, toggle, status, manifestURL, grid, data) {
  const context = canvas.getContext("2d");
  const landMask = canvas.ownerDocument.createElement("canvas");
  const maskContext = landMask.getContext("2d");
  const landMaskColors = new Map(grid.categories.map(({ id, physical_class }) => [
    id, physical_class === "land" ? 0xff000000 : 0,
  ]));
  let maskedView;
  let view;
  let overview;
  let nativeCoverage;
  let regionalCoverage;
  let overviewRequest;
  let scheduled = false;
  const images = new Map();

  function releaseImage(image) {
    image.controller.abort();
    image.bitmap?.close();
  }

  function scheduleDraw() {
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(() => {
      scheduled = false;
      draw();
    });
  }

  function requestTile(url, visibleURLs) {
    visibleURLs.add(url);
    if (!images.has(url)) {
      const controller = new AbortController();
      const image = { controller, bitmap: null };
      images.set(url, image);
      loadImage(url, controller.signal)
        .then((bitmap) => {
          if (controller.signal.aborted) bitmap.close();
          else {
            image.bitmap = bitmap;
            scheduleDraw();
          }
        })
        .catch(() => {
          if (!controller.signal.aborted) status.textContent = "Some terrain detail is unavailable.";
        });
    }
    return images.get(url).bitmap;
  }

  function draw() {
    if (!view || !overview) return;
    const { width, height, dpr, ox, oy, scale } = view;
    const pixelsPerDegree = scale / grid.step;
    const worldWidth = WORLD_COLUMNS * pixelsPerDegree;
    const mapHeight = grid.height * scale;
    const backingWidth = Math.round(width * dpr);
    const backingHeight = Math.round(height * dpr);
    if (canvas.width !== backingWidth) canvas.width = backingWidth;
    if (canvas.height !== backingHeight) canvas.height = backingHeight;
    context.setTransform(dpr, 0, 0, dpr, 0, 0);
    context.clearRect(0, 0, width, height);
    context.save();
    context.beginPath();
    context.rect(0, oy, width, mapHeight);
    context.clip();

    for (let left = ox; left < width; left += worldWidth) {
      context.drawImage(overview, left, oy, worldWidth, WORLD_ROWS * pixelsPerDegree);
    }

    const tileView = { ox, oy, pixelsPerDegree, width, height };
    const visibleURLs = new Set();
    function drawTile(bitmap, { column, row }, pixelsPerTile) {
      if (bitmap) {
        context.drawImage(
          bitmap, ox + column * pixelsPerTile, oy + row * pixelsPerTile,
          pixelsPerTile, pixelsPerTile,
        );
      }
    }

    if (pixelsPerDegree >= REGIONAL_PIXELS_PER_DEGREE) {
      for (const tile of visibleTerrainTiles(tileView, REGIONAL_TILE_DEGREES)) {
        if (!regionalCoverage.has(tile.key)) continue;
        const url = `${GLO90_URL}region/${tile.row}/${tile.wrappedColumn}.webp`;
        // Keep regional relief visible when zooming into the native tiles.
        if (pixelsPerDegree < DETAIL_PIXELS_PER_DEGREE || images.has(url)) {
          drawTile(requestTile(url, visibleURLs), tile, pixelsPerDegree * REGIONAL_TILE_DEGREES);
        }
      }
    }

    const visible = pixelsPerDegree >= DETAIL_PIXELS_PER_DEGREE
      ? visibleTerrainTiles(tileView)
        .filter(({ key }) => nativeCoverage.has(key))
      : [];
    const showCloseDetail = pixelsPerDegree >= CLOSE_DETAIL_PIXELS_PER_DEGREE;
    for (const tile of visible) {
      // Keep the 90 m tile visible while the larger 30 m version loads.
      const path = `detail/${tile.row}/${tile.wrappedColumn}.webp`;
      const detail = requestTile(GLO90_URL + path, visibleURLs);
      const closeDetail = showCloseDetail && requestTile(GLO30_URL + path, visibleURLs);
      drawTile(closeDetail || detail, tile, pixelsPerDegree);
    }
    for (const [url, image] of images) {
      if (!visibleURLs.has(url)) {
        releaseImage(image);
        images.delete(url);
      }
    }
    context.restore();

    // A coastal terrain tile can contain relief over cells classified as water.
    // Mask the composited tiles once, using the map's physical classes.
    if (maskedView !== view) {
      if (landMask.width !== backingWidth) landMask.width = backingWidth;
      if (landMask.height !== backingHeight) landMask.height = backingHeight;
      maskContext.putImageData(renderLandMask(grid, data, {
        width: backingWidth, height: backingHeight,
        scale: scale * dpr, ox: ox * dpr, oy: oy * dpr,
      }, landMaskColors), 0, 0);
      maskedView = view;
    }
    context.save();
    context.resetTransform();
    context.globalCompositeOperation = "destination-in";
    context.drawImage(landMask, 0, 0);
    context.restore();
  }

  toggle.addEventListener("change", async () => {
    if (!toggle.checked) {
      overviewRequest?.abort();
      overviewRequest = undefined;
      overview?.close();
      overview = undefined;
      for (const image of images.values()) releaseImage(image);
      images.clear();
      canvas.hidden = true;
      canvas.width = 0;
      canvas.height = 0;
      landMask.width = 0;
      landMask.height = 0;
      maskedView = undefined;
      status.textContent = "";
      return;
    }
    if (overview || overviewRequest) return;

    overviewRequest = new AbortController();
    const { signal } = overviewRequest;
    status.textContent = "Loading terrain…";
    try {
      const response = await fetch(manifestURL, { signal });
      if (!response.ok) throw new Error("Terrain metadata could not load");
      const { coverage } = await response.json();
      if (!Array.isArray(coverage)) throw new Error("Invalid preview terrain coverage");
      const bitmap = await loadImage(GLO90_URL + "overview.webp", signal);
      // The image decoder can finish after its fetch has been cancelled.
      if (signal.aborted) {
        bitmap.close();
        return;
      }
      overview = bitmap;
      nativeCoverage = new Set(coverage);
      // Every group containing a native tile has a regional image.
      const regionalColumns = WORLD_COLUMNS / REGIONAL_TILE_DEGREES;
      regionalCoverage = new Set(coverage.map(key => {
        const row = Math.floor(key / WORLD_COLUMNS / REGIONAL_TILE_DEGREES);
        const column = Math.floor((key % WORLD_COLUMNS) / REGIONAL_TILE_DEGREES);
        return row * regionalColumns + column;
      }));
      status.textContent = "";
      canvas.hidden = false;
      scheduleDraw();
    } catch {
      if (!signal.aborted) status.textContent = "Terrain is unavailable.";
    } finally {
      if (!signal.aborted) overviewRequest = undefined;
    }
  });

  control.hidden = false;
  return {
    update(nextView) {
      if (view && Object.keys(nextView).every(key => view[key] === nextView[key])) return;
      view = nextView;
      draw();
    },
  };
}
