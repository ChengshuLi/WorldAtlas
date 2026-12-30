import { loadLocalGrid, cellValue, wrapColumn } from "./grid-data.js";
import { createRenderer, replaceWithCanvas } from "./grid-renderer.js";
import { createTerrainOverlay } from "./terrain.js";
import { bindEntitySearch } from "./entity-search.js";
import {
  makeModeDisplay,
  matchingLegendItems,
  toggleSelection,
  activeCategoryCodes,
} from "./legend-model.js";

const $ = (selector) => document.querySelector(selector);
const map = $("#map");
let canvas = $("#canvas");
const status = $("#status");
const selection = $("#selection");
const legendButtons = new Map();

let meta, data, renderer;
let terrain;
let items = [];
let categoriesByCode;
let activeModeId;
let selectedGroups = new Set();
let hoveredGroup = null;
let mapPointer = null;
let selectedCell = null;
let scale = 1;
let requestedScale = null; // World view follows the viewport's fit scale.
let ox = 0;
let oy = 0;
let dpr = 1;
let viewportWidth = map.clientWidth;
let viewportHeight = map.clientHeight;
let drawing = false;

function minScale(width = viewportWidth, height = viewportHeight) {
  return Math.min(width / meta.width, height / meta.height);
}

function updateView() {
  scale = Math.max(minScale(), scale);
  const period = meta.width * scale;
  ox %= period;
  if (ox > 0) ox -= period;

  const height = meta.height * scale;
  oy =
    height <= viewportHeight
      ? (viewportHeight - height) / 2
      : Math.min(0, Math.max(viewportHeight - height, oy));
  // Zoom and keyboard navigation can change the cell under a stationary pointer.
  if (mapPointer) highlightGroup(ownerOf(cellAt(mapPointer)));
  requestDraw();
}

function fitWorld() {
  if (!meta) return;
  requestedScale = null;
  scale = minScale();
  ox = (viewportWidth - meta.width * scale) / 2;
  oy = (viewportHeight - meta.height * scale) / 2;
  updateView();
}

function zoom(
  factor,
  x = viewportWidth / 2,
  y = viewportHeight / 2,
  nextX = x,
  nextY = y,
) {
  if (!meta) return;
  const minimum = minScale();
  const nextScale = Math.max(minimum, Math.min(36, scale * factor));
  if (factor !== 1) requestedScale = nextScale === minimum ? null : nextScale;
  ox = nextX - ((x - ox) * nextScale) / scale;
  oy = nextY - ((y - oy) * nextScale) / scale;
  scale = nextScale;
  updateView();
}

function requestDraw() {
  if (drawing) return;
  drawing = true;
  requestAnimationFrame(() => {
    drawing = false;
    if (!renderer) return;
    renderer.draw({
      scale,
      ox,
      oy,
      dpr,
      selected: selectedCell,
      activeCodes: activeCategoryCodes(items, selectedGroups, hoveredGroup),
      outlineCodes: activeCategoryCodes(items, selectedGroups),
    });
    terrain?.update({ scale, ox, oy, dpr, width: viewportWidth, height: viewportHeight });
  });
}

function resize() {
  const width = map.clientWidth;
  const height = map.clientHeight;
  if (!width || !height) return;

  if (renderer && (width !== viewportWidth || height !== viewportHeight)) {
    const nextScale = Math.max(minScale(width, height), requestedScale ?? 0);
    const ratio = nextScale / scale;
    ox = width / 2 - (viewportWidth / 2 - ox) * ratio;
    oy = height / 2 - (viewportHeight / 2 - oy) * ratio;
    scale = nextScale;
  }
  viewportWidth = width;
  viewportHeight = height;

  dpr = Math.min(devicePixelRatio || 1, 2);
  canvas.width = Math.round(width * dpr);
  canvas.height = Math.round(height * dpr);
  if (renderer) updateView();
}

function cellAt({ clientX, clientY }) {
  const bounds = canvas.getBoundingClientRect();
  const px = Math.floor((clientX - bounds.left) * canvas.width / bounds.width);
  const py = Math.floor((clientY - bounds.top) * canvas.height / bounds.height);
  if (px < 0 || px >= canvas.width || py < 0 || py >= canvas.height) return null;

  // Both renderers sample the center of each backing pixel.
  const pixelScale = scale * dpr;
  const x = wrapColumn(Math.floor((px + 0.5 - ox * dpr) / pixelScale), meta.width);
  const y = Math.floor((py + 0.5 - oy * dpr) / pixelScale);
  if (y < 0 || y >= meta.height) return null;
  return { x, y, code: cellValue(data.rows, data.runs, x, y) };
}

