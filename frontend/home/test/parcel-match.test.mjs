import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

import { findParcelAtPoint } from "../html/js/utils.js";

function loadTurf() {
  const source = readFileSync(new URL("../html/js/turf.min.js", import.meta.url), "utf8");
  const sandbox = {};
  sandbox.globalThis = sandbox;
  sandbox.self = sandbox;
  vm.runInNewContext(source, sandbox);
  return sandbox.turf;
}

const turf = loadTurf();

function square(id, x0, y0, size) {
  return {
    type: "Feature",
    properties: { id },
    geometry: {
      type: "Polygon",
      coordinates: [[[x0, y0], [x0 + size, y0], [x0 + size, y0 + size], [x0, y0 + size], [x0, y0]]],
    },
  };
}

const west = square("west", -72.0, 46.0, 0.001);
const east = square("east", -71.998, 46.0, 0.001);

test("returns the polygon that contains the point, not the first one", () => {
  assert.equal(findParcelAtPoint([west, east], -71.9975, 46.0005, turf), east);
});

test("returns null when no polygon contains the point, never a neighbour", () => {
  assert.equal(findParcelAtPoint([west, east], -71.9985, 46.0005, turf), null);
});

test("returns null for an empty or missing list", () => {
  assert.equal(findParcelAtPoint([], -71.9975, 46.0005, turf), null);
  assert.equal(findParcelAtPoint(null, -71.9975, 46.0005, turf), null);
  assert.equal(findParcelAtPoint(undefined, -71.9975, 46.0005, turf), null);
});

test("skips a feature whose geometry makes turf throw", () => {
  const broken = { type: "Feature", properties: { id: "broken" }, geometry: null };
  const bogus = { type: "Feature", properties: { id: "bogus" }, geometry: { type: "Polygon", coordinates: "x" } };
  assert.equal(findParcelAtPoint([broken, bogus, east], -71.9975, 46.0005, turf), east);
});
