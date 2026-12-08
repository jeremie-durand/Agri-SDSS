import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const JS_DIR = new URL("../html/js/", import.meta.url);

const vendoredBuilds = readdirSync(JS_DIR).filter((name) => name.endsWith(".min.js"));

test("vendored builds are present", () => {
  assert.ok(vendoredBuilds.includes("turf.min.js"));
});

for (const name of vendoredBuilds) {
  test(`${name} evaluates no strings, which Caddy's CSP blocks`, () => {
    const source = readFileSync(new URL(name, JS_DIR), "utf8");
    assert.doesNotMatch(source, /(?<![\w$.])Function\s*\(/);
    assert.doesNotMatch(source, /(?<![\w$.])eval\s*\(/);
  });
}

test("turf.min.js exposes the functions the map calls", () => {
  const source = readFileSync(new URL("turf.min.js", JS_DIR), "utf8");
  const sandbox = {};
  sandbox.globalThis = sandbox;
  sandbox.self = sandbox;
  vm.runInNewContext(source, sandbox);
  for (const fn of ["point", "booleanPointInPolygon", "area", "intersect", "featureCollection", "bbox", "bboxClip"]) {
    assert.equal(typeof sandbox.turf[fn], "function", fn);
  }
});
