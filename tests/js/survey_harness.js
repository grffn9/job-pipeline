// Runs ui_files/onboarding.js in Node against a tiny fake DOM and a fake server, then prints what
// the survey shows as JSON. Used by tests/test_onboarding_js.py; reads its setup from stdin:
//   {script, views: {path: view}, actions: ["submit" | "upload" | "click:<label>" | "wait", ...],
//    fake_timers?: bool, connected?: bool, confirm?: bool}
// `views` maps each API path to what it answers ("POST <path>" for a POST only, "*" for any other
// path); a view {"sequence": [a, b, ...]} answers a, then b, ..., then the last one again;
// {"fails": message} refuses the request with that error; {"held": view} answers view only at a
// "release" action.
// "upload" picks a file on the shown file question, "click:<label>" clicks the button with
// that text or aria-label (nothing happens in an inert part of the page), "slide:<n>" moves the shown slider to n, "toggle:<i>" ticks or
// unticks the i-th company, "check:<id>" ticks or unticks the checkbox with that id, and "set:<id>=<value>" types value into the input with that id.
// "profile" opens the Profile tab again (window.refreshProfile). `confirm` is what every
// window.confirm answers; the output's `confirms` is what each asked.
// With fake_timers, a timer with a delay waits for a "wait" action,
// which runs every timer pending then (one poll round), or a "timer" action, which runs only the
// oldest one, as two set a moment apart fire; without, timers are real. The output's
// `text` is every bit of text the survey shows, `posted` each POST's path and body, `buttons`
// each labelled button, `picked` the chosen radio's text, `links` each link's text, href and download name, `sliders` each
// slider, `numbers` each number input, `inputs` each text/url input's value by id, `summary`,
// `sections` and `overview` what the summary shows, and `progress` each pull progress the
// survey handed the Jobs tab (window.showPullProgress).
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
    this.inert = false;
    this.value = "";
    this.files = [];
    this.classList = { add() {}, remove() {} };
    this.scrollTop = 0;
  }
  setAttribute(k, v) {
    this.attrs[k] = v;
    if (k === "hidden") this.hidden = true;
    if (k === "disabled") this.disabled = true;
  }
  getAttribute(k) {
    return this.attrs[k];
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  append(...kids) {
    this.children.push(...kids);
  }
  replaceChildren(...kids) {
    this.children = kids;
  }
  focus() {}
  // Undefined (never connected) unless the setup asks for `connected`: then whether the node
  // is on the page, so the survey redraws after work it waited on.
  get isConnected() {
    if (!connected) return undefined;
    for (const n of root.walk()) if (n === this) return true;
    return false;
  }
  closest(tag) {
    const up = (n, path) => {
      if (n === this) return path;
      for (const c of n.children) {
        const found = c instanceof Node && up(c, [...path, n]);
        if (found) return found;
      }
      return null;
    };
    return [this, ...(up(root, []) || []).reverse()].find((n) => n.tag === tag) || null;
  }
  // Only the "[attr=value]" selectors the script uses.
  querySelectorAll(sel) {
    const [, attr, value] = sel.match(/^\[([\w-]+)=([\w-]+)\]$/);
    return [...this.walk()].filter((n) => n !== this && n.attrs[attr] === value);
  }
  get dataset() {
    return { value: this.attrs["data-value"] };
  }
  *walk() {
    yield this;
    for (const c of this.children) if (c instanceof Node) yield* c.walk();
  }
}

let connected = false;
const root = new Node("body");
for (const id of ["survey-bar", "survey-count", "setup-count", "survey-stage", "survey", "survey-progress"]) {
  const n = new Node("div");
  n.attrs.id = id;
  root.append(n);
}
root.children[0].append(new Node("span"));

function find(sel) {
  const [id, child] = sel.replace(/^#/, "").split(" ");
  for (const n of root.walk()) {
    if (n.attrs.id === id) return child ? n.children.find((c) => c.tag === child) : n;
  }
  return null;
}

function el(tag, props = {}, ...children) {
  const node = new Node(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : String(v));
  }
  for (const c of children.flat()) if (c !== null && c !== undefined && c !== false) node.append(c);
  return node;
}

// Whether a browser would let the person use node: not when it is in an inert part of the page.
const usable = (node) => {
  for (const n of root.walk()) if (n.inert) for (const inside of n.walk()) if (inside === node) return false;
  return true;
};

const tick = () => new Promise((r) => setImmediate(r));

