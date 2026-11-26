// Runs ui_files/app.js (the Jobs and Runs tabs) in Node against a tiny fake DOM and a fake
// server, then prints what the page shows as JSON. Used by tests/test_app_js.py; reads its
// setup from stdin:
//   {script, views: {path: view}, failing: {path: message}, actions: ["apply" | "apply-selected"]}
// `views` maps each API path to what it answers; a path in `failing` answers 500 with that error.
// "apply" presses the first row's Apply button; "apply-selected" ticks every row and presses
// Apply to selected; "pull:<json>" hands the page a pull's progress as onboarding.js does
// (window.showPullProgress), "load" reloads the jobs. Prints {banner, text, confirms, calls}: `text` is every string the page
// shows (text and title attributes) in the order it was drawn.
"use strict";

const vm = require("node:vm");

class Node {
  constructor(tag) {
    this.tag = tag;
    this.attrs = {};
    this.children = [];
    this.listeners = {};
    this.textContent = "";
    this.className = "";
    this.style = {};
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.value = "";
    this.dataset = {};
    this.scrollTop = 0;
    this.classList = { add() {}, remove() {}, toggle() {} };
  }
  get title() {
    return this.attrs.title || "";
  }
  set title(v) {
    this.attrs.title = String(v);
  }
  setAttribute(k, v) {
    this.attrs[k] = v;
    if (k === "hidden") this.hidden = true;
    if (k === "disabled") this.disabled = true;
    if (k === "checked") this.checked = true;
    if (k.startsWith("data-")) this.dataset[k.slice(5)] = v;
  }
  getAttribute(k) {
    return this.attrs[k];
  }
  removeAttribute(k) {
    delete this.attrs[k];
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  fire(type, event = {}) {
    for (const fn of this.listeners[type] || []) fn({ target: this, preventDefault() {}, ...event });
  }
  append(...kids) {
    for (const k of kids) this.children.push(k instanceof Node ? k : textNode(k));
  }
  replaceChildren(...kids) {
    this.children = [];
    this.append(...kids);
  }
  closest() {
    return null;
  }
  focus() {}
  scrollIntoView() {}
  *walk() {
    yield this;
    for (const c of this.children) yield* c.walk();
  }
}

function textNode(text) {
  const n = new Node("#text");
  n.textContent = String(text);
  return n;
}

// Every element the page looks up by id exists, made the first time it is asked for, and the
// tabs and the token meta tag are there as in index.html.
const byId = new Map();
function node(id) {
  if (!byId.has(id)) {
    const n = new Node("div");
    n.attrs.id = id;
    byId.set(id, n);
  }
  return byId.get(id);
}
const meta = new Node("meta");
meta.attrs.content = "t";
const tabs = ["setup", "jobs", "runs"].map((name) => {
  const b = new Node("button");
  b.dataset.tab = name;
  return b;
});
const sections = ["setup", "jobs", "runs"].map((name) => {
  const s = new Node("section");
  s.id = `tab-${name}`;
  return s;
});

function querySelector(sel) {
  if (sel.startsWith("meta")) return meta;
  const m = /^#([\w-]+)(?: (\w+))?$/.exec(sel);
  if (!m) return null; // rows and cells by attribute: not needed here
  const n = node(m[1]);
  if (!m[2]) return n;
  let child = n.children.find((c) => c.tag === m[2]);
  if (!child) {
    child = new Node(m[2]);
    n.children.push(child);
  }
  return child;
}

function querySelectorAll(sel) {
  if (sel === "[role=tab]") return tabs;
  if (sel === ".tab") return sections;
  if (sel === "#grid tbody input[type=checkbox]") {
    return [...querySelector("#grid tbody").walk()].filter((n) => n.tag === "input" && n.attrs.type === "checkbox");
  }
  return [];
}

function document_() {
  return {
    querySelector,
    querySelectorAll,
    createElement: (tag) => new Node(tag),
  };
}

const tick = () => new Promise((r) => setImmediate(r));

function shown() {
  const out = [];
  const seen = new Set();
  for (const root of byId.values()) {
    for (const n of root.walk()) {
      if (seen.has(n)) continue;
      seen.add(n);
      if (n.hidden) continue;
      if (n.textContent) out.push(n.textContent);
      if (n.attrs.title) out.push(n.attrs.title);
    }
  }
  return out;
}

async function main() {
  let input = "";
  for await (const chunk of process.stdin) input += chunk;
  const { script, views, failing = {}, actions = [] } = JSON.parse(input);
  const calls = [];
  const confirms = [];
  const fetch = async (path, opts = {}) => {
    calls.push({ path, method: opts.method || "GET" });
    if (path in failing) {
      return { ok: false, status: 500, statusText: "Error", json: async () => ({ error: failing[path] }) };
    }
    return { ok: true, status: 200, json: async () => views[path] || {} };
  };
  node("banner").hidden = true; // as in index.html
  const store = new Map();
  const window = {
    confirm: (text) => {
      confirms.push(text);
      return false;
    },
    prompt: () => "",
    open() {},
  };
  vm.runInNewContext(script, {
    window,
    document: document_(),
    fetch,
    localStorage: { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v) },
    setTimeout: () => 0, // polls and toasts never come back: the page is read once it settles
    clearTimeout() {},
    setImmediate,
    console,
  });
  for (let i = 0; i < 10; i++) await tick();
  const body = querySelector("#grid tbody");
  for (const action of actions) {
    if (action === "apply") {
      const button = [...body.walk()].find((n) => n.tag === "button" && n.className === "apply");
      button.fire("click");
    } else if (action === "apply-selected") {
      for (const box of querySelectorAll("#grid tbody input[type=checkbox]")) {
        box.checked = true;
        box.fire("change");
      }
      querySelector("#apply-selected").fire("click");
    } else if (action.startsWith("pull:")) {
      window.showPullProgress(JSON.parse(action.slice("pull:".length)));
    } else if (action === "load") {
      await window.jobPipeline.loadJobs();
    }
    for (let i = 0; i < 5; i++) await tick();
  }
  const banner = querySelector("#banner");
  process.stdout.write(
    JSON.stringify({
      banner: banner.hidden ? "" : querySelector("#banner-text").textContent,
      text: shown(),
      confirms,
      calls,
    }),
  );
}

main().catch((e) => {
  process.stderr.write(String(e && e.stack ? e.stack : e));
  process.exit(1);
});
