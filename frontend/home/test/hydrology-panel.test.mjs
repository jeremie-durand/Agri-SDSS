import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

import {
  flowTileJsonUrl,
  initFlowpathSection,
  scaThresholdColormap,
  thresholdLabel,
} from "../html/js/flowpath.js";
import { initHydrologyTab, resetHydrologyPanel, showHydrologyTab } from "../html/js/hydrology.js";

function deferred() {
  let resolve;
  const promise = new Promise((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

async function flush() {
  for (let i = 0; i < 10; i += 1) await new Promise((resolve) => setImmediate(resolve));
}

class FakeElement {
  constructor(id) {
    this.id = id;
    this.hidden = false;
    this.disabled = false;
    this.textContent = "";
    this.innerHTML = "";
    this.className = "";
    this.value = "";
    this.listeners = {};
  }

  addEventListener(type, handler) {
    this.listeners[type] = handler;
  }

  dispatch(type, value) {
    if (value !== undefined) this.value = value;
    return this.listeners[type]({ target: this });
  }
}

let elements;
let mapLayers;
let jobCalls;
let jobResults;
let context;
let fetchCalls;

function el(id) {
  if (!elements.has(id)) elements.set(id, new FakeElement(id));
  return elements.get(id);
}

function parcel(extra = {}) {
  return {
    type: "Feature",
    properties: {},
    geometry: {
      type: "Polygon",
      coordinates: [[[-72.0, 46.0], [-71.99, 46.0], [-71.99, 46.01], [-72.0, 46.01], [-72.0, 46.0]]],
    },
    ...extra,
  };
}

function runJob(processId, body) {
  jobCalls.push({ processId, body });
  const pending = deferred();
  jobResults.push(pending);
  return pending.promise;
}

const FLOW_RESULT = {
  assets: {
    sca: { tilejson: "https://sdss.example/raster-api/cog/WebMercatorQuad/tilejson.json?url=sca.tif&rescale=0,1" },
    ls: { tilejson: "https://sdss.example/raster-api/cog/WebMercatorQuad/tilejson.json?url=ls.tif&rescale=0,10" },
    slope: { tilejson: "https://sdss.example/raster-api/cog/WebMercatorQuad/tilejson.json?url=slope.tif" },
    filled_dtm: { tilejson: "https://sdss.example/raster-api/cog/WebMercatorQuad/tilejson.json?url=dtm.tif" },
  },
  summary: { slope: { mean_percent: 3 }, ls: { mean: 1 } },
};

let windowListeners;

function fireOutlineSettled() {
  windowListeners["sdss-parcel-outline"].forEach((handler) => handler());
}

beforeEach(() => {
  windowListeners = {};
  elements = new Map();
  mapLayers = new Set();
  jobCalls = [];
  jobResults = [];
  fetchCalls = [];
  context = { collectionId: "bdppad_demo", feature: parcel() };

  const T = new Proxy({}, { get: (_target, key) => String(key) });
  globalThis.window = {
    T: { en: T, fr: T },
    lang: "en",
    location: { origin: "https://sdss.example" },
    addEventListener: (type, handler) => {
      (windowListeners[type] ||= []).push(handler);
    },
  };
  globalThis.document = { getElementById: el };
  globalThis.fetch = async (url) => {
    fetchCalls.push(url);
    const query = url.split("?")[1];
    return { ok: true, json: async () => ({ tiles: [`https://sdss.example/raster-api/cog/tiles/{z}/{x}/{y}?${query}`] }) };
  };
  globalThis.L = {
    latLngBounds: (a, b) => [a, b],
    tileLayer: (url, options) => ({
      url,
      options,
      setUrlCalls: 0,
      setUrl(next) {
        this.url = next;
        this.setUrlCalls += 1;
      },
      addTo(map) {
        map.addLayer(this);
        return this;
      },
    }),
    layerGroup: (layers) => ({
      layers,
      addTo(map) {
        map.addLayer(this);
        return this;
      },
    }),
  };
  const map = {
    addLayer: (layer) => mapLayers.add(layer),
    removeLayer: (layer) => mapLayers.delete(layer),
  };
  initFlowpathSection(map, runJob, () => context, { debounceMs: 0 });
  initHydrologyTab(map, () => context, { runJob });
  resetHydrologyPanel();
});

test("nothing is sent before the tab is shown", async () => {
  await flush();
  assert.deepEqual(jobCalls, []);
  showHydrologyTab();
  await flush();
  assert.deepEqual(jobCalls, []);
});

test("an AAC cell sends nothing and asks for a parcel", async () => {
  context = { collectionId: "aac_2024", feature: parcel({ approximate: true }) };
  showHydrologyTab();
  assert.equal(el("somHydroStatus").textContent, "hydro-status-aac");
  assert.equal(el("somFlowpathRun").disabled, true);
  el("somFlowpathRun").dispatch("click");
  await flush();
  assert.deepEqual(jobCalls, []);
});

test("a click box sends nothing and shows the outline message", async () => {
  context = { collectionId: "bdppad_demo", feature: parcel({ approximate: true }) };
  showHydrologyTab();
  assert.equal(el("somHydroStatus").textContent, "hydro-status-approximate");
  assert.equal(el("somFlowpathRun").disabled, true);
  el("somFlowpathRun").dispatch("click");
  await flush();
  assert.deepEqual(jobCalls, []);
});

test("an exact outline is sent to lidar-flowpath on demand", async () => {
  showHydrologyTab();
  el("somFlowpathRun").dispatch("click");
  assert.equal(jobCalls.length, 1);
  assert.equal(jobCalls[0].processId, "lidar-flowpath");
  assert.deepEqual(jobCalls[0].body.inputs.polygon, context.feature.geometry);
  jobResults[0].resolve(FLOW_RESULT);
  await flush();
  assert.equal(mapLayers.size, 1);
});

test("a flow run that ends after a reset adds no overlay", async () => {
  showHydrologyTab();
  el("somFlowpathRun").dispatch("click");
  resetHydrologyPanel();
  context = { collectionId: "bdppad_demo", feature: parcel() };
  jobResults[0].resolve(FLOW_RESULT);
  await flush();
  assert.equal(mapLayers.size, 0);
  assert.equal(el("somFlowpathLegend").hidden, true);
});

test("a reset removes the previous parcel's flow overlay", async () => {
  showHydrologyTab();
  el("somFlowpathRun").dispatch("click");
  jobResults[0].resolve(FLOW_RESULT);
  await flush();
  assert.equal(mapLayers.size, 1);
  resetHydrologyPanel();
  assert.equal(mapLayers.size, 0);
  assert.equal(el("somFlowpathLegend").hidden, true);
});

test("an outline still loading does not block the flow run once it arrives", async () => {
  context = {
    collectionId: "bdppad_demo",
    feature: parcel({ approximate: true, outlinePending: true }),
  };
  showHydrologyTab();
  assert.equal(el("somHydroStatus").textContent, "hydro-status-outline-loading");
  assert.equal(el("somFlowpathRun").disabled, false);
  el("somFlowpathRun").dispatch("click");
  await flush();
  assert.deepEqual(jobCalls, []);
  assert.equal(el("somFlowpathStatus").textContent.includes("flowpath-outline-pending"), true);

  context = { collectionId: "bdppad_demo", feature: parcel() };
  showHydrologyTab();
  assert.equal(el("somHydroStatus").textContent, "");
  el("somFlowpathRun").dispatch("click");
  assert.equal(jobCalls.length, 1);
  assert.deepEqual(jobCalls[0].body.inputs.polygon, context.feature.geometry);
});

test("a run for a previous parcel does not re-enable the button of the next one", async () => {
  showHydrologyTab();
  el("somFlowpathRun").dispatch("click");
  resetHydrologyPanel();
  context = { collectionId: "bdppad_demo", feature: parcel() };
  showHydrologyTab();
  el("somFlowpathRun").dispatch("click");
  assert.equal(jobCalls.length, 2);
  assert.equal(el("somFlowpathRun").disabled, true);
  jobResults[0].resolve(FLOW_RESULT);
  await flush();
  assert.equal(el("somFlowpathRun").disabled, true);
  assert.equal(mapLayers.size, 0);
  jobResults[1].resolve(FLOW_RESULT);
  await flush();
  assert.equal(el("somFlowpathRun").disabled, false);
  assert.equal(mapLayers.size, 1);
});

test("showing the tab again during a run keeps the run button disabled", async () => {
  showHydrologyTab();
  el("somFlowpathRun").dispatch("click");
  showHydrologyTab();
  assert.equal(el("somFlowpathRun").disabled, true);
  el("somFlowpathRun").dispatch("click");
  assert.equal(jobCalls.length, 1);
  jobResults[0].resolve(FLOW_RESULT);
  await flush();
  assert.equal(el("somFlowpathRun").disabled, false);
});

test("an outline lookup that ends without a parcel shows the outline message on the open tab", () => {
  const pending = parcel({ approximate: true, outlinePending: true });
  context = { collectionId: "bdppad_demo", feature: pending };
  showHydrologyTab();
  assert.equal(el("somHydroStatus").textContent, "hydro-status-outline-loading");
  pending.outlinePending = false;
  fireOutlineSettled();
  assert.equal(el("somHydroStatus").textContent, "hydro-status-approximate");
  assert.equal(el("somFlowpathRun").disabled, true);
});

test("an outline that arrives while the tab is open clears the loading status", () => {
  context = {
    collectionId: "bdppad_demo",
    feature: parcel({ approximate: true, outlinePending: true }),
  };
  showHydrologyTab();
  context = { collectionId: "bdppad_demo", feature: parcel() };
  fireOutlineSettled();
  assert.equal(el("somHydroStatus").textContent, "");
  assert.equal(el("somFlowpathRun").disabled, false);
});

test("an outline that settles while another tab is shown changes nothing until the tab opens", () => {
  const pending = parcel({ approximate: true, outlinePending: true });
  context = { collectionId: "bdppad_demo", feature: pending };
  showHydrologyTab();
  el("somPanelHydro").hidden = true;
  pending.outlinePending = false;
  fireOutlineSettled();
  assert.equal(el("somHydroStatus").textContent, "hydro-status-outline-loading");
  showHydrologyTab();
  assert.equal(el("somHydroStatus").textContent, "hydro-status-approximate");
});

function onlyLayer() {
  assert.equal(mapLayers.size, 1);
  return [...mapLayers][0];
}

function tileParams(url) {
  return new URLSearchParams(url.split("?")[1]);
}

async function runToResult() {
  showHydrologyTab();
  el("somFlowpathRun").dispatch("click");
  jobResults[0].resolve(FLOW_RESULT);
  await flush();
}

test("a run shows flow concentration first, with the threshold slider", async () => {
  await runToResult();
  assert.equal(fetchCalls.length, 1);
  const params = tileParams(fetchCalls[0]);
  assert.equal(params.get("url"), "sca.tif");
  assert.equal(params.get("expression"), "log10(b1)");
  assert.equal(params.get("rescale"), "0,4");
  assert.equal(params.get("colormap"), scaThresholdColormap(2));
  assert.equal(fetchCalls[0].startsWith("/raster-api/"), true);
  assert.equal(tileParams(onlyLayer().url).get("expression"), "log10(b1)");
  assert.equal(el("somFlowpathLayers").hidden, false);
  assert.equal(el("somFlowpathThresholdRow").hidden, false);
  assert.equal(el("somFlowpathLegendTitle").textContent, "flowpath-legend-sca");
});

test("switching layer swaps the overlay and fetches only that layer's tilejson", async () => {
  await runToResult();
  const first = onlyLayer();
  el("somFlowpathLayer").dispatch("change", "slope");
  await flush();
  assert.equal(mapLayers.has(first), false);
  const slope = onlyLayer();
  assert.equal(tileParams(slope.url).get("url"), "slope.tif");
  assert.equal(tileParams(slope.url).has("expression"), false);
  assert.equal(fetchCalls.length, 2);
  assert.equal(tileParams(fetchCalls[1]).get("url"), "slope.tif");
  assert.equal(jobCalls.length, 1);
  assert.equal(el("somFlowpathThresholdRow").hidden, true);
  assert.equal(el("somFlowpathLegendTitle").textContent, "flowpath-legend-slope");

  el("somFlowpathLayer").dispatch("change", "relief");
  await flush();
  const relief = onlyLayer();
  assert.equal(relief.layers.length, 2);
  assert.deepEqual(relief.layers.map((layer) => tileParams(layer.url).get("algorithm")), ["hillshade", "contours"]);
  const contours = tileParams(relief.layers[1].url);
  assert.equal(contours.get("expression"), "b1*20");
  assert.deepEqual(JSON.parse(contours.get("algorithm_params")), { increment: 20, thickness: 1 });
  assert.equal(fetchCalls.length, 3);
  assert.equal(tileParams(fetchCalls[2]).get("url"), "dtm.tif");
});

test("a layer answer that arrives after another switch is dropped", async () => {
  await runToResult();
  const slow = deferred();
  const fastFetch = globalThis.fetch;
  globalThis.fetch = (url) => {
    fetchCalls.push(url);
    return slow.promise;
  };
  el("somFlowpathLayer").dispatch("change", "ls");
  globalThis.fetch = fastFetch;
  el("somFlowpathLayer").dispatch("change", "slope");
  await flush();
  slow.resolve({ ok: true, json: async () => ({ tiles: ["https://sdss.example/late/{z}/{x}/{y}?url=ls.tif"] }) });
  await flush();
  assert.equal(tileParams(onlyLayer().url).get("url"), "slope.tif");
});

test("the remove button leaves no flow overlay and hides the layer controls", async () => {
  await runToResult();
  el("somFlowpathRemove").dispatch("click");
  assert.equal(mapLayers.size, 0);
  assert.equal(el("somFlowpathLayers").hidden, true);
  assert.equal(el("somFlowpathThresholdRow").hidden, true);
});

test("moving the threshold rewrites the colormap without a tilejson or process request", async () => {
  await runToResult();
  const layer = onlyLayer();
  el("somFlowpathThreshold").dispatch("input", "3");
  assert.equal(el("somFlowpathThresholdValue").textContent, thresholdLabel(3, "en"));
  assert.equal(el("somFlowpathClasses").innerHTML.includes(thresholdLabel(3, "en")), true);
  assert.equal(el("somFlowpathClasses").innerHTML.includes(thresholdLabel(4, "en")), true);
  el("somFlowpathThreshold").dispatch("input", "3.5");
  await new Promise((resolve) => setTimeout(resolve, 5));
  assert.equal(fetchCalls.length, 1);
  assert.equal(jobCalls.length, 1);
  assert.equal(onlyLayer(), layer);
  assert.equal(layer.setUrlCalls, 1);
  assert.equal(tileParams(layer.url).get("colormap"), scaThresholdColormap(3.5));
  assert.equal(tileParams(layer.url).get("expression"), "log10(b1)");
  assert.equal(layer.url.includes("/{z}/{x}/{y}?"), true);
});

test("the language toggle redraws the flow legend without a request", async () => {
  await runToResult();
  window.lang = "fr";
  window.T.fr = { "flowpath-legend-sca": "Concentration" };
  windowListeners["sdss-lang-change"].forEach((handler) => handler());
  assert.equal(el("somFlowpathLegendTitle").textContent, "Concentration");
  assert.equal(el("somFlowpathThresholdValue").textContent, thresholdLabel(2, "fr"));
  assert.equal(fetchCalls.length, 1);
  assert.equal(jobCalls.length, 1);
});

test("cells below the threshold are transparent and the rest is blue", () => {
  const entries = JSON.parse(scaThresholdColormap(2));
  assert.deepEqual(entries[0], [[0, 127.5], [0, 0, 0, 0]]);
  assert.equal(entries.length, 5);
  assert.deepEqual(entries[1][0], [127.5, 159.38]);
  assert.equal(entries[4][0][1], 256);
  assert.equal(entries.slice(1).every(([, color]) => color[3] === 255), true);
});

test("the threshold label reads the area in metres in the UI language", () => {
  assert.equal(thresholdLabel(3, "fr"), "1\u00a0000 m");
  assert.equal(thresholdLabel(3, "en"), "1,000 m");
  assert.equal(thresholdLabel(2, "en"), "100 m");
  assert.equal(thresholdLabel(2.5, "en"), "320 m");
});

test("the tilejson URL stays same-origin and replaces the display parameters", () => {
  const url = flowTileJsonUrl(FLOW_RESULT.assets.ls.tilejson, "ls", 2, "https://sdss.example");
  assert.equal(url.startsWith("/raster-api/cog/WebMercatorQuad/tilejson.json?"), true);
  const params = tileParams(url);
  assert.equal(params.getAll("rescale").length, 1);
  assert.equal(params.get("rescale"), "0,10");
});

test("a threshold moved while the first tilejson loads applies to the new layer", async () => {
  const slow = deferred();
  const fastFetch = globalThis.fetch;
  globalThis.fetch = (url) => {
    fetchCalls.push(url);
    return slow.promise.then(() => fastFetch(url));
  };
  showHydrologyTab();
  el("somFlowpathRun").dispatch("click");
  jobResults[0].resolve(FLOW_RESULT);
  await flush();
  el("somFlowpathThreshold").dispatch("input", "3");
  await new Promise((resolve) => setTimeout(resolve, 5));
  slow.resolve();
  await flush();
  globalThis.fetch = fastFetch;
  assert.equal(tileParams(onlyLayer().url).get("colormap"), scaThresholdColormap(3));
});

test("a layer whose tilejson fails leaves no overlay and keeps the layer choice", async () => {
  await runToResult();
  globalThis.fetch = async (url) => {
    fetchCalls.push(url);
    return { ok: false, status: 502 };
  };
  el("somFlowpathLayer").dispatch("change", "slope");
  await flush();
  assert.equal(mapLayers.size, 0);
  assert.equal(el("somFlowpathStatus").textContent.includes("flowpath-error"), true);
  assert.equal(el("somFlowpathLayers").hidden, false);
});
