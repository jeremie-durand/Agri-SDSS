import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { beforeEach, test } from "node:test";
import vm from "node:vm";

import {
  flowTileJsonUrl,
  initFlowpathSection,
  scaThresholdColormap,
  thresholdLabel,
} from "../html/js/flowpath.js";
import {
  clipWater,
  drainageShares,
  formatDistance,
  initHydrologyTab,
  nearestStationWithData,
  rainPeriod,
  resetHydrologyPanel,
  showHydrologyTab,
  waterBox,
} from "../html/js/hydrology.js";

function loadTurf() {
  const source = readFileSync(new URL("../html/js/turf.min.js", import.meta.url), "utf8");
  const sandbox = {};
  sandbox.globalThis = sandbox;
  sandbox.self = sandbox;
  vm.runInNewContext(source, sandbox);
  return sandbox.turf;
}

const turf = loadTurf();

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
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
let postCalls;
let testMap;
let charts;
let waterCalls;

function postProcess(processId, inputs) {
  const pending = deferred();
  postCalls.push({ processId, inputs, pending });
  return pending.promise;
}

function postFor(processId, index = 0) {
  return postCalls.filter((call) => call.processId === processId)[index];
}

function fetchWater(box) {
  const pending = deferred();
  waterCalls.push({ box, pending });
  return pending.promise;
}

function makeChart(canvas, config) {
  const chart = { canvas, config, destroyed: false, destroy() { this.destroyed = true; } };
  charts.push(chart);
  return chart;
}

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
  postCalls = [];
  charts = [];
  waterCalls = [];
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
    polyline: (latlngs, options) => ({ kind: "polyline", latlngs, options }),
    circleMarker: (latlng, options) => ({ kind: "circleMarker", latlng, options }),
    geoJSON: (data, options) => ({ kind: "geoJSON", data, options }),
    layerGroup: (layers) => ({
      layers,
      addLayer(layer) {
        this.layers.push(layer);
      },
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
  testMap = map;
  initFlowpathSection(map, runJob, () => context, { debounceMs: 0 });
  initHydrologyTab(map, () => context, {
    postProcess,
    fetchWater,
    turf,
    makeChart,
    today: () => new Date(2026, 6, 15),
  });
  resetHydrologyPanel();
});