function ownerOf(cell) {
  return categoriesByCode.get(cell?.code)?.ownerId ?? null;
}

function cellCount(item) {
  return `${Number(item.count).toLocaleString()} cells`;
}

function updateSelection() {
  $("#legend-clear").hidden = selectedGroups.size === 0;
  const cell = selectedCell;
  if (cell) {
    const category = categoriesByCode.get(cell.code);
    const lon = -180 + (cell.x + 0.5) * meta.step;
    const lat = 90 - (cell.y + 0.5) * meta.step;
    selection.textContent = `Cell ${cell.x}, ${cell.y} · ${lat.toFixed(5)}°, ${lon.toFixed(5)}° · ${category?.name || "Unknown"} (${category?.physical_class || "unknown"})`;
  } else if (selectedGroups.size === 1) {
    const item = items.find(item => selectedGroups.has(item.id));
    selection.textContent = `${item.name} · ${cellCount(item)}`;
  } else if (selectedGroups.size) {
    selection.textContent = `${selectedGroups.size} selected`;
  } else {
    selection.textContent = "Click a cell to select it.";
  }
  requestDraw();
}

function highlightGroup(id) {
  if (id === hoveredGroup) return;
  legendButtons.get(hoveredGroup)?.classList.remove("highlighted");
  hoveredGroup = id;
  legendButtons.get(id)?.classList.add("highlighted");
  requestDraw();
}

function toggleGroup(id) {
  selectedGroups = toggleSelection(selectedGroups, id);
  highlightGroup(null);
  legendButtons.get(id)?.setAttribute("aria-pressed", String(selectedGroups.has(id)));
  updateSelection();
}

function renderLegend() {
  const list = $("#legend-list");
  list.replaceChildren();
  legendButtons.clear();
  const visible = matchingLegendItems(items, $("#legend-search").value);
  if (!visible.length) {
    const empty = document.createElement("div");
    empty.className = "legend-empty";
    empty.textContent = "No matching areas.";
    list.append(empty);
    return;
  }

  for (const item of visible) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "legend-item";
    button.setAttribute("aria-pressed", String(selectedGroups.has(item.id)));

    const swatch = document.createElement("i");
    swatch.className = "swatch";
    swatch.style.backgroundColor = `rgb(${item.color.join(",")})`;
    swatch.setAttribute("aria-hidden", "true");

    const name = document.createElement("span");
    name.className = "legend-name";
    name.textContent = item.name;

    const count = document.createElement("span");
    count.className = "legend-count";
    count.textContent = cellCount(item);
    button.append(swatch, name, count);

    button.addEventListener("pointerenter", () => highlightGroup(item.id));
    button.addEventListener("pointerleave", () => highlightGroup(null));
    button.addEventListener("focus", () => highlightGroup(item.id));
    button.addEventListener("blur", () => highlightGroup(null));
    button.addEventListener("click", () => toggleGroup(item.id));
    legendButtons.set(item.id, button);
    list.append(button);
  }
}

function setLegend(open) {
  const panel = $("#legend-panel");
  panel.hidden = !open;
  const toggle = $("#legend-toggle");
  toggle.hidden = open;
  toggle.setAttribute("aria-expanded", String(open));
  highlightGroup(null);
  if (open && selectedGroups.size === 1) {
    const [id] = selectedGroups;
    legendButtons.get(id)?.scrollIntoView({ block: "nearest" });
  }
  (open ? panel : toggle).focus({ preventScroll: true });
}

function bindLegendControls() {
  $("#legend-collapse").addEventListener("click", () => setLegend(false));
  $("#legend-toggle").addEventListener("click", () => setLegend(true));
  $("#legend-search").addEventListener("input", () => {
    highlightGroup(null);
    renderLegend();
  });
  $("#legend-clear").addEventListener("click", () => {
    selectedGroups.clear();
    highlightGroup(null);
    renderLegend();
    $("#legend-panel").focus({ preventScroll: true });
    updateSelection();
  });
}