async function main() {
  let input = "";
  for await (const chunk of process.stdin) input += chunk;
  const { script, views, actions, fake_timers: fakeTimers, connected: on, confirm = false } = JSON.parse(input);
  connected = Boolean(on);
  const pending = new Map();
  let timerId = 0;
  const later = fakeTimers
    ? (fn, ms) => {
        if (!ms) return setTimeout(fn, 0);
        pending.set(++timerId, fn);
        return timerId;
      }
    : setTimeout;
  const cancel = fakeTimers ? (id) => (pending.delete(id) ? undefined : clearTimeout(id)) : clearTimeout;
  const served = {};
  const held = []; // requests waiting for a "release" action
  const calls = [];
  const posted = [];
  let scans = 0;
  const fetch = async (path, opts = {}) => {
    const method = opts.method || "GET";
    calls.push({ path, method });
    if (method === "POST") posted.push({ path, body: opts.body });
    const key = `${method} ${path}`;
    const found = key in views ? key : path in views ? path : "*";
    let view = views[found];
    if (view && Array.isArray(view.sequence)) {
      const n = (served[found] = (served[found] || 0) + 1);
      view = view.sequence[Math.min(n, view.sequence.length) - 1];
    }
    if (view && view.held) {
      await new Promise((r) => held.push(r));
      view = view.held;
    }
    if (view && view.fails) {
      return { ok: false, status: 400, statusText: "Bad Request", json: async () => ({ ...view, error: view.fails }) };
    }
    return { ok: true, json: async () => view };
  };
  const api = async (path, body) => {
    const resp = await fetch(path, body === undefined ? {} : { method: "POST", body });
    const view = await resp.json();
    if (view && view.fails) throw new Error(view.fails);
    return view;
  };
  let reloads = 0;
  const progress = [];
  const confirms = [];
  const window = {
    confirm: (text) => {
      confirms.push(text);
      return confirm;
    },
    jobPipeline: { scanSelected: async () => void scans++, loadJobs: async () => void reloads++ },
    showPullProgress: (p) => void progress.push(p),
  };
  vm.runInNewContext(script, {
    window,
    document: { querySelector: find },
    $: find,
    el,
    api,
    fetch,
    TOKEN: "t",
    keepTyping: (_box, redraw) => redraw(), // app.js's; the focus is that page's tests' matter
    setTimeout: later,
    clearTimeout: cancel,
    console,
  });
  await tick();
  for (const action of actions) {
    if (action === "wait") {
      const due = [...pending.values()];
      pending.clear();
      for (const fn of due) fn();
    } else if (action === "release") {
      for (const answer of held.splice(0)) answer();
    } else if (action === "profile") {
      window.refreshProfile();
    } else if (action === "timer") {
      const [id, fn] = [...pending][0] || [];
      pending.delete(id);
      if (fn) fn();
    } else if (action === "submit") {
      const form = [...root.walk()].find((n) => n.tag === "form");
      for (const fn of form.listeners.submit || []) fn({ preventDefault() {} });
    } else if (action === "upload") {
      const input = [...root.walk()].find((n) => n.tag === "input" && n.attrs.type === "file");
      input.files = [{ name: "My CV.docx", size: 1000 }];
      for (const fn of input.listeners.change || []) fn({});
    } else if (action.startsWith("click:")) {
      const label = action.slice("click:".length);
      const button = [...root.walk()].find(
        (n) => n.tag === "button" && (n.textContent === label || n.attrs["aria-label"] === label),
      );
      if (!button) throw new Error(`no button labelled ${label}`);
      if (usable(button)) for (const fn of button.listeners.click || []) fn({ target: button });
    } else if (action.startsWith("slide:")) {
      const range = [...root.walk()].find((n) => n.tag === "input" && n.attrs.type === "range");
      if (!range) throw new Error("no slider");
      range.value = action.slice("slide:".length);
      for (const fn of range.listeners.input || []) fn({ target: range });
    } else if (action.startsWith("set:")) {
      const [id, value] = action.slice("set:".length).split("=");
      const input = find(`#${id}`);
      if (!input) throw new Error(`no input #${id}`);
      input.value = value;
      for (const type of ["input", "change"]) for (const fn of input.listeners[type] || []) fn({ target: input });
    } else if (action.startsWith("toggle:") || action.startsWith("check:")) {
      const [kind, id] = action.split(":");
      const box = find(kind === "check" ? `#${id}` : `#company-${id}`);
      if (!box) throw new Error(`no checkbox for ${action}`);
      box.checked = !("checked" in box ? box.checked : "checked" in box.attrs);
      for (const fn of box.listeners.change || []) fn({ target: box });
    }
    for (let i = 0; i < 5; i++) await tick();
  }
  const error = find("#survey-error");
  const q = find("#survey-q");
  // Every bit of text a node and the nodes in it show, in order.
  const parts = (n) =>
    n.hidden
      ? []
      : [
          ...(n.textContent ? [n.textContent] : []),
          ...n.children.flatMap((c) => (c instanceof Node ? parts(c) : typeof c === "string" ? [c] : [])),
        ];
  const hasClass = (n, name) => n.className.split(/\s+/).includes(name);
  // The summary's rows, label to answer (its text joined by spaces, and each bit apart in
  // summaryParts, its tags in summaryTags), when the summary is shown.
  const summary = {};
  const summaryParts = {};
  const summaryTags = {};
  for (const row of root.walk()) {
    const dt = row.children.find((c) => c instanceof Node && c.tag === "dt");
    const dd = row.children.find((c) => c instanceof Node && c.tag === "dd");
    if (!dt || !dd) continue;
    summaryParts[dt.textContent] = parts(dd);
    summary[dt.textContent] = parts(dd).join(" ");
    summaryTags[dt.textContent] = [...dd.walk()].filter((n) => hasClass(n, "tag")).map((n) => parts(n).join(" "));
  }
  // The summary's sections: each heading, what it says of its answers, and its rows' labels.
  const sections = [...root.walk()]
    .filter((n) => hasClass(n, "summary-section"))
    .map((s) => ({
      title: [...s.walk()].find((n) => n.tag === "h2").textContent,
      status: [...s.walk()].filter((n) => hasClass(n, "summary-status")).map((n) => n.textContent)[0] || "",
      rows: [...s.walk()].filter((n) => n.tag === "dt").map((n) => n.textContent),
    }));
  // The overview at the summary's top, one entry per figure.
  const overview = [...root.walk()].filter((n) => hasClass(n, "summary-stat")).map((n) => parts(n).join(" "));
  const buttons = [...root.walk()]
    .filter((n) => n.tag === "button" && n.attrs["aria-label"])
    .map((n) => ({ label: n.attrs["aria-label"], disabled: "disabled" in n.attrs, pressed: n.attrs["aria-pressed"] }));
  const radio = [...root.walk()].find((n) => n.attrs["aria-checked"] === "true");
  const links = [...root.walk()]
    .filter((n) => n.tag === "a" && !n.hidden)
    .map((n) => ({ text: n.textContent, href: n.attrs.href, download: n.attrs.download }));
  const sliders = [...root.walk()]
    .filter((n) => n.tag === "input" && n.attrs.type === "range")
    .map((n) => ({
      label: n.attrs["aria-label"],
      value: Number(n.value !== "" ? n.value : n.attrs.value),
      min: Number(n.attrs.min),
      max: Number(n.attrs.max),
    }));
  const numbers = [...root.walk()]
    .filter((n) => n.tag === "input" && n.attrs.type === "number")
    .map((n) => ({
      label: n.attrs["aria-label"],
      value: Number(n.value !== "" ? n.value : n.attrs.value),
      min: Number(n.attrs.min),
      max: Number(n.attrs.max),
    }));
  // Every text or url input on the shown question, by id, with what it holds.
  const inputs = {};
  for (const n of root.walk()) {
    if (["input", "textarea"].includes(n.tag) && n.attrs.id && ["text", "url", "email"].includes(n.attrs.type || "text")) {
      inputs[n.attrs.id] = n.value !== "" ? n.value : n.attrs.value == null ? "" : String(n.attrs.value);
    }
  }
  const texts = [];
  const gather = (n) => {
    if (n.hidden) return;
    if (n.textContent) texts.push(n.textContent);
    for (const c of n.children) {
      if (c instanceof Node) gather(c);
      else if (typeof c === "string") texts.push(c);
    }
  };
  gather(find("#survey-stage"));
  const notes = [...root.walk()]
    .filter((n) => n.className === "profile-note")
    .flatMap((n) => n.children.map((c) => c.textContent));
  process.stdout.write(
    JSON.stringify({
      error: error ? error.textContent : null,
      question: q ? q.textContent : null,
      text: texts.join(" | "),
      calls,
      posted,
      confirms,
      scans,
      notes,
      summary,
      summaryParts,
      summaryTags,
      sections,
      overview,
      buttons,
      picked: radio ? radio.textContent : null,
      links,
      sliders,
      numbers,
      inputs,
      reloads,
      progress,
      progress_hidden: Boolean(find("#survey-progress").hidden),
    }),
  );
}

main().catch((e) => {
  process.stderr.write(String(e && e.stack ? e.stack : e));
  process.exit(1);
});