test("nothing is sent before the tab is shown", async () => {
  await flush();
  assert.deepEqual(jobCalls, []);
  assert.deepEqual(postCalls, []);
  assert.deepEqual(waterCalls, []);
  showHydrologyTab();
  await flush();
  assert.deepEqual(jobCalls, []);
  assert.deepEqual(waterCalls, []);
  assert.deepEqual(postCalls.map((call) => call.processId).sort(), ["msc-observations", "pedo-coverage", "water-distance"]);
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
  const flowSummary = el("somFlowpathSummary").textContent;
  assert.match(flowSummary, /flowpath-slope.*3\.0 %/);
  assert.match(flowSummary, /flowpath-ls.*1\.00/);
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

test("a layer whose tilejson fails leaves no overlay and clears the layer choice", async () => {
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
  assert.equal(el("somFlowpathLayer").value, "");
});

test("a layer whose tilejson failed can be chosen again", async () => {
  await runToResult();
  const working = globalThis.fetch;
  globalThis.fetch = async (url) => {
    fetchCalls.push(url);
    return { ok: false, status: 502 };
  };
  el("somFlowpathLayer").dispatch("change", "slope");
  await flush();
  globalThis.fetch = working;
  el("somFlowpathLayer").dispatch("change", "slope");
  await flush();
  assert.equal(tileParams(onlyLayer().url).get("url"), "slope.tif");
  assert.equal(el("somFlowpathStatus").textContent, "");
  assert.equal(el("somFlowpathLayer").value, "slope");
});

test("the loading status stays while the first layer's tilejson loads", async () => {
  const slow = deferred();
  const working = globalThis.fetch;
  globalThis.fetch = (url) => {
    fetchCalls.push(url);
    return slow.promise.then(() => working(url));
  };
  showHydrologyTab();
  el("somFlowpathRun").dispatch("click");
  jobResults[0].resolve(FLOW_RESULT);
  await flush();
  assert.equal(el("somFlowpathStatus").textContent, "flowpath-loading");
  slow.resolve();
  await flush();
  globalThis.fetch = working;
  assert.equal(el("somFlowpathStatus").textContent, "");
});

test("a reset during a flow run leaves the next parcel's button usable", () => {
  showHydrologyTab();
  el("somFlowpathRun").dispatch("click");
  assert.equal(el("somFlowpathRun").disabled, true);
  resetHydrologyPanel();
  assert.equal(el("somFlowpathRun").disabled, false);
});

test("vector.js fires the outline event the hydrology tab listens to once the lookup settles", () => {
  const vector = readFileSync(new URL("../html/js/vector.js", import.meta.url), "utf8");
  const hydrology = readFileSync(new URL("../html/js/hydrology.js", import.meta.url), "utf8");
  assert.match(vector, /\.finally\(function\s*\(\)\s*\{\s*window\.dispatchEvent\(new CustomEvent\('sdss-parcel-outline'\)\)/);
  assert.match(hydrology, /addEventListener\('sdss-parcel-outline'/);
});

const WATER_ANSWER = { distance_m: 350, parcel_point: [-71.995, 46.005], nearest_point: [-71.99, 46.008] };

function station(id, coordinates, pr) {
  const time = pr.map((_v, i) => `2026-06-${String(i + 1).padStart(2, "0")}`);
  return {
    type: "Feature",
    geometry: { type: "Point", coordinates },
    properties: { station_id: id, station_name: `Station ${id}`, data: { time, pr } },
  };
}

function waterLayers() {
  return [...mapLayers].filter((layer) => layer.layers && layer.layers.some((l) => l.kind === "polyline"));
}

test("each request is sent once per parcel with the polygon, across tab switches", async () => {
  showHydrologyTab();
  showHydrologyTab();
  await flush();
  assert.equal(postCalls.length, 3);
  for (const call of postCalls) {
    assert.equal(call.inputs.location_type, "polygon");
    assert.deepEqual(call.inputs.polygon, context.feature.geometry);
  }
  const rain = postFor("msc-observations").inputs;
  assert.equal(rain.collection, "climate-daily");
  assert.deepEqual(rain.variables, ["pr"]);
  assert.equal(rain.start_date, "2026-06-15");
  assert.equal(rain.end_date, "2026-07-14");
  resetHydrologyPanel();
  context = { collectionId: "bdppad_demo", feature: parcel() };
  showHydrologyTab();
  assert.equal(postCalls.length, 6);
});

test("the rainfall period is the 30 days ending yesterday", () => {
  assert.deepEqual(rainPeriod(new Date(2026, 2, 1)), { start_date: "2026-01-30", end_date: "2026-02-28" });
});

test("an outline still loading sends nothing until it arrives on the open tab", async () => {
  context = { collectionId: "bdppad_demo", feature: parcel({ approximate: true, outlinePending: true }) };
  showHydrologyTab();
  assert.deepEqual(postCalls, []);
  context = { collectionId: "bdppad_demo", feature: parcel() };
  fireOutlineSettled();
  assert.equal(postCalls.length, 3);
});

test("an approximate parcel sends no hydrology request", () => {
  context = { collectionId: "bdppad_demo", feature: parcel({ approximate: true }) };
  showHydrologyTab();
  assert.deepEqual(postCalls, []);
  assert.equal(el("somHydroWater").hidden, true);
});

test("a distance draws one dashed line with two markers", async () => {
  showHydrologyTab();
  postFor("water-distance").pending.resolve(WATER_ANSWER);
  await flush();
  assert.equal(el("somHydroWaterValue").textContent, "350 m");
  const groups = waterLayers();
  assert.equal(groups.length, 1);
  assert.deepEqual(groups[0].layers.map((l) => l.kind), ["polyline", "circleMarker", "circleMarker"]);
  assert.deepEqual(groups[0].layers[0].latlngs, [[46.005, -71.995], [46.008, -71.99]]);
  assert.ok(groups[0].layers[0].options.dashArray);
  resetHydrologyPanel();
  assert.equal(mapLayers.size, 0);
  assert.equal(el("somHydroWater").hidden, true);
  assert.equal(el("somHydroWaterValue").textContent, "");
});

test("a null distance shows the no water message and draws nothing", async () => {
  showHydrologyTab();
  postFor("water-distance").pending.resolve({ distance_m: null, parcel_point: null, nearest_point: null });
  await flush();
  assert.equal(el("somHydroWaterStatus").textContent, "hydro-water-none");
  assert.equal(el("somHydroWaterValue").textContent, "");
  assert.equal(mapLayers.size, 0);
});

test("the distance reads metres below 1 km and kilometres from 1 km", () => {
  assert.equal(formatDistance(350, "en"), "350 m");
  assert.equal(formatDistance(1234, "en"), "1.23 km");
  assert.equal(formatDistance(1234, "fr"), "1,23 km");
  assert.equal(formatDistance(999.7, "en"), "1.00 km");
});

test("late answers for a previous parcel change nothing", async () => {
  showHydrologyTab();
  const first = postCalls.slice();
  resetHydrologyPanel();
  context = { collectionId: "bdppad_demo", feature: parcel() };
  showHydrologyTab();
  first.find((c) => c.processId === "water-distance").pending.resolve(WATER_ANSWER);
  first.find((c) => c.processId === "msc-observations").pending.resolve({ features: [station("a", [-72, 46], [1, 2])] });
  first.find((c) => c.processId === "pedo-coverage").pending.resolve({
    source: "irda_2026",
    classes: [{ symbole: "LOAM Bon", share_pct: 100 }],
  });
  await flush();
  assert.equal(mapLayers.size, 0);
  assert.equal(el("somHydroWaterValue").textContent, "");
  assert.equal(el("somHydroWaterStatus").textContent, "hydro-loading");
  assert.equal(el("somHydroRainValue").textContent, "");
  assert.equal(charts.length, 0);
  assert.equal(el("somHydroDrainList").innerHTML, "");
});

test("the water box covers the parcel and the nearest point plus 300 m", () => {
  const [w, s, e, n] = waterBox(parcel().geometry, [-71.98, 46.02], 300);
  const metres = (a, b) => turf.distance(turf.point(a), turf.point(b), { units: "meters" });
  assert.ok(Math.abs(metres([w, 46.01], [-72.0, 46.01]) - 300) < 5);
  assert.ok(Math.abs(metres([e, 46.01], [-71.98, 46.01]) - 300) < 5);
  assert.ok(Math.abs(metres([-71.99, s], [-71.99, 46.0]) - 300) < 5);
  assert.ok(Math.abs(metres([-71.99, n], [-71.99, 46.02]) - 300) < 5);
});

test("a feature turf cannot clip is skipped, not the whole answer", () => {
  const box = [-72, 46, -71.99, 46.01];
  const point = { type: "Feature", properties: {}, geometry: { type: "Point", coordinates: [-71.995, 46.005] } };
  const line = { type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: [[-72.005, 46.005], [-71.995, 46.005]] } };
  const failing = { bboxClip: (f, b) => { if (f.geometry.type === "Point") throw new Error("geometry Point not supported"); return turf.bboxClip(f, b); } };
  const warn = console.warn;
  console.warn = () => {};
  try {
    assert.equal(clipWater([point, line], box, failing).length, 1);
  } finally {
    console.warn = warn;
  }
});

test("a water line crossing the box ends at its edge", () => {
  const box = [-72, 46, -71.99, 46.01];
  const crossing = { type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: [[-72.005, 46.005], [-71.995, 46.005]] } };
  const outside = { type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: [[-73, 47], [-73.1, 47.1]] } };
  const clipped = clipWater([crossing, outside], box, turf);
  assert.equal(clipped.length, 1);
  assert.deepEqual(JSON.parse(JSON.stringify(clipped[0].geometry.coordinates)), [[-72, 46.005], [-71.995, 46.005]]);
});

async function answerWater(index = 0) {
  showHydrologyTab();
  postFor("water-distance", index).pending.resolve(WATER_ANSWER);
  await flush();
}

test("the GRHQ water around the parcel is clipped and drawn with the line", async () => {
  await answerWater();
  assert.equal(waterCalls.length, 1);
  const box = waterCalls[0].box;
  assert.deepEqual(box, waterBox(parcel().geometry, WATER_ANSWER.nearest_point, 300));
  waterCalls[0].pending.resolve({
    type: "FeatureCollection",
    features: [{ type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: [[-73, 46.005], [-71, 46.005]] } }],
  });
  await flush();
  const network = waterLayers()[0].layers.find((l) => l.kind === "geoJSON");
  const line = JSON.parse(JSON.stringify(network.data.features[0].geometry.coordinates));
  assert.deepEqual(line, [[box[0], 46.005], [box[2], 46.005]]);
  resetHydrologyPanel();
  assert.equal(mapLayers.size, 0);
});

test("a null distance requests no GRHQ water", async () => {
  showHydrologyTab();
  postFor("water-distance").pending.resolve({ distance_m: null, parcel_point: null, nearest_point: null });
  await flush();
  assert.deepEqual(waterCalls, []);
});

test("a late GRHQ answer for a previous parcel is not added to the next parcel's line", async () => {
  await answerWater();
  resetHydrologyPanel();
  context = { collectionId: "bdppad_demo", feature: parcel() };
  await answerWater(1);
  waterCalls[0].pending.resolve({
    type: "FeatureCollection",
    features: [{ type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: [[-72.0, 46.005], [-71.99, 46.005]] } }],
  });
  await flush();
  assert.equal(waterLayers().length, 1);
  assert.equal(waterLayers()[0].layers.some((l) => l.kind === "geoJSON"), false);
});