function bindMapControls() {
  $("#tool-in").addEventListener("click", () => zoom(2));
  $("#tool-out").addEventListener("click", () => zoom(0.5));
  $("#tool-world").addEventListener("click", fitWorld);
  $("#tool-sources").addEventListener("click", () => $("#sources-dialog").showModal());
}

function bindCanvasControls() {
  const pointers = new Map();
  let drag = null;
  let pinch = null;
  const startDrag = ({ x, y }, panning = false) => ({ x, y, ox, oy, panning });

  function clearMapHover() {
    if (!mapPointer) return;
    mapPointer = null;
    highlightGroup(null);
  }

  function measurePinch() {
    const [a, b] = pointers.values();
    return {
      x: (a.x + b.x) / 2,
      y: (a.y + b.y) / 2,
      distance: Math.hypot(b.x - a.x, b.y - a.y),
    };
  }

  canvas.addEventListener("pointerleave", clearMapHover);
  canvas.addEventListener("pointerdown", (event) => {
    if (!data || event.button > 0 || pointers.size === 2) return;
    const active = pointers.values().next().value;
    if (active && (active.type !== "touch" || event.pointerType !== "touch")) return;

    mapPointer = null;
    const point = { x: event.offsetX, y: event.offsetY, type: event.pointerType };
    canvas.focus({ preventScroll: true });
    canvas.setPointerCapture(event.pointerId);
    pointers.set(event.pointerId, point);
    if (pointers.size === 2) {
      pinch = measurePinch();
      drag = null;
    } else {
      drag = startDrag(point);
    }
  });
  canvas.addEventListener("pointermove", (event) => {
    if (!pointers.size && !event.buttons && event.pointerType !== "touch") {
      mapPointer = { clientX: event.clientX, clientY: event.clientY };
      highlightGroup(ownerOf(cellAt(mapPointer)));
      return;
    }
    const point = pointers.get(event.pointerId);
    if (!point) return;
    point.x = event.offsetX;
    point.y = event.offsetY;
    if (pinch) {
      const next = measurePinch();
      if (pinch.distance && next.distance) {
        zoom(next.distance / pinch.distance, pinch.x, pinch.y, next.x, next.y);
      }
      pinch = next;
      return;
    }
    const dx = point.x - drag.x;
    const dy = point.y - drag.y;
    if (!drag.panning && Math.hypot(dx, dy) < 5) return;
    highlightGroup(null);
    drag.panning = true;
    ox = drag.ox + dx;
    oy = drag.oy + dy;
    updateView();
  });
  function finishPointer(event) {
    if (!pointers.delete(event.pointerId)) return;
    if (pinch) {
      pinch = null;
      drag = startDrag(pointers.values().next().value, true);
      return;
    }
    highlightGroup(null);
    if (event.type === "pointerup" && !drag.panning) {
      selectedCell = cellAt(event);
      const id = ownerOf(selectedCell);
      if (id === null) updateSelection();
      else toggleGroup(id);
    }
    drag = null;
  }
  canvas.addEventListener("pointerup", finishPointer);
  canvas.addEventListener("pointercancel", finishPointer);
  canvas.addEventListener("lostpointercapture", finishPointer);
  canvas.addEventListener(
    "wheel",
    (event) => {
      if (!data) return;
      event.preventDefault();
      zoom(Math.exp(-event.deltaY * 0.002), event.offsetX, event.offsetY);
    },
    { passive: false },
  );
  canvas.addEventListener("keydown", (event) => {
    if (!data || event.defaultPrevented || event.isComposing || event.altKey) return;
    const key = event.key.toLowerCase();
    if (event.ctrlKey || event.metaKey) {
      if (
        key === "c" &&
        !event.shiftKey &&
        selectedCell &&
        !document.getSelection()?.toString() &&
        navigator.clipboard
      ) {
        event.preventDefault();
        navigator.clipboard.writeText(selection.textContent).catch((error) => {
          console.warn("Could not copy the selected map cell.", error);
        });
      }
      return;
    }
    if (key === "+" || key === "=") {
      event.preventDefault();
      zoom(2);
      return;
    }
    if (key === "-") {
      event.preventDefault();
      zoom(0.5);
      return;
    }
    const delta = { w: [0, 64], a: [64, 0], s: [0, -64], d: [-64, 0] }[key];
    if (delta) {
      event.preventDefault();
      ox += delta[0];
      oy += delta[1];
      updateView();
    }
  });
  canvas.addEventListener("webglcontextlost", (event) => {
    event.preventDefault();
    pointers.clear();
    clearMapHover();
    renderer.destroy();
    try {
      setRenderer(replaceWithCanvas(canvas, meta, data));
      requestDraw();
    } catch (error) {
      renderer = null;
      data = null;
      showError(error);
    }
  }, { once: true });
}

