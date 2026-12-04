import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const WELCOME_MODAL = new URL("../html/js/welcome-modal.js", import.meta.url);
const VERSION_PATTERN = /\b\d+\.\d+\.\d+\b/;

class FakeElement {
  constructor(tag) {
    this.tag = tag;
    this.className = "";
    this.innerHTML = "";
    this.textContent = "";
    this.attributes = {};
    this.listeners = {};
    this.children = [];
    this.parent = null;
    this.parts = {};
  }

  setAttribute(name, value) {
    this.attributes[name] = value;
  }

  appendChild(child) {
    child.parent = this;
    this.children.push(child);
    return child;
  }

  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this);
    this.parent = null;
  }

  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }

  querySelector(selector) {
    return (this.parts[selector] ||= new FakeElement(selector));
  }
}

function fakeStore(entries = {}) {
  const data = new Map(Object.entries(entries));
  return {
    data,
    getItem: (key) => (data.has(key) ? data.get(key) : null),
    setItem: (key, value) => data.set(key, String(value)),
  };
}

function runWelcomeModal(store, source = readFileSync(WELCOME_MODAL, "utf8")) {
  const body = new FakeElement("body");
  const documentListeners = {};
  const document = {
    head: new FakeElement("head"),
    body,
    createElement: (tag) => new FakeElement(tag),
    getElementById: () => null,
    addEventListener(type, fn) {
      (documentListeners[type] ||= []).push(fn);
    },
    removeEventListener(type, fn) {
      documentListeners[type] = (documentListeners[type] || []).filter((f) => f !== fn);
    },
  };
  vm.runInNewContext(source, { document, localStorage: store });
  const modal = body.children.find((el) => el.className === "sdss-welcome-modal") || null;
  return { modal, documentListeners };
}

test("welcome popup opens with an empty store", () => {
  assert.ok(runWelcomeModal(fakeStore()).modal);
});

test("welcome popup opens when only the old version key is stored", () => {
  const store = fakeStore({ "sdss-welcome-version-seen": "1.0.0" });
  assert.ok(runWelcomeModal(store).modal);
});

const dismissals = {
  button: ({ modal }) => modal.querySelector(".sdss-welcome-modal__dismiss").listeners.click[0](),
  backdrop: ({ modal }) => modal.querySelector(".sdss-welcome-modal__backdrop").listeners.click[0](),
  Escape: ({ documentListeners }) => documentListeners.keydown[0]({ key: "Escape" }),
};

for (const [name, dismiss] of Object.entries(dismissals)) {
  test(`welcome popup stays closed after a dismissal by ${name}`, () => {
    const store = fakeStore();
    const run = runWelcomeModal(store);
    dismiss(run);
    assert.equal(store.getItem("sdss-welcome-seen"), "1");
    assert.equal(runWelcomeModal(store).modal, null);
  });
}

for (const lang of ["fr", "en"]) {
  test(`welcome popup markup has no version number in ${lang}`, () => {
    const { modal } = runWelcomeModal(fakeStore({ "sdss-lang": lang }));
    assert.ok(modal);
    assert.doesNotMatch(modal.innerHTML, VERSION_PATTERN);
  });
}
