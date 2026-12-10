import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

import { pickParcelUnderField } from "../html/js/utils.js";
import { awaitsExactOutline, bdppadCollectionForYear, bdppadOutlineFor, MIN_FIELD_SHARE } from "../html/js/vegetation.js";

function loadTurf() {
  const source = readFileSync(new URL("../html/js/turf.min.js", import.meta.url), "utf8");
  const sandbox = {};
  sandbox.globalThis = sandbox;
  sandbox.self = sandbox;
  vm.runInNewContext(source, sandbox);
  return sandbox.turf;
}

const turf = loadTurf();

function rect(id, x0, y0, x1, y1) {
  return {
    type: "Feature",
    properties: { id },
    geometry: {
      type: "Polygon",
      coordinates: [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]],
    },
  };
}

const field = rect("field", -72.0, 46.0, -71.999, 46.001);
const mostlyUnder = rect("mostly", -72.0002, 46.0, -71.9993, 46.001);
const sliver = rect("sliver", -71.9993, 46.0, -71.998, 46.001);
const IDS = ["bdppad_v03_an_2023_s_20250120", "bdppad_v03_an_2024_s_20260105", "som_field_boundaries"];

function recorder(parcels) {
  const calls = [];
  const fetchItems = async (collectionId, bbox) => {
    calls.push({ collectionId, bbox });
    return parcels;
  };
  return { calls, fetchItems };
}

test("a parcel must cover half of the field", () => {
  assert.equal(MIN_FIELD_SHARE, 0.5);
});

test("picks the parcel with the largest overlap when it covers at least half the field", () => {
  assert.equal(pickParcelUnderField(field, [sliver, mostlyUnder], turf, MIN_FIELD_SHARE), mostlyUnder);
});

test("returns null when no parcel covers half of the field", () => {
  assert.equal(pickParcelUnderField(field, [sliver], turf, MIN_FIELD_SHARE), null);
  assert.equal(pickParcelUnderField(field, [], turf, MIN_FIELD_SHARE), null);
});

test("chooses the BDPPAD collection of the field's year, else the latest", () => {
  assert.equal(bdppadCollectionForYear(IDS, "2023"), "bdppad_v03_an_2023_s_20250120");
  assert.equal(bdppadCollectionForYear(IDS, "2019"), "bdppad_v03_an_2024_s_20260105");
  assert.equal(bdppadCollectionForYear(["som_field_boundaries"], "2024"), null);
});

test("a BDPPAD feature is its own outline and nothing is fetched", async () => {
  const { calls, fetchItems } = recorder([]);
  const outline = await bdppadOutlineFor({
    collectionId: "bdppad_demo_an_2025",
    feature: mostlyUnder,
    collectionIds: IDS,
    year: "2025",
    fetchItems,
    turfLib: turf,
  });
  assert.equal(outline, mostlyUnder.geometry);
  assert.equal(calls.length, 0);
});

test("a private field is replaced by the BDPPAD parcel under it", async () => {
  const { calls, fetchItems } = recorder([sliver, mostlyUnder]);
  const outline = await bdppadOutlineFor({
    collectionId: "som_field_boundaries",
    feature: field,
    collectionIds: IDS,
    year: "2024",
    fetchItems,
    turfLib: turf,
  });
  assert.equal(outline, mostlyUnder.geometry);
  assert.notEqual(outline, field.geometry);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].collectionId, "bdppad_v03_an_2024_s_20260105");
  assert.deepEqual(Array.from(calls[0].bbox), [-72.0, 46.0, -71.999, 46.001]);
});

test("a private field with no BDPPAD parcel under it gives no outline", async () => {
  const { fetchItems } = recorder([sliver]);
  const outline = await bdppadOutlineFor({
    collectionId: "som_field_boundaries",
    feature: field,
    collectionIds: IDS,
    year: "2024",
    fetchItems,
    turfLib: turf,
  });
  assert.equal(outline, null);
});

test("no BDPPAD collection listed gives no outline and fetches nothing", async () => {
  const { calls, fetchItems } = recorder([mostlyUnder]);
  const outline = await bdppadOutlineFor({
    collectionId: "som_field_boundaries",
    feature: field,
    collectionIds: ["som_field_boundaries"],
    year: "2024",
    fetchItems,
    turfLib: turf,
  });
  assert.equal(outline, null);
  assert.equal(calls.length, 0);
});

function outlineRun(collectionId, feature, parcels) {
  const { calls, fetchItems } = recorder(parcels);
  const run = bdppadOutlineFor({ collectionId, feature, collectionIds: IDS, year: "2024", fetchItems, turfLib: turf });
  return { run, calls };
}

function clickBox(lng, lat, metres) {
  return turf.bbox(turf.buffer(turf.point([lng, lat]), metres / 2000, { units: "kilometers", steps: 4 }));
}

const CLICK = [-72.5, 46.2];
const [bx0, by0, bx1, by1] = clickBox(CLICK[0], CLICK[1], 500);
const aacBox = rect("aac-box", bx0, by0, bx1, by1).geometry;
const smallParcel = rect("small", -72.5015, 46.199, -72.4985, 46.2012);
const besideParcel = rect("beside", -72.4985, 46.199, -72.496, 46.2012);

test("only a pending outline lookup asks for a retry", () => {
  assert.equal(awaitsExactOutline({ approximate: true, outlinePending: true }), true);
  assert.equal(awaitsExactOutline({ approximate: true, outlinePending: false }), false);
  assert.equal(awaitsExactOutline({ approximate: true }), false);
  assert.equal(awaitsExactOutline({ approximate: false, outlinePending: true }), false);
  assert.equal(awaitsExactOutline(null), false);
  assert.equal(awaitsExactOutline(undefined), false);
});

test("an AAC click gives the small BDPPAD parcel under the click, never its 500 m box", async () => {
  assert.ok(turf.area(smallParcel) / 10000 < 12.5);
  const box = { type: "Feature", geometry: aacBox, approximate: true, clickPoint: CLICK };
  const { run, calls } = outlineRun("aac_2024", box, [besideParcel, smallParcel]);
  assert.equal(await run, smallParcel.geometry);
  assert.equal(calls[0].collectionId, "bdppad_v03_an_2024_s_20260105");
  assert.deepEqual(calls[0].bbox, [CLICK[0] - 0.0002, CLICK[1] - 0.0002, CLICK[0] + 0.0002, CLICK[1] + 0.0002]);
});

test("an AAC click on no BDPPAD parcel gives no outline", async () => {
  const box = { type: "Feature", geometry: aacBox, approximate: true, clickPoint: CLICK };
  const { run } = outlineRun("aac_2024", box, [besideParcel]);
  assert.equal(await run, null);
});

test("a BDPPAD feature whose exact outline never came uses the stored parcel at the click", async () => {
  const box = { type: "Feature", geometry: aacBox, approximate: true, clickPoint: CLICK, outlinePending: false };
  const { run, calls } = outlineRun("bdppad_demo_an_2025", box, [smallParcel]);
  assert.equal(await run, smallParcel.geometry);
  assert.equal(calls[0].collectionId, "bdppad_demo_an_2025");
});

test("an approximate feature without a click point gives no outline", async () => {
  const { run } = outlineRun("bdppad_demo_an_2025", { type: "Feature", geometry: aacBox, approximate: true }, [smallParcel]);
  assert.equal(await run, null);
});