test("a truncated GRHQ answer draws no partial network", async () => {
  await answerWater();
  const warn = console.warn;
  console.warn = () => {};
  waterCalls[0].pending.resolve({
    type: "FeatureCollection",
    numberMatched: 900,
    features: [{ type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: [[-72.0, 46.005], [-71.99, 46.005]] } }],
  });
  await flush();
  console.warn = warn;
  assert.equal(waterLayers()[0].layers.some((l) => l.kind === "geoJSON"), false);
});

test("a failed or empty GRHQ answer keeps the line and the distance", async () => {
  await answerWater();
  waterCalls[0].pending.reject(new Error("HTTP 400"));
  await flush();
  const kinds = waterLayers()[0].layers.map((l) => l.kind);
  assert.deepEqual(kinds, ["polyline", "circleMarker", "circleMarker"]);
  assert.equal(el("somHydroWaterValue").textContent, "350 m");
  assert.equal(el("somHydroWaterStatus").textContent, "");
  resetHydrologyPanel();
  context = { collectionId: "bdppad_demo", feature: parcel() };
  await answerWater(1);
  waterCalls[1].pending.resolve({ type: "FeatureCollection", features: [] });
  await flush();
  assert.deepEqual(waterLayers()[0].layers.map((l) => l.kind), ["polyline", "circleMarker", "circleMarker"]);
});

