// Runs ui_files/app.js (the Jobs and Runs tabs) in Node against a tiny fake DOM and a fake
// server, then prints what the page shows as JSON. Used by tests/test_app_js.py; reads its
// setup from stdin:
//   {script, views: {path: view}, failing: {path: message}, actions: [action, ...]}
// `views` maps each API path to what it answers; a path in `failing` answers 500 with that error.
// An action is "apply" (press the first row's Apply button), "apply-selected" (tick every row
// and press Apply to selected), {click: class, id} (press that row's button of that class),
// {status: value, id} (pick that row's status), or {edit: column key, id, how: "dblclick" |
// "enter", value, press: "Enter" | "Escape"} (open that cell's editor by double-clicking it or
// selecting it and pressing Enter, type value, press the key), {drag: id, onto: id, half: "top"
// | "bottom", shift} (drag that row by its number onto the top or bottom half of another row,
// holding Shift as it drops), {key, alt, id} (select that row's first cell and press the key,
// with Alt), {sort: column label} (click that column's header), {check: element id} (tick that
// checkbox) or {press: element id} (click that toolbar button). Prints {banner, text, confirms,
// calls, noEditor, rows, orderReset}: `text` is every string the page shows (text and title attributes) in
// the order it was drawn, `calls` each request {path, method, body}, `noEditor` the cells whose
// editor didn't open, and `rows` the job ids of the table's rows, top to bottom, `orderReset` whether
// Back to rank order shows. With `confirm:
// true` in the setup every window.confirm is answered OK, else Cancel. "pull:<json>" hands the page a pull's progress as onboarding.js does
// (window.showPullProgress), and "load" reloads the jobs. The page is unlocked once it has
// started, as onboarding.js does for a set-up profile, unless setup has `locked: true`.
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
    this.parent = null;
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
    for (const k of kids) {
      const kid = k instanceof Node ? k : textNode(k);
      kid.parent = this;
      this.children.push(kid);
    }
  }
  replaceChildren(...kids) {
    this.children = [];
    this.append(...kids);
  }
  closest(sel) {
    const any = sel.split(",").map((s) => s.trim());
    for (let n = this; n; n = n.parent) if (any.some((s) => matches(n, s))) return n;
    return null;
  }
  querySelector(sel) {
    return [...this.walk()].slice(1).find((n) => matches(n, sel)) || null;
  }
  select() {}
  focus() {}
  getBoundingClientRect() {
    return { top: 100, bottom: 120, height: 20, left: 0, right: 100, width: 100 }; // every row
  }
  scrollIntoView() {}
  *walk() {
    yield this;
    for (const c of this.children) yield* c.walk();
  }
}

