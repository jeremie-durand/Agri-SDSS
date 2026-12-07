import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

import { initFlowpathSection } from "../html/js/flowpath.js";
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
    this.listeners = {};
  }

  addEventListener(type, handler) {
    this.listeners[type] = handler;
  }

  dispatch(type) {
    return this.listeners[type]({ target: this });
  }
}

let elements;
let mapLayers;
let jobCalls;
let jobResults;
let context;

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
  assets: { ls: { tilejson: "https://sdss.example/raster/cog/tilejson.json?url=ls.tif" } },
  summary: { slope: { mean_percent: 3 }, ls: { mean: 1 } },
};

let windowListeners;

function fireOutlineSettled() {
  windowListeners["sdss-parcel-outline"]();
}

beforeEach(() => {
  windowListeners = {};
  elements = new Map();
  mapLayers = new Set();
  jobCalls = [];
  jobResults = [];
  context = { collectionId: "bdppad_demo", feature: parcel() };

  const T = new Proxy({}, { get: (_target, key) => String(key) });
  globalThis.window = {
    T: { en: T, fr: T },
    lang: "en",
    location: { origin: "https://sdss.example" },
    addEventListener: (type, handler) => {
      windowListeners[type] = handler;
    },
  };
  globalThis.document = { getElementById: el };
  globalThis.fetch = async () => ({ ok: true, json: async () => ({ tiles: ["/tiles/{z}/{x}/{y}"] }) });
  globalThis.L = {
    latLngBounds: (a, b) => [a, b],
    tileLayer: (url) => ({
      url,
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
  initFlowpathSection(map, runJob, () => context);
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