test("the nearest station without values is skipped", () => {
  const near = station("near", [-71.995, 46.005], [null, null]);
  const far = station("far", [-71.5, 46.5], [2, null, 3]);
  const chosen = nearestStationWithData([far, near], [-71.995, 46.005], "pr");
  assert.equal(chosen.station, far);
  assert.equal(chosen.total, 5);
  assert.equal(chosen.count, 2);
  assert.equal(nearestStationWithData([near], [-71.995, 46.005], "pr"), null);
});

test("the rainfall total and day count come from the chosen station", async () => {
  showHydrologyTab();
  const values = Array.from({ length: 30 }, (_v, i) => (i < 24 ? 1.5 : null));
  postFor("msc-observations").pending.resolve({
    features: [station("near", [-71.995, 46.005], Array(30).fill(null)), station("far", [-71.9, 46.1], values)],
  });
  await flush();
  const text = el("somHydroRainValue").textContent;
  assert.ok(text.includes("36 mm"), text);
  assert.ok(text.includes("Station far"), text);
  assert.ok(text.includes("24/30"), text);
  assert.equal(charts.length, 1);
  assert.deepEqual(charts[0].config.data.datasets[0].data, values);
  assert.equal(charts[0].canvas, el("somHydroRainChart"));
  resetHydrologyPanel();
  assert.equal(charts[0].destroyed, true);
});