// One simple selector: tag, tag.class, tag[attr] or tag[attr="value"].
function matches(n, sel) {
  const m = /^(\w+)(?:\.([\w-]+))?(?:\[([\w-]+)(?:="([^"]*)")?\])?$/.exec(sel);
  if (!m || n.tag !== m[1]) return false;
  if (m[2] && !n.className.split(" ").includes(m[2])) return false;
  if (m[3] && !(m[3] in n.attrs)) return false;
  return m[4] === undefined || String(n.attrs[m[3]]) === m[4];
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
  const within = /^#([\w-]+) (\w+\[.+\])$/.exec(sel); // e.g. #grid tr[data-id="12"]
  if (within) return node(within[1]).querySelector(within[2]);
  const m = /^#([\w-]+)(?: (\w+))?$/.exec(sel);
  if (!m) return null;
  const n = node(m[1]);
  if (!m[2]) return n;
  let child = n.children.find((c) => c.tag === m[2]);
  if (!child) {
    child = new Node(m[2]);
    n.append(child);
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
  const { script, views, failing = {}, actions = [], locked = false, confirm = false } = JSON.parse(input);
  const calls = [];
  const confirms = [];
  const noEditor = [];
  const fetch = async (path, opts = {}) => {
    calls.push({ path, method: opts.method || "GET", body: opts.body ? JSON.parse(opts.body) : null });
    if (path in failing) {
      return { ok: false, status: 500, statusText: "Error", json: async () => ({ error: failing[path] }) };
    }
    return { ok: true, status: 200, json: async () => views[path] || {} };
  };
  node("banner").hidden = true; // as in index.html
  node("download-data").hidden = true;
  node("order-reset").hidden = true;
  for (const b of tabs) b.hidden = b.dataset.tab !== "setup";
  const store = new Map();
  const window = {
    confirm: (text) => {
      confirms.push(text);
      return confirm;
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
  if (!locked) {
    window.lockTabs(false); // a set-up profile: onboarding.js opens Jobs and Runs
    for (let i = 0; i < 10; i++) await tick();
  }
  const body = querySelector("#grid tbody");
  const row = (id) => body.querySelector(`tr[data-id="${id}"]`);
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
    } else if (typeof action === "string" && action.startsWith("pull:")) {
      window.showPullProgress(JSON.parse(action.slice("pull:".length)));
    } else if (action === "lock" || action === "unlock") {
      window.lockTabs(action === "lock");
    } else if (action === "load") {
      await window.jobPipeline.loadJobs();
    } else if (action.drag) {
      const grid = querySelector("#grid-wrap");
      const handle = row(action.drag).querySelector("td.rownum");
      const target = row(action.onto).querySelector("td[data-col]");
      const transfer = { setData() {}, setDragImage() {}, effectAllowed: "", dropEffect: "" };
      const at = { clientY: action.half === "bottom" ? 115 : 105, shiftKey: !!action.shift };
      grid.fire("dragstart", { target: handle, dataTransfer: transfer });
      grid.fire("dragover", { target, dataTransfer: transfer, ...at });
      grid.fire("drop", { target, dataTransfer: transfer, ...at });
      grid.fire("dragend", { target: handle, dataTransfer: transfer });
    } else if (action.key) {
      const grid = querySelector("#grid-wrap");
      grid.fire("click", { target: row(action.id).querySelector("td[data-col]") });
      grid.fire("keydown", { target: grid, key: action.key, altKey: !!action.alt });
    } else if (action.sort) {
      const head = [...querySelector("#grid thead").walk()].find(
        (n) => n.tag === "button" && n.attrs.title.startsWith(`Sort by ${action.sort} `),
      );
      head.fire("click");
    } else if (action.check) {
      node(action.check).checked = true;
      node(action.check).fire("change");
    } else if (action.press) {
      node(action.press).fire("click");
    } else if (action.click) {
      row(action.id).querySelector(`button.${action.click}`).fire("click");
    } else if (action.status !== undefined) {
      const select = row(action.id).querySelector("select");
      select.value = action.status;
      select.fire("change");
    } else if (action.edit) {
      const grid = querySelector("#grid-wrap");
      const td = row(action.id).querySelector(`td.c-${action.edit}`);
      if (action.how === "enter") {
        grid.fire("click", { target: td });
        grid.fire("keydown", { target: grid, key: "Enter" });
      } else {
        grid.fire("dblclick", { target: td });
      }
      const input = td.querySelector("input");
      if (!input) {
        noEditor.push(`#${action.id} ${action.edit}`);
      } else {
        input.value = action.value ?? input.value;
        input.fire("keydown", { key: action.press || "Enter" });
      }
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
      noEditor,
      rows: body.children.filter((n) => n.dataset.id !== undefined).map((n) => Number(n.dataset.id)),
      tabs: Object.fromEntries(tabs.map((b) => [b.dataset.tab, !b.hidden])),
      download: !querySelector("#download-data").hidden,
      orderReset: !node("order-reset").hidden,
    }),
  );
}

main().catch((e) => {
  process.stderr.write(String(e && e.stack ? e.stack : e));
  process.exit(1);
});