function setRenderer(next) {
  renderer = next;
  canvas = renderer.canvas;
  bindCanvasControls();
}

function showError(error) {
  status.textContent = error?.message || String(error);
  status.classList.add("error");
}

function applyMode(mode, selectedId = null) {
  const display = makeModeDisplay(mode, meta);
  activeModeId = mode.level_id;
  items = display.items;
  categoriesByCode = display.categoriesByCode;
  meta.palette = display.palette;
  selectedGroups.clear();
  if (selectedId !== null) {
    selectedGroups.add(selectedId);
    selectedCell = null;
  }
  hoveredGroup = null;
  mapPointer = null;

  const search = $("#legend-search");
  search.value = "";
  const label = `Search ${mode.label.toLowerCase()}s`;
  search.labels[0].textContent = label;
  search.placeholder = label + "…";
  $("#legend-list").setAttribute("aria-label", mode.label);
  const unbuilt = $("#legend-unbuilt");
  unbuilt.hidden = display.unbuiltCells === 0;
  unbuilt.textContent = `Unbuilt at this level · ${display.unbuiltCells.toLocaleString()} cells`;
  for (const button of $("#map-modes").children)
    button.setAttribute("aria-pressed", String(button.dataset.level === activeModeId));
  $("#legend-list").scrollTop = 0;
  renderLegend();
  updateSelection();
}

function bindModeControls() {
  bindEntitySearch(meta.modes, (mode, id) => {
    applyMode(mode, id);
    legendButtons.get(id)?.scrollIntoView({ block: "nearest" });
    fitWorld();
    canvas.focus({ preventScroll: true });
  });
  const buttons = $("#map-modes");
  if (meta.modes.length < 2) return;
  buttons.hidden = false;
  for (const mode of meta.modes) {
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.level = mode.level_id;
    button.textContent = mode.label;
    button.setAttribute("aria-pressed", String(mode.level_id === activeModeId));
    button.addEventListener("click", () => {
      if (mode.level_id !== activeModeId) applyMode(mode);
    });
    buttons.append(button);
  }
}

async function startViewer() {
  const controller = new AbortController();
  const { signal } = controller;
  try {
    const configURL = new URL("./config.json", import.meta.url);
    const response = await fetch(configURL);
    if (!response.ok) throw Error("Map configuration could not load");
    meta = await response.json();
    if (meta.inland_water_release) {
      $("#inland-water-release").textContent = `, release ${meta.inland_water_release}`;
    }
    const mode = meta.modes.find(({ level_id }) => level_id === meta.default_mode);
    const grid = await loadLocalGrid(meta, configURL, signal);
    data = grid;
    applyMode(mode);
    if (meta.map_version) {
      const release = $("#map-release");
      release.textContent = `${meta.map_version.toUpperCase()} · SHA-256 ${meta.combined_sha256.slice(0, 12)}`;
      release.title = `SHA-256 of the decoded rows and runs. Full hash: ${meta.combined_sha256}`;
    }
    setRenderer(createRenderer(canvas, meta, grid));
    bindModeControls();
    if (meta.terrain && location.pathname.startsWith("/releases/")) {
      terrain = createTerrainOverlay(
        $("#terrain-canvas"), $("#terrain-control"), $("#terrain-toggle"),
        $("#terrain-status"), new URL(meta.terrain, configURL), meta, grid,
      );
      $("#terrain-source").hidden = false;
    }
    resize();
    fitWorld();
    status.textContent = "";
  } catch (error) {
    controller.abort();
    showError(error);
  }
}

bindLegendControls();
bindMapControls();
new ResizeObserver(resize).observe(map);
await startViewer();

window.addEventListener("pagehide", (event) => {
  if (!event.persisted) renderer?.destroy();
});