test("no station with a value shows the no observation message and no chart", async () => {
  showHydrologyTab();
  postFor("msc-observations").pending.resolve({ features: [station("near", [-72, 46], [null])] });
  await flush();
  assert.equal(el("somHydroRainStatus").textContent, "hydro-rain-none");
  assert.equal(charts.length, 0);
  assert.equal(el("somHydroRainChartWrap").hidden, true);
});

test("drainage shares are summed by the drainage word, best to worst", () => {
  assert.deepEqual(
    drainageShares([
      { symbole: "ARGILE Imparfait", share_pct: 50 },
      { symbole: "LOAM Bon", share_pct: 38 },
      { symbole: "TILL Imparfait", share_pct: 12 },
    ]),
    [{ name: "Bon", share: 38 }, { name: "Imparfait", share: 62 }],
  );
});

test("Très mauvais is not counted as Mauvais and the case is ignored", () => {
  assert.deepEqual(
    drainageShares([
      { symbole: "ORGANIQUE mauvais", share_pct: 30 },
      { symbole: "TILL Très mauvais", share_pct: 70 },
    ]),
    [{ name: "Mauvais", share: 30 }, { name: "Très mauvais", share: 70 }],
  );
});

test("non-soil classes go to Autre, last", () => {
  assert.deepEqual(
    drainageShares([
      { symbole: "Étendue d'eau", share_pct: 5 },
      { symbole: "Zones non-cartographiées", share_pct: 3 },
      { symbole: "SABLE Excessif", share_pct: 92 },
    ]),
    [{ name: "Excessif", share: 92 }, { name: "Autre", share: 8 }],
  );
});

test("no soil class shows the outside the soil map message", async () => {
  showHydrologyTab();
  postFor("pedo-coverage").pending.resolve({ source: null, classes: [] });
  await flush();
  assert.equal(el("somHydroDrainStatus").textContent, "hydro-drain-none");
  assert.equal(el("somHydroDrainList").innerHTML, "");
  assert.equal(el("somHydroDrainBar").hidden, true);
});

test("the language toggle redraws every section without a request", async () => {
  window.lang = "fr";
  window.T.fr = {
    "hydro-rain-days": "jours rapportés",
    "hydro-rain-axis": "Précipitations (mm)",
    "hydro-drain-imparfait": "Imparfait",
    "hydro-drain-bon": "Bon",
    "hydro-water-none": "Aucun",
  };
  window.T.en = {
    "hydro-rain-days": "days reported",
    "hydro-rain-axis": "Precipitation (mm)",
    "hydro-drain-imparfait": "Imperfect",
    "hydro-drain-bon": "Good",
    "hydro-water-none": "None",
  };
  showHydrologyTab();
  postFor("water-distance").pending.resolve({ distance_m: 1234, parcel_point: [-72, 46], nearest_point: [-71.99, 46] });
  postFor("msc-observations").pending.resolve({ features: [station("a", [-72, 46], [1.5, 2])] });
  postFor("pedo-coverage").pending.resolve({
    source: "irda_2026",
    classes: [
      { symbole: "ARGILE Imparfait", share_pct: 62 },
      { symbole: "LOAM Bon", share_pct: 38 },
    ],
  });
  await flush();
  assert.equal(el("somHydroWaterValue").textContent, "1,23 km");
  assert.ok(el("somHydroRainValue").textContent.includes("jours rapportés"));
  assert.ok(el("somHydroDrainList").innerHTML.includes("Imparfait 62"));
  const callsBefore = postCalls.length;
  const layersBefore = [...mapLayers];

  window.lang = "en";
  windowListeners["sdss-lang-change"].forEach((handler) => handler());
  assert.equal(el("somHydroWaterValue").textContent, "1.23 km");
  assert.ok(el("somHydroRainValue").textContent.includes("days reported"));
  assert.equal(charts.at(-1).config.data.datasets[0].label, "Precipitation (mm)");
  assert.equal(charts.at(-2).destroyed, true);
  assert.ok(el("somHydroDrainList").innerHTML.includes("Imperfect 62"));
  assert.ok(el("somHydroDrainList").innerHTML.includes("Good 38"));
  assert.equal(postCalls.length, callsBefore);
  assert.deepEqual([...mapLayers], layersBefore);
  assert.deepEqual(jobCalls, []);
  assert.deepEqual(fetchCalls, []);
});

