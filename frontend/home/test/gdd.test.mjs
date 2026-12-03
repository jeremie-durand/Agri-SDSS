import assert from "node:assert/strict";
import test from "node:test";

import { gddYear, pickGddValue } from "../html/js/gdd.js";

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
