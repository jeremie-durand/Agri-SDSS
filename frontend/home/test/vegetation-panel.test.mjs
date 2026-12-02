import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

import {
  VEG_MAX_CLOUD_PCT,
  initVegetationTab,
  isPublicParcelCollection,
  resetVegetationPanel,
  showVegetationTab,
} from "../html/js/vegetation.js";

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
    this.value = "";
    this.textContent = "";
    this.className = "";
    this.src = "";
    this.options = [];
    this.listeners = {};
  }

  set innerHTML(_value) {
    this.options = [];
  }

  appendChild(child) {
    this.options.push(child);
  }

  removeAttribute(name) {
    this[name] = "";
  }

  addEventListener(type, handler) {
    this.listeners[type] = handler;
  }

  dispatch(type, target = this) {
    return this.listeners[type]({ target });
  }
}

let elements;
let mapLayers;
let imageRequests;
let jobCalls;
let jobResults;
let context;
let windowListeners;

function el(id) {
  if (!elements.has(id)) elements.set(id, new FakeElement(id));
  return elements.get(id);
}

function parcel(name) {
  return {
    type: "Feature",
    properties: { name },
    geometry: {
      type: "Polygon",
      coordinates: [[[-72.0, 46.0], [-71.99, 46.0], [-71.99, 46.01], [-72.0, 46.01], [-72.0, 46.0]]],
    },
  };
}

function series(dates) {
  return {
    bbox: [-72.0, 46.0, -71.99, 46.01],
    truncated: false,
    scenes: dates.map((date) => ({
      date,
      item_id: `S2_${date}`,
      processing_baseline: 5.11,
      mean: 0.5,
      median: 0.5,
      min: 0.1,
      max: 0.9,
      unusable_pct: 0,
      image_url: `https://pc.example/${date}.png`,
    })),
  };
}

function runJob(processId, body) {
  jobCalls.push({ processId, body });
  const pending = deferred();
  jobResults.push(pending);
  return pending.promise;
}

function selectDate(index) {
  const select = el("somVegDate");
  select.value = String(index);
  select.dispatch("change");
}

function overlayUrls() {
  return [...mapLayers].map((layer) => layer.url);
}

beforeEach(() => {
  elements = new Map();
  mapLayers = new Set();
  imageRequests = new Map();
  jobCalls = [];
  jobResults = [];
  context = { collectionId: "bdppad_demo", feature: parcel("A") };
  windowListeners = {};

  const T = new Proxy({}, { get: (_target, key) => (key === "veg-source" ? "max {pct} %" : String(key)) });
  globalThis.window = {
    T: { en: T, fr: { "veg-source": "plus de {pct} %" } },
    lang: "en",
    addEventListener: (type, handler) => {
      windowListeners[type] = handler;
    },
  };
  globalThis.document = {
    getElementById: el,
    createElement: () => ({ value: "", textContent: "" }),
  };
  globalThis.Chart = class {
    destroy() {}
  };
  globalThis.L = {
    imageOverlay: (url) => ({
      url,
      addTo(map) {
        map.addLayer(this);
        return this;
      },
    }),
  };
  globalThis.fetch = (url) => {
    const pending = deferred();
    imageRequests.set(url, pending);
    return pending.promise;
  };
  globalThis.URL.createObjectURL = (blob) => `blob:${blob}`;
  globalThis.URL.revokeObjectURL = () => {};

  const map = {
    addLayer: (layer) => mapLayers.add(layer),
    removeLayer: (layer) => mapLayers.delete(layer),
  };
  initVegetationTab(map, () => context, runJob);
  resetVegetationPanel();
});

function answerImage(date) {
  imageRequests.get(`https://pc.example/${date}.png`).resolve({
    ok: true,
    blob: async () => date,
  });
}

test("the source line names the cloud threshold the tab sends", () => {
  assert.equal(el("somVegSource").textContent, `max ${VEG_MAX_CLOUD_PCT} %`);
  showVegetationTab();
  assert.equal(jobCalls[0].body.inputs.max_cloud_pct, VEG_MAX_CLOUD_PCT);
});

test("the source line follows the language toggle", () => {
  window.lang = "fr";
  windowListeners["sdss-lang-change"]();
  assert.equal(el("somVegSource").textContent, `plus de ${VEG_MAX_CLOUD_PCT} %`);
});

test("a date range is computed once per parcel", async () => {
  showVegetationTab();
  assert.equal(jobCalls.length, 1);
  assert.equal(jobCalls[0].processId, "vegetation-indices");
  jobResults[0].resolve(series(["2026-06-01"]));
  await flush();

  el("somVegRun").dispatch("click");
  showVegetationTab();
  await flush();
  assert.equal(jobCalls.length, 1);
  assert.equal(el("somVegDate").options.length, 1);
});