test("a failed request shows the error on its own section only", async () => {
  showHydrologyTab();
  postFor("pedo-coverage").pending.reject(new Error("HTTP 429"));
  postFor("water-distance").pending.resolve(WATER_ANSWER);
  await flush();
  assert.equal(el("somHydroDrainStatus").textContent, "hydro-error");
  assert.equal(el("somHydroDrainStatus").className, "som-field__status error");
  assert.equal(el("somHydroWaterValue").textContent, "350 m");
  assert.equal(el("somHydroWaterStatus").textContent, "");
});

test("showing the tab again retries only the failed sections", async () => {
  showHydrologyTab();
  postFor("pedo-coverage").pending.reject(new Error("HTTP 429"));
  postFor("water-distance").pending.resolve(WATER_ANSWER);
  await flush();
  showHydrologyTab();
  assert.equal(postCalls.filter((c) => c.processId === "pedo-coverage").length, 2);
  assert.equal(postCalls.filter((c) => c.processId === "water-distance").length, 1);
  assert.equal(postCalls.filter((c) => c.processId === "msc-observations").length, 1);
  postFor("pedo-coverage", 1).pending.resolve({
    source: "irda_2026",
    classes: [{ symbole: "ARGILE Bon", share_pct: 100 }],
  });
  await flush();
  assert.equal(el("somHydroDrainStatus").textContent, "");
  assert.equal(waterLayers().length, 1);
});

test("a failure for a previous parcel changes nothing", async () => {
  showHydrologyTab();
  const first = postCalls.slice();
  resetHydrologyPanel();
  context = { collectionId: "bdppad_demo", feature: parcel() };
  showHydrologyTab();
  first.find((c) => c.processId === "pedo-coverage").pending.reject(new Error("HTTP 500"));
  await flush();
  assert.equal(el("somHydroDrainStatus").textContent, "hydro-loading");
});

test("the nearest station is measured in metres, not degrees", () => {
  const centre = [-72, 46];
  const east = station("east", [-71.9, 46], [1]);
  const north = station("north", [-72, 46.085], [2]);
  assert.equal(nearestStationWithData([north, east], centre, "pr").station, east);
});

test("the default requests use the same-origin process and vector-api paths", async () => {
  const requests = [];
  globalThis.fetch = async (url, init = {}) => {
    requests.push({ url, init });
    if (url.includes("/water-distance/")) return { ok: true, json: async () => ({ id: "result", value: WATER_ANSWER }) };
    if (url.includes("/vector-api/")) return { ok: true, json: async () => ({ type: "FeatureCollection", features: [] }) };
    return { ok: false, status: 503 };
  };
  initHydrologyTab(testMap, () => context, { turf, makeChart, today: () => new Date(2026, 6, 15) });
  showHydrologyTab();
  await flush();
  const water = requests.find((r) => r.url.includes("/water-distance/"));
  assert.equal(water.url, "/process-api/processes/water-distance/execution?f=json");
  assert.equal(water.init.method, "POST");
  assert.deepEqual(JSON.parse(water.init.body).inputs, { location_type: "polygon", polygon: parcel().geometry });
  assert.equal(el("somHydroWaterValue").textContent, "350 m");
  const network = requests.find((r) => r.url.startsWith("/vector-api/"));
  const [path, query] = network.url.split("?");
  assert.equal(path, "/vector-api/postgis/collections/public.grhq_water_union/items");
  const params = new URLSearchParams(query);
  assert.equal(params.get("f"), "geojson");
  assert.equal(params.get("limit"), "500");
  assert.equal(params.get("bbox"), waterBox(parcel().geometry, WATER_ANSWER.nearest_point, 300).join(","));
  assert.equal(el("somHydroDrainStatus").textContent, "hydro-error");
});
