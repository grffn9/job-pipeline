// Runs ui_files/app.js (the Jobs and Runs tabs) in Node against a tiny fake DOM and a fake
// server, then prints what the page shows as JSON. Used by tests/test_app_js.py; reads its
// setup from stdin:
//   {script, views: {path: view}, failing: {path: message}, actions: [action, ...]}
// `views` maps each API path to what it answers; a path in `failing` answers 500 with that error.
// An action is "apply" (press the first row's Apply button), "apply-selected" (tick every row
// and press Apply to selected), {click: class, id} (press that row's button of that class),
// {status: value, id} (pick that row's status), or {edit: column key, id, how: "dblclick" |
// "enter", value, press: "Enter" | "Escape"} (open that cell's editor by double-clicking it or
// selecting it and pressing Enter, type value, press the key). Prints {banner, text, confirms,
// calls, noEditor}: `text` is every string the page shows (text and title attributes) in the
// order it was drawn, `calls` each request {path, method, body}, and `noEditor` the cells whose
// editor didn't open. "pull:<json>" hands the page a pull's progress as onboarding.js does
// (window.showPullProgress), and "load" reloads the jobs. The page is unlocked once it has
// started, as onboarding.js does for a set-up profile, unless setup has `locked: true`.
// Columns: {drag: key, drop: key} drags one column's header onto another's, {move: key, dir:
// "left" | "right"} presses that column's move button in the Columns menu, "columns-reset"
// presses the menu's Reset, and {select: key, id} clicks a cell. setup `storage` seeds
// localStorage. The output also has `heads` (the table's column labels, in order), `toggles`
// (the Columns menu's, in order), `moveOff` (the menu's disabled move buttons, "key dir"),
// `cellRef` (the formula bar's cell reference) and `storage` (localStorage at the end).
// A view may be {seq: [view, ...]}: each request gets the next (the last one repeats). "poll"
// refreshes the runs; {click: "answer", id} opens a run's questions, {answers: [...]} types
// and sends them, "skip-questions" skips them; {click: "review", id} opens a packet's review,
// {tab: piece} picks a piece, {revise: text} asks the AI to change it. `opened` lists the
// dialogs open at the end, `links` every link's href.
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
const tabs = ["setup", "jobs"].map((name) => {
  const b = new Node("button");
  b.dataset.tab = name;
  return b;
});
const sections = ["setup", "jobs"].map((name) => {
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
  const { script, views, failing = {}, actions = [], locked = false, storage = {} } = JSON.parse(input);
  const calls = [];
  const confirms = [];
  const noEditor = [];
  const served = {}; // how many times each path was answered, for a {seq: [...]} view
  const fetch = async (path, opts = {}) => {
    calls.push({ path, method: opts.method || "GET", body: opts.body ? JSON.parse(opts.body) : null });
    if (path in failing) {
      return { ok: false, status: 500, statusText: "Error", json: async () => ({ error: failing[path] }) };
    }
    let view = views[path] || {};
    if (Array.isArray(view.seq)) {
      const n = served[path] || 0;
      served[path] = n + 1;
      view = view.seq[Math.min(n, view.seq.length - 1)];
    }
    return { ok: true, status: 200, json: async () => view };
  };
  node("banner").hidden = true; // as in index.html
  node("download-data").hidden = true;
  for (const b of tabs) b.hidden = b.dataset.tab !== "setup";
  const store = new Map(Object.entries(storage));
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
    localStorage: {
      getItem: (k) => store.get(k) ?? null,
      setItem: (k, v) => store.set(k, String(v)),
      removeItem: (k) => store.delete(k),
    },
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
  const head = (key) => querySelector("#grid thead").querySelector(`th[data-key="${key}"]`);
  const toggleRow = (key) => node("column-toggles").children.find((c) => c.dataset.key === key);
  const transfer = () => ({ effectAllowed: "", dropEffect: "", setData() {}, getData: () => "" });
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
    } else if (action === "poll") {
      await window.jobPipeline.refreshRuns();
    } else if (action === "skip-questions") {
      node("questions-skip").fire("click");
    } else if (action.answers) {
      const boxes = [...node("questions-list").walk()].filter((n) => n.tag === "textarea");
      boxes.forEach((box, i) => (box.value = action.answers[i] ?? ""));
      node("questions-form").fire("submit");
    } else if (action.tab) {
      const tab = [...node("review-tabs").walk()].find((n) => n.tag === "button" && n.dataset.piece === action.tab);
      tab.fire("click");
    } else if (action.revise !== undefined) {
      node("review-request").value = action.revise;
      node("review-form").fire("submit");
    } else if (action === "columns-reset") {
      node("columns-reset").fire("click");
    } else if (action.drag) {
      const from = head(action.drag);
      const to = head(action.drop);
      const dataTransfer = transfer();
      from.fire("dragstart", { dataTransfer });
      to.fire("dragover", { dataTransfer });
      to.fire("drop", { dataTransfer });
      from.fire("dragend", { dataTransfer });
    } else if (action.move) {
      toggleRow(action.move).querySelector(`button[data-dir="${action.dir}"]`).fire("click");
    } else if (action.select) {
      querySelector("#grid-wrap").fire("click", { target: row(action.id).querySelector(`td.c-${action.select}`) });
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
  const heads = [...querySelector("#grid thead").walk()].filter((n) => n.tag === "th" && n.dataset.key);
  const label = (n) =>
    [...n.walk()].find((k) => k.tag === "button" && k.className === "sort")?.textContent ?? "";
  const toggles = node("column-toggles").children;
  const toggleText = (r) => [...r.walk()].filter((k) => k.tag === "#text").map((k) => k.textContent.trim());
  process.stdout.write(
    JSON.stringify({
      banner: banner.hidden ? "" : querySelector("#banner-text").textContent,
      text: shown(),
      confirms,
      calls,
      noEditor,
      tabs: Object.fromEntries(tabs.map((b) => [b.dataset.tab, !b.hidden])),
      download: !querySelector("#download-data").hidden,
      heads: heads.map(label),
      toggles: toggles.map((r) => toggleText(r).filter(Boolean).join(" ")),
      moveOff: toggles.flatMap((r) =>
        [...r.walk()]
          .filter((k) => k.tag === "button" && k.disabled)
          .map((k) => `${r.dataset.key} ${k.dataset.dir}`),
      ),
      cellRef: node("cell-ref").textContent,
      opened: [...byId.entries()].filter(([, n]) => "open" in n.attrs).map(([id]) => id),
      links: [...byId.values()].flatMap((r) => [...r.walk()]).filter((n) => n.attrs.href && !n.hidden).map((n) => n.attrs.href),
      storage: Object.fromEntries(store),
    }),
  );
}

main().catch((e) => {
  process.stderr.write(String(e && e.stack ? e.stack : e));
  process.exit(1);
});
