import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const SOURCE = readFileSync(new URL("../html/js/chatbot-bridge.js", import.meta.url), "utf8");

class FakeElement {
  constructor(tag) {
    this.tag = tag;
    this.style = {};
    this.textContent = "";
    this.value = "";
    this.children = [];
    this.listeners = {};
  }

  appendChild(child) {
    this.children.push(child);
    return child;
  }

  insertBefore(child) {
    this.children.unshift(child);
    return child;
  }

  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }

  dispatchEvent() {
    return true;
  }

  focus() {}

  get firstChild() {
    return this.children[0] || null;
  }
}

async function flush() {
  for (let i = 0; i < 10; i += 1) await new Promise((resolve) => setImmediate(resolve));
}

function loadBridge() {
  const created = [];
  const textarea = new FakeElement("textarea");
  const body = new FakeElement("body");
  const windowListeners = {};
  const fetchCalls = [];
  const parentPosts = [];
  const document = {
    readyState: "complete",
    head: new FakeElement("head"),
    body,
    createElement(tag) {
      const el = new FakeElement(tag);
      created.push(el);
      return el;
    },
    getElementById: () => null,
    querySelector: (selector) => (selector === "textarea" ? textarea : null),
    querySelectorAll: () => [],
    createTreeWalker: () => ({ nextNode: () => null }),
    addEventListener() {},
  };
  function XMLHttpRequest() {}
  XMLHttpRequest.prototype.open = function open() {};
  XMLHttpRequest.prototype.send = function send() {};
  const sandbox = {
    document,
    localStorage: { getItem: () => "fr" },
    XMLHttpRequest,
    MutationObserver: class {
      observe() {}
    },
    NodeFilter: { SHOW_TEXT: 4 },
    Event: class {
      constructor(type) {
        this.type = type;
      }
    },
    HTMLTextAreaElement: { prototype: {} },
    setTimeout,
    clearTimeout,
    console,
  };
  sandbox.window = sandbox;
  sandbox.parent = { postMessage: (message) => parentPosts.push(message) };
  sandbox.addEventListener = (type, fn) => {
    (windowListeners[type] ||= []).push(fn);
  };
  sandbox.fetch = async (url) => {
    fetchCalls.push(String(url));
    const body = String(url).startsWith("/api/query")
      ? { action: "navigate_to", navigate_to: { latitude: 46.8, longitude: -71.2 } }
      : { collections: [], properties: { suphec: 4.2 } };
    const response = { ok: true, json: async () => body };
    response.clone = () => response;
    return response;
  };
  const before = { fetch: sandbox.fetch, XMLHttpRequest, open: XMLHttpRequest.prototype.open, send: XMLHttpRequest.prototype.send };
  vm.runInNewContext(SOURCE, sandbox);
  const analyse = created.find((el) => el.tag === "button" && el.textContent.startsWith("Analyse"));
  const label = created.find((el) => el.tag === "span");
  const post = (data) => windowListeners.message.forEach((fn) => fn({ data: { type: "AGRI_SDSS_CONTEXT", ...data } }));
  const click = () => analyse.listeners.click.forEach((fn) => fn());
  const switchLang = (lang) => windowListeners["sdss-lang-change"].forEach((fn) => fn({ detail: { lang } }));
  return { sandbox, before, textarea, label, fetchCalls, parentPosts, post, click, switchLang };
}

test("a BDPPAD parcel gets its prompt", async () => {
  const bridge = loadBridge();
  bridge.post({ featureId: "123", collection: "bdppad_demo_an_2025", properties: { typpar: "A" } });
  bridge.click();
  await flush();
  assert.ok(bridge.fetchCalls.length > 0);
  assert.match(bridge.textarea.value, /Parcel ID: 123/);
  assert.match(bridge.textarea.value, /typpar: A/);
});

for (const collection of ["som_field_boundaries", "public.som_field_boundaries", "BareSoil_TOPCLI_2023_Part01", "sentinel2_eo_products", ""]) {
  test(`${collection || "a feature without collection"} sends nothing`, async () => {
    const bridge = loadBridge();
    bridge.post({ featureId: "7", collection, properties: { owner: "secret" } });
    bridge.click();
    await flush();
    assert.deepEqual(bridge.fetchCalls, []);
    assert.equal(bridge.textarea.value, "");
    assert.match(bridge.label.textContent, /n’est pas publique/);
  });
}

test("the not-public notice follows the language toggle", async () => {
  const bridge = loadBridge();
  bridge.post({ featureId: "7", collection: "som_field_boundaries" });
  bridge.click();
  bridge.switchLang("en");
  assert.equal(bridge.label.textContent, "This layer is not public: nothing about it is sent to the assistant.");
  bridge.switchLang("fr");
  assert.match(bridge.label.textContent, /n’est pas publique/);
});

test("the bridge leaves the chatbot's requests untouched", () => {
  const { sandbox, before } = loadBridge();
  assert.equal(sandbox.fetch, before.fetch);
  assert.equal(sandbox.XMLHttpRequest, before.XMLHttpRequest);
  assert.equal(sandbox.XMLHttpRequest.prototype.open, before.open);
  assert.equal(sandbox.XMLHttpRequest.prototype.send, before.send);
});

test("the bridge posts nothing to its parent window", async () => {
  const bridge = loadBridge();
  bridge.post({ featureId: "123", collection: "bdppad_demo_an_2025", properties: { typpar: "A" } });
  bridge.click();
  await bridge.sandbox.fetch("/api/query");
  await flush();
  assert.deepEqual(bridge.parentPosts, []);
});
