import assert from "node:assert/strict";
import test from "node:test";

import { defaultSeason } from "../html/js/vegetation.js";

test("defaultSeason after the season gives the whole current season", () => {
  assert.deepEqual(defaultSeason(new Date(2026, 11, 1)), { start: "2026-04-01", end: "2026-10-31" });
});

test("defaultSeason during the season ends today", () => {
  assert.deepEqual(defaultSeason(new Date(2026, 5, 15)), { start: "2026-04-01", end: "2026-06-15" });
});

test("defaultSeason before April gives the previous season", () => {
  assert.deepEqual(defaultSeason(new Date(2027, 1, 15)), { start: "2026-04-01", end: "2026-10-31" });
});

test("defaultSeason on April 1 starts the current season", () => {
  assert.deepEqual(defaultSeason(new Date(2026, 3, 1)), { start: "2026-04-01", end: "2026-04-01" });
});

test("defaultSeason on March 31 gives the previous season", () => {
  assert.deepEqual(defaultSeason(new Date(2026, 2, 31)), { start: "2025-04-01", end: "2025-10-31" });
});

test("defaultSeason on the afternoon of October 31 ends that day", () => {
  assert.deepEqual(defaultSeason(new Date(2026, 9, 31, 15)), { start: "2026-04-01", end: "2026-10-31" });
});
