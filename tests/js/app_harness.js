// Runs ui_files/app.js (the Jobs and Runs tabs) in Node against a tiny fake DOM and a fake
// server, then prints what the page shows as JSON. Used by tests/test_app_js.py; reads its
// setup from stdin:
//   {script, views: {path: view}, failing: {path: message}, actions: [action, ...]}
// `views` maps each API path to what it answers; a path in `failing` answers 500 with that error;
// a path in `pending` (a list) is never answered. The output's `withPdfs` is the review's Include
// PDFs box: {shown, checked, disabled}.
// An action is "apply" (press the first row's Apply button), "apply-selected" (tick every row
// and press Apply to selected), "apply-go" (press Build in the Apply dialog), {click: class, id} (press that row's button of that class),
// {typeKey: provider, text} (type in that AI card's key or code field without sending it),
// {typeCap: provider, text} (the same in its cap box), {status: value, id} (pick that row's status), or {edit: column key, id, how: "dblclick" |
// "enter", value, press: "Enter" | "Escape"} (open that cell's editor by double-clicking it or
// selecting it and pressing Enter, type value, press the key), {choose: column key, id, value,
// press: "Escape"?} (open that cell's dropdown, pick value, or press Escape), or {multi: column
// key, id, pick: {name: "required" | "optional" | "none"}, press: "save" | "cancel" | "none" |
// "Escape" | "Enter" | "Enter-optional" | "Enter-cancel" | "blur-outside" | "blur-to-search" |
// "blur-inside" | "click-inside" | "safari-cancel"} (open that cell's checklist, set each named
// document, then act on it or leave it open with "none"). Prints {banner, bannerIn (the id of the element holding the error banner), text,
// confirms, calls, noEditor, picked}: `picked` is what each checklist had ticked when it
// opened, `text` every string the page shows (text and title attributes) in the order drawn, `calls` each request {path, method, body}, and `noEditor` the cells whose
// editor didn't open. "pull:<json>" hands the page a pull's progress as onboarding.js does
// (window.showPullProgress), and "load" reloads the jobs. "menu" presses the profile picture,
// {menu: tab} presses that account menu item, {menuKey} presses a key in the open menu, and
// "outside-click" clicks somewhere else on the page. The page is
// unlocked once it has started, as onboarding.js does for a set-up profile, unless setup has
// `locked: true`. Also prints `tabs` (which view buttons show: the Jobs and Runs tabs and the
// account menu's Profile and Data), `views` (the shown sections), `menu` ({open, expanded,
// email, focused}) and the Data page's `download` and `noData`.
// Rows: {dragRow: id, onto: id, half: "top" | "bottom", shift} drags that row by its number onto
// the top or bottom half of another row (holding Shift as it drops), {key, alt, id} selects that
// row's first cell and presses the key (with Alt), {sort: column label} clicks that column's
// sort button, {check: element id} ticks that checkbox and {press: element id} clicks that
// toolbar button ("toast-action" is the toast's Undo), {tick: id} ticks that row's box and
// {restoreRemoved: id} presses Restore on that job in the Removed jobs list, {tickRemoved: id}
// ticks it there (for {press: "restore-selected"}), {removeLink: id}
// presses Remove on that job in the Check links dialog, {addLeftOut: title} presses Add anyway
// on that job in a company's Jobs left out dialog (opened with {company, do: "left-out-open"});
// "restore-skipped" presses the last scan summary's button for the matches it skipped as removed
// (a company's own is {company, do: "restore-skipped"});
// {boardLink: url} submits the Job board link dialog (opened with {company, do: "board-link"}).
// `addJob` in the output is what the Add job dialog's company, position and link boxes hold. setup
// `confirm: true` answers every window.confirm OK, else Cancel. The output
// also has `rows` (the table's job ids, top to bottom), `cells` (each row's cell text by column
// key: {id: {key: text}}), `orderReset` (whether Back to rank order shows) and `moveButtons`
// (each row's touch move buttons: {id: {upLabel, downLabel, upDisabled, downDisabled}};
// {click: "move-up" | "move-down", id} presses one).
// Columns: {drag: key, drop: key, half: "left" | "right"} drags one column's header onto that
// half of another's, {rightClick: key}
// right-clicks that column's header (the column menu opens), {columnItem: text} presses the
// open column menu's item with that text, {columnKey: key} presses a key in the open column
// menu, {headerKey: key, hit, shift} presses the key hit (with Shift) on that column's focused sort
// button, "focused-contextmenu" fires the contextmenu a browser sends the focused element for
// those keys, and {select: key, id} clicks a cell. setup `storage` seeds localStorage. The output
// also has `heads` (the table's column labels, in order), `columnMenu` ({open, items: the
// shown items' text, off: the disabled ones' text, prevented: whether the right-click or key
// kept the browser's own menu away, focused: the focused element's role, opens: how many
// times it was filled}), `focusedSort` (the key of the column whose sort button has focus), `cellRef` (the formula bar's cell reference),
// `selectedColumn` (the highlighted cell's place among the columns shown, from 0) and `storage`
// (localStorage at the end).
// Companies: {company: name, do: "check" | "uncheck" | "notes" | "rescan" | "remove", value}
// acts on that company's row, {addCompany: name, careers} submits the Add company form and
// {findMore: count} submits the Find more companies dialog's search (opened with {press:
// "find-more"}), {untickMore: name} unticks a company it found,
// "companies-load" reloads the list; `companies` in the output is the rows' keys, in order.
// A view may be a list: one answer per request, the last again once they run out. setup
// `confirm` is what window.confirm answers (false unless given).
// Runs: "poll" refreshes them; {click: "answer", id} opens a run's questions, {answers: [...]}
// types and sends them, "skip-questions" skips them; {click: "review", id} opens a packet's
// review, {tab: piece} picks a piece, {ownDocument: file} chooses your own .docx for it
// (`reviewReplace` in the output), {revise: text} asks the AI to change it, "undo" presses
// Undo last change, "remove" presses the button that removes a piece added from the review
// (`reviewRemove` in the output: whether it is shown and disabled, and its text),
// {add: piece, details} picks that piece under Found another application requirement?, types
// details (keep: true leaves the box as it is) and asks the AI to write it, "check-form"
// presses Check the form again, "read-form-in-browser" presses Read it in a browser (`browser` in
// `reviewAdd`: whether it shows, its text and whether it is disabled), {pickAdd: piece} only picks that piece and {type: element id,
// text} types text into that box (`reviewAdd` in the output: whether that section shows, its
// pieces, its details box's label and whether its button is disabled, the pieces marked as the
// form asking for them, the picked piece, the details box's text, what the form check found and
// the check button's text and whether it is disabled), {uncheck: element id} unticks that checkbox. `opened` lists the dialogs
// open at the end, `links` every shown link's href, `frames` every shown frame's src,
// `frameLoads` the src of each frame put in the page, once each time: a browser loads it then,
// `reviewApprove` the Approve button (shown, disabled) and the approval line, `reviewZip` the
// archive link's href and whether it is disabled, `packetPreview` the plain-text preview,
// {approve}/{packetRevise: notes} press Approve / send a packet revision,
// `reviewUndo` whether that button is shown and disabled, `top` the shown dialogs and
// popovers in the top layer, bottom to top (a browser draws the last over the others), and
// `sheets` the review's drawn Word pages, each as its texts joined with "|", and `pageImages`
// the images drawn on them ({src, alt, width, height}).
// Timers never fire, unless setup has `clock: true`: then {wait: ms} moves the page's clock on by
// ms, firing each timer that falls due, in order. An answer in a view's list may be {failsWith:
// status, error}: that request fails with that status.
// setup `call: [name, ...args]` calls that function of the page's once it has settled, and
// the output's `called` is what it returned (for the page's pure helpers, such as planPages).
// Interview Prep: {openTab: name} presses that tab's button ("interviews"), {interviewStage: job
// id, value} picks that job's stage, {track: job id, stage} tracks a job from the toolbar,
// {interviewForm: "new-upcoming" | "edit-upcoming" | "log-prior", id: job id, values: {field:
// text}} fills that job's form and sends it, and {interviewClick: class, id: job id} presses
// that job's button of that class ("edit-upcoming", "prep-generate", "prep-refresh"). setup
// `statuses` maps a path to {status, body}: that answer, ok only for a 2xx status. The output's
// `interviews` is {aiSetup: {shown, text}, empty, cards: {job id: [its texts, in order]},
// buttons: {job id: {class: disabled}}}, and `markup` every string the page set as innerHTML
// (which it must never do).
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
  // The page must never parse text as markup: each use is recorded for the output's `markup`.
  set innerHTML(v) {
    markup.push(String(v));
  }
  get innerHTML() {
    return "";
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
  removeEventListener(type, fn) {
    if (this.listeners[type]) this.listeners[type] = this.listeners[type].filter((f) => f !== fn);
  }
  fire(type, event = {}) {
    for (const fn of [...(this.listeners[type] || [])]) fn({ target: this, preventDefault() {}, ...event });
  }
  append(...kids) {
    for (const k of kids) {
      const kid = k instanceof Node ? k : textNode(k);
      kid.parent?.children.splice(kid.parent.children.indexOf(kid), 1);
      if (kid.parent && focused && kid.contains(focused)) focused = null; // as a browser does
      kid.parent = this;
      this.children.push(kid);
      if (kid.tag === "iframe") frameLoads.push(kid.attrs.src);
    }
  }
  prepend(kid) {
    this.append(kid);
    this.children.unshift(this.children.pop());
  }
  hasAttribute(k) {
    return k in this.attrs;
  }
  replaceChildren(...kids) {
    this.children = [];
    this.append(...kids);
  }
  remove() {
    this.parent?.children.splice(this.parent.children.indexOf(this), 1);
    this.parent = null;
  }
  insertBefore(kid, before) {
    this.append(kid);
    if (before) this.children.splice(this.children.indexOf(before), 0, this.children.pop());
  }
  contains(other) {
    for (let n = other; n; n = n.parent) if (n === this) return true;
    return false;
  }
  focus() {
    focused = this;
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
  reset() {}
  getBoundingClientRect() {
    return { top: 100, bottom: 120, height: 20, left: 0, right: 100, width: 100 }; // every row
  }
  scrollIntoView() {}
  // The top layer as a browser keeps it: a modal dialog or a popover goes on top when shown.
  showModal() {
    this.attrs.open = "";
    topLayer.push(this);
  }
  close() {
    if (!("open" in this.attrs)) return;
    delete this.attrs.open;
    dropFromTop(this);
    this.fire("close");
  }
  showPopover() {
    if (topLayer.includes(this)) throw new Error("InvalidStateError: the popover is already showing");
    topLayer.push(this);
  }
  hidePopover() {
    dropFromTop(this);
  }
  *walk() {
    yield this;
    for (const c of this.children) yield* c.walk();
  }
}

const topLayer = [];
const markup = [];
const frameLoads = [];
function dropFromTop(n) {
  const at = topLayer.indexOf(n);
  if (at >= 0) topLayer.splice(at, 1);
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
let focused = null;
const meta = new Node("meta");
meta.attrs.content = "t";
// The view buttons as in index.html: the Jobs, Companies and Runs tabs, and the account menu's
// Profile and Data items (inside #account-menu, which sits inside #account with the picture).
const account = node("account");
const accountButton = node("account-button");
const accountMenu = node("account-menu");
account.append(accountButton, accountMenu);
const VIEW_BUTTONS = {
  setup: "menu-profile", jobs: "tab-btn-jobs", companies: "tab-btn-companies",
  data: "menu-data", interviews: "tab-btn-interviews",
};
const TAB_VIEWS = new Set(["jobs", "companies", "interviews"]);
const tabs = Object.entries(VIEW_BUTTONS).map(([name, id]) => {
  const b = node(id);
  b.tag = "button";
  b.dataset.tab = name;
  b.attrs.role = TAB_VIEWS.has(name) ? "tab" : "menuitem";
  if (b.attrs.role === "menuitem") accountMenu.append(b);
  return b;
});
const signOut = node("menu-sign-out");
signOut.tag = "a";
signOut.attrs.role = "menuitem";
accountMenu.append(signOut);
const sections = Object.keys(VIEW_BUTTONS).map((name) => {
  const s = new Node("section");
  s.id = `tab-${name}`;
  return s;
});
const pageListeners = {};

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
  if (sel === "[role=tab]") return tabs.filter((b) => b.attrs.role === "tab");
  if (sel === "[data-tab]") return tabs;
  if (sel === "#account-menu [role=menuitem]") return [...accountMenu.children];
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
    // no layout here: a range has no line boxes, so no paragraph is split
    createRange: () => ({ selectNodeContents() {}, getClientRects: () => [] }),
    addEventListener(type, fn) {
      (pageListeners[type] ||= []).push(fn);
    },
    removeEventListener(type, fn) {
      if (pageListeners[type]) pageListeners[type] = pageListeners[type].filter((f) => f !== fn);
    },
    get activeElement() {
      return focused;
    },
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
  const {
    script, views, failing = {}, pending = [], actions = [], locked = false, storage = {}, confirm = false,
    call = null, search = "", statuses = {}, held = [], clock = false,
  } = JSON.parse(input);
  const holding = []; // answers kept back by `held`: [{path, n, resolve}], sent by {release}
  const timers = new Map(); // with `clock`, the timers waiting: id -> {at, fn}
  let now = 0;
  let timerIds = 0;
  const assigned = []; // where the page sent the browser (window.location.assign)
  const replaced = []; // what it tidied the link to (history.replaceState)
  const calls = [];
  const confirms = [];
  let profileReads = 0; // times the page asked onboarding.js to show the profile as it is now
  const noEditor = [];
  const picked = [];
  const fetch = async (path, opts = {}) => {
    // a JSON body as sent, or a raw upload: its file's name, with the headers that came with it
    const raw = opts.body && typeof opts.body !== "string";
    calls.push({
      path,
      method: opts.method || "GET",
      body: raw ? { file: opts.body.name } : opts.body ? JSON.parse(opts.body) : null,
      ...(raw ? { headers: opts.headers } : {}),
    });
    if (pending.includes(path)) return new Promise(() => {});
    if (held.includes(path)) {
      const n = calls.filter((c) => c.path === path).length; // this request's number, from 1
      const answer = Array.isArray(views[path]) ? views[path][n - 1] : views[path];
      const { status = answer?.failsWith || 200, body = answer } = statuses[path] || {};
      const ok = status < 300;
      return new Promise((resolve) =>
        holding.push({ path, n, resolve: () => resolve({ ok, status, statusText: ok ? "OK" : "Error", json: async () => body || {} }) }),
      );
    }
    if (path in statuses) {
      const { status, body } = statuses[path];
      const ok = status >= 200 && status < 300;
      return { ok, status, statusText: ok ? "OK" : "Error", json: async () => body || {} };
    }
    if (path in failing) {
      return { ok: false, status: 500, statusText: "Error", json: async () => ({ error: failing[path] }) };
    }
    const view = views[path];
    // A list of answers: one per request, the last one again once they run out.
    const answer = Array.isArray(view) ? view[Math.min(calls.filter((c) => c.path === path).length, view.length) - 1] : view;
    if (answer && answer.failsWith) {
      const { failsWith: status, error } = answer;
      return { ok: false, status, statusText: "Error", json: async () => ({ error }) };
    }
    return { ok: true, status: 200, json: async () => answer || {} };
  };
  node("banner").hidden = true; // as in index.html
  node("banner-slot").append(node("banner"));
  node("download-data").hidden = true;
  node("no-data").hidden = true;
  accountMenu.hidden = true;
  node("order-reset").hidden = true;
  node("discover-status").hidden = true;
  node("discover-error").hidden = true;
  node("add-job-error").hidden = true;
  node("interview-ai-setup").hidden = true; // as in index.html
  for (const id of ["ai-setup-page", "discover-ai-setup", "packet-ai-setup", "packet-build-error"]) node(id).hidden = true;
  for (const value of ["profile", "upload"]) {
    const option = new Node("option");
    option.attrs.value = value;
    node("packet-source").append(option);
  }
  node("interviews-empty").hidden = true;
  for (const b of tabs) b.hidden = b.dataset.tab !== "setup";
  for (const s of sections) s.hidden = s.id !== "tab-setup";
  const store = new Map(Object.entries(storage));
  const window = {
    confirm: (text) => {
      confirms.push(text);
      return confirm;
    },
    prompt: () => "",
    refreshProfile: () => void profileReads++,
    open() {},
    location: { search, pathname: "/", assign: (url) => assigned.push(url) },
    history: { replaceState: (_state, _title, url) => replaced.push(url) },
  };
  const context = {
    window,
    location: window.location,
    document: document_(),
    fetch,
    localStorage: {
      getItem: (k) => store.get(k) ?? null,
      setItem: (k, v) => store.set(k, String(v)),
      removeItem: (k) => store.delete(k),
    },
    // without `clock`, polls and toasts never come back: the page is read once it settles
    setTimeout: (fn, ms = 0) => {
      if (!clock) return 0;
      timers.set(++timerIds, { at: now + ms, fn });
      return timerIds;
    },
    clearTimeout: (id) => void timers.delete(id),
    setImmediate,
    URLSearchParams,
    console,
  };
  vm.runInNewContext(script, context);
  for (let i = 0; i < 10; i++) await tick();
  if (!locked) {
    window.lockTabs(false); // a set-up profile: onboarding.js opens Jobs and Runs
    for (let i = 0; i < 10; i++) await tick();
  }
  const body = querySelector("#grid tbody");
  const card = (id) => node("interview-list").querySelector(`article[data-id="${id}"]`);
  const row = (id) => body.querySelector(`tr[data-id="${id}"]`);
  const head = (key) => querySelector("#grid thead").querySelector(`th[data-key="${key}"]`);
  const columnMenu = node("column-menu");
  columnMenu.hidden = true; // as in index.html
  let columnMenuOpens = 0;
  const fillColumnMenu = columnMenu.replaceChildren.bind(columnMenu);
  columnMenu.replaceChildren = (...kids) => {
    columnMenuOpens++;
    fillColumnMenu(...kids);
  };
  const cellMenu = node("cell-menu");
  cellMenu.hidden = true;
  const cellReset = node("cell-reset");
  cellReset.hidden = true;
  cellReset.textContent = "Let scans update this again";
  let prevented = false;
  let cellPrevented = false;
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
    } else if (action === "apply-go") {
      node("apply-form").fire("submit"); // Build in the Apply dialog
      for (let i = 0; i < 10; i++) await tick();
    } else if (typeof action === "string" && action.startsWith("pull:")) {
      window.showPullProgress(JSON.parse(action.slice("pull:".length)));
    } else if (action === "lock" || action === "unlock") {
      window.lockTabs(action === "lock");
    } else if (action === "menu") {
      accountButton.fire("click");
    } else if (action === "outside-click") {
      for (const fn of [...(pageListeners.click || [])]) fn({ target: node("grid-wrap"), preventDefault() {} });
    } else if (action.menu) {
      const item = tabs.find((b) => b.dataset.tab === action.menu);
      item.fire("click");
      for (const fn of pageListeners.click || []) fn({ target: item, preventDefault() {} });
    } else if (action.menuKey) {
      accountMenu.fire("keydown", { key: action.menuKey, target: accountMenu });
    } else if (action.wait !== undefined) {
      const until = now + action.wait;
      for (;;) {
        const [id, timer] = [...timers].sort((a, b) => a[1].at - b[1].at)[0] || [];
        if (!timer || timer.at > until) break;
        timers.delete(id);
        now = timer.at;
        timer.fn();
        for (let i = 0; i < 10; i++) await tick();
      }
      now = until;
    } else if (action === "poll") {
      await window.jobPipeline.refreshRuns();
    } else if (action === "scan-poll") {
      await window.jobPipeline.refreshScan();
      for (let i = 0; i < 10; i++) await tick();
    } else if (action === "discover-poll") {
      await window.jobPipeline.refreshDiscover();
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.discover !== undefined) {
      node("discover-queries").value = action.discover.queries || "";
      node("discover-filter-prefs").checked = Boolean(action.discover.filter_prefs);
      node("discover-form").fire("submit");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.addJob !== undefined) {
      node("add-company").value = action.addJob.company || "";
      node("add-title").value = action.addJob.title || "";
      node("add-url").value = action.addJob.url || "";
      node("add-learned-via").value = action.addJob.learned_via || "";
      node("add-notes").value = action.addJob.notes || "";
      node("add-job-form").fire("submit");
      for (let i = 0; i < 10; i++) await tick();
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
    } else if (action === "approve") {
      node("review-approve").fire("click");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.packetRevise !== undefined) {
      node("packet-revise-notes").value = action.packetRevise;
      node("packet-revise-form").fire("submit");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.upload !== undefined) {
      const input = node("packet-upload");
      input.files = [action.upload];
      input.fire("change");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.ownDocument !== undefined) {
      const input = node("review-replace-file");
      input.files = [action.ownDocument];
      input.fire("change");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.release !== undefined) {
      holding.find((x) => x.path === action.release && x.n === action.n).resolve();
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.source !== undefined) {
      node("packet-source").value = action.source;
      node("packet-source").fire("change");
    } else if (action === "generate-packet") {
      node("packet-generate").fire("click");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.question !== undefined) {
      node("packet-question-new").value = action.question;
      node("packet-question-add").fire("click");
    } else if (action.editQuestion !== undefined) {
      const box = [...node("packet-questions").walk()].filter((n) => n.tag === "input")[action.editQuestion];
      box.value = action.text;
      box.fire("input");
    } else if (action.removeQuestion !== undefined) {
      const buttons = [...node("packet-questions").walk()].filter((n) => n.tag === "button");
      buttons[action.removeQuestion].fire("click");
    } else if (action === "answer-questions") {
      node("packet-answer").fire("click");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action === "undo") {
      node("review-undo").fire("click");
    } else if (action === "check-form") {
      node("review-add-check").fire("click");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action === "read-form-in-browser") {
      node("review-add-browser").fire("click");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.type !== undefined) {
      node(action.type).value = action.text;
      node(action.type).fire("input");
    } else if (action.pickAdd !== undefined) {
      const select = node("review-add-piece");
      select.value = action.pickAdd;
      select.fire("change");
    } else if (action === "remove") {
      node("review-remove").fire("click");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.add !== undefined) {
      const select = node("review-add-piece");
      select.value = action.add;
      select.fire("change");
      if (action.details !== undefined || !action.keep) node("review-add-details").value = action.details ?? "";
      node("review-add-form").fire("submit");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.aiKey) {
      // paste a key into a provider's card on the Profile and save it
      const card = [...node("ai-providers").walk()].find((n) => n.tag === "li" && n.dataset.provider === action.aiKey);
      [...card.walk()].find((n) => n.tag === "input").value = action.text;
      [...card.walk()].find((n) => n.tag === "form").fire("submit");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.typeKey) {
      // type in a provider card's first field (its key, or Claude's code) and stay there
      const card = [...node("ai-providers").walk()].find((n) => n.tag === "li" && n.dataset.provider === action.typeKey);
      const input = [...card.walk()].find((n) => n.tag === "input");
      input.value = action.text;
      input.focus();
    } else if (action.typeCap) {
      const card = [...node("ai-providers").walk()].find((n) => n.tag === "li" && n.dataset.provider === action.typeCap);
      [...card.walk()].find((n) => n.tag === "input" && n.className === "ai-cap-input").value = action.text;
    } else if (action.aiCap) {
      // the cap form on a provider's card: type an amount or (amount: null) tick No cap, and save
      const card = [...node("ai-providers").walk()].find((n) => n.tag === "li" && n.dataset.provider === action.aiCap);
      const form = [...card.walk()].find((n) => n.tag === "form" && n.className.includes("ai-cap-form"));
      const [amount, none] = [...form.walk()].filter((n) => n.tag === "input");
      if (action.amount === null) none.checked = true;
      else amount.value = action.amount;
      form.fire("submit");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.aiButton) {
      // a button on a provider's card: its sign-in, or Disconnect
      const card = [...node("ai-providers").walk()].find((n) => n.tag === "li" && n.dataset.provider === action.aiButton);
      [...card.walk()].find((n) => n.tag === "button" && n.textContent === action.text).fire("click");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action === "load") {
      await window.jobPipeline.loadJobs();
    } else if (action.dragRow) {
      const grid = querySelector("#grid-wrap");
      const handle = row(action.dragRow).querySelector("td.rownum");
      const target = row(action.onto).querySelector("td[data-col]");
      const transfer = { setData() {}, setDragImage() {}, effectAllowed: "", dropEffect: "" };
      const at = { clientY: action.half === "bottom" ? 115 : 105, shiftKey: !!action.shift };
      grid.fire("dragstart", { target: handle, dataTransfer: transfer });
      grid.fire("dragover", { target, dataTransfer: transfer, ...at });
      grid.fire("drop", { target, dataTransfer: transfer, ...at });
      grid.fire("dragend", { target: handle, dataTransfer: transfer });
    } else if (action.choose || action.multi) {
      const key = action.choose || action.multi;
      const td = row(action.id).querySelector(`td.c-${key}`);
      querySelector("#grid-wrap").fire("dblclick", { target: td });
      const freshTd = row(action.id).querySelector(`td.c-${key}`);
      const select = freshTd.querySelector("select");
      const list = freshTd.querySelector("div.multi-edit");
      if (action.choose && select) {
        if (action.press === "Escape") {
          select.fire("keydown", { key: "Escape" });
        } else {
          select.value = action.value;
          select.fire("change");
        }
      } else if (action.multi && list) {
        const boxes = [...list.walk()].filter((n) => n.tag === "input");
        const box = (kind, name) => boxes.find((n) => n.attrs[`data-${kind}`] === name);
        picked.push(
          boxes
            .filter((n) => n.attrs["data-material"] !== undefined && n.checked)
            .map((n) => n.attrs["data-material"] + (box("optional", n.attrs["data-material"]).checked ? " (optional)" : "")),
        );
        for (const [name, how] of Object.entries(action.pick || {})) {
          const material = box("material", name);
          material.checked = how !== "none";
          material.fire("change");
          const optional = box("optional", name);
          optional.checked = how === "optional";
          optional.fire("change");
        }
        if (action.press === "none") {
          // leave the checklist open for subsequent actions
        } else if (action.press === "Escape") {
          list.fire("keydown", { key: "Escape" });
        } else if (action.press === "Enter") {
          list.fire("keydown", { key: "Enter", target: boxes[0] });
        } else if (action.press === "Enter-optional") {
          list.fire("keydown", { key: "Enter", target: boxes[1] });
        } else if (action.press === "Enter-cancel") {
          const cancel = list.querySelector("button.cancel");
          cancel.fire("keydown", { key: "Enter", target: cancel });
          cancel.fire("click");
        } else if (action.press === "blur-outside") {
          list.fire("focusout", { relatedTarget: null });
        } else if (action.press === "blur-to-search") {
          node("search").focus();
          list.fire("focusout", { relatedTarget: node("search") });
        } else if (action.press === "blur-inside") {
          list.fire("focusout", { relatedTarget: boxes[1] });
        } else if (action.press === "click-inside") {
          list.fire("mousedown");
          list.fire("focusout", { relatedTarget: null });
          for (const fn of [...(pageListeners.mouseup || [])]) fn({ target: list });
          for (const fn of [...(pageListeners.click || [])]) fn({ target: list, preventDefault() {} });
        } else if (action.press === "safari-cancel") {
          const cancel = list.querySelector("button.cancel");
          list.fire("mousedown", { target: cancel });
          list.fire("focusout", { relatedTarget: null });
          for (const fn of [...(pageListeners.mouseup || [])]) fn({ target: cancel });
          cancel.fire("click");
          for (const fn of [...(pageListeners.click || [])]) fn({ target: cancel, preventDefault() {} });
        } else {
          list.querySelector(`button.${action.press || "save"}`).fire("click");
        }
      } else {
        noEditor.push(`#${action.id} ${key}`);
      }
    } else if (action.edit) {
      const grid = querySelector("#grid-wrap");
      const td = row(action.id).querySelector(`td.c-${action.edit}`);
      if (action.how === "enter") {
        grid.fire("click", { target: td });
        grid.fire("keydown", { target: grid, key: "Enter" });
      } else {
        grid.fire("dblclick", { target: td });
      }
      const input = row(action.id).querySelector(`td.c-${action.edit}`).querySelector("input");
      if (!input) {
        noEditor.push(`#${action.id} ${action.edit}`);
      } else {
        input.value = action.value ?? input.value;
        input.fire("keydown", { key: action.press || "Enter" });
      }
    } else if (action.key) {
      const grid = querySelector("#grid-wrap");
      grid.fire("click", { target: row(action.id).querySelector("td[data-col]") });
      grid.fire("keydown", { target: grid, key: action.key, altKey: !!action.alt });
    } else if (action.sort) {
      const button = [...querySelector("#grid thead").walk()].find(
        (n) => n.tag === "button" && n.attrs.title.startsWith(`Sort by ${action.sort} `),
      );
      button.fire("click");
    } else if (action.uncheck) {
      node(action.uncheck).checked = false;
      node(action.uncheck).fire("change");
    } else if (action.check) {
      node(action.check).checked = true;
      node(action.check).fire("change");
    } else if (action.press) {
      node(action.press).fire("click");
    } else if (action.rightClick) {
      const th = head(action.rightClick);
      th.fire("contextmenu", { clientX: 40, clientY: 60, preventDefault: () => (prevented = true) });
    } else if (action.rightClickCell) {
      const td = row(action.rightClickCell.id).querySelector(`td.c-${action.rightClickCell.key}`);
      querySelector("#grid-wrap").fire("contextmenu", {
        target: td,
        clientX: 40,
        clientY: 60,
        preventDefault: () => (cellPrevented = true),
      });
    } else if (action.cellItem) {
      const item = [...cellMenu.walk()].find(
        (n) => n.attrs.role === "menuitem" && n.textContent === action.cellItem,
      );
      if (!item) throw new Error(`no cell menu item ${action.cellItem}`);
      item.fire("click");
      for (const fn of [...(pageListeners.click || [])]) fn({ target: item, preventDefault() {} });
    } else if (action.cellKey) {
      cellMenu.fire("keydown", { key: action.cellKey, target: cellMenu });
    } else if (action.columnItem) {
      const item = [...columnMenu.walk()].find(
        (n) => n.attrs.role === "menuitem" && n.textContent === action.columnItem,
      );
      if (!item) throw new Error(`no column menu item ${action.columnItem}`);
      item.fire("click");
      for (const fn of [...(pageListeners.click || [])]) fn({ target: item, preventDefault() {} });
    } else if (action.headerKey) {
      const th = head(action.headerKey);
      const sort = th.querySelector("button.sort");
      sort.focus();
      th.fire("keydown", {
        target: sort,
        currentTarget: th,
        key: action.hit,
        shiftKey: !!action.shift,
        preventDefault: () => (prevented = true),
      });
    } else if (action === "focused-contextmenu") {
      // bubbles from the focused element up, as a browser's keyboard contextmenu does
      const event = { target: focused, clientX: 0, clientY: 0, preventDefault: () => (prevented = true) };
      for (let n = focused; n; n = n.parent) n.fire("contextmenu", { ...event, currentTarget: n });
    } else if (action.columnKey) {
      columnMenu.fire("keydown", { key: action.columnKey, target: columnMenu });
    } else if (action.drag) {
      const from = head(action.drag);
      const to = head(action.drop);
      const dataTransfer = transfer();
      from.fire("dragstart", { dataTransfer });
      const at = { clientX: action.half === "right" ? 75 : 25 };
      to.fire("dragover", { dataTransfer, ...at });
      to.fire("drop", { dataTransfer, ...at });
      from.fire("dragend", { dataTransfer });
    } else if (action.select) {
      querySelector("#grid-wrap").fire("click", { target: row(action.id).querySelector(`td.c-${action.select}`) });
    } else if (action.company) {
      const tr = node("company-list").querySelector(`tr[data-company="${action.company.toLowerCase()}"]`);
      if (action.do === "check" || action.do === "uncheck") {
        const box = tr.querySelector("input");
        box.checked = action.do === "check";
        box.fire("change");
      } else if (action.do === "notes") {
        const area = tr.querySelector("textarea");
        area.value = action.value;
        area.fire("change");
      } else {
        tr.querySelector(`button.${action.do}`).fire("click");
      }
    } else if (action.addCompany !== undefined) {
      node("company-add-name").value = action.addCompany;
      node("company-add-careers").value = action.careers || "";
      node("company-add-form").fire("submit");
    } else if (action.findMore !== undefined) {
      node("more-count").value = String(action.findMore);
      node("more-form").fire("submit");
    } else if (action.untickMore) {
      const box = [...node("more-list").walk()].find((n) => n.tag === "input" && n.attrs["data-name"] === action.untickMore);
      box.checked = false;
      box.fire("change");
    } else if (action === "restore-skipped") {
      node("scan-summary").querySelector("button.restore-skipped").fire("click");
    } else if (action === "companies-load") {
      await window.jobPipeline.loadCompanies();
    } else if (action.tick) {
      const box = row(action.tick).querySelector("input[type]");
      box.checked = true;
      box.fire("change");
    } else if (action.restoreRemoved) {
      node("removed-list").querySelector(`button[data-id="${action.restoreRemoved}"]`).fire("click");
    } else if (action.tickRemoved) {
      const box = node("removed-list").querySelector(`input[data-id="${action.tickRemoved}"]`);
      box.checked = true;
      box.fire("change");
    } else if (action.removeLink) {
      const where = ["links-dead", "links-unchecked"].map((id) => node(id));
      const button = where.map((n) => n.querySelector(`button[data-id="${action.removeLink}"]`)).find(Boolean);
      button.fire("click");
    } else if (action.addLeftOut !== undefined) {
      node("left-out-groups").querySelector(`button[aria-label="Add ${action.addLeftOut} anyway"]`).fire("click");
    } else if (action.boardLink !== undefined) {
      node("board-url").value = action.boardLink;
      node("board-form").fire("submit");
    } else if (action.openTab) {
      tabs.find((b) => b.dataset.tab === action.openTab).fire("click");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.track !== undefined) {
      node("interview-track-job").value = String(action.track);
      node("interview-track-stage").value = action.stage;
      node("interview-track-form").fire("submit");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.interviewStage !== undefined) {
      const select = card(action.interviewStage).querySelector("select.stage-picker");
      select.value = action.value;
      select.fire("change");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.interviewForm) {
      const form = card(action.id).querySelector(`form.${action.interviewForm}`);
      for (const box of form.walk()) {
        const key = box.attrs["data-field"];
        if (key !== undefined && key in (action.values || {})) box.value = action.values[key];
      }
      form.fire("submit");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.interviewClick) {
      card(action.id).querySelector(`button.${action.interviewClick}`).fire("click");
      for (let i = 0; i < 10; i++) await tick();
    } else if (action.click) {
      row(action.id).querySelector(`button.${action.click}`).fire("click");
    } else if (action.status !== undefined) {
      const select = row(action.id).querySelector("select");
      select.value = action.status;
      select.fire("change");
    }
    for (let i = 0; i < 5; i++) await tick();
  }
  const banner = querySelector("#banner");
  const heads = [...querySelector("#grid thead").walk()].filter((n) => n.tag === "th" && n.dataset.key);
  const label = (n) =>
    [...n.walk()].find((k) => k.tag === "button" && k.className === "sort")?.textContent ?? "";
  const menuItemsShown = [...columnMenu.walk()].filter((n) => n.attrs.role === "menuitem" && !n.hidden);
  const cellMenuItems = [...cellMenu.walk()].filter((n) => n.attrs.role === "menuitem" && !n.hidden);
  const correctedCells = [];
  const cells = {};
  let selectedColumn = null;
  for (const tr of body.children) {
    if (tr.dataset.id === undefined) continue;
    const texts = (cells[tr.dataset.id] = {});
    for (const td of tr.children) {
      const cls = td.className.split(" ");
      const key = cls.find((c) => c.startsWith("c-"));
      if (cls.includes("sel")) selectedColumn = Number(td.attrs["data-col"]);
      if (key) texts[key.slice(2)] = [...td.walk()].map((n) => n.textContent).join("");
      if (!cls.includes("corrected")) continue;
      const colCls = cls.find((c) => c.startsWith("c-")) || "";
      correctedCells.push({ id: Number(tr.dataset.id), key: colCls.slice(2), title: td.attrs.title || "" });
    }
  }
  process.stdout.write(
    JSON.stringify({
      banner: banner.hidden ? "" : querySelector("#banner-text").textContent,
      bannerIn: banner.parent ? banner.parent.attrs.id : "",
      toast: node("toast").hidden ? "" : node("toast-text").textContent,
      text: shown(),
      confirms,
      profileReads,
      calls,
      noEditor,
      picked,
      multiOpen: Boolean(body.querySelector("div.multi-edit")),
      focused: focused ? focused.attrs.id || "" : "",
      rows: body.children.filter((n) => n.dataset.id !== undefined).map((n) => Number(n.dataset.id)),
      tabs: Object.fromEntries(tabs.map((b) => [b.dataset.tab, !b.hidden])),
      views: sections.filter((x) => !x.hidden).map((x) => x.id),
      menu: {
        open: !accountMenu.hidden,
        expanded: accountButton.attrs["aria-expanded"] === "true",
        email: node("signed-in-email").textContent,
        focused: focused ? focused.attrs.id || "" : "",
      },
      download: !querySelector("#download-data").hidden,
      noData: !querySelector("#no-data").hidden,
      orderReset: !node("order-reset").hidden,
      heads: heads.map(label),
      columnMenu: {
        open: !columnMenu.hidden,
        items: menuItemsShown.map((n) => n.textContent),
        off: menuItemsShown.filter((n) => n.disabled).map((n) => n.textContent),
        prevented,
        focused: focused ? focused.attrs.role || "" : "",
        opens: columnMenuOpens,
      },
      focusedSort: focused && focused.className === "sort" ? focused.closest("th").dataset.key : "",
      cellMenu: {
        open: !cellMenu.hidden,
        items: cellMenuItems.map((n) => n.textContent),
        prevented: cellPrevented,
      },
      cellReset: { shown: !cellReset.hidden, text: cellReset.textContent },
      correctedCells,
      cells,
      cellRef: node("cell-ref").textContent,
      selectedColumn,
      review: {
        title: node("review-title").textContent,
        request: node("review-request").value,
        notes: node("packet-revise-notes").value,
        details: node("review-add-details").value,
        error: node("review-error").hidden ? "" : node("review-error").textContent,
      },
      withPdfs: {
        shown: !node("review-with-pdfs-label").hidden,
        checked: Boolean(node("review-with-pdfs").checked),
        disabled: Boolean(node("review-with-pdfs").disabled),
      },
      reviewApprove: {
        shown: !node("review-approve").hidden,
        disabled: Boolean(node("review-approve").disabled),
        status: node("review-approval").textContent,
      },
      reviewRevise: {
        disabled: Boolean(node("review-revise").disabled),
        request: Boolean(node("review-request").disabled),
        kept: node("review-kept").hidden ? "" : node("review-kept").textContent,
      },
      applyDialog: {
        options: !node("apply-options").hidden,
        letters: !node("apply-optional-letters-row").hidden,
        essays: !node("apply-essays-row").hidden,
        essaysOnly: !node("apply-essays-only-row").hidden,
      },
      packetRevise: {
        pieces: node("packet-revise-piece")
          .children.filter((n) => n.tag === "option" && !n.hidden)
          .map((n) => n.attrs.value),
        disabled: Boolean(node("packet-revise-submit").disabled),
        error: node("packet-revise-error").hidden ? "" : node("packet-revise-error").textContent,
      },
      reviewZip: {
        href: node("review-zip").attrs.href || "",
        disabled: node("review-zip").attrs["aria-disabled"] === "true",
      },
      packetPreview: node("review-packet-text").textContent,
      packetBuild: {
        questionsShown: !node("packet-own-questions").hidden,
        upload: node("packet-upload-status").textContent,
        generate: node("packet-generate").textContent,
        generateDisabled: Boolean(node("packet-generate").disabled),
        tailorDisabled: Boolean(node("packet-source").children.find((n) => n.attrs.value === "upload").disabled),
        questions: [...node("packet-questions").walk()].filter((n) => n.tag === "input").map((n) => n.value),
        answerDisabled: Boolean(node("packet-answer").disabled),
        error: node("packet-build-error").hidden ? "" : node("packet-build-error").textContent,
      },
      aiSetups: Object.fromEntries(
        ["ai-setup-page", "discover-ai-setup", "packet-ai-setup"].map((id) => [
          id,
          {
            shown: !node(id).hidden,
            text: [...node(id).walk()].filter((n) => n.tag === "p").map((n) => n.textContent).join(""),
            links: [...node(id).walk()].filter((n) => n.attrs.href).map((n) => n.attrs.href),
          },
        ]),
      ),
      interviewSetupLinks: [...node("interview-ai-setup-link").walk()].filter((n) => n.attrs.href).map((n) => n.attrs.href),
      reviewForm: !node("review-form").hidden,
      reviewUndo: { shown: !node("review-undo").hidden, disabled: Boolean(node("review-undo").disabled) },
      reviewReplace: {
        shown: !node("review-replace").hidden,
        disabled: Boolean(node("review-replace-file").disabled),
        label: node("review-replace-label").textContent,
        status: node("review-replace-status").textContent,
        error: node("review-replace-error").hidden ? "" : node("review-replace-error").textContent,
      },
      reviewRemove: {
        shown: !node("review-remove").hidden,
        disabled: Boolean(node("review-remove").disabled),
        text: node("review-remove").textContent,
      },
      reviewAdd: {
        shown: !node("review-add").hidden,
        form: !node("review-add-form").hidden,
        options: node("review-add-piece").children.filter((n) => n.tag === "option").map((n) => n.attrs.value),
        label: node("review-add-details-label").textContent,
        placeholder: node("review-add-details").getAttribute("placeholder"),
        disabled: Boolean(node("review-add-submit").disabled),
        suggested: node("review-add-piece")
          .children.filter((n) => n.tag === "option" && n.dataset.suggested !== undefined)
          .map((n) => n.attrs.value),
        picked: node("review-add-piece").value,
        details: node("review-add-details").value,
        found: node("review-add-found").hidden ? "" : node("review-add-found").textContent,
        check: { text: node("review-add-check").textContent, disabled: Boolean(node("review-add-check").disabled) },
        browser: {
          shown: !node("review-add-browser").hidden,
          text: node("review-add-browser").textContent,
          disabled: Boolean(node("review-add-browser").disabled),
        },
      },
      opened: [...byId.entries()].filter(([, n]) => "open" in n.attrs).map(([id]) => id),
      addJob: { company: node("add-company").value, title: node("add-title").value, url: node("add-url").value },
      top: topLayer.filter((n) => !n.hidden).map((n) => n.attrs.id),
      links: [...byId.values()].flatMap((r) => [...r.walk()]).filter((n) => n.attrs.href && !n.hidden).map((n) => n.attrs.href),
      sheets: [...node("review-preview").walk()]
        .filter((n) => n.className.split(" ").includes("doc-sheet"))
        .map((sheet) => [...sheet.walk()].filter((k) => k.textContent && k.tag !== "#text").map((k) => k.textContent).join("|")),
      pageImages: [...node("review-preview").walk()]
        .filter((n) => n.tag === "img")
        .map((n) => ({ src: n.attrs.src, alt: n.attrs.alt, width: n.style.width, height: n.style.height })),
      frames: [...byId.values()].flatMap((r) => [...r.walk()]).filter((n) => n.tag === "iframe" && !n.hidden).map((n) => n.attrs.src),
      frameLoads,
      companies: node("company-list")
        .children.filter((r) => r.tag === "tr" && r.dataset.company)
        .map((r) => r.dataset.company),
      storage: Object.fromEntries(store),
      assigned,
      replaced,
      aiKey: {
        shown: !node("ai-key").hidden,
        className: node("ai-key").className,
        title: node("ai-key-title").textContent,
        status: node("ai-key-status").textContent,
        error: node("ai-key-error").hidden ? "" : node("ai-key-error").textContent,
        cards: [...node("ai-providers").walk()]
          .filter((n) => n.tag === "li")
          .map((n) => ({
            id: n.dataset.provider,
            buttons: [...n.walk()].filter((k) => k.tag === "button").map((k) => k.textContent),
          })),
        // what each card's first field holds ("" when it is empty), and the card whose field has the focus
        typed: Object.fromEntries(
          node("ai-providers").children.map((card) => [
            card.dataset.provider,
            [...card.walk()].find((n) => n.tag === "input" && n.attrs["aria-label"])?.value ?? "",
          ]),
        ),
        focused: node("ai-providers").contains(focused) ? focused.closest("li").dataset.provider : null,
        // each capped provider's amount box and status line
        caps: Object.fromEntries(
          [...node("ai-providers").walk()]
            .filter((n) => n.tag === "form" && n.className.includes("ai-cap-form"))
            .map((form) => {
              const all = [...form.walk()];
              const [amount, none] = all.filter((n) => n.tag === "input");
              const status = all.find((n) => n.className.includes("ai-cap-status")).textContent;
              return [form.parent.dataset.provider, { amount: amount.value, none: none.checked, status }];
            }),
        ),
      },
      called: call ? context[call[0]](...call.slice(1)) : null,
      markup,
      interviews: {
        aiSetup: { shown: !node("interview-ai-setup").hidden, text: node("interview-ai-setup-text").textContent },
        empty: !node("interviews-empty").hidden,
        cards: Object.fromEntries(
          node("interview-list").children.map((c) => [
            c.attrs["data-id"],
            [...c.walk()].filter((n) => n.tag !== "#text" || n.textContent).map((n) => n.textContent).filter(Boolean),
          ]),
        ),
        buttons: Object.fromEntries(
          node("interview-list").children.map((c) => [
            c.attrs["data-id"],
            Object.fromEntries(
              [...c.walk()].filter((n) => n.tag === "button").map((n) => [n.className, Boolean(n.disabled)]),
            ),
          ]),
        ),
        trackOptions: node("interview-track-job").children.map((n) => n.textContent),
      },
      moveButtons: Object.fromEntries(
        body.children
          .filter((n) => n.dataset.id !== undefined)
          .map((tr) => {
            const up = tr.querySelector("button.move-up");
            const down = tr.querySelector("button.move-down");
            return [
              Number(tr.dataset.id),
              {
                upLabel: up ? up.getAttribute("aria-label") : null,
                downLabel: down ? down.getAttribute("aria-label") : null,
                upDisabled: Boolean(up && up.disabled),
                downDisabled: Boolean(down && down.disabled),
              },
            ];
          }),
      ),
    }),
  );
}

main().catch((e) => {
  process.stderr.write(String(e && e.stack ? e.stack : e));
  process.exit(1);
});