test("an approximate parcel sends no job", async () => {
  context.feature = { ...parcel("A"), approximate: true };
  showVegetationTab();
  await flush();
  assert.equal(jobCalls.length, 0);
  assert.equal(el("somVegStatus").textContent, "veg-status-approximate");
});

test("a series that answers after the parcel changed is dropped", async () => {
  showVegetationTab();
  context.feature = parcel("B");
  resetVegetationPanel();
  jobResults[0].resolve(series(["2026-06-01"]));
  await flush();

  assert.equal(el("somVegResults").hidden, true);
  assert.equal(el("somVegDate").options.length, 0);
  assert.equal(mapLayers.size, 0);
});

test("only the last selected date reaches the map", async () => {
  showVegetationTab();
  jobResults[0].resolve(series(["2026-06-01", "2026-07-01", "2026-08-01"]));
  await flush();
  selectDate(0);
  selectDate(1);

  answerImage("2026-07-01");
  answerImage("2026-06-01");
  answerImage("2026-08-01");
  await flush();

  assert.deepEqual(overlayUrls(), ["blob:2026-07-01"]);
  assert.equal(el("somVegImage").src, "blob:2026-07-01");
  assert.equal(el("somVegSceneId").textContent, "S2_2026-07-01");
});

test("an empty range after a full one clears the overlay", async () => {
  showVegetationTab();
  jobResults[0].resolve(series(["2026-06-01"]));
  await flush();
  answerImage("2026-06-01");
  await flush();
  assert.equal(mapLayers.size, 1);

  el("somVegStart").value = "2025-12-20";
  el("somVegEnd").value = "2025-12-22";
  el("somVegRun").dispatch("click");
  jobResults[1].resolve(series([]));
  await flush();

  assert.equal(mapLayers.size, 0);
  assert.equal(el("somVegResults").hidden, true);
  assert.equal(el("somVegStatus").textContent, "veg-status-empty");
});

test("reopening the modal computes the series again", async () => {
  showVegetationTab();
  jobResults[0].resolve(series(["2026-06-01"]));
  await flush();

  resetVegetationPanel();
  showVegetationTab();
  assert.equal(jobCalls.length, 2);
});

test("only bdppad collections are public parcels", () => {
  assert.equal(isPublicParcelCollection("bdppad_an_2024"), true);
  for (const id of ["som_field_boundaries", "aac_2024", "parcels_2024", "", null, undefined, 42]) {
    assert.equal(isPublicParcelCollection(id), false, String(id));
  }
});

for (const approximate of [true, false]) {
  test(`a som_field_boundaries parcel sends nothing (approximate: ${approximate})`, async () => {
    context = { collectionId: "som_field_boundaries", feature: { ...parcel("A"), approximate } };
    showVegetationTab();
    el("somVegRun").dispatch("click");
    await flush();
    assert.equal(jobCalls.length, 0);
    assert.equal(el("somVegStatus").textContent, "veg-status-not-bdppad");
    assert.equal(el("somVegRun").disabled, false);
  });
}

test("a parcels_2024 parcel sends nothing", async () => {
  context = { collectionId: "parcels_2024", feature: parcel("A") };
  showVegetationTab();
  el("somVegRun").dispatch("click");
  await flush();
  assert.equal(jobCalls.length, 0);
  assert.equal(el("somVegStatus").textContent, "veg-status-not-bdppad");
});

test("an approximate AAC cell keeps its own message", async () => {
  context = { collectionId: "aac_2024", feature: { ...parcel("A"), approximate: true } };
  showVegetationTab();
  await flush();
  assert.equal(jobCalls.length, 0);
  assert.equal(el("somVegStatus").textContent, "veg-status-aac");
});

test("the not-bdppad message follows the language toggle", () => {
  context = { collectionId: "som_field_boundaries", feature: parcel("A") };
  showVegetationTab();
  window.T.fr["veg-status-not-bdppad"] = "BDPPAD seulement";
  window.lang = "fr";
  windowListeners["sdss-lang-change"]();
  assert.equal(el("somVegStatus").textContent, "BDPPAD seulement");
});

test("a parcel moved to another collection is adopted again", async () => {
  showVegetationTab();
  assert.equal(jobCalls.length, 1);
  context = { collectionId: "som_field_boundaries", feature: context.feature };
  showVegetationTab();
  await flush();
  assert.equal(jobCalls.length, 1);
  assert.equal(el("somVegStatus").textContent, "veg-status-not-bdppad");
});
