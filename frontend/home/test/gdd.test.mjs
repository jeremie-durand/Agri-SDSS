import assert from "node:assert/strict";
import test from "node:test";

import {
  fetchGdd,
  GDD_PLAUSIBLE_MAX,
  GDD_PLAUSIBLE_MIN,
  gddYear,
  ImplausibleGddError,
  pickGddValue,
  ringCentre,
} from "../html/js/gdd.js";

test("gddYear in early January skips the year ERA5-Land does not cover yet", () => {
  assert.equal(gddYear(new Date(2027, 0, 5)), "2025");
});

test("gddYear in mid-February still gives two years back", () => {
  assert.equal(gddYear(new Date(2027, 1, 15)), "2025");
});

test("gddYear once the previous December is covered gives the previous year", () => {
  assert.equal(gddYear(new Date(2027, 3, 15)), "2026");
});

test("gddYear in December gives the previous year", () => {
  assert.equal(gddYear(new Date(2026, 11, 3)), "2025");
});

test("pickGddValue returns the value of the requested year", () => {
  const values = [{ period_start: "2025-01-01", value: 1834.6 }];
  assert.equal(pickGddValue(values, "2025"), 1834.6);
});

test("pickGddValue ignores a null value", () => {
  assert.equal(pickGddValue([{ period_start: "2025-01-01", value: null }], "2025"), null);
});

test("pickGddValue never falls back to another year", () => {
  assert.equal(pickGddValue([{ period_start: "2024-01-01", value: 1700 }], "2025"), null);
});

test("pickGddValue handles missing values", () => {
  assert.equal(pickGddValue(undefined, "2025"), null);
});

function fakeRunner(answers) {
  const calls = [];
  const run = async (processId, body) => {
    calls.push({ processId, body });
    const answer = answers[processId];
    if (answer instanceof Error) throw answer;
    return answer;
  };
  return { run, calls };
}

const GEOM = { type: "Polygon", coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]] };

test("fetchGdd uses the Finch value when pavics-indicators succeeds", async () => {
  const { run, calls } = fakeRunner({
    "pavics-indicators": { value: { properties: { values: [{ period_start: "2025-01-01", value: 1834.6 }] } } },
  });
  const result = await fetchGdd(run, GEOM, "2025", () => assert.fail("no fallback expected"));
  assert.deepEqual(result, { value: 1834.6, source: "finch" });
  assert.deepEqual(calls.map((c) => c.processId), ["pavics-indicators"]);
  assert.equal(calls[0].body.inputs.thresh, 5);
});

test("fetchGdd falls back to climate-indicators when Finch fails", async () => {
  const failure = new Error("The PAVICS remote computation service (Finch) did not finish in time.");
  const { run, calls } = fakeRunner({
    "pavics-indicators": failure,
    "climate-indicators": { value: { properties: { result: { total_gdd: 1790.2, daily_gdd: [0, 4.2] } } } },
  });
  let reported = null;
  const result = await fetchGdd(run, GEOM, "2025", (e) => { reported = e; });
  assert.deepEqual(result, { value: 1790.2, source: "local" });
  assert.equal(reported, failure);
  const local = calls[1].body.inputs;
  assert.equal(calls[1].processId, "climate-indicators");
  assert.equal(local.location_type, "point");
  assert.deepEqual(local.point, [0.6666666666666666, 0.3333333333333333]);
  assert.equal(local.indicator, "gdd");
  assert.equal(local.base_temp, 5);
  assert.equal(local.start_date, "2025-01-01");
  assert.equal(local.end_date, "2025-12-31");
});

test("fetchGdd throws the local error when both processes fail", async () => {
  const { run } = fakeRunner({
    "pavics-indicators": new Error("finch down"),
    "climate-indicators": new Error("thredds down"),
  });
  await assert.rejects(fetchGdd(run, GEOM, "2025"), /thredds down/);
});

test("fetchGdd returns no value when the local result has no total", async () => {
  const { run } = fakeRunner({
    "pavics-indicators": new Error("finch down"),
    "climate-indicators": { value: { properties: { result: {} } } },
  });
  assert.deepEqual(await fetchGdd(run, GEOM, "2025"), { value: null, source: "local" });
});

test("ringCentre averages the outer ring of a MultiPolygon", () => {
  const multi = { type: "MultiPolygon", coordinates: [[[[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]]] };
  assert.deepEqual(ringCentre(multi), [1, 1]);
});

test("fetchGdd treats an all-missing local series as no value", async () => {
  const { run } = fakeRunner({
    "pavics-indicators": new Error("finch down"),
    "climate-indicators": { value: { properties: { result: { total_gdd: 0, daily_gdd: [null, null] } } } },
  });
  assert.deepEqual(await fetchGdd(run, GEOM, "2025"), { value: null, source: "local" });
});

test("fetchGdd skips the local run when onFallback returns false", async () => {
  const { run, calls } = fakeRunner({ "pavics-indicators": new Error("finch down") });
  assert.equal(await fetchGdd(run, GEOM, "2025", () => false), null);
  assert.deepEqual(calls.map((c) => c.processId), ["pavics-indicators"]);
});

const LOCAL_OK = { value: { properties: { result: { total_gdd: 1790.2, daily_gdd: [0, 4.2] } } } };

function finchAnswer(value) {
  return { value: { properties: { values: [{ period_start: "2025-01-01", value }] } } };
}

for (const [label, finchValue] of [
  ["a kelvin-sized total", 98000],
  ["a negative total", -12],
  ["a zero total", 0],
  ["a January-sized total", 3.2],
  ["a total just under the plausible minimum", GDD_PLAUSIBLE_MIN - 0.1],
  ["no value for the year", null],
]) {
  test(`fetchGdd falls back to climate-indicators when Finch gives ${label}`, async () => {
    const { run, calls } = fakeRunner({
      "pavics-indicators": finchAnswer(finchValue),
      "climate-indicators": LOCAL_OK,
    });
    let reported = null;
    const result = await fetchGdd(run, GEOM, "2025", (e) => { reported = e; });
    assert.deepEqual(result, { value: 1790.2, source: "local" });
    assert.ok(reported instanceof ImplausibleGddError);
    assert.equal(reported.value, finchValue);
    assert.deepEqual(calls.map((c) => c.processId), ["pavics-indicators", "climate-indicators"]);
  });
}

for (const bound of [GDD_PLAUSIBLE_MIN, GDD_PLAUSIBLE_MAX]) {
  test(`fetchGdd keeps a Finch total of ${bound}, at the edge of the plausible band`, async () => {
    const { run } = fakeRunner({ "pavics-indicators": finchAnswer(bound) });
    const result = await fetchGdd(run, GEOM, "2025", () => assert.fail("no fallback expected"));
    assert.deepEqual(result, { value: bound, source: "finch" });
  });
}
