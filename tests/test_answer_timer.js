const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

const script = readFileSync(require.resolve("../satprep/static/app.js"), "utf8");

test("a retry keeps the same visit but a successful mock save starts a new one", () => {
  let now = 0;
  const storage = new Map();
  function visit(revision, recorded) {
    const listeners = {};
    const addEventListener = (name, fn) => { listeners[name] = fn; };
    const elements = { namedItem: () => ({ value: String(revision) }) };
    const field = { value: "0", form: { elements, addEventListener } };
    const nodes = {
      "answer-time": { dataset: { total: recorded, current: recorded } },
      elapsed_ms: field, timer: {}, "active-total": {},
    };
    const document = { addEventListener, getElementById: id => nodes[id] };
    runInNewContext(script, {
      document, window: { addEventListener },
      location: { pathname: "/mock/session/0" },
      performance: { now: () => now },
      setInterval: fn => { listeners.tick = fn; },
      sessionStorage: {
        getItem: key => storage.get(key),
        setItem: (key, value) => storage.set(key, value),
      },
    });
    return { listeners, document, field, nodes };
  }

  const first = visit(0, 0);
  now += 30000;
  first.listeners.submit();
  first.listeners.pagehide();
  now += 60000;

  const retry = visit(0, 0);
  assert.equal(retry.nodes.timer.textContent, "0:30");
  retry.document.hidden = true;
  retry.listeners.visibilitychange();
  now += 120000;
  retry.document.hidden = false;
  retry.listeners.visibilitychange();
  now += 10000;
  retry.listeners.submit();
  assert.equal(retry.field.value, "40000");

  const next = visit(1, 40000);
  now += 5000;
  next.listeners.tick();
  assert.equal(next.nodes["active-total"].textContent, "0:45");
  next.listeners.submit();
  assert.equal(next.field.value, "5000");
});
