const WORLD_COLUMNS = 360;
const WORLD_ROWS = 180;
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
      const wrappedColumn = ((column % worldColumns) + worldColumns) % worldColumns;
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

export function createTerrainOverlay(canvas, control, slider, status, manifestURL, grid) {
  const context = canvas.getContext("2d");
  let view;
  let overview;
  let manifest;
  let loading = false;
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
    if (!view || !overview || Number(slider.value) === 0) return;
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

    if (manifest.regional && pixelsPerDegree >= REGIONAL_PIXELS_PER_DEGREE) {
      const { degrees, coverage } = manifest.regional;
      for (const tile of visibleTerrainTiles(tileView, degrees)) {
        if (!coverage.has(tile.key)) continue;
        const url = `${manifest.url}region/${tile.row}/${tile.wrappedColumn}.webp`;
        // Keep regional relief visible when zooming into the native tiles.
        if (pixelsPerDegree < DETAIL_PIXELS_PER_DEGREE || images.has(url)) {
          drawTile(requestTile(url, visibleURLs), tile, pixelsPerDegree * degrees);
        }
      }
    }

    const visible = pixelsPerDegree >= DETAIL_PIXELS_PER_DEGREE
      ? visibleTerrainTiles(tileView)
        .filter(({ key }) => manifest.coverage.has(key))
      : [];
    const closeDetailURL = pixelsPerDegree >= CLOSE_DETAIL_PIXELS_PER_DEGREE
      ? manifest.closeDetailURL : undefined;
    for (const tile of visible) {
      // Keep the 90 m tile visible while the larger 30 m version loads.
      const path = `detail/${tile.row}/${tile.wrappedColumn}.webp`;
      const detail = requestTile(manifest.url + path, visibleURLs);
      const closeDetail = closeDetailURL
        && requestTile(closeDetailURL + path, visibleURLs);
      drawTile(closeDetail || detail, tile, pixelsPerDegree);
    }
    for (const [url, image] of images) {
      if (!visibleURLs.has(url)) {
        releaseImage(image);
        images.delete(url);
      }
    }
    context.restore();
  }

  slider.addEventListener("input", async () => {
    const opacity = Number(slider.value) / 100;
    canvas.style.opacity = String(opacity);
    if (!opacity) {
      for (const image of images.values()) releaseImage(image);
      images.clear();
      status.textContent = "";
      return;
    }
    if (overview) {
      scheduleDraw();
    } else if (!loading) {
      loading = true;
      status.textContent = "Loading terrain…";
      try {
        const response = await fetch(manifestURL);
        if (!response.ok) throw new Error("Terrain metadata could not load");
        const {
          url, coverage, close_detail_url: closeDetailURL, regional_tile_degrees: regionalDegrees,
          overview_url: overviewURL = `${url}overview.webp`,
        } = await response.json();
        if (!/^\/terrain\/copernicus-glo90-v[1-9][0-9]*\/$/.test(url) || !Array.isArray(coverage)
            || !/^\/terrain\/copernicus-glo90-v[1-9][0-9]*\/overview\.webp$/.test(overviewURL)
            || (closeDetailURL !== undefined
              && !/^\/terrain\/copernicus-glo30-v[1-9][0-9]*\/$/.test(closeDetailURL))) {
          throw new Error("Invalid preview terrain metadata");
        }
        manifest = { url, coverage: new Set(coverage), closeDetailURL };
        if (regionalDegrees !== undefined) {
          if (!Number.isInteger(regionalDegrees) || regionalDegrees < 1
              || WORLD_ROWS % regionalDegrees !== 0) {
            throw new Error("Invalid regional terrain tile size");
          }
          // A regional image exists for every group with at least one native tile.
          const regionalColumns = WORLD_COLUMNS / regionalDegrees;
          manifest.regional = {
            degrees: regionalDegrees,
            coverage: new Set(coverage.map(key =>
              Math.floor(Math.floor(key / WORLD_COLUMNS) / regionalDegrees) * regionalColumns
              + Math.floor((key % WORLD_COLUMNS) / regionalDegrees))),
          };
        }
        overview = await loadImage(overviewURL);
        status.textContent = "";
        scheduleDraw();
      } catch {
        status.textContent = "Terrain is unavailable.";
      } finally {
        loading = false;
      }
    }
  });

  control.hidden = false;
  canvas.hidden = false;
  return {
    update(nextView) {
      view = nextView;
      draw();
    },
  };
}
