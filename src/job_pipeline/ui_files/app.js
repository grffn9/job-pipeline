// job-pipeline ui: the Jobs, Companies and Interview Prep tabs, each Apply's progress and questions,
// and the review of a built packet. Job data comes from scraped postings (and the
// questions and documents from an agent that read them), so it is only ever set as
// text (textContent, attributes), never parsed as markup.
"use strict";

const TOKEN = document.querySelector('meta[name="job-pipeline-token"]').getAttribute("content");
// Pre-#196 keys: the column layout used to live in the browser's localStorage, so it didn't
// follow the account to another computer and was shared by every account signed in from the
// same browser. loadJobs() moves a layout found under these keys to the account once, and
// clears them once the account has one.
const HIDDEN_KEY = "job-pipeline.hidden-columns";
const ORDER_KEY = "job-pipeline.column-order"; // the column keys in the order you put them
const CUSTOM_STATUSES_KEY = "job-pipeline.custom-statuses";
const NUMERIC = new Set(["rank", "id", "effort", "benefits", "growth", "mission", "fit", "balance"]);
const WEB_LINK = /^https?:\/\/\S+$/i;
// A column the person edits in place has an edit spec from the server ({kind: text | date |
// int | list | choice | multi, options, placeholder}): what they track, and what a scan sourced
// wrong or didn't pull. Status has its own picker; the server checks every value it is sent.
const EDIT_HINT = "Double-click or press Enter to edit";
// The portal's bug report form, with this app already picked. The account menu links to it.
const REPORT_BUG_URL = "https://apps.griffinmunhall.com/report?app=job-pipeline";
const CORRECTED_HINT = "Corrected by you";
// Columns that summarize other correctable fields in the database.
const CELL_FIELDS = {
  where: ["locations", "countries", "workplace"],
  materials: ["materials", "essays"],
};
const MOVE_HINT =
  "Drag to move this row; hold Shift as you drop to swap it with that row. " +
  "Alt+↑ or Alt+↓ moves the selected row.";
const POLL_ACTIVE = 2000;
const POLL_IDLE = 10000;
const POLL_RETRIES = 5; // failed polls in a row a check or a sign-in asks again after

// Whether to ask again after a poll that failed, where failed counts those that failed in a row
// before it: the server may be restarting or out of reach. A refusal (signed out, a sign-in that
// ended) is final. Each retry waits twice as long as the one before (retryWait).
function pollAgain(e, failed) {
  return failed < POLL_RETRIES && (!e.status || e.status >= 500);
}

function retryWait(ms, failed) {
  return ms * 2 ** failed;
}

const state = {
  columns: [], // in the order shown: the server's, rearranged as you saved (orderColumns)
  serverColumns: [], // in the server's order, for the column menu's Reset columns
  jobs: [],
  statuses: [],
  ai: true, // whether this account may use AI: the server's, or its own key (Apply builds with it)
  ownKey: false, // whether this server can keep the account's own AI keys
  portal: null, // {page}, where the account's AI comes from its AI profile in the portal, not from here
  agent: true, // whether its AI can build packets (runs an agent): the Apply and review buttons
  builders: "Claude, Anthropic, OpenRouter or GitHub Copilot", // whose AI builds packets here
  aiBusy: false, // a key being saved or removed, or a sign-in starting
  aiView: null, // the last /api/ai-key view, which the provider cards are drawn from
  claudeLogin: null, // Claude Code's sign-in terminal while it is open: {state, lines, error}
  claudeTerm: null, // that terminal's text and input on its card
  claudeTimer: null,
  deviceLogin: null, // a GitHub device sign-in under way: {provider, user_code, verification_uri, interval}
  deviceTimer: null,
  applyOptions: { optional_letters: false, essays: false }, // the server's own, ticked to start
  applying: null, // the Apply dialog's run to start: {ids, rebuild}
  sort: null, // {key, dir: 1 | -1}; null = your order (each job's position), else rank order
  query: "",
  statusFilter: new Set(),
  showFiltered: false, // jobs your prefs rule out stay hidden unless you ask for them
  hidden: new Set(), // column keys, as loaded from the account (loadJobs)
  layoutOrder: [], // the account's saved column order (keys), as loaded from the account
  widths: {}, // column key (ACTIONS for Apply) -> the width in pixels the person gave it
  heights: {}, // job id -> the height in pixels the person gave its row
  companyWidths: null, // the Companies table's, by column key; null until the account's are loaded
  dragging: null, // the key of the column whose header is being dragged
  selected: new Set(),
  active: new Map(), // job id -> {state: "queued" | "running" | "waiting", run}: its run now
  runs: [], // the account's apply runs, as /api/runs last gave them
  questions: null, // the questions open now: {run, ask, id, boxes}
  answered: new Set(), // "run:ask" rounds sent, which read as running until the run moves on
  questionDrafts: {}, // each job's custom application questions typed in the review, by job id
  review: null, // the packet open for review: {id, data, piece}
  replacing: new Set(), // ids of the jobs whose document is being replaced with the person's own
  packetBusy: new Set(), // ids of the jobs whose packet's revision or approval request is out
  scan: null,
  discover: null, // the account's online discovery run, as /api/discover last gave it
  pull: null, // the setup survey's running company pull: {done, total, jobs}, from onboarding.js
  cell: null, // {id, key}: the selected cell
  visible: [], // jobs shown, in order
  shown: [], // columns shown, in order
  locked: true, // only Profile shows until the profile is set up (onboarding.js unlocks it)
  started: false, // start() has signed in and wired the page
  opened: false, // Jobs and its runs have been loaded and their polls started (openJobs)
  hasData: false, // the account has something for Download my data (the jobs view's has_data)
  hiddenJobs: 0, // jobs of companies unticked on the Companies tab, which Jobs doesn't show
  removedCount: 0, // jobs the person removed (of the companies shown), which Removed jobs lists
  removedList: null, // the Removed jobs dialog's jobs, as /api/jobs/removed gave them, while open
  removedTicked: new Set(), // the ids ticked in it, for Restore selected
  links: null, // the latest check of the saved jobs' links, as /api/jobs/links gave it
  companies: [], // the Companies tab's list, as the server gives it
  canRescan: true, // whether this server can rescan one company
  companyQuery: "",
  more: null, // the search for more companies, as /api/companies/more last gave it
  moreUnticked: new Set(), // the found companies (companyKey) you unticked, left out of Add
  companiesStale: false, // a redraw waits while you type a note
  // Interview Prep, as /api/interviews last gave it: {stages, jobs (tracked, with their
  // interviews and prep), others (to start tracking)}, the upcoming interview being edited
  // (its id) and the jobs whose prep is being made.
  interviews: { stages: [], jobs: [], others: [], editing: null, busy: new Set() },
};

const $ = (sel) => document.querySelector(sel);

// --- helpers ---

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : String(v));
  }
  for (const c of children.flat()) {
    if (c !== null && c !== undefined && c !== false) node.append(c);
  }
  return node;
}

// How long to wait before each new try at a read the server was down for: it is back within
// seconds of a restart.
const RETRY_WAITS = [1000, 2000, 3000, 4000, 5000];

async function api(path, body) {
  const opts =
    body === undefined
      ? {}
      : {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Job-Pipeline-Token": TOKEN },
          body: JSON.stringify(body),
        };
  let resp;
  let data;
  for (let tries = 0; ; tries++) {
    resp = await fetch(path, opts);
    data = {};
    try {
      data = await resp.json();
    } catch {
      // not JSON: the status line says what happened
    }
    // A 502 with no error of the server's own comes from the proxy in front of it, which can't
    // reach it: it is restarting. Only a read is asked again, as a change may have been made.
    const down = resp.status === 502 && !data.error && body === undefined;
    if (!down || tries >= RETRY_WAITS.length) break;
    await new Promise((resolve) => setTimeout(resolve, RETRY_WAITS[tries]));
  }
  if (resp.status === 401) {
    // signed out (the session ended, or the owner turned this sign-in off): sign in again
    location.assign("/signin");
    const error = new Error(data.error || "You're signed out.");
    error.status = resp.status;
    throw error;
  }
  if (!resp.ok) {
    const error = new Error(data.error || `${resp.status} ${resp.statusText}`);
    error.status = resp.status;
    error.code = data.code || ""; // e.g. "ai_setup_required": no AI connected yet
    throw error;
  }
  return data;
}

// --- answers that come late ---

// The server's answers don't always come back in the order they were asked for. Each list the
// page shows (the jobs, the companies, the interviews, the runs) and each status it follows (the
// scan, online discovery) keeps when, on the page's own count, its latest read was asked, the read it shows was asked, and a change to it was last
// answered: an answer asked for before either of the last two may hold an older list than the
// one shown.
let clock = 0;
const jobsSeen = { asked: 0, shown: 0, changed: 0 };
const companiesSeen = { asked: 0, shown: 0, changed: 0 };
const interviewsSeen = { asked: 0, shown: 0, changed: 0 };
const runsSeen = { asked: 0, shown: 0, changed: 0 };
const scanSeen = { asked: 0, shown: 0, changed: 0 };
const discoverSeen = { asked: 0, shown: 0, changed: 0 };

function isStale(seen, began) {
  return began < seen.shown || began < seen.changed;
}

// Read a list: what ask() answers, asked again while a change was answered meanwhile. null when a
// newer read was asked for, whose answer is the one to show.
async function readLatest(seen, ask) {
  for (;;) {
    const began = (seen.asked = ++clock);
    let data;
    try {
      data = await ask();
    } catch (e) {
      if (isStale(seen, began) && began !== seen.asked) return null;
      throw e;
    }
    if (!isStale(seen, began)) {
      seen.shown = began;
      return data;
    }
    if (began !== seen.asked) return null;
  }
}

// A change to a list, begun at began, was answered. True when the list in its answer can be
// shown; false when another answer came meanwhile, so the list has to be read again.
function changeAnswered(seen, began) {
  const current = !isStale(seen, began);
  seen.changed = ++clock;
  return current;
}

// The "connect an AI first" prompt every web AI action shows on ai_setup_required: the server's
// reason as text, and a link to where a provider is connected (aiSetupLink). slot is the id of the
// element it goes in; "" for message clears it.
function showAiSetup(slot, message) {
  const holder = $(`#${slot}`);
  holder.hidden = !message;
  holder.replaceChildren(
    ...(message
      ? [
          el("p", { class: "ai-setup-text", text: message }),
          aiSetupLink("button primary", "Set up your AI on the account page"),
        ]
      : []),
  );
}

// The link to where this account's AI is set up: its AI profile in the portal, where that supplies
// it (null when the server doesn't know its address), else the account page, with that text.
function aiSetupLink(className, accountText) {
  if (!state.portal) return el("a", { class: className, href: "/account", text: accountText });
  if (!state.portal.page) return null;
  const link = { class: className, href: state.portal.page, target: "_blank", rel: "noopener noreferrer" };
  return el("a", { ...link, text: "Open your AI profile in the portal" });
}

// Show the setup prompt in slot when e is the server's "no AI connected" answer; false otherwise.
function aiSetupFailure(slot, e) {
  if (!e || e.code !== AI_SETUP_REQUIRED) return false;
  showAiSetup(slot, e.message || "Connect your AI first.");
  return true;
}

// A layout found under the pre-#196 localStorage keys, or null if neither key is set (an
// account with nothing to migrate).
function localLayout() {
  if (localStorage.getItem(HIDDEN_KEY) === null && localStorage.getItem(ORDER_KEY) === null) {
    return null;
  }
  const list = (key) => {
    try {
      const parsed = JSON.parse(localStorage.getItem(key) || "null");
      return Array.isArray(parsed) ? parsed.filter((k) => typeof k === "string") : [];
    } catch {
      return [];
    }
  };
  return { order: list(ORDER_KEY), hidden: list(HIDDEN_KEY) };
}

// Save the account's column order and hidden columns, with the sort shown now; [] for either
// list resets it to the server's own order. sizes ({widths} and/or {heights}) saves those too;
// left out, the account keeps the ones it has. One save at a time, in the order asked, so the
// last change is the one kept. Resolves to the saved layout, or null when it failed (shown as
// a toast); callers other than loadJobs don't wait for it.
let layoutSaves = Promise.resolve();
function saveLayout(order, hidden, sizes = {}) {
  const layout = { order, hidden, ...(state.sort ? { sort: state.sort } : {}), ...sizes };
  const save = async () => {
    try {
      const data = await api("/api/columns", layout);
      return data.layout || layout;
    } catch (e) {
      showError(`Couldn't save your columns and sort: ${e.message}`);
      return null;
    }
  };
  layoutSaves = layoutSaves.then(save);
  return layoutSaves;
}

// Save the Companies table's column widths, in turn with the Jobs table's layout.
function saveCompanyWidths() {
  const widths = { ...state.companyWidths };
  layoutSaves = layoutSaves.then(async () => {
    try {
      await api("/api/companies/widths", { widths });
    } catch (e) {
      showError(`Couldn't save your column widths: ${e.message}`);
    }
  });
}

// The server's columns in the saved order: the saved columns take the places the server
// gives them, in that order, and a column added since keeps the server's place for it.
function orderColumns(columns, order) {
  const keys = new Set(columns.map((c) => c.key));
  const saved = order.filter((k) => keys.has(k));
  const placed = new Set(saved);
  const byKey = new Map(columns.map((c) => [c.key, c]));
  let next = 0;
  return columns.map((c) => (placed.has(c.key) ? byKey.get(saved[next++]) : c));
}

// The saved sort, or null when there is none or its column is gone.
function savedSort(sort, columns) {
  return sort && columns.some((c) => c.key === sort.key) ? { key: sort.key, dir: sort.dir } : null;
}

// Put a column "before" or "after" another, as Excel does: the rest, hidden ones too, keep
// their order. Saves the order and redraws the table, unless the column is already there.
function moveColumn(key, target, how) {
  const col = columnOf(key);
  const cols = state.columns.filter((c) => c.key !== key);
  const at = cols.findIndex((c) => c.key === target);
  if (!col || at < 0) return;
  cols.splice(how === "after" ? at + 1 : at, 0, col);
  if (cols.every((c, i) => c === state.columns[i])) return;
  state.columns = cols;
  state.layoutOrder = cols.map((c) => c.key);
  saveLayout(state.layoutOrder, [...state.hidden]);
  renderGrid();
}

function customStatuses() {
  try {
    const saved = JSON.parse(localStorage.getItem(CUSTOM_STATUSES_KEY) || "[]");
    return Array.isArray(saved)
      ? [...new Set(saved.filter((s) => typeof s === "string" && s.trim()).map((s) => s.trim()))]
      : [];
  } catch {
    return [];
  }
}

function saveCustomStatus(status) {
  const all = customStatuses();
  if (!all.includes(status)) localStorage.setItem(CUSTOM_STATUSES_KEY, JSON.stringify([...all, status]));
}

function statusOptions() {
  const saved = customStatuses();
  const inJobs = state.jobs.map((job) => job.status).filter((status) => !state.statuses.includes(status));
  return [...new Set([...state.statuses, ...saved, ...inJobs])];
}

// A modal dialog keeps the rest of the page inert, so an error raised while one is open is drawn
// inside it, where it can be read and dismissed; closing the dialog puts it back on the page.
const DIALOGS = [
  "#add-job-dialog", "#discover-dialog", "#questions-dialog", "#review-dialog", "#removed-dialog",
  "#links-dialog", "#left-out-dialog", "#more-dialog", "#board-dialog",
];

function showError(message) {
  $("#banner-text").textContent = message;
  $("#banner").hidden = false;
  const open = DIALOGS.map((id) => $(id)).find((dialog) => dialog.hasAttribute("open"));
  if (open) open.prepend($("#banner"));
}

function returnBanner() {
  $("#banner-slot").append($("#banner"));
}

// The toast is a popover, so it shows in the top layer over any open dialog. Showing it again
// puts it back on top of whatever opened since (raiseToast). action ({label, run}) gives it a
// button, a removal's Undo (undoToast), and keeps it up longer so there is time to press it.
let toastTimer;
let toastAction = null; // the toast's button (action), while it shows one
function toast(message, action) {
  const box = $("#toast");
  $("#toast-text").textContent = message;
  const button = $("#toast-action");
  toastAction = action || null;
  button.hidden = !action;
  if (action) button.textContent = action.label;
  box.hidden = false;
  raiseToast();
  clearTimeout(toastTimer);
  toastTimer = setTimeout(hideToast, action ? 10000 : 4000);
}

function hideToast() {
  const box = $("#toast");
  box.hidden = true;
  toastAction = null;
  if (typeof box.hidePopover === "function") box.hidePopover();
}

function pressToast() {
  const action = toastAction;
  clearTimeout(toastTimer);
  hideToast();
  if (action) action.run();
}

// A removal's toast, whose Undo puts ids back. When it replaces an Undo still showing, it says
// where the jobs that one would have put back are now.
function undoToast(message, ids, run) {
  const onTable = new Set(state.jobs.map((j) => j.id));
  const earlier = ((toastAction && toastAction.gone) || []).filter((id) => !onTable.has(id) && !ids.includes(id));
  const where = earlier.length ? `. To put back ${jobRefs(earlier)}, open Removed jobs` : "";
  toast(message + where, { label: "Undo", run, gone: [...earlier, ...ids] });
}

function raiseToast() {
  const box = $("#toast");
  if (box.hidden || typeof box.showPopover !== "function") return;
  try {
    box.hidePopover();
    box.showPopover();
  } catch {
    // an older browser without the top layer: the toast shows as it did
  }
}

function plural(n, one, many = one + "s") {
  return `${n} ${n === 1 ? one : many}`;
}

// --- cell values ---

function display(job, key, full = false) {
  const v = job[key];
  switch (key) {
    case "where": // full: every other place it lists, not just how many
      return (full && job.where_all) || v || "";
    case "materials": // the required essays too, counted from the form or typed in by hand
      return job.essays > 0 ? `${v}, ${plural(job.essays, "essay")}` : v || "";
    case "form_read":
      return v ? "Yes" : "No";
    case "benefits": // kinds of benefit the posting lists; blank when it lists none
    case "growth": // kinds of career-growth signal it lists; blank when it lists none
    case "mission": // fit with the person's causes, 1-5; blank when there is no signal
    case "fit": // chance of an interview, 1-5; blank when not rated
      return v ? String(v) : "";
    case "balance": // signals for minus against work-life balance; blank when there are none
      return v > 0 ? `+${v}` : v ? String(v) : "";
  }
  if (v === null || v === undefined) return "";
  if (typeof v === "object") return JSON.stringify(v);
  return String(v);
}

function sortValue(job, key) {
  if (key === "pay") return job.pay_sort ?? null; // annual USD minimum; other pay sorts last
  if (key === "where") return job.where_sort ?? null; // best place first, as the location rank key
  if (["benefits", "growth", "mission", "fit"].includes(key)) return job[key] || null; // no signal sorts last
  if (key === "culture") return job.culture_sort ?? null; // the score; the cell shows its label
  if (key === "stability") return job.stability_sort ?? null; // stable first; blank sorts last
  if (key === "size") return job.size_sort ?? null; // your company types order; unknown last
  if (NUMERIC.has(key)) return job[key] ?? null;
  const text = display(job, key);
  return text === "" ? null : text.toLowerCase();
}

function compare(a, b) {
  const { key, dir } = state.sort;
  const x = sortValue(a, key);
  const y = sortValue(b, key);
  if (x === null || y === null) return (x === null) - (y === null) || a.rank - b.rank;
  const c =
    typeof x === "number" && typeof y === "number"
      ? x - y
      : String(x).localeCompare(String(y), undefined, { numeric: true });
  return c * dir || a.rank - b.rank;
}

// --- your order: the rows as you moved them (each job's position, 1 first; 0 = not placed) ---

function placed() {
  return state.jobs.some((j) => j.position > 0);
}

// rows in your order: jobs not placed yet (found since you moved the rows) first, in rank
// order, then the placed ones by position. With none placed, that is rank order.
function inYourOrder(rows) {
  return [...rows].sort(
    (a, b) => (a.position > 0) - (b.position > 0) || a.position - b.position || a.rank - b.rank,
  );
}

// Every job's id in the order the table shows them now, the filters aside: sorted by the
// header's column if one is picked, else in your order.
function shownOrder() {
  return (state.sort ? [...state.jobs].sort(compare) : inYourOrder(state.jobs)).map((j) => j.id);
}

// Move job id to just "before" or "after" job target, or "swap" the two, in the order the table
// shows (so moving a row of a sorted table keeps that sort as your order, and rows the filters
// hide keep their places), and save it.
function moveRow(id, target, how) {
  if (id === target) return;
  const ids = shownOrder();
  const from = ids.indexOf(id);
  if (from < 0 || !ids.includes(target)) return;
  if (how === "swap") {
    const to = ids.indexOf(target);
    [ids[from], ids[to]] = [ids[to], ids[from]];
  } else {
    ids.splice(from, 1);
    ids.splice(ids.indexOf(target) + (how === "after" ? 1 : 0), 0, id);
  }
  saveOrder(ids, how === "swap" ? `Swapped #${id} and #${target}` : `Moved #${id}`);
}

// Show ids as your order ([]: rank order) at once, then save it. Saves go one at a time in the
// order made, so the last move is the one kept. One the server refuses puts the rows back in the
// order last saved, unless a later move is still to be saved: that one's order has this one in it.
let orderSaves = Promise.resolve();
let ordersOut = 0; // saves not answered yet: until they are, the rows stay as last moved
let lastOrder = new Map(); // job id -> position, as last moved
let savedOrder = new Map(); // job id -> position, as last saved
function saveOrder(ids, done) {
  if (!ordersOut) savedOrder = new Map(state.jobs.map((j) => [j.id, j.position || 0]));
  const position = new Map(ids.map((id, n) => [id, n + 1]));
  for (const j of state.jobs) j.position = position.get(j.id) || 0;
  lastOrder = position;
  ordersOut++;
  if (state.sort) {
    state.sort = null;
    saveLayout(state.layoutOrder, [...state.hidden]);
  }
  renderGrid();
  orderSaves = orderSaves.then(async () => {
    try {
      await api("/api/order", { ids });
      savedOrder = position;
      changeAnswered(jobsSeen, clock);
      toast(done);
    } catch (e) {
      if (ordersOut > 1) return;
      for (const j of state.jobs) j.position = savedOrder.get(j.id) || 0;
      showError(`Couldn't save the order: ${e.message}`);
      renderGrid();
    } finally {
      ordersOut--;
    }
  });
}

// Take the server's jobs, keeping the order the person moved them into while it is being saved.
function setJobs(jobs) {
  if (ordersOut) for (const j of jobs) j.position = lastOrder.get(j.id) || 0;
  state.jobs = jobs;
}

// A change to the jobs, begun at began, was answered: show the table it answers with, or read the
// jobs again when that table may be older than the one shown. False when the page has to make the
// change to its own rows (until that read answers, or for a server that sends no table).
function takeJobs(data, began) {
  const current = changeAnswered(jobsSeen, began);
  if (!Array.isArray(data.jobs)) return false;
  if (current) setJobs(data.jobs);
  else loadJobs();
  return current;
}

function resetOrder() {
  if (window.confirm("Forget the order you moved the rows into, and show them best first again?")) {
    saveOrder([], "Back to rank order");
  }
}

// The row being dragged by its number ({id, redraw}): null when no row is (a column's header
// drag is state.dragging).
let rowDrag = null;

function dropMark(tr, how) {
  for (const row of document.querySelectorAll("#grid tbody tr")) {
    row.classList.remove("drop-before", "drop-after", "drop-swap");
  }
  if (tr && how) tr.classList.add(`drop-${how}`);
}

// Where a drag over row tr would drop: Shift swaps, else above or below by the half it is over.
function dropHow(e, tr) {
  if (e.shiftKey) return "swap";
  const box = tr.getBoundingClientRect();
  return e.clientY < box.top + box.height / 2 ? "before" : "after";
}

function dragTarget(e) {
  const tr = rowDrag && e.target.closest("tr[data-id]");
  return tr && Number(tr.dataset.id) !== rowDrag.id ? tr : null;
}

function wireDrag(grid) {
  grid.addEventListener("dragstart", (e) => {
    const handle = e.target.closest("td.rownum");
    const tr = handle && handle.closest("tr[data-id]");
    if (!tr) return;
    rowDrag = { id: Number(tr.dataset.id), redraw: false };
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData("text/plain", `#${tr.dataset.id}`); // Firefox drags only with data
    e.dataTransfer.setDragImage(tr, 16, 12); // the whole row, not just its number
    tr.classList.add("dragging");
  });
  grid.addEventListener("dragover", (e) => {
    if (!rowDrag) return; // a column's header, or text or a file dragged in
    const tr = dragTarget(e);
    dropMark(tr, tr && dropHow(e, tr));
    if (!tr) return;
    e.preventDefault(); // this row takes the drop
    e.dataTransfer.dropEffect = "move";
  });
  grid.addEventListener("drop", (e) => {
    const tr = dragTarget(e);
    if (!tr) return;
    e.preventDefault();
    const { id } = rowDrag;
    const how = dropHow(e, tr);
    endDrag();
    moveRow(id, Number(tr.dataset.id), how);
  });
  grid.addEventListener("dragend", endDrag);
}

// The drag is over: unmark the rows, and draw the table if a reload came in during it.
function endDrag() {
  if (!rowDrag) return;
  const { redraw } = rowDrag;
  rowDrag = null;
  dropMark(null);
  for (const tr of document.querySelectorAll("#grid tbody tr")) tr.classList.remove("dragging");
  if (redraw) renderGrid();
}

// --- resizing the Jobs and Companies tables' columns and the Jobs table's rows, as in a spreadsheet ---
// Drag the right edge of a column's header or the bottom edge of a row's number (on a touch
// screen, of its tick box's cell). A size is kept with the account (saveLayout,
// saveCompanyWidths); a column or row without one has the stylesheet's.

const ACTIONS = "actions"; // the Apply column's key in state.widths: it isn't one of the server's
const COL_SIZE = { min: 40, max: 1200 };
const ROW_SIZE = { min: 26, max: 400 };
const KEY_STEP = 10; // pixels an arrow key resizes by
const ROW_LINE = 18; // .cell-text's line height in app.css

// The drag under way ({redraw}), which renderGrid waits for: a redraw would take its handle away.
let resizing = null;

function clampSize(px, { min, max }) {
  return Math.round(Math.min(max, Math.max(min, px)));
}

// Give one cell its column's width, or with none the stylesheet's.
function widthOf(cell, px) {
  const width = px ? `${px}px` : "";
  Object.assign(cell.style, { width, minWidth: width, maxWidth: width });
  cell.classList.toggle("set-width", Boolean(px));
}

function columnCells(key) {
  if (key === ACTIONS) return [...document.querySelectorAll("#grid .sticky-2")];
  const head = $("#grid thead").querySelector(`th[data-key="${key}"]`);
  return [...(head ? [head] : []), ...document.querySelectorAll(`#grid tbody td.c-${key}`)];
}

// The tables whose columns resize: the table's id, the cells of one of its columns (header
// first), the widths set, saving them, and drawing the saved ones again after a cancelled drag.
const JOBS_TABLE = {
  id: "grid",
  cells: columnCells,
  widths: () => state.widths,
  save: () => saveLayout(state.layoutOrder, [...state.hidden], { widths: state.widths }),
  redraw: () => renderGrid(),
};
const COMPANIES_TABLE = {
  id: "company-grid",
  cells: companyCells,
  widths: () => state.companyWidths,
  save: saveCompanyWidths,
  redraw: showCompanyWidths,
};

function showWidth(key, px, table = JOBS_TABLE) {
  for (const cell of table.cells(key)) widthOf(cell, px);
}

function setWidth(key, px, table = JOBS_TABLE) {
  const widths = table.widths();
  widths[key] = clampSize(px, COL_SIZE);
  showWidth(key, widths[key], table);
  table.save();
}

// As wide as the column's widest cell needs, header included.
function fitColumn(key, table = JOBS_TABLE) {
  const grid = $(`#${table.id}`);
  const cells = table.cells(key);
  if (!cells.length) return;
  grid.classList.add("fitting"); // the table at its contents' width, each cell on one line
  for (const cell of cells) Object.assign(cell.style, { width: "auto", minWidth: "0", maxWidth: "none" });
  const px = Math.ceil(cells[0].getBoundingClientRect().width);
  grid.classList.remove("fitting");
  setWidth(key, px, table);
}

function askWidth(key, label) {
  const now = Math.round(columnCells(key)[0].getBoundingClientRect().width);
  const typed = window.prompt(`Width of ${label} in pixels (${COL_SIZE.min} to ${COL_SIZE.max}):`, String(now));
  if (typed === null) return;
  const px = Number(typed.trim());
  if (!typed.trim() || !Number.isFinite(px)) showError("A column's width is a number of pixels, such as 200.");
  else setWidth(key, px);
}

// Draw a row at a height of its own: its text wraps onto the lines that fit, the last one cut
// with an ellipsis.
function showHeight(tr, px) {
  tr.classList.add("sized");
  tr.style.setProperty("--row-h", `${px}px`);
  tr.style.setProperty("--row-lines", String(Math.max(1, Math.floor((px - 4) / ROW_LINE))));
  for (const td of tr.querySelectorAll("td[data-col]")) {
    // a table cell can't be shorter than what it holds, so its text goes in a box that can
    if (td.querySelector(".cell-text, input, select, .multi-edit")) continue;
    td.replaceChildren(el("div", { class: "cell-text" }, [...td.childNodes]));
  }
}

// The rows a resize of this one covers: every ticked row shown when it is ticked, as a
// spreadsheet resizes the rows selected; else itself.
function rowsWith(id) {
  if (!state.selected.has(id)) return [id];
  return state.visible.map((j) => j.id).filter((i) => state.selected.has(i));
}

function rowElement(id) {
  return document.querySelector(`#grid tbody tr[data-id="${id}"]`);
}

// Save these rows' height; null puts back the standard one.
function setHeights(ids, px) {
  for (const id of ids) {
    if (px === null) delete state.heights[id];
    else state.heights[id] = clampSize(px, ROW_SIZE);
  }
  saveLayout(state.layoutOrder, [...state.hidden], { heights: state.heights });
  if (px === null) renderGrid();
  else for (const id of ids) showHeight(rowElement(id), state.heights[id]);
}

// Alt+Shift+arrow: the selected cell's row, taller or shorter.
function resizeSelectedRow(by) {
  const tr = state.cell && rowElement(state.cell.id);
  if (tr) setHeights(rowsWith(state.cell.id), tr.getBoundingClientRect().height + by);
}

// The edge that is dragged. at(e) reads the pointer along its axis, size() the size now, show(px)
// draws a size while dragging, save(px) keeps the last one, undo() draws the saved sizes again
// after a cancelled drag and fit() answers a double-click.
function resizeHandle(props, limits, { at, size, show, save, undo, fit }) {
  let drag = null; // {from, size, px}: px is null until the pointer moves
  const end = (keep) => {
    if (!drag) return;
    const { px } = drag;
    const { redraw } = resizing;
    drag = null;
    resizing = null;
    if (px !== null) {
      if (keep) save(px);
      else undo();
    }
    if (redraw) renderGrid();
  };
  const handle = el("div", {
    ...props,
    onmousedown: (e) => e.preventDefault(), // or the header's or row's own drag starts
    onpointerdown: (e) => {
      if (e.button !== 0) return;
      e.stopPropagation();
      handle.setPointerCapture(e.pointerId);
      drag = { from: at(e), size: size(), px: null };
      resizing = { redraw: false };
    },
    onpointermove: (e) => {
      if (!drag || (drag.px === null && at(e) === drag.from)) return;
      drag.px = clampSize(drag.size + at(e) - drag.from, limits);
      show(drag.px);
    },
    onpointerup: () => end(true),
    onpointercancel: () => end(false),
    onlostpointercapture: () => end(false),
    // Chrome takes a quick finger drag for a flick, touch-action or not, and swallows the next tap
    // as the one that stops the flick, so a move button tapped right after would do nothing.
    ontouchmove: (e) => {
      if (e.cancelable) e.preventDefault();
    },
    ondblclick: (e) => {
      e.stopPropagation();
      fit();
    },
  });
  return handle;
}

// A column's edge. The Jobs table's column menus set a width from the keyboard; its Apply column
// and the Companies table's have no menu, so their edges take the focus and the arrow keys.
function columnHandle(key, label, table = JOBS_TABLE) {
  const own = table !== JOBS_TABLE || key === ACTIONS;
  const width = () => table.cells(key)[0].getBoundingClientRect().width;
  const handle = resizeHandle(
    {
      class: "col-resize",
      title: `Drag to resize ${label}; double-click to fit its contents`,
      ...(own
        ? { role: "separator", tabindex: "0", "aria-orientation": "vertical", "aria-label": `Resize ${label}: left and right arrow keys, Enter to fit its contents` }
        : { "aria-hidden": "true" }),
    },
    COL_SIZE,
    {
      at: (e) => e.clientX,
      size: width,
      show: (px) => showWidth(key, px, table),
      save: (px) => setWidth(key, px, table),
      undo: table.redraw,
      fit: () => fitColumn(key, table),
    },
  );
  if (own) {
    handle.addEventListener("keydown", (e) => {
      const by = { ArrowLeft: -KEY_STEP, ArrowRight: KEY_STEP }[e.key];
      if (!by && e.key !== "Enter") return;
      e.preventDefault();
      e.stopPropagation(); // the table's arrow keys move its selected cell
      if (by) setWidth(key, width() + by, table);
      else fitColumn(key, table);
    });
  }
  return handle;
}

// A row's edge: "row-resize" under its number for a mouse, and "row-resize-touch" under its tick
// box for a touch screen, where the move buttons fill the number's cell (app.css shows one).
function rowHandle(job, kind) {
  return resizeHandle(
    {
      class: kind,
      "aria-hidden": "true",
      title: "Drag to resize this row, or every ticked row if it is ticked; double-click for the standard height",
    },
    ROW_SIZE,
    {
      at: (e) => e.clientY,
      size: () => rowElement(job.id).getBoundingClientRect().height,
      show: (px) => rowsWith(job.id).forEach((id) => showHeight(rowElement(id), px)),
      save: (px) => setHeights(rowsWith(job.id), px),
      undo: renderGrid,
      fit: () => setHeights(rowsWith(job.id), null),
    },
  );
}

function canSelect(job) {
  return state.agent && job.can_apply && !state.active.has(job.id);
}

// --- the Jobs tab ---

function visibleJobs() {
  const q = state.query.trim().toLowerCase();
  let rows = state.jobs.filter(
    (j) =>
      (state.statusFilter.size === 0 || state.statusFilter.has(j.status)) &&
      (state.showFiltered || !j.filtered) &&
      (!q || state.columns.some((c) => display(j, c.key, true).toLowerCase().includes(q))),
  );
  return state.sort ? [...rows].sort(compare) : inYourOrder(rows);
}

function renderGrid() {
  if (rowDrag) {
    rowDrag.redraw = true; // a reload mid-drag would take away the row being dragged: wait
    return;
  }
  if (resizing) {
    resizing.redraw = true; // likewise the edge being dragged
    return;
  }
  const focusBack = keepFocus(); // before state.shown changes: it says which column a cell is in
  state.shown = state.columns.filter((c) => !state.hidden.has(c.key));
  state.visible = visibleJobs();
  const cols = state.shown;
  const heads = el(
    "tr",
    { class: "heads" },
    el("th", { class: "corner sticky-0", text: "#", title: MOVE_HINT }),
    el("th", { class: "sticky-1 center" }, selectAllBox()),
    el("th", { class: "sticky-2" }, "Apply", columnHandle(ACTIONS, "Apply")),
    cols.map(headerCell),
  );
  widthOf(heads.children[2], state.widths[ACTIONS]);
  $("#grid thead").replaceChildren(heads);
  const body = state.visible.map((job, i) => rowFor(job, i, cols));
  if (!body.length) {
    const text = state.jobs.length
      ? "No jobs match these filters."
      : state.hiddenJobs
        ? `No jobs to show: ${plural(state.hiddenJobs, "job is", "jobs are")} hidden with the companies you unticked on the Companies tab.`
        : state.pull
        ? "No jobs yet: they'll show up here as your companies are checked."
        : "No jobs yet: scan your companies on the Companies tab to find some, or press Add job to enter one.";
    body.push(el("tr", {}, el("td", { class: "empty", colspan: cols.length + 3, text })));
  }
  const open = editing;
  const caret = open && open.input ? [open.input.selectionStart, open.input.selectionEnd] : [0, 0];
  redrawing = true; // removing the open editor blurs it: that isn't the person leaving it
  try {
    $("#grid tbody").replaceChildren(...body);
  } finally {
    redrawing = false;
  }
  if (open) keepEditor(open, caret);
  renderChips();
  renderFilteredToggle();
  renderStatus();
  showCell();
  focusBack();
}

// A redraw replaces the header, the rows and the status chips. Returns what puts the focus back
// after it: on the control drawn in place of the one that had it, else (its row is gone, or an
// editor closed) on the table, where the arrow keys work. It does nothing when the focus was
// elsewhere.
function keepFocus() {
  const control = document.activeElement;
  const grid = $("#grid");
  const chips = $("#status-chips");
  let find;
  if (control && chips.contains(control)) {
    const status = control.getAttribute("data-status"); // null: All
    find = () => [...chips.children].find((c) => c.getAttribute("data-status") === status) || chips.children[0];
  } else if (control && grid.contains(control)) {
    const cell = cellAt(control);
    const id = control.closest("tr[data-id]")?.getAttribute("data-id");
    const key = control.closest("th[data-key]")?.getAttribute("data-key");
    find = () => {
      if (grid.contains(control)) return control; // in the open editor, put back as it was
      // A cell holds one control, whose class may change (a status picker's names its status).
      if (cell) return cellElement(cell)?.querySelector(control.tagName);
      const within = id ? `tbody tr[data-id="${id}"]` : key ? `th[data-key="${key}"]` : "thead";
      return [...(grid.querySelector(within)?.querySelectorAll(control.tagName) || [])].find(
        (c) => c.className === control.className,
      );
    };
  } else {
    return () => {};
  }
  return () => {
    const next = find();
    if (next) next.focus({ preventScroll: true });
    if (!next || document.activeElement !== next) $("#grid-wrap").focus({ preventScroll: true });
  };
}

// Jobs your prefs rule out (prefs changed since they were found, or added by hand) are kept,
// so changing the prefs back brings them back, but they stay hidden unless you ask for them.
function renderFilteredToggle() {
  const n = state.jobs.filter((j) => j.filtered).length;
  $("#show-filtered-toggle").hidden = n === 0;
  $("#show-filtered-text").textContent = `Show ${plural(n, "job")} your preferences rule out`;
}

// A redraw (a finished scan, run or pull reloads the table at any time) puts the open cell
// editor back in its cell as it was: what has been typed and the caret (keepFocus does the focus
// of a dropdown or checklist).
function keepEditor(open, [start, end]) {
  const td = cellElement(open);
  if (!td) {
    open.close(); // its job or column is gone: there is nothing left to save it to
    return;
  }
  td.replaceChildren(open.node);
  if (open.multi) td.classList.add("multi-open");
  if (open.input) {
    open.input.focus();
    open.input.setSelectionRange(start, end);
  }
}

// Every row can be ticked: Apply to selected builds the ticked jobs that can be built, and
// Remove selected removes them all.
function selectAllBox() {
  const selectable = state.visible;
  const box = el("input", {
    type: "checkbox",
    id: "select-all",
    "aria-label": "Select every job shown",
    title: "Select every job shown",
    disabled: selectable.length === 0,
    checked: selectable.length > 0 && selectable.every((j) => state.selected.has(j.id)),
    onchange: (e) => {
      for (const j of selectable) {
        if (e.target.checked) state.selected.add(j.id);
        else state.selected.delete(j.id);
      }
      for (const b of document.querySelectorAll("#grid tbody input[type=checkbox]")) {
        b.checked = state.selected.has(Number(b.dataset.id));
      }
      renderStatus();
    },
  });
  return box;
}

// A column's header: press it to sort, drag it onto the left or right half of another header to
// put it on that side of it, or right-click it for its column menu (hide or move it, show hidden columns).
function headerCell(col) {
  const on = state.sort && state.sort.key === col.key;
  const arrow = on ? (state.sort.dir === 1 ? " ▲" : " ▼") : "";
  const back = placed() ? "your order" : "rank order";
  // Which side of this column the dragged one would go: the half of the header it is over.
  const side = (e) => {
    const box = th.getBoundingClientRect();
    return e.clientX < box.left + box.width / 2 ? "before" : "after";
  };
  const mark = (how) => {
    th.classList.remove("drop-before", "drop-after");
    if (how) th.classList.add(`drop-${how}`);
  };
  const th = el(
    "th",
    {
      "aria-sort": on ? (state.sort.dir === 1 ? "ascending" : "descending") : "none",
      "data-key": col.key,
      draggable: "true",
      oncontextmenu: (e) => openColumnMenu(col.key, e),
      // Chromium on macOS sends no contextmenu for these keys, so open the menu here; on
      // the platforms that would, preventing the keydown stops that second open.
      onkeydown: (e) => {
        if (isMenuKey(e)) openColumnMenu(col.key, e);
      },
      ondragstart: (e) => {
        state.dragging = col.key;
        th.classList.add("dragging");
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", col.label); // Firefox starts a drag only with data
      },
      ondragend: () => {
        state.dragging = null;
        th.classList.remove("dragging");
      },
      ondragover: (e) => {
        if (state.dragging === null) return; // not a column: text or a file dragged in
        e.preventDefault();
        e.dataTransfer.dropEffect = "move";
        mark(state.dragging === col.key ? null : side(e));
      },
      ondragleave: () => mark(null),
      ondrop: (e) => {
        e.preventDefault();
        mark(null);
        const from = state.dragging;
        state.dragging = null;
        if (from !== null) moveColumn(from, col.key, side(e));
      },
    },
    el("span", { class: "col-grip", "aria-hidden": "true", title: "Drag between two columns to move this one there", text: "⠿" }),
    el("button", {
      type: "button",
      class: "sort",
      title: `Sort by ${col.label} (again: reverse, then ${back}). Right-click to hide or move it`,
      text: col.label + arrow,
      onclick: () => cycleSort(col.key),
    }),
    col.help ? helpButton(col) : null,
    columnHandle(col.key, col.label),
  );
  widthOf(th, state.widths[col.key]);
  return th;
}

// A column's "?": its explanation in a popup under it (and as its tooltip).
function helpButton(col) {
  return el("button", {
    type: "button",
    class: "col-help",
    "aria-label": `What ${col.label} means`,
    "aria-expanded": "false",
    title: col.help,
    text: "?",
    onclick: (e) => {
      e.stopPropagation();
      toggleHelp(e.currentTarget, col);
    },
  });
}

function toggleHelp(button, col) {
  const pop = $("#col-help");
  const open = !pop.hidden && pop.dataset.key === col.key;
  closeHelp();
  if (open) return;
  $("#col-help-title").textContent = col.label;
  $("#col-help-text").textContent = col.help;
  pop.dataset.key = col.key;
  pop.hidden = false;
  const box = button.getBoundingClientRect();
  const left = Math.max(8, Math.min(box.left, window.innerWidth - pop.offsetWidth - 8));
  pop.style.left = `${left + window.scrollX}px`;
  pop.style.top = `${box.bottom + window.scrollY + 4}px`;
  button.setAttribute("aria-expanded", "true");
}

function closeHelp() {
  const pop = $("#col-help");
  if (pop.hidden) return;
  pop.hidden = true;
  for (const b of document.querySelectorAll(".col-help[aria-expanded=true]")) {
    b.setAttribute("aria-expanded", "false");
  }
}

function cycleSort(key) {
  if (!state.sort || state.sort.key !== key) state.sort = { key, dir: 1 };
  else if (state.sort.dir === 1) state.sort = { key, dir: -1 };
  else state.sort = null;
  saveLayout(state.layoutOrder, [...state.hidden]);
  renderGrid();
}

// Up/down buttons for a touch screen (app.css shows them only on a coarse pointer): HTML5 drag
// needs a mouse and Alt+↑/↓ needs a keyboard, so a phone or tablet has neither; reuse moveRow's
// swap, same as Alt+↑/↓ does.
function rowMoveButtons(job, i) {
  const prev = state.visible[i - 1];
  const next = state.visible[i + 1];
  return el(
    "div",
    { class: "row-move" },
    el("button", {
      type: "button",
      class: "move-up",
      text: "▲",
      "aria-label": `Move #${job.id} up`,
      title: `Move #${job.id} up`,
      disabled: !prev,
      onclick: prev ? () => moveRow(job.id, prev.id, "swap") : undefined,
    }),
    el("button", {
      type: "button",
      class: "move-down",
      text: "▼",
      "aria-label": `Move #${job.id} down`,
      title: `Move #${job.id} down`,
      disabled: !next,
      onclick: next ? () => moveRow(job.id, next.id, "swap") : undefined,
    }),
  );
}

function rowFor(job, i, cols) {
  const tr = el("tr", { class: job.filtered ? "dim" : undefined, "data-id": job.id });
  if (job.filtered) tr.title = `Ruled out by your preferences: ${job.filtered}`;
  const box = el("input", {
    type: "checkbox",
    "data-id": job.id,
    "aria-label": `Select #${job.id}`,
    checked: state.selected.has(job.id),
    onchange: (e) => {
      if (e.target.checked) state.selected.add(job.id);
      else state.selected.delete(job.id);
      renderStatus();
    },
  });
  tr.append(
    el(
      "td",
      { class: "rownum sticky-0", draggable: "true", title: MOVE_HINT },
      el("span", { class: "rownum-n", text: String(i + 1) }),
      rowMoveButtons(job, i),
      rowHandle(job, "row-resize"),
    ),
    el("td", { class: "sticky-1 center" }, box, rowHandle(job, "row-resize-touch")),
    el("td", { class: "sticky-2 actions" }, el("div", { class: "row-actions" }, actionsFor(job))),
  );
  widthOf(tr.children[2], state.widths[ACTIONS]);
  cols.forEach((col, ci) => tr.append(cellFor(job, col, ci)));
  if (state.heights[job.id]) showHeight(tr, state.heights[job.id]);
  return tr;
}

// What each question round is about, in the questions dialog's heading.
const KIND_WORDS = { resume: "your resume", letter: "your cover letter", questions: "your essay answers" };

// What a job's run is doing, in a few words: its step, or that it waits its turn.
function runWords(a) {
  if (a.state === "waiting") return "The AI has questions for you";
  if (a.state === "running") return `${a.run.step || "Starting"}…`;
  return "Queued";
}

function actionsFor(job) {
  const a = state.active.get(job.id);
  const out = [];
  if (a && a.state === "waiting") {
    out.push(
      el("button", {
        type: "button",
        class: "answer",
        title: `The AI has questions about ${KIND_WORDS[a.run.kind] || "your packet"}: answer them so it can go on`,
        text: "Answer questions",
        onclick: () => openQuestions(job),
      }),
    );
  } else if (a) {
    const words = runWords(a);
    out.push(el("span", { class: `badge ${a.state}`, title: words, text: words }));
  } else if (job.status === "ready") {
    out.push(
      el("button", {
        type: "button",
        class: "rebuild",
        disabled: !state.agent,
        title: state.agent ? "Build this job's packet again: the one it has now moves to an old- folder" : applyBlocked(job),
        text: "Rebuild",
        onclick: () => applyTo([job], true),
      }),
    );
  } else {
    const why = job.can_apply && state.agent ? "" : applyBlocked(job);
    out.push(
      el("button", {
        type: "button",
        class: "apply",
        disabled: !job.can_apply || !state.agent,
        title: why || "Build this job's application packet",
        text: "Apply",
        onclick: () => applyTo([job]),
      }),
    );
  }
  if (job.can_open) {
    out.push(
      el("button", {
        type: "button",
        class: "review",
        title: "Read its resume, cover letter and answers, have the AI change them, and download them",
        text: "Review",
        onclick: () => openReview(job),
      }),
    );
  }
  if (job.status === "ready") {
    out.push(
      el("button", {
        type: "button",
        class: "mark-applied",
        title: "You submitted it: mark it applied, with today as its submitted date",
        text: "Mark applied",
        onclick: () => saveEdit(job, { status: "applied" }, `#${job.id} marked applied`),
      }),
    );
  }
  out.push(
    el("button", {
      type: "button",
      class: "toggle-job",
      title: "Toggle this job off (you can restore it later)",
      "aria-label": `Toggle #${job.id}`,
      text: "Hide",
      onclick: () => toggleJob(job, false),
    }),
  );
  out.push(
    el("button", {
      type: "button",
      class: "remove-job",
      title: "Remove this job: it leaves your jobs, and a scan won't add it again",
      "aria-label": `Remove #${job.id}`,
      text: "×",
      onclick: () => removeJob(job),
    }),
  );
  return out;
}

// A job you started on (its status moved on, or it has a packet, a stage, an interview or notes:
// db.started) can go too, but its confirm says what goes with it: it was the record of that
// application.
function isStarted(job) {
  return Boolean(job.started) || job.status !== "new" || Boolean(job.can_open);
}

// The jobs a confirm names, one per line, up to 12.
function jobLines(jobs) {
  const names = jobs.slice(0, 12).map((j) => `  #${j.id} ${j.company} — ${j.title}`);
  if (jobs.length > 12) names.push(`  …and ${jobs.length - 12} more`);
  return names.join("\n");
}

async function removeJob(job) {
  const record = isStarted(job)
    ? `

${job.status === "new" ? "You've started on it" : `You've marked it ${job.status}`}: it leaves the table with what you recorded on it ` +
      "(its packet's files stay)."
    : "";
  const ok = window.confirm(
    `Remove #${job.id} ${job.company} — ${job.title}?

It leaves your jobs, and a scan won't add it again.${record}`,
  );
  if (ok) await removeJobs([job]);
}

// Remove selected: the ticked jobs, after one confirm that names them.
async function removeSelected() {
  const jobs = state.jobs.filter((j) => state.selected.has(j.id));
  if (jobs.length <= 1) {
    if (jobs.length) await removeJob(jobs[0]);
    return;
  }
  const started = jobs.filter(isStarted).length;
  const record = started
    ? `

${started} of them you've started on: they leave the table with what you recorded on ` +
      "them (their packets' files stay)."
    : "";
  const ok = window.confirm(
    `Remove ${jobs.length} jobs?\n\n${jobLines(jobs)}\n\n` +
      `They leave your jobs, and a scan won't add them again.${record}`,
  );
  if (ok) await removeJobs(jobs);
}

function jobRefs(ids) {
  return ids.map((id) => `#${id}`).join(", ");
}

// Remove jobs in one request; the toast's Undo puts them back.
async function removeJobs(jobs) {
  const ids = jobs.map((j) => j.id);
  const which = jobRefs(ids);
  try {
    const began = ++clock;
    const data = await api("/api/jobs/remove", ids.length === 1 ? { id: ids[0] } : { ids });
    if (!takeJobs(data, began)) state.jobs = state.jobs.filter((j) => !ids.includes(j.id));
    state.removedCount = typeof data.removed === "number" ? data.removed : state.removedCount + ids.length;
    ids.forEach((id) => state.selected.delete(id));
    undoToast(`Removed ${which}: a scan won't add ${ids.length === 1 ? "it" : "them"} again`, ids, () => restoreJobs(ids));
  } catch (e) {
    showError(`Couldn't remove ${which}: ${e.message}`);
  }
  renderGrid();
}

// Put removed jobs back as they were: the toast's Undo, or Restore in the Removed jobs list.
async function restoreJobs(ids) {
  const which = jobRefs(ids);
  try {
    const began = ++clock;
    const data = await api("/api/jobs/restore", { ids });
    takeJobs(data, began);
    state.removedCount =
      typeof data.removed === "number" ? data.removed : Math.max(0, state.removedCount - ids.length);
    if (state.removedList) {
      state.removedList = state.removedList.filter((j) => !ids.includes(j.id));
      renderRemoved();
    }
    if (state.links && linksOpen()) await refreshLinks(); // a job the check listed is back
    // the Companies tab offers to restore the ones a scan skipped: these are back
    if (state.companies.some((c) => skippedRemoved(c).some((id) => ids.includes(id)))) await loadCompanies();
    toast(`Put back ${ids.length > 5 ? plural(ids.length, "job") : which}: ${ids.length === 1 ? "it's" : "they're"} on your table again`);
  } catch (e) {
    showError(`Couldn't put back ${which}: ${e.message}`);
  }
  renderGrid();
}

async function toggleJob(job, active) {
  try {
    const began = ++clock;
    const data = await api("/api/jobs/toggle", { id: job.id, active });
    if (!takeJobs(data, began) && !data.active) state.jobs = state.jobs.filter((j) => j.id !== job.id);
    if (typeof data.removed === "number") state.removedCount = data.removed;
    if (!data.active) state.selected.delete(job.id);
    if (data.active) toast(`Restored #${job.id}`);
    else undoToast(`Hid #${job.id}: you can restore it anytime`, [job.id], () => toggleJob(job, true));
  } catch (e) {
    showError(`Couldn't toggle #${job.id}: ${e.message}`);
  }
  renderGrid();
}

// --- the Removed jobs list: the jobs you removed, to put any back ---

async function openRemoved() {
  const list = $("#removed-list");
  state.removedList = null;
  state.removedTicked = new Set();
  renderRestoreSelected();
  list.replaceChildren(el("li", { class: "muted", text: "Loading…" }));
  openDialog($("#removed-dialog"));
  try {
    const data = await api("/api/jobs/removed");
    state.removedList = Array.isArray(data.jobs) ? data.jobs : [];
    state.removedCount = state.removedList.length;
    renderRemoved();
    renderStatus();
  } catch (e) {
    list.replaceChildren();
    showError(`Couldn't load your removed jobs: ${e.message}`);
  }
}

// The ticked jobs still in the list: what Restore selected puts back, in one request.
function tickedRemoved() {
  return (state.removedList || []).filter((j) => state.removedTicked.has(j.id)).map((j) => j.id);
}

function renderRestoreSelected() {
  const n = tickedRemoved().length;
  const button = $("#restore-selected");
  button.disabled = n === 0;
  button.textContent = n ? `Restore ${plural(n, "job")}` : "Restore selected";
}

function renderRemoved() {
  const list = $("#removed-list");
  if (!state.removedList) return;
  renderRestoreSelected();
  if (!state.removedList.length) {
    list.replaceChildren(
      el("li", { class: "muted", text: "You haven't removed any jobs. The ones you remove show here, to put back." }),
    );
    return;
  }
  list.replaceChildren(
    ...state.removedList.map((j) => {
      const name = `#${j.id} ${j.company} — ${j.title}`;
      const url = String(j.url || "");
      return el(
        "li",
        {},
        el("input", {
          type: "checkbox",
          "data-id": j.id,
          "aria-label": `Select #${j.id} to restore`,
          checked: state.removedTicked.has(j.id),
          onchange: (e) => {
            if (e.target.checked) state.removedTicked.add(j.id);
            else state.removedTicked.delete(j.id);
            renderRestoreSelected();
          },
        }),
        el(
          "span",
          { class: "removed-name" },
          WEB_LINK.test(url)
            ? el("a", { href: url, target: "_blank", rel: "noopener noreferrer", text: name })
            : el("span", { text: name }),
          el("span", { class: "muted small", text: `${j.status} · removed ${j.removed}` }),
        ),
        el("button", {
          type: "button",
          class: "restore",
          "data-id": j.id,
          title: "Put it back on your table as it was",
          "aria-label": `Restore #${j.id}`,
          text: "Restore",
          onclick: () => restoreJobs([j.id]),
        }),
      );
    }),
  );
}

// --- Check links: the saved jobs' links checked again, to remove the dead ones you pick ---

let linksTimer;
let linksAsked = 0; // only the latest read asked for is shown; a check started or a close ends it

function linksOpen() {
  return $("#links-dialog").hasAttribute("open");
}

async function openLinks() {
  state.links = null;
  openDialog($("#links-dialog"));
  renderLinks();
  await refreshLinks();
}

function stopLinks() {
  clearTimeout(linksTimer);
  linksAsked += 1;
}

function closeLinks() {
  stopLinks();
  closeDialog($("#links-dialog"));
}

// The check as the server has it now; while it runs and the dialog is open, again shortly. A read
// that fails is asked again while the dialog waits for one (failed: how many just did, in a row).
async function refreshLinks(failed = 0) {
  stopLinks();
  const asked = linksAsked;
  try {
    const links = await api("/api/jobs/links");
    if (asked !== linksAsked) return;
    state.links = links;
  } catch (e) {
    if (asked !== linksAsked) return;
    const running = Boolean(state.links) && state.links.state === "running";
    if (!running && !failed) showError(`Couldn't check the links: ${e.message}`);
    if (state.links && !running) return; // the finished check stays listed
    if (pollAgain(e, failed)) {
      linksTimer = setTimeout(() => refreshLinks(failed + 1), retryWait(POLL_ACTIVE, failed));
      return;
    }
    state.links = { state: "failed", error: e.message }; // so it can be started again
    renderLinks();
    return;
  }
  if (failed) $("#banner").hidden = true;
  renderLinks();
  if (state.links.state === "running" && linksOpen()) linksTimer = setTimeout(refreshLinks, POLL_ACTIVE);
}

async function startLinks() {
  stopLinks();
  try {
    state.links = await api("/api/jobs/links", {});
  } catch (e) {
    showError(`Couldn't check the links: ${e.message}`);
    return;
  }
  stopLinks(); // a read asked for before the check started may hold the one before it
  renderLinks();
  if (state.links.state === "running" && linksOpen()) linksTimer = setTimeout(refreshLinks, POLL_ACTIVE);
}

// Remove one job the check listed, as the table's Remove does (asking first, with Undo).
async function removeLinkJob(j) {
  await removeJob({ id: j.id, company: j.company, title: j.title, status: "new" });
  if (linksOpen()) await refreshLinks();
}

function linksSummary(links, dead, unchecked) {
  if (!links) return "Loading…";
  if (links.state === "idle") return "Press Check now to check every saved job's link.";
  if (links.state === "running") return `Checking links… ${links.checked || 0} of ${links.total || 0}`;
  if (links.state === "failed") return `Couldn't finish checking the links: ${links.error || "something went wrong"}`;
  if (!links.total) return "There are no saved jobs to check: ones you've started on are left alone.";
  if (!dead.length && !unchecked.length) return `All ${plural(links.total, "link")} open their postings.`;
  return `Checked ${plural(links.total, "link")}: ${dead.length} dead, ${unchecked.length} couldn't be checked.`;
}

function linkItem(j) {
  const name = `#${j.id} ${j.company} — ${j.title}`;
  const url = String(j.url || "");
  return el(
    "li",
    {},
    el(
      "span",
      { class: "removed-name" },
      WEB_LINK.test(url)
        ? el("a", { href: url, target: "_blank", rel: "noopener noreferrer", text: name })
        : el("span", { text: name }),
      el("span", { class: "muted small", text: j.problem }),
    ),
    el("button", {
      type: "button",
      class: "restore",
      "data-id": j.id,
      title: "Remove it from your jobs: a scan won't add it again",
      "aria-label": `Remove #${j.id}`,
      text: "Remove",
      onclick: () => removeLinkJob(j),
    }),
  );
}

function renderLinks() {
  const links = state.links;
  const jobs = links && Array.isArray(links.jobs) ? links.jobs : [];
  const dead = jobs.filter((j) => j.dead);
  const unchecked = jobs.filter((j) => !j.dead);
  $("#links-status").textContent = linksSummary(links, dead, unchecked);
  const groups = [
    ["dead", dead, `Dead links (${dead.length})`],
    ["unchecked", unchecked, `Couldn't be checked (${unchecked.length})`],
  ];
  for (const [key, list, heading] of groups) {
    const title = $(`#links-${key}-title`);
    title.textContent = heading;
    title.hidden = !list.length;
    const box = $(`#links-${key}`);
    box.replaceChildren(...list.map(linkItem));
    box.hidden = !list.length;
  }
  $("#links-unchecked-note").hidden = !unchecked.length;
  const start = $("#links-start");
  const running = Boolean(links) && links.state === "running";
  start.disabled = !links || running;
  start.textContent = running ? "Checking…" : links && links.state !== "idle" ? "Check again" : "Check now";
}

function applyBlocked(job) {
  const place = state.portal ? "your AI profile in the portal" : "your Profile";
  if (!state.ai) {
    return state.ownKey
      ? `Apply needs AI: connect your own in ${place}, or ask the server's owner`
      : "Apply uses the server's AI account, which your account isn't allowed to use: ask the server's owner";
  }
  if (!state.agent) return `Building a packet needs ${state.builders}: connect one in ${place}`;
  if (job.status === "ready") return "Its packet is built: Review it, then submit it";
  return `Status is ${job.status}: only new jobs are built`;
}

function editedFields(job, key) {
  const edited = new Set(Array.isArray(job?.edited) ? job.edited : []);
  return (CELL_FIELDS[key] || [key]).filter((f) => edited.has(f));
}

function cellFor(job, col, ci) {
  const text = display(job, col.key);
  const isCorrected = editedFields(job, col.key).length > 0;
  const classes = [`c-${col.key}`];
  if (NUMERIC.has(col.key)) classes.push("num");
  if (col.edit) classes.push("editable");
  if (isCorrected) classes.push("corrected");
  if (state.cell && state.cell.id === job.id && state.cell.key === col.key) classes.push("sel");
  const td = el("td", { class: classes.join(" "), "data-col": ci });
  widthOf(td, state.widths[col.key]);
  const href = { title: job.url, url: job.url, apply_url: job.apply_url }[col.key] || "";
  if (WEB_LINK.test(href) && text) {
    td.append(el("a", { href, target: "_blank", rel: "noopener noreferrer", text }));
  } else if (col.key === "status") {
    td.append(statusPicker(job));
  } else {
    td.textContent = text;
  }
  const full = text ? display(job, col.key, true) : "";
  if (full) td.title = isCorrected ? `${full}\n${CORRECTED_HINT}` : full;
  else if (isCorrected) td.title = CORRECTED_HINT;
  else if (col.edit) td.title = EDIT_HINT;
  return td;
}

function statusPicker(job) {
  const select = el("select", {
    class: `status-picker${state.statuses.includes(job.status) ? ` s-${job.status}` : ""}`,
    "aria-label": `Status for #${job.id}`,
    title: "Change status",
  });
  for (const status of statusOptions()) {
    select.append(el("option", { value: status, text: status, selected: status === job.status }));
  }
  select.append(el("option", { value: "__custom__", text: "Add custom status…" }));
  select.addEventListener("change", async () => {
    let status = select.value;
    if (status === "__custom__") {
      status = (window.prompt("Name the new status:") || "").trim();
      if (!status) {
        select.value = job.status;
        return;
      }
      saveCustomStatus(status);
    }
    await saveEdit(job, { status }, `#${job.id} is now ${status}`);
  });
  return select;
}

// --- editing a job: what you track, and corrections to what a scan found ---

async function saveEdit(job, fields, done) {
  // The server checks each value (a bad date saves nothing) and answers with the job as stored
  // and the whole table ranked again, since a correction changes what is worked out from it
  // (effort, where, rank); marking a job applied fills in its submitted date.
  try {
    const began = ++clock;
    const data = await api("/api/update", { id: job.id, ...fields });
    if (!takeJobs(data, began)) Object.assign(job, data.job);
    toast(done);
  } catch (e) {
    showError(`Couldn't update #${job.id}: ${e.message}`);
  }
  renderGrid();
}

async function unmarkEdited(job, col, fields) {
  try {
    const began = ++clock;
    const data = await api("/api/jobs/unmark", { id: job.id, fields });
    if (!takeJobs(data, began)) Object.assign(job, data.job);
    toast(`Scans can update #${job.id}'s ${col.label.toLowerCase()} again`);
  } catch (e) {
    showError(`Couldn't reset #${job.id}'s ${col.label.toLowerCase()}: ${e.message}`);
  }
  renderGrid();
}

// The cell editor open now ({id, key, node, input?, multi?, close}), which renderGrid keeps
// open, and whether renderGrid is replacing the rows (so the editor's blur isn't the person
// leaving it).
let editing = null;
let redrawing = false;

function columnOf(key) {
  return state.columns.find((c) => c.key === key);
}

function editCell(cell, td = cellElement(cell)) {
  const job = cell && state.jobs.find((j) => j.id === cell.id);
  const col = cell && columnOf(cell.key);
  if (!job || !col || !td || !col.edit) return;
  if (editing && editing.id === job.id && editing.key === col.key) return;
  if (editing && editing.multi) {
    editing.finish(true);
    td = cellElement(cell);
  }
  const editor = { choice: choiceEditor, multi: materialsEditor }[col.edit.kind] || textEditor;
  editor(job, col, td);
}

// Puts node in td as its cell's editor. finish(save) closes it, saving value() unless that is
// undefined (nothing changed), and moves the arrow keys back to the table unless focus already
// moved elsewhere.
function openEditor(job, col, td, node, value, onClose) {
  let finished = false;
  const close = () => {
    finished = true;
    if (editing && editing.node === node) editing = null;
    if (onClose) onClose();
  };
  const finish = async (save) => {
    if (finished) return;
    close();
    const v = save ? value() : undefined;
    // A reload while it was open replaced the job's object: save to the one shown now.
    const current = state.jobs.find((j) => j.id === job.id) || job;
    if (v !== undefined) {
      await saveEdit(current, { [col.key]: v }, `Saved #${job.id}'s ${col.label.toLowerCase()}`);
    } else {
      renderGrid();
    }
    if (
      !editing &&
      (!document.activeElement ||
        document.activeElement === document.body ||
        node.contains(document.activeElement))
    ) {
      $("#grid-wrap").focus(); // the arrow keys move from this cell again
    }
  };
  editing = { id: job.id, key: col.key, node, close, finish };
  td.replaceChildren(node);
  return finish;
}

function textEditor(job, col, td) {
  const before = display(job, col.key);
  const input = el("input", {
    type: "text",
    class: "cell-edit",
    "aria-label": `${col.label} for #${job.id}`,
    placeholder: col.edit.placeholder,
    title: "Enter saves, Escape cancels",
  });
  input.value = before;
  const finish = openEditor(job, col, td, input, () => {
    const value = input.value.trim();
    return value === before ? undefined : value;
  });
  editing.input = input; // renderGrid puts back what was typed, and the caret
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === "Escape") {
      e.preventDefault();
      finish(e.key === "Enter");
    }
  });
  input.addEventListener("blur", () => {
    if (!redrawing) finish(true);
  });
  input.focus();
  input.select();
}

// A dropdown of the field's options ("" first, shown as —); picking one saves it. A value the
// job has that isn't an option (an old import's category) stays on the list, so it isn't lost.
function choiceEditor(job, col, td) {
  const before = display(job, col.key);
  const options = col.edit.options.includes(before) ? col.edit.options : [...col.edit.options, before];
  const select = el("select", {
    class: "cell-select",
    "aria-label": `${col.label} for #${job.id}`,
    title: "Pick one; Escape cancels",
  });
  for (const option of options) select.append(el("option", { value: option, text: option || "—" }));
  select.value = before;
  const finish = openEditor(job, col, td, select, () => (select.value === before ? undefined : select.value));
  select.addEventListener("change", () => finish(true));
  select.addEventListener("keydown", (e) => {
    if (e.key === "Escape" || e.key === "Enter") {
      e.preventDefault();
      finish(e.key === "Enter");
    }
  });
  select.addEventListener("blur", () => {
    if (!redrawing) finish(false);
  });
  select.focus();
}

const OPTIONAL = /\s*\(optional\)$/i;

// The job's materials as [name, optional] pairs, from "Resume, Cover Letter (optional)".
function materialsOf(job) {
  return String(job.materials || "")
    .split(/[,;\n]/)
    .map((item) => item.trim())
    .filter(Boolean)
    .map((item) => [item.replace(OPTIONAL, ""), OPTIONAL.test(item)]);
}

// A checklist of documents, each with an "optional" tick: the known ones, plus any other the
// job asks for (a document its application form named). Save sends the ticked ones.
function materialsEditor(job, col, td) {
  const have = new Map(materialsOf(job).map(([name, optional]) => [name.toLowerCase(), [name, optional]]));
  const known = new Set(col.edit.options.map((name) => name.toLowerCase()));
  const choices = [
    ...col.edit.options.map((name) => [name, have.get(name.toLowerCase())]),
    ...[...have.values()].filter(([name]) => !known.has(name.toLowerCase())).map((pair) => [pair[0], pair]),
  ];
  const rows = choices.map(([name, picked]) => {
    const box = el("input", { type: "checkbox", "data-material": name, checked: Boolean(picked) });
    const optional = el("input", {
      type: "checkbox",
      "data-optional": name,
      checked: Boolean(picked && picked[1]),
      disabled: !picked,
      "aria-label": `${name} is optional`,
    });
    box.addEventListener("change", () => {
      optional.disabled = !box.checked;
      if (!box.checked) optional.checked = false;
    });
    const line = el(
      "div",
      { class: "multi-row" },
      el("label", {}, box, ` ${name}`),
      el("label", { class: "multi-optional" }, optional, " optional"),
    );
    return { name, box, optional, line };
  });
  const value = () =>
    rows.filter((r) => r.box.checked).map((r) => (r.optional.checked ? `${r.name} (optional)` : r.name));
  const before = JSON.stringify(value());
  const save = el("button", { type: "button", class: "save", text: "Save" });
  const cancel = el("button", { type: "button", class: "cancel", text: "Cancel" });
  const node = el(
    "div",
    { class: "multi-edit", role: "group", "aria-label": `${col.label} for #${job.id}` },
    rows.map((r) => r.line),
    el("div", { class: "multi-actions" }, save, cancel),
  );
  let pointerInside = false;
  const onMousedown = () => {
    pointerInside = true;
  };
  const onMouseup = () => {
    pointerInside = false;
  };
  const onOutsideClick = (e) => {
    if (!node.contains(e.target)) finish(true);
  };
  const finish = openEditor(
    job,
    col,
    td,
    node,
    () => {
      const now = value();
      return JSON.stringify(now) === before ? undefined : now;
    },
    () => {
      document.removeEventListener("click", onOutsideClick);
      document.removeEventListener("mouseup", onMouseup);
    },
  );
  editing.multi = true;
  td.classList.add("multi-open"); // the cell grows to show the list
  save.addEventListener("click", () => finish(true));
  cancel.addEventListener("click", () => finish(false));
  node.addEventListener("mousedown", onMousedown);
  node.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      e.preventDefault();
      finish(false);
    } else if (e.key === "Enter" && e.target.getAttribute("type") === "checkbox") {
      e.preventDefault();
      finish(true);
    }
  });
  // Moving focus within the checklist (Tab between boxes/buttons, or a click inside) keeps it
  // open; tabbing out or clicking elsewhere closes and saves, as text cells do on blur.
  node.addEventListener("focusout", (e) => {
    if (!redrawing && !pointerInside && !node.contains(e.relatedTarget)) finish(true);
  });
  document.addEventListener("mouseup", onMouseup);
  document.addEventListener("click", onOutsideClick);
  if (rows.length) rows[0].box.focus();
}

function renderChips() {
  const counts = new Map();
  for (const j of state.jobs) counts.set(j.status, (counts.get(j.status) || 0) + 1);
  const chip = (label, value, n) =>
    el("button", {
      type: "button",
      class: "chip",
      "data-status": value === null ? undefined : value,
      "aria-pressed": String(value === null ? state.statusFilter.size === 0 : state.statusFilter.has(value)),
      text: `${label} ${n}`,
      onclick: () => {
        if (value === null) state.statusFilter.clear();
        else if (state.statusFilter.has(value)) state.statusFilter.delete(value);
        else state.statusFilter.add(value);
        renderGrid();
      },
    });
  const statuses = [...state.statuses, ...[...counts.keys()].filter((s) => !state.statuses.includes(s))];
  $("#status-chips").replaceChildren(
    chip("All", null, state.jobs.length),
    ...statuses.filter((s) => counts.get(s)).map((s) => chip(s, s, counts.get(s))),
  );
}

function renderStatus() {
  const picked = [...state.selected].filter((id) => state.jobs.some((j) => j.id === id));
  state.selected = new Set(picked);
  const buildable = buildableSelected();
  const button = $("#apply-selected");
  button.disabled = buildable.length === 0;
  button.textContent = buildable.length ? `Apply to ${plural(buildable.length, "job")}` : "Apply to selected";
  const ready = rebuildableSelected();
  $("#rebuild-selected").hidden = ready.length === 0;
  $("#rebuild-selected").textContent = `Rebuild ${plural(ready.length, "job")}`;
  const remove = $("#remove-selected");
  remove.disabled = picked.length === 0;
  remove.textContent = picked.length ? `Remove ${plural(picked.length, "job")}` : "Remove selected";
  const removed = $("#removed-jobs");
  removed.hidden = state.removedCount === 0;
  removed.textContent = `Removed jobs (${state.removedCount})`;
  const all = $("#select-all");
  if (all) {
    all.checked = state.visible.length > 0 && state.visible.every((j) => state.selected.has(j.id));
  }
  const hiddenCols = state.columns.length - state.shown.length;
  const yours = placed();
  $("#order-reset").hidden = !yours;
  $("#status-left").textContent =
    `${state.visible.length} of ${plural(state.jobs.length, "job")} shown` +
    (yours && !state.sort ? " in your order" : "") +
    (picked.length ? ` · ${picked.length} selected` : "") +
    (hiddenCols
      ? ` · ${plural(hiddenCols, "column")} hidden: right-click a header to show ${hiddenCols === 1 ? "it" : "them"}`
      : "") +
    (state.hiddenJobs ? ` · ${plural(state.hiddenJobs, "job")} from unchecked companies hidden` : "");
  $("#jobs-count").textContent = state.jobs.length ? String(state.jobs.length) : "";
}

// The column menu: right-click a header (or press the menu key or Shift+F10 on it) to hide
// that column or move it past its shown neighbour (dragging headers is the other way to move
// them), set its width, and to show again the columns hidden before. Reset puts back every
// column in the server's order at its standard width.
let columnMenuFor = null; // the key of the column whose menu is open

// The keys that open a context menu from the keyboard: the menu key, or Shift+F10.
function isMenuKey(e) {
  return e.key === "ContextMenu" || (e.shiftKey && e.key === "F10");
}

function columnsChanged() {
  return state.hidden.size > 0 || state.layoutOrder.length > 0 || Object.keys(state.widths).length > 0;
}

function openPopupMenu(menu, label, items, e, anchor) {
  menu.replaceChildren(...items);
  menu.setAttribute("aria-label", label);
  menu.hidden = false;
  // At the pointer; one opened from the keyboard has no pointer, so under the anchor.
  let x = e.clientX;
  let y = e.clientY;
  const target = anchor || e.currentTarget;
  if (!x && !y && target && target.getBoundingClientRect) {
    const box = target.getBoundingClientRect();
    x = box.left;
    y = box.bottom;
  }
  const size = menu.getBoundingClientRect();
  const w = typeof window.innerWidth === "number" ? window.innerWidth : Infinity;
  const h = typeof window.innerHeight === "number" ? window.innerHeight : Infinity;
  menu.style.left = `${Math.max(0, Math.min(x || 0, w - size.width - 4))}px`;
  menu.style.top = `${Math.max(0, Math.min(y || 0, h - size.height - 4))}px`;
  const first = items.find((b) => b.getAttribute("role") === "menuitem" && !b.disabled);
  if (first) first.focus();
}

function wirePopupMenu(menu, close) {
  menu.addEventListener("keydown", (e) => {
    const items = [...menu.children].filter((b) => b.getAttribute("role") === "menuitem" && !b.disabled);
    const at = items.indexOf(document.activeElement);
    const moves = { ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: items.length - 1 };
    if (e.key === "Escape" || e.key === "Tab") {
      e.preventDefault();
      close(true);
    } else if (e.key in moves && items.length) {
      e.preventDefault();
      items[(moves[e.key] + items.length) % items.length].focus();
    }
  });
  // A contextmenu that lands on the open menu (a platform that sends it on keyup, after
  // focus has moved into the menu) must not bring up the browser's own menu over it.
  menu.addEventListener("contextmenu", (e) => e.preventDefault());
  document.addEventListener("click", (e) => {
    if (!menu.contains(e.target)) close(false);
  });
  // The menu stays where it opened: scrolling the table or the page would leave it behind.
  document.addEventListener("scroll", () => close(false), true);
}

function openColumnMenu(key, e) {
  const col = columnOf(key);
  if (!col) return;
  e.preventDefault(); // not the browser's own menu
  closeCellMenu(false);
  const shown = state.shown;
  const at = shown.findIndex((c) => c.key === key);
  const hidden = state.columns.filter((c) => state.hidden.has(c.key));
  // An action redraws the header: the keyboard goes to focusKey's sort button, not the hidden menu.
  const item = (text, disabled, act, focusKey = key) =>
    el("button", {
      type: "button",
      role: "menuitem",
      tabindex: "-1",
      disabled,
      text,
      onclick: () => {
        closeColumnMenu();
        act();
        focusHeader(focusKey);
      },
    });
  const sep = () => el("div", { class: "column-menu-sep", role: "separator" });
  const neighbour = shown[at + 1] || shown[at - 1]; // none when it is the only one: Hide is off
  const items = [
    item(`Hide ${col.label}`, shown.length <= 1, () => setHidden([key], true), neighbour?.key),
    item("Move left", at <= 0, () => moveColumn(key, shown[at - 1].key, "before")),
    item("Move right", at < 0 || at >= shown.length - 1, () => moveColumn(key, shown[at + 1].key, "after")),
    item("Fit to contents", at < 0, () => fitColumn(key)),
    item("Column width…", at < 0, () => askWidth(key, col.label)),
  ];
  if (hidden.length) {
    items.push(sep(), ...hidden.map((c) => item(`Show ${c.label}`, false, () => setHidden([c.key], false))));
    if (hidden.length > 1) {
      items.push(item("Show all columns", false, () => setHidden(hidden.map((c) => c.key), false)));
    }
  }
  if (columnsChanged()) items.push(sep(), item("Reset columns", false, resetColumns));
  columnMenuFor = key;
  openPopupMenu($("#column-menu"), `${col.label} column`, items, e);
}

// Close the column menu; back: put the keyboard back on its column's header.
function closeColumnMenu(back = false) {
  const menu = $("#column-menu");
  if (menu.hidden) return;
  menu.hidden = true;
  const key = columnMenuFor;
  columnMenuFor = null;
  if (back && key !== null) focusHeader(key);
}

// Put the keyboard on a column's sort button, or on the table when that column isn't shown.
function focusHeader(key) {
  const sort = $("#grid thead").querySelector(`th[data-key="${key}"]`)?.querySelector("button.sort");
  (sort || $("#grid-wrap")).focus();
}

function setHidden(keys, hide) {
  for (const k of keys) {
    if (hide) state.hidden.add(k);
    else state.hidden.delete(k);
  }
  saveLayout(state.layoutOrder, [...state.hidden]);
  renderGrid();
}

function resetColumns() {
  state.hidden.clear();
  state.sort = null;
  state.layoutOrder = [];
  state.columns = [...state.serverColumns];
  const widened = Object.keys(state.widths).length > 0;
  state.widths = {};
  saveLayout([], [], widened ? { widths: {} } : {});
  renderGrid();
}

function wireColumnMenu() {
  wirePopupMenu($("#column-menu"), closeColumnMenu);
}

// A corrected cell's right-click menu: offer to let scans update that field again.
function openCellMenu(cell, td, e) {
  const job = cell && state.jobs.find((j) => j.id === cell.id);
  const col = cell && columnOf(cell.key);
  const fields = job && col ? editedFields(job, col.key) : [];
  if (!fields.length) return;
  e.preventDefault();
  closeColumnMenu(false);
  const reset = el("button", {
    type: "button",
    role: "menuitem",
    tabindex: "-1",
    text: "Let scans update this again",
    onclick: () => {
      closeCellMenu(true);
      unmarkEdited(job, col, fields);
    },
  });
  openPopupMenu($("#cell-menu"), `${col.label} for #${job.id}`, [reset], e, td);
}

function closeCellMenu(back = false) {
  const menu = $("#cell-menu");
  if (menu.hidden) return;
  menu.hidden = true;
  if (back) $("#grid-wrap").focus();
}

function wireCellMenu() {
  wirePopupMenu($("#cell-menu"), closeCellMenu);
}

// --- the selected cell, Excel's formula bar ---

function cellAt(target) {
  const td = target.closest("td[data-col]");
  const tr = td && td.closest("tr[data-id]");
  if (!td || !tr) return null;
  return { id: Number(tr.dataset.id), key: state.shown[Number(td.dataset.col)].key };
}

function selectCell(cell, scroll = false) {
  state.cell = cell;
  for (const td of document.querySelectorAll("#grid td.sel")) td.classList.remove("sel");
  const td = cellElement(cell);
  if (td) {
    td.classList.add("sel");
    if (scroll) td.scrollIntoView({ block: "nearest", inline: "nearest" });
  }
  showCell();
}

function cellElement(cell) {
  if (!cell) return null;
  const ci = state.shown.findIndex((c) => c.key === cell.key);
  const tr = document.querySelector(`#grid tr[data-id="${cell.id}"]`);
  return ci < 0 || !tr ? null : tr.querySelector(`td[data-col="${ci}"]`);
}

function showCell() {
  const cell = state.cell;
  const job = cell && state.jobs.find((j) => j.id === cell.id);
  const col = cell && state.columns.find((c) => c.key === cell.key);
  if (!job || !col) {
    $("#cell-ref").textContent = "—";
    $("#cell-value").textContent = "Click a cell to see all of it here.";
    $("#cell-value").classList.add("muted");
    showCellReset(false);
    return;
  }
  $("#cell-ref").textContent = `#${job.id} ${col.label}`;
  $("#cell-value").textContent = display(job, col.key, true);
  $("#cell-value").classList.remove("muted");
  showCellReset(editedFields(job, col.key).length > 0);
}

// Show or hide the formula bar's reset button. Hiding it while it has the focus (it was just
// pressed) puts the keyboard on the table, where the arrow keys go on from the selected cell.
function showCellReset(show) {
  const reset = $("#cell-reset");
  if (!reset) return;
  const focused = document.activeElement === reset;
  reset.hidden = !show;
  if (!show && focused) $("#grid-wrap").focus({ preventScroll: true });
}

function moveCell(dRow, dCol) {
  if (!state.visible.length || !state.shown.length) return;
  let r = 0;
  let c = 0;
  if (state.cell) {
    r = Math.max(0, state.visible.findIndex((j) => j.id === state.cell.id));
    c = Math.max(0, state.shown.findIndex((x) => x.key === state.cell.key));
    r = Math.min(state.visible.length - 1, Math.max(0, r + dRow));
    c = Math.min(state.shown.length - 1, Math.max(0, c + dCol));
  }
  selectCell({ id: state.visible[r].id, key: state.shown[c].key }, true);
}

// Alt+↑ / Alt+↓: swap the selected cell's row with the row shown above or below it.
function moveSelectedRow(step) {
  const r = state.cell ? state.visible.findIndex((j) => j.id === state.cell.id) : -1;
  const next = state.visible[r + step];
  if (r < 0 || !next) return;
  moveRow(state.cell.id, next.id, "swap");
  const td = cellElement(state.cell);
  if (td) td.scrollIntoView({ block: "nearest", inline: "nearest" });
}

// --- actions ---

// The ticked jobs Apply to selected builds: the ones that can be built now.
function buildableSelected() {
  return state.jobs.filter((j) => state.selected.has(j.id) && canSelect(j));
}

// The ticked jobs Rebuild builds again: the ready ones no run is working on.
function rebuildableSelected() {
  return state.jobs.filter(
    (j) => state.selected.has(j.id) && state.agent && j.status === "ready" && !state.active.has(j.id),
  );
}

// Apply (new jobs) or Rebuild (ready ones, or only their essays): the dialog names the jobs and
// says what happens, with this run's options ticked as the server would build them, and starts the run on Build.
function applyTo(jobs, rebuild = false) {
  if (!jobs.length) return;
  const n = jobs.length;
  const packets = n === 1 ? "an application packet" : `${n} application packets`;
  $("#apply-title").textContent = rebuild ? `Rebuild ${packets}` : `Build ${packets}`;
  const list = $("#apply-jobs");
  list.replaceChildren(
    ...jobs.slice(0, 12).map((j) => el("li", { text: `#${j.id} ${j.company} — ${j.title}` })),
  );
  if (n > 12) list.append(el("li", { text: `…and ${n - 12} more` }));
  $("#apply-optional-letters").checked = state.applyOptions.optional_letters === true;
  // the link is one job's own; a job with one gets what its form asks for, essays included
  const link = n === 1 ? jobs[0].apply_url || "" : "";
  $("#apply-link-box").hidden = n !== 1;
  $("#apply-link").value = link;
  $("#apply-essays").checked = state.applyOptions.essays === true || Boolean(link);
  $("#apply-essays-only").checked = false;
  state.applying = { ids: jobs.map((j) => j.id), rebuild, link, jobs };
  showApplyOptions();
  renderApplyMode();
  openDialog($("#apply-dialog"));
  $("#apply-go").focus();
}

// Whether the dialog has an option ("optional_letters" or "essays"): one of its jobs' forms may
// ask for it (the server's offers). The form at a link typed here hasn't been read, so it may too.
function applyOffers(key) {
  const { jobs, link } = state.applying;
  if (jobs.length === 1 && $("#apply-link").value.trim() !== link) return true;
  return jobs.some((j) => !j.offers || j.offers[key] !== false);
}

// Show only the options the jobs' forms leave to choose, and no empty box when there are none.
function showApplyOptions() {
  const letters = applyOffers("optional_letters");
  const essays = applyOffers("essays");
  const only = essays && state.applying.rebuild;
  $("#apply-optional-letters-row").hidden = !letters;
  $("#apply-essays-row").hidden = !essays;
  $("#apply-essays-only-row").hidden = !only;
  if (!only) $("#apply-essays-only").checked = false;
  $("#apply-options").hidden = !letters && !essays;
}

// What the dialog's run will do: build, rebuild or (ticked there) only redraft the essays, which
// keeps the resume and letter, so the other options don't apply.
function renderApplyMode() {
  const { rebuild } = state.applying;
  const essaysOnly = rebuild && $("#apply-essays-only").checked;
  let does = "";
  if (essaysOnly) {
    does = "Only the essay answers are written again. The resume and cover letter stay as they are. ";
  } else if (rebuild) {
    does =
      "Each packet is written again from the start. The one it has now moves to an old- folder " +
      "inside its packet folder, and comes back if the rebuild doesn't finish. ";
  }
  $("#apply-note").textContent =
    does +
    "They're built in the background, one packet at a time, and each row shows how its packet " +
    "is going. Each takes minutes and uses your agent's plan. If the AI has questions for you, " +
    "the row asks you to answer them. You review and submit each one yourself.";
  $("#apply-optional-letters").disabled = essaysOnly;
  $("#apply-essays").disabled = essaysOnly;
  $("#apply-go").textContent = essaysOnly ? "Redraft essays" : rebuild ? "Rebuild" : "Build";
}

// A link typed in the Apply dialog: its form's essays are drafted too, unless unticked after.
function applyLinkTyped() {
  const { link } = state.applying;
  const typed = $("#apply-link").value.trim();
  if (typed && typed !== link) $("#apply-essays").checked = true;
  showApplyOptions();
  renderApplyMode();
}

// What the toast adds on how the form at a job's apply link is read (the server's "form").
const FORM_READS = {
  browser: ". The AI reads the form at your link first",
  read: ", for what the form at your link asks",
  board: ", for what the form at your link asks",
  unread:
    ". This server can't read the form at your link, so check what it asks for and add it in Review",
};

async function startApply(event) {
  event.preventDefault();
  const applying = state.applying;
  // read while the dialog is open: closing it forgets the jobs
  const letters = Boolean(applying) && applyOffers("optional_letters");
  const essays = Boolean(applying) && applyOffers("essays");
  closeDialog($("#apply-dialog"));
  if (!applying) return;
  const { ids, rebuild, link } = applying;
  const typed = ids.length === 1 ? $("#apply-link").value.trim() : link;
  const essaysOnly = rebuild && $("#apply-essays-only").checked;
  const body = essaysOnly
    ? { ids, essays_only: true }
    : {
        ids,
        // one that isn't shown isn't sent: the run then gets the server's own setting
        ...(letters ? { optional_letters: $("#apply-optional-letters").checked } : {}),
        ...(essays ? { essays: $("#apply-essays").checked } : {}),
        ...(rebuild ? { rebuild: true } : {}),
      };
  if (typed !== link) body.apply_url = typed;
  showAiSetup("ai-setup-page", "");
  try {
    const { run, form } = await api("/api/apply", body);
    ids.forEach((id) => state.selected.delete(id));
    const which = run.ids.map((id) => `#${id}`).join(", ");
    const verb = rebuild ? "Rebuilding" : "Building";
    const doing = essaysOnly
      ? "Redrafting the essays"
      : `${verb} ${run.ids.length === 1 ? "the packet" : "packets"}`;
    toast(`${doing} for ${which}: each row shows how it's going${FORM_READS[form] || ""}`);
    if (typed !== link) await loadJobs(); // the row has its new link
    await refreshRuns();
    schedulePoll(); // poll at the active pace now, not after the idle wait already scheduled
  } catch (e) {
    if (typed !== link) await loadJobs(); // the link may have been saved all the same
    if (!aiSetupFailure("ai-setup-page", e)) showError(`Couldn't start ${rebuild ? "the rebuild" : "apply"}: ${e.message}`);
  }
}

function openDialog(dialog) {
  if (typeof dialog.showModal === "function") dialog.showModal();
  else dialog.setAttribute("open", "");
  raiseToast(); // a toast already showing stays above the dialog
}

function closeDialog(dialog) {
  if (typeof dialog.close === "function") dialog.close();
  else dialog.removeAttribute("open");
}

// --- a run's questions: the AI stops, the row asks, you answer here ---

function openQuestions(job) {
  const a = state.active.get(job.id);
  if (!a || a.state !== "waiting") return;
  const run = a.run;
  const boxes = run.questions.map((_, i) =>
    el("textarea", { id: `question-${i}`, rows: 3, maxlength: 4000, placeholder: "Your answer (or leave it blank)" }),
  );
  state.questions = { run: run.id, ask: run.ask, id: job.id, boxes };
  $("#questions-title").textContent =
    `#${job.id} ${job.company} — ${job.title}: questions about ${KIND_WORDS[run.kind] || "your packet"}`;
  $("#questions-error").hidden = true;
  $("#questions-list").replaceChildren(
    ...run.questions.map((q, i) => el("li", {}, el("label", { for: `question-${i}`, text: q }), boxes[i])),
  );
  openDialog($("#questions-dialog"));
  if (boxes.length) boxes[0].focus();
}

function closeQuestions() {
  state.questions = null;
  closeDialog($("#questions-dialog"));
}

async function sendAnswers(skip) {
  const q = state.questions;
  if (!q) return;
  const body = skip
    ? { run: q.run, ask: q.ask, skip: true }
    : { run: q.run, ask: q.ask, answers: q.boxes.map((b) => b.value.trim()) };
  const buttons = [$("#questions-send"), $("#questions-skip")];
  buttons.forEach((b) => (b.disabled = true));
  try {
    await api("/api/runs/answer", body);
    state.answered.add(`${q.run}:${q.ask}`);
    closeQuestions();
    toast(skip ? `#${q.id}: the AI goes on without your answers` : `Thanks: the AI goes on with your answers for #${q.id}`);
    await refreshRuns();
    schedulePoll();
  } catch (e) {
    $("#questions-error").textContent = `Couldn't send your answers: ${e.message}`;
    $("#questions-error").hidden = false;
  } finally {
    buttons.forEach((b) => (b.disabled = false));
  }
}

// --- the review: a built packet's pieces to read, change with the AI and download ---

let reviewsAsked = 0; // only the latest review asked for opens
let reviewTextOf = null; // id of the job whose review last opened: the text in its boxes is for it
async function openReview(job) {
  const asked = ++reviewsAsked;
  try {
    const data = await api(`/api/review/${job.id}`);
    if (asked !== reviewsAsked) return;
    // pdfs: each piece's PDF this time the review opened ({state: rendering|ready|failed}, and
    // once ready the version of the file it was made from and the frame showing it);
    // withPdfs: whether Download for submission includes them
    const piece = data.pieces.length ? data.pieces[0].piece : null;
    const r = {
      id: job.id, data, piece, pdfs: {}, withPdfs: true, packet: null,
      reloads: 0, // the latest reload asked for: only its answer is shown
      upload: null, // the resume/CV uploaded here: {upload_id, name}
      uploadSeq: 0, // the latest file chosen: only its answer may set upload
      uploading: false, // that file is still on its way
      building: false, // a generate/tailor request is out
      answering: false, // a questions request is out
      questions: (state.questionDrafts[job.id] ||= []), // this job's own questions, until answered
    };
    r.packet = await loadPacket(r.id);
    if (asked !== reviewsAsked) return;
    state.review = r;
    resetPacketBuild(r);
    $("#review-request").value = "";
    if (reviewTextOf !== r.id) {
      // typed for another job's packet; the same job's stays when its review opens again
      $("#packet-revise-notes").value = "";
      $("#review-add-details").value = "";
    }
    reviewTextOf = r.id;
    for (const slot of ["#review-error", "#packet-revise-error", "#review-add-error", "#review-replace-error"]) $(slot).hidden = true;
    openDialog($("#review-dialog")); // open first: a Word page is laid out by measuring it
    renderReview();
  } catch (e) {
    if (asked !== reviewsAsked) return;
    showError(`Couldn't open #${job.id}'s packet: ${e.message}`);
  }
}

async function reloadReview() {
  const r = state.review;
  if (!r) return;
  const asked = ++r.reloads;
  const current = () => state.review === r && r.reloads === asked;
  try {
    const data = await api(`/api/review/${r.id}`);
    if (!current()) return; // closed, another opened or this one reloaded again meanwhile
    const packet = await loadPacket(r.id);
    if (!current()) return;
    // all at once, and drawn below: Approve covers r.packet, so it is always the one shown
    r.data = data;
    r.packet = packet;
    r.pdfs = currentPdfs(r.pdfs, data.pieces);
    if (!data.pieces.some((p) => p.piece === r.piece)) r.piece = data.pieces.length ? data.pieces[0].piece : null;
    renderReview();
  } catch (e) {
    if (!current()) return;
    showError(`Couldn't reload #${r.id}'s packet: ${e.message}`);
  }
}

// The PDFs still right for these pieces: each one made from its document's file as it is now.
// Any other is made again: a changed document's, one of an unknown version, and one still
// rendering, since nothing says yet which version it will be.
function currentPdfs(pdfs, pieces) {
  const kept = pieces.filter((p) => {
    const pdf = pdfs[p.piece];
    return p.pdf && p.version && pdf && pdf.state === "ready" && pdf.version === p.version;
  });
  return Object.fromEntries(kept.map((p) => [p.piece, pdfs[p.piece]]));
}

// Why something asked for in review r failed: in its error line (slot), or on the page once
// another review is open or it is closed.
function reviewFailed(r, slot, message) {
  if (state.review !== r) {
    showError(`#${r.id}'s packet: ${message}`);
    return;
  }
  const error = $(slot);
  error.textContent = message;
  error.hidden = false;
}

function renderReview() {
  const r = state.review;
  if (!r) return;
  const { data } = r;
  $("#review-title").textContent = `#${data.id} ${data.company} — ${data.title}`;
  const link = $("#review-link");
  link.hidden = !data.url;
  if (data.url) link.setAttribute("href", data.url);
  // The server opens only a web link; say so when it left the job's stored link out.
  const skipped = $("#review-skipped");
  skipped.hidden = !data.skipped;
  skipped.textContent = data.skipped ? `This job's stored link isn't a web page, so it can't open: ${data.skipped}` : "";
  $("#review-checks").replaceChildren(...data.checks.map((c) => el("li", { text: c })));
  $("#review-checks-box").hidden = !data.checks.length;
  $("#review-tabs").replaceChildren(
    ...data.pieces.map((p) =>
      el("button", {
        type: "button",
        role: "tab",
        class: "review-tab",
        "data-piece": p.piece,
        "aria-selected": String(p.piece === r.piece),
        text: p.label,
        onclick: () => {
          r.piece = p.piece;
          $("#review-error").hidden = true;
          $("#review-replace-error").hidden = true;
          renderReview();
        },
      }),
    ),
  );
  const piece = data.pieces.find((p) => p.piece === r.piece);
  // every document's PDF is started as the review opens, not as its tab is picked, so Download
  // for submission knows whether all of them are there
  const made = data.pieces.filter((p) => p.pdf).map((p) => ({ piece: p, pdf: reviewPdf(r, p) }));
  const pdf = reviewPdf(r, piece);
  const preview = $("#review-preview");
  const showPdf = pdf && pdf.state === "ready";
  const showPage = !showPdf && piece && piece.page;
  preview.className = showPdf ? "review-preview pdf" : showPage ? "review-preview page" : "review-preview";
  // A frame put in the page again loads its PDF again and loses the reader's place, so one already
  // showing this PDF stays as it is. It is kept with its PDF's entry in r.pdfs, which a reload
  // drops once the document has changed. Its address names the version it shows, so the file
  // changing as the frame loads can't pass another version off as this one.
  if (!showPdf || preview.querySelector("iframe") !== pdf.frame) {
    if (showPdf) {
      const version = pdf.version ? `?version=${encodeURIComponent(pdf.version)}` : "";
      const src = pdfPath(data.id, piece) + version + PAGE_ONLY;
      pdf.frame = el("iframe", { class: "review-pdf", src, title: `${piece.label} (PDF)` });
    }
    preview.replaceChildren(
      ...(!piece
        ? [el("p", { class: "muted", text: "This packet has no documents to review yet." })]
        : showPdf
          ? [pdf.frame]
          : showPage
            ? []
            : piece.text.split("\n").map((line) => el("p", { class: line.trim() ? undefined : "blank", text: line }))),
    );
  }
  if (showPage) drawPages(preview, piece.page, `/api/review/${data.id}/image/${piece.piece}/`);
  const note = $("#review-pdf-note");
  note.textContent = pdfNote(data, piece, pdf);
  note.hidden = !note.textContent;
  const file = $("#review-file");
  file.hidden = !piece;
  if (piece) {
    file.setAttribute("href", `/api/packet/${data.id}/${encodeURIComponent(piece.file)}`);
    file.setAttribute("download", piece.file);
    file.textContent = `Download ${piece.file}`;
  }
  const pdfLink = $("#review-pdf");
  pdfLink.hidden = !pdf || pdf.state === "failed";
  if (!pdfLink.hidden) {
    pdfLink.setAttribute("href", pdfPath(data.id, piece));
    pdfLink.setAttribute("download", piece.pdf);
    pdfLink.textContent = `Download ${piece.pdf}`;
  }
  const failed = made.filter((m) => m.pdf.state === "failed");
  const making = made.some((m) => m.pdf.state === "rendering");
  const offerPdfs = made.length > 0 && !failed.length && !making;
  const withPdfs = $("#review-with-pdfs");
  withPdfs.checked = offerPdfs && r.withPdfs;
  withPdfs.disabled = !offerPdfs;
  $("#review-with-pdfs-label").hidden = !made.length;
  const pdfsNote = $("#review-pdfs-note");
  pdfsNote.textContent = failed.length
    ? `The PDFs aren't included in the download. ${failed.map((m) => `${m.piece.label}: ${m.pdf.message}`).join(" ")}`
    : making
      ? "Making the PDFs… they can be included in the download once they're all ready."
      : "";
  pdfsNote.hidden = !pdfsNote.textContent;
  const zip = offerPdfs && r.withPdfs ? "packet-with-pdfs.zip" : "packet.zip";
  renderPacket(r, zip);
  $("#review-undo").hidden = !(piece && piece.undo);
  const remove = $("#review-remove");
  remove.hidden = !(piece && piece.remove);
  remove.textContent = piece ? `Remove this ${piece.label.toLowerCase()}` : "";
  $("#review-form").hidden = !piece || Boolean(piece.follows); // one made from another piece changes with it
  $("#review-request-label").textContent = piece ? `Ask the AI to change your ${piece.label.toLowerCase()}` : "";
  const own = canReplace(r, piece);
  $("#review-replace").hidden = !own;
  $("#review-replace-label").textContent = own ? `Your edited ${piece.label.toLowerCase()} (.docx)` : "";
  $("#review-applied").hidden = data.status !== "ready";
  renderReviewAdd();
  renderReviewBusy();
  renderPacketBuild(r);
}

// --- building a packet from the profile or an uploaded resume/CV, and the person's own questions ---

const UPLOAD_TYPES = [".docx", ".pdf", ".txt"];

function resetPacketBuild(r) {
  showAiSetup("packet-ai-setup", "");
  $("#packet-upload-status").textContent = "";
  $("#packet-build-error").hidden = true;
  $("#packet-question-new").value = "";
  $("#packet-source").value = "profile";
  r.editing = -1;
  renderPacketBuild(r);
}

function packetBuildError(message) {
  const error = $("#packet-build-error");
  error.textContent = message;
  error.hidden = !message;
}

// Whether the packet builder offers a piece: the packet has it, or the form may ask for it.
function offersPiece(r, piece) {
  const asks = r.data.asks || {};
  return asks[piece] !== false || r.data.pieces.some((p) => p.piece === piece);
}

const REVISE_PIECES = { resume: "Resume", letter: "Cover letter", answers: "Answers" };

function renderPacketBuild(r) {
  const questions = offersPiece(r, "answers");
  $("#packet-own-questions").hidden = !questions;
  $("#packet-build-summary").textContent =
    "Build the packet with your AI: upload a resume" + (questions ? ", or add your own questions" : "");
  const revise = $("#packet-revise-piece");
  const picked = revise.value;
  const pieces = Object.keys(REVISE_PIECES).filter((p) => offersPiece(r, p));
  revise.replaceChildren(...pieces.map((p) => el("option", { value: p, text: REVISE_PIECES[p] })));
  revise.value = pieces.includes(picked) ? picked : "resume";
  const upload = r.upload;
  $("#packet-upload-status").textContent = r.uploading
    ? "Uploading…"
    : upload
      ? `Uploaded: ${upload.name}`
      : "No resume uploaded yet.";
  const choice = $("#packet-source");
  const tailor = choice.querySelector('option[value="upload"]');
  if (tailor) tailor.disabled = !upload || r.uploading;
  if ((!upload || r.uploading) && choice.value === "upload") choice.value = "profile";
  $("#packet-generate").textContent = choice.value === "upload" ? "Tailor my uploaded resume" : "Generate from my profile";
  $("#packet-generate").disabled = r.building;
  $("#packet-answer").disabled = !r.questions.length || r.answering;
  $("#packet-questions").replaceChildren(
    ...r.questions.map((text, i) => {
      // every question is text (value, textContent): never markup
      const input = el("input", { type: "text", class: "packet-question", "aria-label": `Question ${i + 1}`, maxlength: "600" });
      input.value = text;
      input.addEventListener("input", () => {
        r.questions[i] = input.value;
      });
      return el(
        "li",
        { "data-index": String(i) },
        input,
        el("button", {
          type: "button",
          class: "packet-question-remove",
          text: "Remove",
          onclick: () => {
            r.questions.splice(i, 1);
            renderPacketBuild(r);
          },
        }),
      );
    }),
  );
}

// Send a file's own bytes: the server's answer, or null once signed out (the page is leaving).
async function sendFile(path, file) {
  const resp = await fetch(path, {
    method: "POST",
    headers: {
      "Content-Type": "application/octet-stream",
      "X-File-Name": encodeURIComponent(String(file.name || "")),
      "X-Job-Pipeline-Token": TOKEN,
    },
    body: file,
  });
  let data = {};
  try {
    data = await resp.json();
  } catch {
    // not JSON
  }
  if (resp.status === 401) {
    location.assign("/signin");
    return null;
  }
  if (!resp.ok) throw new Error(data.error || `${resp.status} ${resp.statusText}`);
  return data;
}

async function uploadResume(file) {
  const r = state.review;
  if (!r || !file) return;
  packetBuildError("");
  const name = String(file.name || "");
  const seq = ++r.uploadSeq; // any new choice, even a refused one, makes the earlier file's answer stale
  r.upload = null;
  r.uploading = false;
  if (!UPLOAD_TYPES.some((t) => name.toLowerCase().endsWith(t))) {
    renderPacketBuild(r);
    packetBuildError(`'${name}' isn't a type we take: choose one of ${UPLOAD_TYPES.join(", ")}`);
    return;
  }
  r.uploading = true;
  renderPacketBuild(r);
  const current = () => state.review === r && r.uploadSeq === seq;
  try {
    const data = await sendFile("/api/review/upload", file);
    if (!data || !current()) return;
    r.upload = { upload_id: data.upload_id, name: data.name || name };
  } catch (e) {
    if (current()) packetBuildError(`Couldn't upload ${name}: ${e.message}`);
  } finally {
    if (current()) {
      r.uploading = false;
      renderPacketBuild(r);
    }
  }
}

function addPacketQuestion() {
  const r = state.review;
  const input = $("#packet-question-new");
  const text = input.value.trim();
  if (!r || !text) return;
  if (!r.questions.some((q) => q.trim().toLowerCase() === text.toLowerCase())) r.questions.push(text);
  input.value = "";
  renderPacketBuild(r);
}

// Whether the review open now is that job's, though it may have been closed and opened again
// since a request was sent: it then shows the packet the request replaced, so it reloads too.
function reviewOpenFor(id) {
  return Boolean(state.review) && state.review.id === id;
}

// Build the packet: tailor the upload, or generate from the profile.
async function buildPacket() {
  const r = state.review;
  if (!r) return;
  if (r.building) return;
  const tailor = $("#packet-source").value === "upload";
  if (tailor && (!r.upload || r.uploading)) {
    packetBuildError("Upload a resume first");
    return;
  }
  packetBuildError("");
  showAiSetup("packet-ai-setup", "");
  r.building = true;
  renderPacketBuild(r);
  try {
    const body = { job_id: r.id };
    if (tailor) body.upload_id = r.upload.upload_id;
    await api(tailor ? "/api/review/tailor" : "/api/review/generate", body);
    if (!reviewOpenFor(r.id)) return;
    await reloadReview();
  } catch (e) {
    if (!reviewOpenFor(r.id)) return; // another job's review is open now: its page isn't touched
    if (!aiSetupFailure("packet-ai-setup", e)) packetBuildError(`Couldn't build the packet: ${e.message}`);
  } finally {
    r.building = false;
    if (state.review === r) renderPacketBuild(r);
  }
}

// Send the person's own questions to be answered; the answers show in the packet preview.
async function answerQuestions() {
  const r = state.review;
  if (!r || r.answering) return;
  const questions = r.questions.map((q) => q.trim()).filter(Boolean);
  if (!questions.length) {
    packetBuildError("Add a question first");
    return;
  }
  packetBuildError("");
  showAiSetup("packet-ai-setup", "");
  r.answering = true;
  renderPacketBuild(r);
  try {
    const body = { job_id: r.id, questions };
    if ($("#packet-source").value === "upload" && r.upload && !r.uploading) body.upload_id = r.upload.upload_id;
    const data = await api("/api/review/questions", body);
    if (!reviewOpenFor(r.id)) return;
    await reloadReview();
    if (!reviewOpenFor(r.id)) return; // another job's review opened during the reload
    if (data.unanswered && data.unanswered.length) {
      packetBuildError(`No answer was written for: ${data.unanswered.join("; ")}`);
    }
  } catch (e) {
    if (!reviewOpenFor(r.id)) return;
    if (!aiSetupFailure("packet-ai-setup", e)) packetBuildError(`Couldn't answer the questions: ${e.message}`);
  } finally {
    r.answering = false;
    if (state.review === r) renderPacketBuild(r);
  }
}

// The packet's plain-text preview and its approval: the archive downloads only once approved.
async function loadPacket(id) {
  try {
    return await api(`/api/review/preview?job_id=${id}`);
  } catch {
    return null; // no preview to approve: the archive stays off
  }
}

function packetText(packet) {
  const parts = (packet.documents || []).map((d) => `${d.name}\n${d.text || ""}`);
  if (packet.answers && packet.answers.present) parts.push(`${packet.answers.file}\n${packet.answers.text || ""}`);
  if (packet.references && packet.references.present) {
    parts.push(`${packet.references.file}\n${packet.references.text || ""}`);
  }
  return parts.join("\n\n");
}

function renderPacket(r, zip) {
  const packet = r.packet;
  const approved = Boolean(packet && packet.approved);
  $("#review-packet").hidden = !packet;
  $("#review-packet-text").textContent = packet ? packetText(packet) : ""; // text, never markup
  $("#review-approval").hidden = !packet;
  $("#review-approval").textContent = approved
    ? "Approved. Any revision clears the approval."
    : "Not approved yet: read each document, then approve the packet to download it.";
  const approve = $("#review-approve");
  approve.hidden = !packet;
  renderPacketButtons();
  approve.textContent = approved ? "Approved" : "Approve packet";
  const link = $("#review-zip");
  if (approved) {
    link.setAttribute("href", `/api/review/${r.id}/${zip}`);
    link.removeAttribute("aria-disabled");
    link.removeAttribute("title");
  } else {
    link.removeAttribute("href");
    link.setAttribute("aria-disabled", "true");
    link.setAttribute("title", "Approve the packet first");
  }
}

// Revise packet and Approve packet: both off while either's request for this job is out, even
// if its review was closed and opened again meanwhile.
function renderPacketButtons() {
  const r = state.review;
  if (!r) return;
  const busy = state.packetBusy.has(r.id);
  $("#packet-revise-submit").disabled = busy;
  $("#review-replace-file").disabled = busy || state.active.has(r.id);
  const replacing = $("#review-replace-status");
  replacing.textContent = state.replacing.has(r.id) ? "Uploading your document and making its PDF…" : "";
  replacing.hidden = !replacing.textContent;
  $("#review-approve").disabled = busy || Boolean(r.packet && r.packet.approved);
}

function setPacketBusy(id, busy) {
  if (busy) state.packetBusy.add(id);
  else state.packetBusy.delete(id);
  renderPacketButtons();
}

async function approvePacket() {
  const r = state.review;
  if (!r || state.packetBusy.has(r.id)) return;
  setPacketBusy(r.id, true);
  try {
    // the digest of the preview shown: the server refuses (409) if the files differ from it
    await api("/api/review/approve", { job_id: r.id, digest: r.packet ? r.packet.digest : "" });
    if (reviewOpenFor(r.id)) await reloadReview();
  } catch (e) {
    if (e.status === 409 && reviewOpenFor(r.id)) await reloadReview(); // show the new version
    showError(`Couldn't approve #${r.id}'s packet: ${e.message}`);
  } finally {
    setPacketBusy(r.id, false);
  }
}

async function revisePacket(event) {
  event.preventDefault();
  const r = state.review;
  if (!r || state.packetBusy.has(r.id)) return;
  const error = $("#packet-revise-error");
  const notes = $("#packet-revise-notes").value.trim();
  if (!notes) {
    error.textContent = "Say what to change first";
    error.hidden = false;
    return;
  }
  error.hidden = true;
  showAiSetup("packet-ai-setup", "");
  setPacketBusy(r.id, true);
  try {
    await api("/api/review/revise", { job_id: r.id, piece: $("#packet-revise-piece").value || "resume", notes });
    if (!state.review || state.review.id !== r.id) return; // what is typed now is for another job's packet
    const box = $("#packet-revise-notes");
    if (state.review === r || box.value.trim() === notes) box.value = ""; // opened again: keep newer notes
    await reloadReview(); // the revision cleared the approval: approve again to download
  } catch (e) {
    if (state.review === r && aiSetupFailure("packet-ai-setup", e)) return;
    reviewFailed(r, "#packet-revise-error", `Couldn't revise: ${e.message}`);
  } finally {
    setPacketBusy(r.id, false);
  }
}

// Found another application requirement?: the pieces the packet lacks, for the person to have
// the AI write when the application form asks for one the build didn't know about.
// For a packet with essay answers, "More essay questions" (more: true) drafts the ones pasted
// after the answers already there.
const ADD_DETAILS = {
  answers: {
    label: "Paste the form's essay questions",
    placeholder:
      'One question per line. Put help text, such as what to cover, on the line under its question, starting "Help text:".',
  },
  references: {
    label: "What the form says about references (optional)",
    placeholder: "e.g. Three professional references, one of them a former manager",
  },
};

function renderReviewAdd() {
  const r = state.review;
  const addable = (r && r.data.addable) || [];
  // with a piece left out because the form doesn't ask for it, the form can still be checked again
  const asks = (r && r.data.asks) || {};
  const leftOut = asks.letter === false || asks.answers === false;
  $("#review-add").hidden = !addable.length && !leftOut;
  $("#review-add-form").hidden = !addable.length;
  if ($("#review-add").hidden) return;
  if (addable.length && !addable.some((p) => p.piece === r.addPiece)) r.addPiece = addable[0].piece;
  const select = $("#review-add-piece");
  select.replaceChildren(
    ...addable.map((p) => {
      const asked = formAsks(r, p.piece);
      const text = asked ? `${p.label} (the form asks for it)` : p.label;
      return el("option", { value: p.piece, text, "data-suggested": Boolean(asked) });
    }),
  );
  select.value = r.addPiece;
  const check = $("#review-add-check");
  check.textContent = r.checking ? "Checking the form…" : "Check the form again";
  check.disabled = Boolean(r.checking) || state.active.has(r.id);
  const found = $("#review-add-found");
  const whys = addable.map((p) => formAsks(r, p.piece)).filter(Boolean).map((m) => `${m.why}.`);
  found.textContent = r.formCheck ? [...whys, r.formCheck.message || ""].join(" ").trim() : "";
  found.hidden = !found.textContent;
  const browser = $("#review-add-browser");
  browser.hidden = !(r.formCheck && r.formCheck.browser);
  browser.textContent = r.reading ? "Reading the form in a browser…" : "Read it in a browser";
  browser.disabled = Boolean(r.reading) || state.active.has(r.id) || !state.agent;
  renderAddDetails();
}

// Read it in a browser: for a form its board can't serve (Workday, say), the server queues a
// run in which the AI reads the form in a browser, which takes minutes. Once it is done the
// review checks the form again, and that check marks what the browser read found.
async function readFormInBrowser() {
  const r = state.review;
  if (!r || r.reading) return;
  const error = $("#review-add-error");
  error.hidden = true;
  r.reading = true;
  renderReviewAdd();
  try {
    await api("/api/review/form/browser", { id: r.id });
    toast("The AI is reading the form in a browser: the review marks what it asks for once it's done");
    await refreshRuns();
    schedulePoll();
    if (state.review === r && !state.active.has(r.id)) {
      // it ended before the page saw it run: say how it went all the same
      const ended = state.runs.find((x) => x.what === "form" && x.ids.includes(r.id));
      if (ended) await tellEnded(r.id, ended.id);
      else r.reading = false;
      renderReviewAdd();
    }
  } catch (e) {
    r.reading = false;
    if (state.review !== r) return;
    error.textContent = `Couldn't read the form in a browser: ${e.message}`;
    error.hidden = false;
    renderReviewAdd();
  }
}

// A browser read of a job's form ended: check the form again in its open review, which then
// marks what the form asks for, or say why it stopped.
async function tellFormRead(id, read, why) {
  const r = state.review;
  if (!r || r.id !== id) {
    if (read) toast(`Read #${id}'s application form: its review marks what it asks for`);
    else showError(`Couldn't read #${id}'s application form: ${why}`);
    return;
  }
  r.reading = false;
  if (read) {
    await checkForm();
    return;
  }
  const error = $("#review-add-error");
  error.textContent = `Couldn't read the form in a browser: ${why}`;
  error.hidden = false;
  renderReviewAdd();
}

// Check the form again: the server reads the job's application form from its board (no agent,
// nothing sent) and says which pieces it asks for that the packet lacks, each with what to send
// for it filled in (the essay questions with their help text) for the person to check. What
// they typed themselves is never replaced.
function formAsks(r, piece) {
  const missing = (r && r.formCheck && r.formCheck.missing) || [];
  return missing.find((m) => m.piece === piece) || null;
}

function fillAddDetails(r) {
  const box = $("#review-add-details");
  if (box.value.trim() && box.value !== r.filled) return; // the person's own words stay
  const asked = formAsks(r, r.addPiece);
  box.value = asked ? asked.details || "" : "";
  r.filled = box.value;
}

async function checkForm() {
  const r = state.review;
  if (!r || r.checking) return;
  const error = $("#review-add-error");
  error.hidden = true;
  r.checking = true;
  renderReviewAdd();
  try {
    const found = await api("/api/review/form", { id: r.id });
    if (state.review !== r) return; // closed or another opened meanwhile
    r.formCheck = found;
    if (Array.isArray(found.addable)) r.data.addable = found.addable;
    if (found.asks) {
      r.data.asks = found.asks;
      renderPacketBuild(r);
    }
    const box = $("#review-add-details");
    const mine = box.value.trim() && box.value !== r.filled;
    const first = (found.missing || []).find((m) => r.data.addable.some((p) => p.piece === m.piece));
    if (first && !mine) r.addPiece = first.piece;
    if (!r.data.addable.some((p) => p.piece === r.addPiece) && r.data.addable.length) {
      r.addPiece = r.data.addable[0].piece;
    }
    fillAddDetails(r);
  } catch (e) {
    if (state.review !== r) return;
    error.textContent = `Couldn't check the form: ${e.message}`;
    error.hidden = false;
  } finally {
    r.checking = false;
    if (state.review === r) renderReviewAdd();
  }
}

// What the review calls a piece being added, in its messages.
function addedWhat(piece) {
  return piece.more ? "new essay questions" : piece.label.toLowerCase();
}

function renderAddDetails() {
  const r = state.review;
  const piece = r && (r.data.addable || []).find((p) => p.piece === r.addPiece);
  if (!piece) return;
  const what = piece.label.toLowerCase();
  const words = ADD_DETAILS[piece.piece] || {
    label: `What the form says about the ${what} (optional)`,
    placeholder: "e.g. Address it to the hiring manager, in 300 words at most",
  };
  $("#review-add-details-label").textContent = words.label;
  $("#review-add-details").setAttribute("placeholder", words.placeholder);
}

async function addPiece(event) {
  event.preventDefault();
  const r = state.review;
  const piece = r && (r.data.addable || []).find((p) => p.piece === r.addPiece);
  if (!piece) return;
  const error = $("#review-add-error");
  const details = $("#review-add-details").value.trim();
  if (piece.piece === "answers" && !details) {
    error.textContent = "Paste the essay questions from the application form first";
    error.hidden = false;
    return;
  }
  error.hidden = true;
  $("#review-error").hidden = true;
  r.done = null;
  try {
    const known = new Set(state.runs.map((x) => x.id));
    await api("/api/review/add", { id: r.id, piece: piece.piece, details });
    r.adding = piece; // tellEnded says how it went and shows it once it's written
    if (state.review === r) $("#review-add-details").value = ""; // else it is another job's
    r.filled = "";
    toast(
      piece.piece === "references"
        ? "The AI is picking your references: the review shows them once it's done"
        : piece.more
        ? "The AI is drafting your new essay questions: the review shows them once it's done"
        : `The AI is writing your ${addedWhat(piece)}: the review shows it once it's done`,
    );
    await refreshRuns();
    schedulePoll();
    await tellIfEnded(r, "revise", known);
  } catch (e) {
    reviewFailed(r, "#review-add-error", `Couldn't ask for that: ${e.message}`);
  }
}

// A document's PDF, where the server makes them: the server renders it (outside the agent,
// once per version of the file; a finished build has already done so) and the review shows the
// pages once it's ready, its text until then or if it can't be made. null for a piece with no PDF.
function reviewPdf(r, piece) {
  if (!r.data.pdf || !piece || !piece.pdf) return null;
  if (!r.pdfs[piece.piece]) {
    r.pdfs[piece.piece] = { state: "rendering" };
    renderPdf(r, piece.piece);
  }
  return r.pdfs[piece.piece];
}

async function renderPdf(r, piece) {
  const asked = r.pdfs[piece];
  let done;
  try {
    const { version } = await api(`/api/review/${r.id}/pdf/${piece}`);
    done = { state: "ready", version };
  } catch (e) {
    done = { state: "failed", message: e.message };
  }
  if (r.pdfs[piece] !== asked) return; // reloaded meanwhile: the new version renders on its own
  r.pdfs[piece] = done;
  if (state.review === r) renderReview(); // the document shown, or what Download offers
}

// Opens the browser's PDF viewer on the page alone. LibreOffice's PDFs ask for its sidebar, which
// covers the page in Firefox (pagemode) and narrows it in Chrome (navpanes).
const PAGE_ONLY = "#pagemode=none&navpanes=0";

function pdfPath(id, piece) {
  return `/api/review/${id}/${piece.piece}.pdf`;
}

// With no PDF, it also says what the drawn page leaves out (docx_page's notes).
function pdfNote(data, piece, pdf) {
  if (!piece || !piece.file.endsWith(".docx")) return "";
  const from = data.pieces.find((p) => p.piece === piece.follows);
  const about = from ? `Made from your ${from.label.toLowerCase()}, for a form that takes them as a file: change them there and this follows. ` : "";
  return (about + pdfState(data, piece, pdf)).trim();
}

function pdfState(data, piece, pdf) {
  const missing = ((piece.page && piece.page.notes) || []).map((note) => ` ${note}`).join("");
  const shown = piece.page
    ? "this is the page drawn from the document, and Word may break a line or page a little differently"
    : "this is the document's text";
  if (!data.pdf) return `A PDF preview isn't available on this server, so ${shown}.${missing}`;
  if (pdf.state === "rendering") return `Making the PDF… until it's ready, ${shown}.${missing}`;
  if (pdf.state === "failed") return `${pdf.message}. So ${shown}.${missing}`;
  return "";
}

// --- a Word document drawn as white pages, from the layout the server reads (docx_page.py) ---
// Lines break where the browser breaks them, so it is close to Word, not exact; pages break
// between those lines by Word's rules (planPages). Every value from the document is set as
// text or as a style property, never as markup.

const PX = 4 / 3; // CSS pixels in a point
const pt = (n) => `${Number(n) || 0}pt`;
// The height of a single-spaced line in Word, as a multiple of the font size, by font.
const SINGLE_LINE = { calibri: 1.22, aptos: 1.2, arial: 1.15, garamond: 1.12, georgia: 1.14, cambria: 1.17 };
// Fonts with the same metrics, for a viewer who hasn't the document's own.
const SAME_METRICS = {
  calibri: "Carlito",
  cambria: "Caladea",
  "times new roman": "Liberation Serif",
  arial: "Liberation Sans",
  "courier new": "Liberation Mono",
  garamond: "EB Garamond",
};
const SERIF = /times|garamond|georgia|cambria|book|palatino|baskerville|caslon|minion|serif/i;

function fontStack(name) {
  const font = String(name || "").replace(/[^\w \-]/g, "");
  const twin = SAME_METRICS[font.toLowerCase()];
  const generic = /mono|courier|consol/i.test(font) ? "monospace" : SERIF.test(font) && !/sans/i.test(font) ? "serif" : "sans-serif";
  return [font && `"${font}"`, twin && `"${twin}"`, generic].filter(Boolean).join(", ");
}

function lineHeight(p) {
  const single = SINGLE_LINE[String(p.font || "").toLowerCase()] || 1.15;
  if (p.rule === "exact") return pt(p.line);
  if (p.rule === "atLeast") return `max(${single}em, ${pt(p.line)})`;
  return String(Math.round(single * (Number(p.line) || 1) * 1000) / 1000);
}

// One line of the paragraph mark's size, in points: an empty paragraph is still a line in Word.
function lineMinimum(p) {
  const single = (SINGLE_LINE[String(p.font || "").toLowerCase()] || 1.15) * (Number(p.size) || 10);
  if (p.rule === "exact") return Number(p.line) || 0;
  if (p.rule === "atLeast") return Math.max(single, Number(p.line) || 0);
  return single * (Number(p.line) || 1);
}

function drawRun(run) {
  const span = el("span", { text: run.text });
  const s = span.style;
  s.fontFamily = fontStack(run.font);
  s.fontSize = pt(run.valign ? run.size * 0.65 : run.size);
  if (run.bold) s.fontWeight = "bold";
  if (run.italic) s.fontStyle = "italic";
  const lines = [run.underline && "underline", run.strike && "line-through"].filter(Boolean);
  if (lines.length) s.textDecorationLine = lines.join(" ");
  if (run.caps) s.textTransform = "uppercase";
  if (run.small_caps) s.fontVariant = "small-caps";
  if (/^[0-9A-Fa-f]{6}$/.test(run.color || "")) s.color = `#${run.color}`;
  if (run.valign === "super" || run.valign === "sub") s.verticalAlign = run.valign;
  return span;
}

// An image at its size, from the server (images: the path its name goes after); one of a type
// the page can't show keeps its place empty.
function drawImage(run, images) {
  const shown = run.image && images;
  const box = shown
    ? el("img", { class: "doc-image", src: images + encodeURIComponent(run.image), alt: run.alt || "" })
    : el("span", { class: "doc-image", title: run.alt || null });
  box.style.width = pt(run.width);
  box.style.height = pt(run.height);
  return box;
}

// A paragraph: an outer box for the space before and after (paddings, so they add up as in
// Word rather than collapse) around the text box with its indents, border and runs. A tab is
// an empty inline box sized once the paragraph is on the page (placeTabs).
function drawParagraph(p, images) {
  const text = el("div", { class: "doc-text" });
  const s = text.style;
  s.textAlign = p.align;
  s.marginLeft = pt(p.left);
  s.marginRight = pt(p.right);
  s.textIndent = pt(p.first);
  s.fontFamily = fontStack(p.font);
  s.fontSize = pt(p.size);
  s.lineHeight = lineHeight(p);
  s.minHeight = pt(lineMinimum(p));
  for (const [side, Side] of [["top", "Top"], ["bottom", "Bottom"]]) {
    const edge = p.border && p.border[side];
    if (!edge) continue;
    const color = /^[0-9A-Fa-f]{6}$/.test(edge.color || "") ? `#${edge.color}` : "#000";
    s[`border${Side}`] = `${pt(edge.width)} solid ${color}`;
    s[`padding${Side}`] = pt(edge.space);
  }
  const tab = () => el("span", { class: "doc-tab" });
  if (p.marker) {
    const marker = drawRun(p.marker);
    marker.className = "doc-marker";
    marker.style.textIndent = "0"; // an inline box would indent its own first line again
    if (p.marker.suffix === "tab" && p.first < 0) marker.style.minWidth = pt(-p.first);
    text.append(marker);
    if (p.marker.suffix === "tab" && !(p.first < 0)) text.append(tab());
    else if (p.marker.suffix === "space") text.append(" ");
  }
  let seg = el("span", { class: "doc-seg" });
  text.append(seg);
  text.docImages = []; // for lineBoxes
  for (const run of p.runs) {
    if (run.tab) {
      seg = el("span", { class: "doc-seg" });
      text.append(tab(), seg);
    } else if (run.br) seg.append(el("br"));
    else if ("image" in run) {
      const image = drawImage(run, images);
      text.docImages.push(image);
      seg.append(image);
    }
    else seg.append(drawRun(run));
  }
  const box = el("div", { class: "doc-p" }, text);
  box.style.paddingTop = pt(p.before);
  box.style.paddingBottom = pt(p.after);
  box.docText = text;
  box.docBlock = p;
  return box;
}

function drawTable(t, images) {
  const table = el("table", { class: t.borders ? "doc-table ruled" : "doc-table" });
  table.append(el("colgroup", {}, ...t.cols.map((w) => {
    const col = el("col");
    col.style.width = pt(w);
    return col;
  })));
  const body = el("tbody");
  for (const row of t.rows) {
    body.append(el("tr", {}, ...row.cells.map((cell) => {
      const td = el("td", cell.span > 1 ? { colspan: cell.span } : {});
      for (const block of cell.blocks) td.append(drawBlock(block, images));
      return td;
    })));
  }
  table.append(body);
  return table;
}

function drawBlock(block, images) {
  return block.kind === "table" ? drawTable(block, images) : block.kind === "p" ? drawParagraph(block, images) : el("div");
}

// Size each tab of a paragraph on the page so the text after it starts at (or, for a right
// or centered stop, ends at or centers on) the next tab stop, measured from the left margin
// as Word does: the paragraph's stops, the hanging indent, then the document's default stops.
function placeTabs(box, layout) {
  const text = box.docText;
  const p = box.docBlock;
  if (!text || !p) return;
  const tabs = [...text.children].filter((k) => k.className === "doc-tab");
  const stops = p.tabs.map((s) => ({ pos: s.pos * PX, align: s.align }));
  if (p.first < 0) stops.push({ pos: p.left * PX, align: "left" });
  stops.sort((a, b) => a.pos - b.pos);
  const step = (Number(layout.tab) || 36) * PX;
  const body = box.parentNode; // the sheet's text area, not yet scaled
  if (!body || !tabs.length) return;
  const margin = body.getBoundingClientRect().left;
  for (const tab of tabs) {
    const x = tab.getBoundingClientRect().left - margin;
    const stop = stops.find((s) => s.pos > x + 0.5) || { pos: (Math.floor(x / step) + 1) * step, align: "left" };
    const after = tab.nextElementSibling ? tab.nextElementSibling.getBoundingClientRect().width : 0;
    let width = stop.pos - x;
    if (stop.align === "right" || stop.align === "decimal") width -= after;
    else if (stop.align === "center") width -= after / 2;
    // a hair short, so text ending right at the margin doesn't wrap on a rounding error
    tab.style.width = `${Math.max(0, width - 0.05)}px`;
  }
}

// A new sheet of that page, with the document's header and footer in its margins: its text area.
function newSheet(pages, page, layout, images) {
  const body = el("div", { class: "doc-body" });
  const sheet = el("div", { class: "doc-sheet" }, body);
  const s = sheet.style;
  s.width = pt(page.width);
  s.minHeight = pt(page.height);
  s.padding = [page.top, page.right, page.bottom, page.left].map(pt).join(" ");
  pages.append(sheet);
  body.docMargins = { top: drawMargin(sheet, layout, "header", images), bottom: drawMargin(sheet, layout, "footer", images) };
  return body;
}

// The document's header (or footer: side) in the sheet's margin, its distance from the sheet's
// edge: how far it reaches in from that edge, in points (0 when there is none).
function drawMargin(sheet, layout, side, images) {
  const part = layout[side];
  if (!part || !part.blocks.length) return 0;
  const box = el("div", { class: "doc-margin" });
  const s = box.style;
  s.left = pt(layout.page.left);
  s.right = pt(layout.page.right);
  s[side === "header" ? "top" : "bottom"] = pt(part.distance);
  if (side === "header") sheet.prepend(box);
  else sheet.append(box);
  for (const block of part.blocks) {
    const drawn = drawBlock(block, images);
    box.append(drawn);
    placeTabs(drawn, layout);
  }
  return part.distance + box.getBoundingClientRect().height / PX;
}

// The page with its top and bottom margins grown to clear a header or footer that reaches past
// them, as Word does; as it is when those would leave less than a quarter of it for the text.
function clearMargins(page, reach) {
  const top = Math.max(page.top, reach.top);
  const bottom = Math.max(page.bottom, reach.bottom);
  return page.height - top - bottom < page.height / 4 ? page : { ...page, top, bottom };
}

// The document's blocks laid onto sheets the size of its pages: each is drawn once on one long
// sheet and measured, then planPages says which lines of it go on which sheet, and a block
// split across sheets is drawn on each, clipped to its lines there (drawPiece), so its lines
// break the same way on both. Then the sheets are scaled to fit. images: the path the server
// serves the document's images under (drawImage).
function drawPages(preview, layout, images) {
  const pages = el("div", { class: "doc-pages" });
  const frame = el("div", { class: "doc-frame" }, pages);
  preview.append(frame);
  const measuring = newSheet(pages, layout.page, layout, images);
  const page = clearMargins(layout.page, measuring.docMargins);
  const room = (page.height - page.top - page.bottom) * PX;
  const boxes = layout.blocks.map((block) => {
    if (block.kind === "break") return null;
    const box = drawBlock(block, images);
    measuring.append(box);
    placeTabs(box, layout);
    return box;
  });
  const items = boxes.map((box, i) => (box ? measureBlock(box, layout.blocks[i]) : { kind: "break" }));
  pages.replaceChildren();
  const used = new Set();
  for (const sheet of planPages(items, room)) {
    const body = newSheet(pages, page, layout, images);
    for (const piece of sheet) {
      const reuse = !used.has(piece.at);
      used.add(piece.at);
      drawPiece(body, reuse ? boxes[piece.at] : drawBlock(layout.blocks[piece.at], images), piece, reuse ? null : layout);
    }
  }
  fitPages(frame);
}

// A drawn block's measure, in px from its top: its height, where its text ends (the space after
// may run past the bottom margin, as in Word), its space before, the boundaries between its
// lines and its paragraph's keep and widow flags. A table's boundaries are those between its
// rows and, in a row that may split (not cant_split, nor a header row), between its lines
// (rowCuts); avoid: the ones of those that break a rule of a paragraph in a cell; header: where
// its leading header rows end, which repeat atop each sheet it runs onto (when there are rows
// after them).
function measureBlock(box, block) {
  const { top, height } = box.getBoundingClientRect();
  const item = { height, bottom: height, before: 0, cuts: [] };
  if (box.docText) {
    const text = box.docText.getBoundingClientRect();
    item.before = text.top - top;
    item.bottom = text.bottom - top;
    item.cuts = lineCuts(box.docText, top).filter((c) => c > item.before + 0.5 && c < item.bottom - 0.5);
    for (const key of ["keep_next", "keep_lines", "widow"]) if (block[key]) item[key] = true;
  } else if (box.tBodies && box.tBodies[0]) {
    const rows = [...box.tBodies[0].rows];
    const flags = (r) => (block.rows && block.rows[r]) || {};
    item.avoid = [];
    let lead = 0;
    while (lead < rows.length && flags(lead).header) lead++;
    if (lead && lead < rows.length) item.header = rows[lead].getBoundingClientRect().top - top;
    rows.forEach((row, r) => {
      if (r) item.cuts.push(row.getBoundingClientRect().top - top);
      if (flags(r).cant_split || flags(r).header) return;
      const { cuts, avoid } = rowCuts(row, top);
      item.cuts.push(...cuts);
      item.avoid.push(...avoid);
    });
    item.cuts.sort((a, b) => a - b);
  }
  return item;
}

// The lines of a paragraph's text, top to bottom: its rectangles, and its images' (which stand
// taller than the text beside them), grouped by the line they sit on.
function lineBoxes(text) {
  const range = document.createRange();
  range.selectNodeContents(text);
  const mid = (r) => (r.top + r.bottom) / 2;
  const lines = [];
  const images = (text.docImages || []).map((image) => image.getBoundingClientRect());
  for (const r of [...range.getClientRects(), ...images].filter((r) => r.height > 0).sort((a, b) => a.top - b.top)) {
    const line = lines[lines.length - 1];
    const same = line && ((mid(r) >= line.top && mid(r) <= line.bottom) || (mid(line) >= r.top && mid(line) <= r.bottom));
    if (same) {
      line.top = Math.min(line.top, r.top);
      line.bottom = Math.max(line.bottom, r.bottom);
    } else lines.push({ top: r.top, bottom: r.bottom });
  }
  return lines;
}

// Halfway between one line's bottom and the next one's top, in px from origin.
const between = (lines, origin) =>
  lines.slice(1).map((line, i) => Math.round(((lines[i].bottom + line.top) / 2 - origin) * 100) / 100);

// Where one line of a paragraph ends and the next begins, in px from origin.
function lineCuts(text, origin) {
  return between(lineBoxes(text), origin);
}

// Where a table row may split, in px from origin: between two lines of one of its cells (in a
// paragraph or from one to the next), where no line of any cell runs across, as Word splits
// each cell between its own lines: {cuts, avoid}, avoid being the cuts that would split a cell
// paragraph that keeps its lines together, or leave one line of a widow-controlled one alone.
function rowCuts(row, origin) {
  const { top, bottom } = row.getBoundingClientRect();
  const lines = [];
  const paragraphs = []; // [{lines, keep_lines, widow}]
  const cuts = new Set();
  for (const cell of row.cells) {
    const own = [];
    for (const text of cell.querySelectorAll(".doc-text")) {
      const { keep_lines, widow } = text.parentNode.docBlock || {};
      const boxes = lineBoxes(text);
      paragraphs.push({ lines: boxes, keep_lines, widow });
      own.push(...boxes);
    }
    own.sort((a, b) => a.top - b.top);
    lines.push(...own);
    for (const cut of between(own, origin)) cuts.add(cut);
  }
  const across = (y) => lines.some((l) => l.top < y - 0.5 && l.bottom > y + 0.5);
  const breaksRule = (y) =>
    paragraphs.some((p) => {
      const above = p.lines.filter((l) => (l.top + l.bottom) / 2 < y).length;
      const below = p.lines.length - above;
      return above > 0 && below > 0 && (p.keep_lines || (p.widow && (above === 1 || below === 1)));
    });
  const found = [...cuts].filter((c) => c + origin > top + 0.5 && c + origin < bottom - 0.5 && !across(c + origin));
  return { cuts: found, avoid: found.filter((c) => breaksRule(c + origin)) };
}

// Which part of each measured block goes on which sheet, as Word breaks pages: a list of sheets,
// each a list of pieces {at: the block's index, from, to: px from its top, to null for its end}.
// A block goes on while its text ends inside the room left; one that doesn't is split at the
// last line boundary that fits, unless it keeps its lines together; with widow control no line
// is left alone at the top or bottom of a sheet; keep with next moves a paragraph (and those
// kept with it) to the sheet the next block starts on; a sheet that begins where the last ran
// out drops the space before of its first block. A rule is dropped where keeping it would need
// more than a sheet. A table that runs onto another sheet starts it with its header rows again,
// a piece {at, from: 0, to: header, header: true}; it isn't split at a cut to avoid (a rule of a
// paragraph in a cell), nor where only header rows would be left above: it then starts on the
// next sheet. items: {kind: "break"} or {height, bottom, before, cuts, avoid, keep_next,
// keep_lines, widow, header} (measureBlock).
function planPages(items, room) {
  const sheets = [[]];
  let y = 0;
  let natural = false; // whether this sheet began where the last ran out, not at a page break
  const fits = (extent) => y + extent <= room + 1;
  const sheet = () => sheets[sheets.length - 1];
  const turn = () => {
    sheets.push([]);
    y = 0;
    natural = true;
  };
  const start = (item) => (natural && !sheet().length ? item.before || 0 : 0);
  // Whether a table may split at this cut, going by its cells' rules and its header rows.
  const allowed = (item, cut) => !(item.avoid && item.avoid.includes(cut)) && !(cut <= item.header);
  // The least of a block that must go on the sheet it starts on: a line, two with widow
  // control, all of it when its lines keep together.
  const head = (item) => {
    const cuts = item.cuts.filter((c) => allowed(item, c));
    const n = cuts.length;
    if (!n || item.keep_lines || (item.widow && n < 2)) return item.bottom;
    return cuts[item.widow ? 1 : 0];
  };
  // How far a run of keep-with-next blocks from i reaches into the block after it, or null
  // when nothing follows it to keep with (the end, or a page break).
  const kept = (i) => {
    let total = 0;
    for (let j = i; j < items.length && items[j].kind !== "break"; j++) {
      if (!items[j].keep_next) return total + head(items[j]);
      total += items[j].height;
    }
    return null;
  };
  items.forEach((item, i) => {
    if (item.kind === "break") {
      sheets.push([]);
      y = 0;
      natural = false;
      return;
    }
    const prev = items[i - 1];
    if (item.keep_next && sheet().length && !(prev && prev.keep_next)) { // a run's first
      const reach = kept(i);
      if (reach !== null && !fits(reach) && reach - (item.before || 0) <= room + 1) turn();
    }
    let from = start(item);
    for (;;) {
      if (item.header && from >= item.header && !sheet().length && item.header < room) {
        sheet().push({ at: i, from: 0, to: item.header, header: true });
        y += item.header;
      }
      if (fits(item.bottom - from)) {
        sheet().push({ at: i, from, to: null });
        y += item.height - from;
        return;
      }
      const empty = sheet().every((piece) => piece.header); // nothing on it but repeated headers
      const left = item.cuts.filter((c) => c > from);
      const fit = left.filter((c) => fits(c - from)).length;
      let lines = item.keep_lines && !empty ? 0 : fit;
      while (lines > 0 && !allowed(item, left[lines - 1])) lines -= 1;
      if (item.widow && left.length + 1 - lines === 1) lines -= 1;
      if (item.widow && lines === 1) lines = 0;
      if (lines <= 0 && !empty) {
        turn();
        from = from || start(item);
        continue;
      }
      if (lines <= 0 && !left.length) {
        sheet().push({ at: i, from, to: null }); // taller than a sheet with no line to split at
        y += item.height - from;
        return;
      }
      // on a sheet of its own it takes what fits, at least a line, whatever the rules say
      const to = left[(lines > 0 ? lines : Math.max(fit, 1)) - 1];
      sheet().push({ at: i, from, to });
      turn();
      from = to;
    }
  });
  return sheets;
}

// One piece of a block on a sheet: the block whole, or clipped to the part between from and to
// (px from its top). layout: tabs to size again, for a block drawn anew for this piece.
function drawPiece(body, box, piece, layout) {
  if (!piece.from && piece.to === null) {
    body.append(box);
  } else {
    const clip = el("div", { class: "doc-clip" });
    if (piece.to !== null) clip.style.height = `${piece.to - piece.from}px`;
    box.style.marginTop = `${-piece.from}px`;
    clip.append(box);
    body.append(clip);
  }
  if (layout) placeTabs(box, layout);
}

// Scale the sheets down to the preview's width (never up), keeping their own proportions.
function fitPages(frame) {
  const pages = frame.firstChild;
  const sheet = pages && pages.firstChild;
  const room = frame.parentNode ? frame.parentNode.clientWidth - 32 : 0;
  if (!sheet || !room || !sheet.offsetWidth) return;
  const scale = Math.min(1, room / sheet.offsetWidth);
  pages.style.transform = `scale(${scale})`;
  frame.style.width = `${sheet.offsetWidth * scale}px`;
  frame.style.height = `${pages.offsetHeight * scale}px`;
}

if (typeof window.addEventListener === "function") {
  window.addEventListener("resize", () => {
    const frame = document.querySelector("#review-preview .doc-frame");
    if (frame) fitPages(frame);
  });
}

// While a run is working on the packet open for review (a revision, say), the review says
// what it is doing and takes no other change; once a revision is made it says so (r.done).
function renderReviewBusy() {
  const r = state.review;
  if (!r) return;
  const a = state.active.get(r.id);
  const busy = $("#review-busy");
  const words = a ? runWords(a) : r.done || "";
  busy.hidden = !words;
  busy.textContent = words;
  const kept = r.data.kept || ""; // why the AI may not change a job you've applied to
  $("#review-kept").textContent = kept;
  $("#review-kept").hidden = !kept;
  $("#review-revise").disabled = Boolean(a) || !state.agent || Boolean(kept);
  $("#review-revise").title = state.agent ? "" : applyBlocked({ status: "ready" });
  $("#review-request").disabled = Boolean(a) || Boolean(kept);
  $("#review-undo").disabled = Boolean(a);
  renderPacketButtons();
  $("#review-remove").disabled = Boolean(a);
  $("#review-add-submit").disabled = Boolean(a) || !state.agent;
  $("#review-add-submit").title = state.agent ? "" : applyBlocked({ status: "ready" });
  $("#review-add-piece").disabled = Boolean(a);
  $("#review-add-details").disabled = Boolean(a);
  $("#review-add-check").disabled = Boolean(a) || Boolean(r.checking);
  $("#review-add-browser").disabled = Boolean(a) || Boolean(r.reading) || !state.agent;
}

function closeReview() {
  state.review = null;
  closeDialog($("#review-dialog"));
}

async function revisePiece(event) {
  event.preventDefault();
  const r = state.review;
  if (!r || !r.piece) return;
  const error = $("#review-error");
  const request = $("#review-request").value.trim();
  if (!request) {
    error.textContent = "Say what to change first, e.g. “Lead with the agents project”";
    error.hidden = false;
    return;
  }
  error.hidden = true;
  r.done = null;
  try {
    const known = new Set(state.runs.map((x) => x.id));
    await api("/api/review/revise", { id: r.id, piece: r.piece, request });
    if (state.review === r) $("#review-request").value = ""; // else it is another job's
    toast("The AI is making your change: the review shows it once it's done");
    await refreshRuns();
    schedulePoll();
    await tellIfEnded(r, "revise", known);
  } catch (e) {
    reviewFailed(r, "#review-error", `Couldn't ask for that change: ${e.message}`);
  }
}

// Edited it yourself?: a resume or cover letter the person may replace with their own .docx (not
// answers, nor a document made from another piece, nor what an applied job was sent with).
function canReplace(r, piece) {
  return Boolean(piece) && ["resume", "letter"].includes(piece.piece) && !r.data.kept;
}

async function replacePiece(file) {
  const r = state.review;
  const piece = r && r.data.pieces.find((p) => p.piece === r.piece);
  if (!file || !canReplace(r, piece) || state.packetBusy.has(r.id)) return;
  const what = piece.label.toLowerCase();
  $("#review-replace-error").hidden = true;
  if (!file.name.toLowerCase().endsWith(".docx")) {
    reviewFailed(r, "#review-replace-error", `'${file.name}' isn't a Word document: choose a .docx`);
    return;
  }
  r.done = null;
  renderReviewBusy();
  state.replacing.add(r.id);
  setPacketBusy(r.id, true);
  try {
    const data = await sendFile(`/api/review/replace?job_id=${r.id}&piece=${piece.piece}`, file);
    if (!data || !reviewOpenFor(r.id)) return;
    const n = data.replaced ? data.replaced.pages : null;
    const length = n ? ` Its PDF is ${n} page${n === 1 ? "" : "s"}.` : "";
    // the review may have been closed and opened again since: say it in the one open now
    state.review.done = `Replaced your ${what} with ${file.name}.${length} Read it, then approve the packet again.`;
    await reloadReview();
  } catch (e) {
    reviewFailed(r, "#review-replace-error", `Couldn't replace your ${what}: ${e.message}`);
  } finally {
    state.replacing.delete(r.id);
    setPacketBusy(r.id, false);
  }
}

// Undo last change: put back the version of the piece shown that its last revision replaced.
async function undoPiece() {
  const r = state.review;
  const piece = r && r.data.pieces.find((p) => p.piece === r.piece);
  if (!piece || !piece.undo) return;
  const what = piece.label.toLowerCase();
  if (!window.confirm(`Put back your ${what} as it was before its last change? That change is discarded.`)) return;
  const error = $("#review-error");
  error.hidden = true;
  r.done = null;
  try {
    await api("/api/review/undo", { id: r.id, piece: piece.piece });
    // said inside the review, in place of an earlier "Made your change"
    r.done = `Put back your ${what} as it was before its last change`;
    await reloadReview();
  } catch (e) {
    renderReviewBusy();
    reviewFailed(r, "#review-error", `Couldn't undo that change: ${e.message}`);
  }
}

// Remove this piece: take out a piece added from the review (Found another application
// requirement?), should it have been added by mistake. A piece the build wrote never offers it.
async function removePiece() {
  const r = state.review;
  const piece = r && r.data.pieces.find((p) => p.piece === r.piece);
  if (!piece || !piece.remove) return;
  const what = piece.label.toLowerCase();
  if (!window.confirm(`Remove the ${what} you added? It's deleted from this packet, with any changes made to it.`)) return;
  const error = $("#review-error");
  error.hidden = true;
  r.done = null;
  try {
    await api("/api/review/remove", { id: r.id, piece: piece.piece });
    r.done = `Removed your ${what}`;
    await reloadReview();
  } catch (e) {
    renderReviewBusy();
    reviewFailed(r, "#review-error", `Couldn't remove it: ${e.message}`);
  }
}

async function markReviewedApplied() {
  const r = state.review;
  const job = r && state.jobs.find((j) => j.id === r.id);
  if (!job) return;
  closeReview();
  await saveEdit(job, { status: "applied" }, `#${job.id} marked applied`);
}

async function scanSelected() {
  try {
    state.scan = await api("/api/scan", {});
    changeAnswered(scanSeen, clock);
    renderScanButton();
    schedulePoll();
    toast("Scanning your checked companies in the background");
    return state.scan;
  } catch (e) {
    showError(`Couldn't start scan: ${e.message}`);
    throw e;
  }
}

function renderScanButton() {
  const button = $("#scan-selected");
  if (!button) return;
  const scan = state.scan;
  const running = scan && scan.state === "running";
  const queued = scan && scan.state === "queued"; // waiting for another run on the server
  button.disabled = running || queued || (scan && scan.state === "unavailable");
  button.textContent = running
    ? `Scanning ${plural((scan.companies || []).length, "company")}…`
    : queued
      ? "Scan queued: waiting for a free slot…"
      : "Scan checked companies";
  if (scan && scan.state === "unavailable") button.title = "Scanning is not configured for this server";
  else if (scan && scan.companies) button.title = scan.companies.join(", ");
  else button.title = "Scan every company ticked on this tab";
}

// How many companies a scan's summary (the server's `scan --summary`) scanned, skipped for having
// no job board and failed, as one phrase: "2 companies scanned, 1 skipped (no job board), 1 failed".
function scanCounts(summary) {
  const parts = [`${plural(summary.scanned || 0, "company", "companies")} scanned`];
  if (summary.skipped) parts.push(`${summary.skipped} skipped (no job board)`);
  if (summary.failed) parts.push(`${summary.failed} failed`);
  return parts.join(", ");
}

// The jobs a scan matched but skipped because the person removed them: c is a company of the
// Companies tab (the ones still removed) or of a scan's summary (all it skipped).
function skippedRemoved(c) {
  return Array.isArray(c.was_removed) ? c.was_removed : [];
}

function skippedInScan(summary) {
  return [...new Set((summary.companies || []).flatMap(skippedRemoved))];
}

function restoreSkippedButton(ids, attrs = {}) {
  const button = el("button", {
    type: "button",
    class: "restore restore-skipped",
    title: "Put them back on your table as they were",
    text: `Restore ${plural(ids.length, "job")}`,
    ...attrs,
    onclick: async () => {
      button.disabled = true;
      await restoreJobs(ids);
      button.disabled = false; // still there only when it failed
    },
  });
  return button;
}

// The last scan's line on the matches it skipped as removed, with a button for those still
// removed (the Companies tab's rows say which). Nothing when it skipped none.
function skippedInScanLine(summary) {
  const all = skippedInScan(summary);
  if (!all.length) return null;
  const still = new Set(state.companies.flatMap(skippedRemoved));
  const ids = all.filter((id) => still.has(id));
  const text = `${plural(all.length, "match was", "matches were")} skipped because you removed ${all.length === 1 ? "it" : "them"} earlier.`;
  return el("p", {}, el("span", { text: `${text} ` }), ids.length ? restoreSkippedButton(ids) : null);
}

// What a finished scan's toast says. A scan that saved some companies while others failed or had
// no board finished with problems: trying it again won't help, so the summary says which.
function scanMessage(scan) {
  const summary = scan.summary;
  if (!summary) {
    return scan.state === "done" ? "Scan complete: jobs are ranked below" : "Scan couldn't run; try it again";
  }
  if (scan.state === "failed") return "Scan failed: no company could be scanned (see why on the Companies tab)";
  const n = skippedInScan(summary).length;
  const skipped = n
    ? `; ${plural(n, "match", "matches")} skipped because you removed ${n === 1 ? "it" : "them"} earlier (restore on the Companies tab)`
    : "";
  if (summary.skipped || summary.failed) {
    return `Scan finished with problems: ${scanCounts(summary)} (see which on the Companies tab)${skipped}`;
  }
  return `Scan complete: ${scanCounts(summary)}${skipped || "; jobs are ranked below"}`;
}

// The Companies tab's note on the last scan: its counts, then each company it skipped or that
// failed, with the reason (set as text: the names and reasons come from the scan).
function renderScanSummary() {
  const box = $("#scan-summary");
  if (!box) return;
  const scan = state.scan;
  const summary = scan && (scan.state === "done" || scan.state === "failed") ? scan.summary : null;
  box.hidden = !summary;
  if (!summary) return;
  const problems = (summary.companies || []).filter((c) => c.state !== "done");
  const leftOut = (summary.companies || []).reduce((n, c) => n + (Array.isArray(c.left_out) ? c.left_out.length : 0), 0);
  const lines = [
    el("p", { text: `Last scan: ${scanCounts(summary)}.` }),
    leftOut
      ? el("p", { text: `${plural(leftOut, "job was", "jobs were")} left out for their link: see which under each company's status.` })
      : null,
    skippedInScanLine(summary),
    problems.length
      ? el("ul", {}, problems.map((c) => el("li", { class: c.state, text: `${c.name}: ${c.message}` })))
      : null,
  ];
  box.replaceChildren(...lines.filter(Boolean)); // it would show a null as text
}

async function refreshScan() {
  const next = await readLatest(scanSeen, () => api("/api/scan"));
  if (!next) return;
  const before = state.scan && state.scan.state;
  state.scan = next;
  renderScanButton();
  renderScanSummary();
  const wasBusy = before === "running" || before === "queued";
  if (wasBusy && (next.state === "done" || next.state === "failed") && !state.locked) {
    await Promise.all([loadJobs(), loadCompanies()]);
    toast(scanMessage(next));
  }
}

function discoverBusy() {
  const s = state.discover && state.discover.state;
  return s === "queued" || s === "running";
}

function discoverMessage(disc) {
  if (disc.state === "failed") {
    return `Online discovery failed: ${disc.error || "couldn't run discovery"}`;
  }
  return `Online discovery complete: ${plural(disc.discovered || 0, "job")} discovered, ${plural(disc.added || 0, "job")} added`;
}

function renderDiscover() {
  const button = $("#discover-jobs");
  const disc = state.discover;
  const st = disc && disc.state;
  if (button) {
    button.disabled = st === "running" || st === "queued" || st === "unavailable";
    button.textContent =
      st === "running"
        ? "Discovering…"
        : st === "queued"
          ? "Discovery queued…"
          : "Online discovery";
    button.title =
      st === "unavailable"
        ? "Online discovery is not configured for this server"
        : "Search online job aggregators and resolve postings to company career sites";
  }
  const box = $("#discover-status");
  if (!box) return;
  if (!disc || !st || st === "idle" || st === "unavailable") {
    box.hidden = true;
    box.replaceChildren();
    return;
  }
  box.hidden = false;
  const kids = [];
  if (st === "queued" || st === "running") {
    const qText = (disc.queries || []).length ? ` (${disc.queries.join(", ")})` : "";
    kids.push(
      el("p", {
        text: `${st === "queued" ? "Online discovery queued" : "Running online discovery"}…${qText}`,
      }),
    );
  } else {
    const parts = [
      `${plural(disc.fetched || 0, "hit")} fetched`,
      `${plural(disc.discovered || 0, "job")} resolved`,
      `${plural(disc.added || 0, "job")} added`,
    ];
    if (disc.updated) parts.push(`${disc.updated} updated`);
    if (disc.discarded) parts.push(`${disc.discarded} discarded`);
    kids.push(el("p", { text: `Online discovery (${st}): ${parts.join(", ")}.` }));
    if (disc.error) {
      kids.push(el("p", { class: "failed", text: disc.error }));
    }
    if (Array.isArray(disc.errors) && disc.errors.length) {
      kids.push(
        el(
          "ul",
          { class: "discover-errors" },
          disc.errors.map((err) =>
            el("li", { class: "failed", text: `${err.aggregator || "Aggregator"}: ${err.error || ""}` }),
          ),
        ),
      );
    }
    if (Array.isArray(disc.jobs) && disc.jobs.length) {
      kids.push(
        el(
          "ul",
          { class: "discover-jobs" },
          disc.jobs.map((j) => {
            const label = `${j.company || ""} — ${j.title || ""}`;
            const meta = [j.aggregator, j.resolution].filter(Boolean).join(", ");
            const suffix = meta ? ` (${meta})` : "";
            return el(
              "li",
              {},
              WEB_LINK.test(j.url || "")
                ? el("a", { href: j.url, target: "_blank", rel: "noopener noreferrer", text: label })
                : label,
              suffix,
            );
          }),
        ),
      );
    }
  }
  box.replaceChildren(...kids);
}

async function refreshDiscover() {
  const next = await readLatest(discoverSeen, () => api("/api/discover"));
  if (!next) return;
  const before = state.discover && state.discover.state;
  state.discover = next;
  renderDiscover();
  const wasBusy = before === "running" || before === "queued";
  if (wasBusy && (next.state === "done" || next.state === "failed") && !state.locked) {
    await Promise.all([loadJobs(), loadCompanies()]);
    toast(discoverMessage(next));
  }
}

function openDiscoverDialog() {
  const dialog = $("#discover-dialog");
  $("#discover-error").hidden = true;
  $("#discover-form").reset();
  openDialog(dialog);
  $("#discover-queries").focus();
}

function closeDiscoverDialog() {
  closeDialog($("#discover-dialog"));
}

async function startDiscover(event) {
  event.preventDefault();
  const error = $("#discover-error");
  error.hidden = true;
  const startBtn = $("#discover-start");
  startBtn.disabled = true;
  const raw = $("#discover-queries").value || "";
  const queries = raw
    .split(/[\n,]+/)
    .map((q) => q.trim())
    .filter(Boolean);
  const filter_prefs = Boolean($("#discover-filter-prefs").checked);
  showAiSetup("discover-ai-setup", "");
  try {
    state.discover = await api("/api/discover", { queries, filter_prefs });
    changeAnswered(discoverSeen, clock);
    closeDiscoverDialog();
    renderDiscover();
    schedulePoll();
    toast("Running online discovery in the background");
    return state.discover;
  } catch (e) {
    if (!aiSetupFailure("discover-ai-setup", e)) {
      error.textContent = `Couldn't start online discovery: ${e.message}`;
      error.hidden = false;
    }
  } finally {
    startBtn.disabled = false;
  }
}

// prefill: {company, title, url} to start from, as a job a scan left out gives them (set as
// the boxes' values, never as markup; a link only when it is a web link, as the box takes).
function addJobDialog(prefill = {}) {
  const dialog = $("#add-job-dialog");
  $("#add-job-error").hidden = true;
  $("#add-job-form").reset();
  $("#add-company").value = prefill.company || "";
  $("#add-title").value = prefill.title || "";
  $("#add-url").value = WEB_LINK.test(prefill.url || "") ? prefill.url : "";
  openDialog(dialog);
  (prefill.company ? $("#add-learned-via") : $("#add-company")).focus();
}

function closeAddJobDialog() {
  closeDialog($("#add-job-dialog"));
}

async function addJob(event) {
  event.preventDefault();
  const error = $("#add-job-error");
  error.hidden = true;
  const save = $("#add-job-save");
  save.disabled = true;
  try {
    const job = await api("/api/add", {
      company: $("#add-company").value,
      title: $("#add-title").value,
      url: $("#add-url").value,
      learned_via: $("#add-learned-via").value,
      notes: $("#add-notes").value,
    });
    changeAnswered(jobsSeen, clock);
    closeAddJobDialog();
    await loadJobs();
    loadCompanies();
    toast(job.added ? `Added #${job.job.id}` : `#${job.job.id} was already in your jobs`);
  } catch (e) {
    error.textContent = `Couldn't add this job: ${e.message}`;
    error.hidden = false;
  } finally {
    save.disabled = false;
  }
}

// --- loading ---

// The jobs and their runs aren't asked for until the profile is set up: the server refuses them
// before then, and nothing about them may show over the survey. So loadJobs and refreshRuns do
// nothing while the page is locked (the survey's company pull still calls loadJobs), and
// unlocking opens them (openJobs).
async function loadJobs() {
  if (state.locked) return;
  try {
    const data = await readLatest(jobsSeen, readJobs);
    if (!data) return;
    setJobs(data.jobs);
    Object.assign(state, {
      columns: orderColumns(data.columns, state.layoutOrder),
      serverColumns: data.columns,
      statuses: data.statuses,
      ai: data.ai !== false,
      agent: canBuild(data),
      builders: data.builders || state.builders,
      applyOptions: { ...state.applyOptions, ...(data.apply_options || {}) },
      hasData: data.has_data === true,
      hiddenJobs: Number(data.hidden) || 0,
      removedCount: Number(data.removed) || 0,
    });
    showDownload();
    $("#banner").hidden = true;
    renderGrid();
  } catch (e) {
    showError(`Couldn't load jobs: ${e.message}`);
  }
}

// The server's jobs view, with the account's column layout and sort taken from the first one.
async function readJobs() {
  const data = await api("/api/jobs");
  if (!state.columns.length) {
    let layout = data.layout || { order: [], hidden: [] };
    state.sort = savedSort(layout.sort, data.columns);
    const local = localLayout();
    let moved = true;
    const none = !layout.order.length && !layout.hidden.length;
    if (none && local && (local.order.length || local.hidden.length)) {
      const saved = await saveLayout(local.order, local.hidden);
      moved = saved !== null;
      layout = saved || local;
    }
    if (moved) {
      // keep the old keys until the account has them, so a failed move is tried again
      localStorage.removeItem(HIDDEN_KEY);
      localStorage.removeItem(ORDER_KEY);
    }
    state.layoutOrder = layout.order;
    state.hidden = new Set(layout.hidden);
    state.widths = { ...layout.widths };
    state.heights = { ...layout.heights };
  }
  return data;
}

// --- the account's own AI: keys sent once when saved, never shown or sent back ---

const AI_CONNECT_PARAM = "ai_connect"; // ui.AI_CONNECT_PARAM: a sign-in came back to this link

// Whether a view (/api/auth/me, /api/jobs, /api/ai-key) says the account may build packets; a
// server from before own keys could be other than Anthropic says only whether it has AI.
function canBuild(view) {
  return "agent" in view ? view.agent !== false : view.ai !== false;
}

function showAiKey(view) {
  if (state.aiView && state.aiView.account !== view.account) dropTypedKeys();
  state.ownKey = view.available;
  state.portal = view.profile || null;
  const section = $("#ai-key");
  section.hidden = !view.available || Boolean(state.portal);
  if (!view.available) return;
  if ("ai" in view) state.ai = view.ai !== false;
  if ("agent" in view) state.agent = canBuild(view);
  if (view.builders) state.builders = view.builders;
  if (state.portal) {
    if (!state.ai) showAiSetup("ai-setup-page", "Job suggestions, AI-checked scans and application packets need AI: set it up in your AI profile in the portal.");
    if (state.columns.length) renderGrid(); // its Apply buttons say where to set it up
    return;
  }
  const providers = view.providers || [];
  const connected = providers.filter((p) => p.connected).map((p) => p.label);
  // With no AI at all, connecting one is the first thing the Profile asks for.
  section.className = state.ai ? "ai-key" : "ai-key first";
  $("#ai-key-title").textContent = state.ai ? "Your AI" : "Connect your AI to get started";
  let status;
  if (!connected.length) {
    status = state.ai
      ? "This server lends you its AI. To use your own instead, connect it here: it is billed to your account, stored encrypted, and never shown again."
      : "Job suggestions, AI-checked scans and application packets run on your own AI account, billed to you. Connect one: it is stored encrypted and never shown again. You can answer the questions below first and connect it later.";
  } else {
    status = `Connected: ${connected.join(", ")}. Your setup drafts, scans and packets use only your own AI.`;
    if (!state.agent) status += ` To build application packets too, connect ${state.builders}.`;
  }
  $("#ai-key-status").textContent = status;
  state.aiView = view;
  renderProviders();
  const error = $("#ai-key-error");
  error.textContent = view.error || "";
  error.hidden = !view.error;
}

// What a provider opens here, in a line.
function providerUses(p) {
  if (p.packets && p.web) return "Builds application packets, searches the web, and runs every AI step.";
  if (p.packets) return "Builds application packets and runs setup drafts and AI-checked scans, without web search.";
  if (p.web) return "Runs every AI step except building application packets.";
  return "Runs setup drafts and AI-checked scans, without web search or application packets.";
}

// p's card. fields are the ones it was last shown with ({key, cap, capForm}): its key field, and
// its cap form while the cap is the same, go on the new card as they are, with what is typed in
// them, so that a key being typed is only ever in its own provider's field.
function providerCard(p, fields = {}) {
  const input = fields.key || el("input", {
    type: "password",
    autocomplete: "off",
    spellcheck: "false",
    maxlength: "600",
    placeholder: p.placeholder || "",
    "aria-label": `${p.label} API key`,
  });
  const form = el(
    "form",
    {
      class: "ai-key-form",
      onsubmit: (e) => {
        e.preventDefault();
        saveAiKey(p, input);
      },
    },
    input,
    el("button", { type: "submit", class: p.connected ? "" : "primary", text: p.connected ? "Replace key" : "Save key" }),
    el("a", { href: p.key_url, target: "_blank", rel: "noopener noreferrer", text: "Get a key" }),
  );
  const methods = p.methods || [];
  const signIn = methods.find((m) => m !== "key");
  let action = null;
  if (!p.connected && signIn === "oauth") {
    action = el("button", { type: "button", class: "primary ai-sign-in", text: `Connect with ${p.label}`, onclick: () => signInTo(p) });
  } else if (!p.connected && signIn === "device") {
    action =
      state.deviceLogin?.provider === p.id
        ? deviceBox(state.deviceLogin)
        : el("button", { type: "button", class: "primary ai-sign-in", text: "Sign in with GitHub", onclick: () => signInWithDevice(p) });
  } else if (!p.connected && signIn === "terminal") {
    action = state.claudeLogin
      ? claudeTerminal()
      : el("button", { type: "button", class: "primary ai-sign-in", text: "Sign in to Claude", onclick: signInToClaude });
  }
  const keyForm = methods.includes("key") ? form : null;
  const cap = p.connected && p.cap ? JSON.stringify(p.cap) : null;
  const caps = cap && (fields.cap === cap ? fields.capForm : capForm(p));
  state.aiFields.set(p.id, { key: keyForm && input, cap, capForm: caps });
  const unavailable = !p.connected && !methods.length && p.unavailable;
  return el(
    "li",
    { class: p.connected ? "ai-provider connected" : "ai-provider", "data-provider": p.id },
    el(
      "div",
      { class: "ai-provider-head" },
      el("strong", { text: p.label }),
      p.connected ? el("span", { class: "ai-badge", text: "Connected" }) : null,
      p.connected
        ? el("button", { type: "button", class: "ai-disconnect", text: "Disconnect", onclick: () => removeAiKey(p) })
        : null,
    ),
    el("p", { class: "muted small", text: `${p.note} ${providerUses(p)}`.trim() }),
    unavailable ? el("p", { class: "muted small ai-unavailable", text: p.unavailable }) : null,
    action,
    action && keyForm && !p.connected ? el("p", { class: "muted small ai-or", text: "or paste a key" }) : null,
    keyForm,
    caps,
  );
}

function renderProviders() {
  const shown = state.aiFields || new Map();
  state.aiFields = new Map();
  const card = (p) => providerCard(p, shown.get(p.id));
  const box = $("#ai-providers");
  keepTyping(box, () => box.replaceChildren(...(state.aiView?.providers || []).map(card)));
}

// Another account is signed in now (from another tab): nothing typed for the last one is kept.
function dropTypedKeys() {
  state.aiFields = null;
  state.claudeTerm = null;
  $("#ai-providers").replaceChildren();
}

// Redraw part of the page: a text field that redraw puts back in box keeps the focus and caret.
// redraw also builds what it shows, since moving the field into a new parent takes its focus.
function keepTyping(box, redraw) {
  const field = document.activeElement;
  const [start, end] = [field?.selectionStart, field?.selectionEnd];
  redraw();
  if (!field || document.activeElement === field || !box.contains(field)) return;
  field.focus({ preventScroll: true });
  if (typeof start === "number") field.setSelectionRange(start, end);
}

// --- a Claude plan: Claude Code's own sign-in, in a terminal on its card. The page only shows
// what Claude Code prints and types what the person types into it, as any terminal would.

function claudeTerminal() {
  if (state.claudeTerm) return state.claudeTerm.box; // as it is, with a code being pasted in it
  const lines = el("pre", { class: "ai-terminal", "aria-live": "polite", "aria-label": "Claude Code's sign-in" });
  const input = el("input", {
    type: "text",
    autocomplete: "off",
    spellcheck: "false",
    maxlength: "2000",
    placeholder: "Paste the code Claude shows you",
    "aria-label": "Type into Claude Code's sign-in",
  });
  const form = el(
    "form",
    {
      class: "ai-key-form",
      onsubmit: (e) => {
        e.preventDefault();
        typeIntoClaude(input);
      },
    },
    input,
    el("button", { type: "submit", class: "primary", text: "Send" }),
    el("button", { type: "button", text: "Cancel", onclick: cancelClaude }),
  );
  const box = el(
    "div",
    { class: "ai-terminal-box" },
    el("p", { class: "muted small", text: "Open the link Claude Code shows, sign in to Claude there, then paste the code it gives you below." }),
    lines,
    form,
  );
  state.claudeTerm = { lines, box };
  drawTerminal(state.claudeLogin);
  return box;
}

function drawTerminal(snap) {
  if (!state.claudeTerm || !snap) return;
  state.claudeTerm.lines.replaceChildren(...(snap.lines || []).flatMap((line) => [terminalLine(line), "\n"]));
}

// A line Claude Code printed, as text, with each https address it names a link.
function terminalLine(line) {
  const parts = line.split(/(https:\/\/\S+)/).filter((part) => part !== "");
  return el(
    "span",
    {},
    ...parts.map((part) =>
      part.startsWith("https://") ? el("a", { href: part, target: "_blank", rel: "noopener noreferrer", text: part }) : part,
    ),
  );
}

async function signInToClaude() {
  if (state.aiBusy) return;
  state.aiBusy = true;
  aiError("");
  try {
    state.claudeLogin = await api("/api/ai-key/claude", {});
    renderProviders();
    pollClaude();
  } catch (e) {
    aiError(e.message);
  } finally {
    state.aiBusy = false;
  }
}

let claudePolls = 0; // only the latest poll's answer counts: a code typed or a cancel replaces it

function stopClaude() {
  clearTimeout(state.claudeTimer);
  claudePolls += 1;
}

// failed: how many polls just failed in a row. Once it gives up, typing a code starts it again.
function pollClaude(failed = 0) {
  stopClaude();
  if (state.claudeLogin?.state !== "running") return;
  const poll = claudePolls;
  state.claudeTimer = setTimeout(async () => {
    try {
      const snap = await api("/api/ai-key/claude");
      if (poll === claudePolls) await claudeChanged(snap);
    } catch (e) {
      if (poll !== claudePolls) return;
      if (pollAgain(e, failed)) pollClaude(failed + 1);
      else aiError(e.message);
    }
  }, retryWait(1000, failed));
}

async function claudeChanged(snap) {
  state.claudeLogin = snap;
  if (snap.state === "running") {
    drawTerminal(snap);
    pollClaude();
    return;
  }
  state.claudeLogin = null;
  state.claudeTerm = null;
  if (snap.state === "signed-in") {
    await loadAiKey();
    if (state.columns.length) renderGrid();
    toast("Connected your Claude plan");
    return;
  }
  renderProviders();
  if (snap.state === "failed") aiError(snap.error || "Claude Code didn't finish signing in: try again");
}

// The code stays in its box until it is sent, so one that couldn't be is there to send again.
async function typeIntoClaude(input) {
  const text = input.value.trim();
  if (!text || input.readOnly) return;
  input.readOnly = true;
  try {
    const snap = await api("/api/ai-key/claude/type", { text });
    input.value = "";
    await claudeChanged(snap);
  } catch (e) {
    aiError(e.message);
  } finally {
    input.readOnly = false;
  }
}

async function cancelClaude() {
  stopClaude();
  try {
    await api("/api/ai-key/claude/cancel", {});
  } catch {
    // it ends on its own after a while
  }
  stopClaude(); // a code typed just before may have started it again
  state.claudeLogin = null;
  state.claudeTerm = null;
  renderProviders();
}

// --- a Copilot plan: GitHub's device sign-in, a code the person types at github.com.

function deviceBox(d) {
  return el(
    "div",
    { class: "ai-device" },
    el(
      "p",
      {},
      "Go to ",
      el("a", { href: d.verification_uri, target: "_blank", rel: "noopener noreferrer", text: d.verification_uri }),
      " and enter ",
      el("code", { class: "ai-device-code", text: d.user_code }),
      ". This connects once GitHub says you've signed in.",
    ),
    el("button", { type: "button", text: "Cancel", onclick: cancelDevice }),
  );
}

async function signInWithDevice(p) {
  if (state.aiBusy) return;
  state.aiBusy = true;
  aiError("");
  try {
    const d = await api("/api/ai-key/device", { provider: p.id });
    state.deviceLogin = { ...d, provider: p.id, label: p.label };
    renderProviders();
    pollDevice();
  } catch (e) {
    aiError(e.message);
  } finally {
    state.aiBusy = false;
  }
}

// failed: how many polls just failed in a row.
function pollDevice(failed = 0) {
  clearTimeout(state.deviceTimer);
  const d = state.deviceLogin;
  if (!d) return;
  state.deviceTimer = setTimeout(async () => {
    if (state.deviceLogin !== d) return;
    try {
      const reply = await api("/api/ai-key/device/poll", {});
      if (reply.state === "connected") {
        state.deviceLogin = null;
        showAiKey(reply);
        if (state.columns.length) renderGrid();
        toast(`Connected ${d.label}`);
        return;
      }
      if (state.deviceLogin !== d) return; // cancelled meanwhile
      d.interval = reply.interval || d.interval;
      pollDevice();
    } catch (e) {
      if (state.deviceLogin !== d) return;
      if (pollAgain(e, failed)) {
        pollDevice(failed + 1);
        return;
      }
      state.deviceLogin = null;
      renderProviders();
      aiError(e.message);
    }
  }, retryWait((d.interval || 5) * 1000, failed));
}

function cancelDevice() {
  clearTimeout(state.deviceTimer);
  state.deviceLogin = null;
  renderProviders();
}

async function loadAiKey() {
  try {
    showAiKey(await api("/api/ai-key"));
  } catch {
    $("#ai-key").hidden = true;
  }
}

function aiError(message) {
  const error = $("#ai-key-error");
  error.textContent = message;
  error.hidden = !message;
}

async function aiKeyChanged(request, done, label) {
  if (state.aiBusy) return;
  state.aiBusy = true;
  aiError("");
  try {
    const view = await request();
    showAiKey(view);
    if (state.columns.length) renderGrid();
    toast(view.checked === false ? `${done}, but ${label} couldn't be reached to check it just now` : done);
    return true;
  } catch (e) {
    aiError(e.message);
    return false;
  } finally {
    state.aiBusy = false;
  }
}

async function saveAiKey(p, input) {
  const key = input.value.trim();
  if (!key) {
    aiError(`Paste your ${p.label} API key first`);
    return;
  }
  if (await aiKeyChanged(() => api("/api/ai-key", { key, provider: p.id }), `Connected ${p.label}`, p.label)) {
    input.value = "";
  }
}

function removeAiKey(p) {
  aiKeyChanged(() => api("/api/ai-key/remove", { provider: p.id }), `Disconnected ${p.label}`, p.label);
}

// Sign in on the provider's own site; it sends the browser back to this page with a code.
async function signInTo(p) {
  if (state.aiBusy) return;
  state.aiBusy = true;
  aiError("");
  try {
    const { url } = await api("/api/ai-key/oauth", { provider: p.id });
    window.location.assign(url);
  } catch (e) {
    aiError(e.message);
  } finally {
    state.aiBusy = false;
  }
}

// A sign-in that came back to this page: exchange its code for the key, then tidy the link so
// a reload doesn't try it again. True when the page came back from one.
async function finishSignIn() {
  const here = window.location;
  const params = new URLSearchParams((here && here.search) || "");
  if (!params.has(AI_CONNECT_PARAM)) return false;
  window.history?.replaceState(null, "", here.pathname || "/");
  const code = params.get("code");
  if (!code) {
    await loadAiKey();
    aiError("The sign-in was cancelled, so nothing was connected");
    return true;
  }
  try {
    const view = await api("/api/ai-key/oauth/finish", { code, state: params.get("state") || "" });
    showAiKey(view);
    const label = (view.providers || []).find((p) => p.id === params.get(AI_CONNECT_PARAM))?.label || "your AI";
    toast(`Connected ${label}`);
  } catch (e) {
    await loadAiKey();
    aiError(e.message);
  }
  return true;
}

function dollars(usd) {
  return `$${Number.isInteger(usd) ? usd : usd.toFixed(2)}`;
}

// The monthly cap on a connected provider's key, on its card: the account's own amount, none, or
// the server's default for it.
function capForm(p) {
  const { own, monthly_usd: usd, default: listed } = p.cap;
  const none = own && usd === null;
  const what = `Apply, AI-checked scans and setup drafts on your ${p.label} key`;
  let status;
  if (none) status = `No cap: ${what} stop only at ${p.label}'s own limits.`;
  else if (own) status = `${what} pause for the month at ${dollars(usd)} spent.`;
  else if (listed != null) status = `${what} pause for the month at ${dollars(listed)} spent, this server's default.`;
  else status = `No cap is set on your ${p.label} key. Set one to pause Apply, scans and drafts at an amount each month.`;
  const amount = own ? usd : listed;
  const input = el("input", {
    type: "number",
    class: "ai-cap-input",
    min: "0.01",
    max: "100000",
    step: "0.01",
    inputmode: "decimal",
    disabled: none,
    "aria-label": `Monthly cap on ${p.label} in US dollars`,
  });
  input.value = amount == null ? "" : String(amount);
  const box = el("input", {
    type: "checkbox",
    class: "ai-cap-box",
    checked: none,
    "aria-label": `No cap on ${p.label}`,
    onchange: () => (input.disabled = box.checked),
  });
  return el(
    "form",
    {
      class: "ai-key-form ai-cap-form",
      novalidate: true,
      onsubmit: (e) => {
        e.preventDefault();
        saveAiCap(p, box.checked ? null : input.value);
      },
    },
    el("span", { class: "ai-key-label", text: "Monthly spending cap" }),
    el("p", { class: "muted small ai-cap-status", text: status }),
    el("span", {}, "$ ", input),
    el("label", { class: "ai-cap-none" }, box, " No cap"),
    el("button", { type: "submit", text: "Save cap" }),
  );
}

// typed: the amount in the box, or null for no cap.
async function saveAiCap(p, typed) {
  const monthly = typed === null ? null : Number(typed);
  if (monthly !== null && !(monthly > 0)) {
    aiError(`Type a monthly amount in US dollars for ${p.label}, or tick No cap`);
    return;
  }
  const done = monthly === null ? `Removed the cap on ${p.label}` : `Capped ${p.label} at ${dollars(monthly)} a month`;
  await aiKeyChanged(() => api("/api/ai-key/cap", { monthly_usd: monthly, provider: p.id }), done, p.label);
}

// Each job a run is working on now, and what for it: "running" (with the run's step) or
// "waiting" (for your answers) for the job it is on, "queued" for the jobs after it. A job the
// run has finished is no longer active.
function activeJobs(runs) {
  const active = new Map();
  for (const run of runs) {
    if (!["queued", "running", "waiting"].includes(run.state)) continue;
    const results = run.results || {};
    const left = run.ids.filter((id) => !results[String(id)]);
    const current = run.state === "queued" ? null : (run.job ?? left[0]);
    const asking = run.state === "waiting" && !state.answered.has(`${run.id}:${run.ask}`);
    for (const id of left) {
      const now = id !== current ? "queued" : asking ? "waiting" : "running";
      active.set(id, { state: now, run });
    }
  }
  return active;
}

// A run the open review just started for its job (one not among the known run ids): when it
// ended before the page ever saw it run, refreshRuns never sees it end, so say how it went
// here all the same, as tellEnded does for one it saw end.
async function tellIfEnded(r, what, known) {
  if (state.review !== r || state.active.has(r.id)) return;
  const ended = state.runs.find((x) => x.what === what && x.ids.includes(r.id) && !known.has(x.id));
  if (ended) await tellEnded(r.id, ended.id);
}

// A job's run has finished with it: say how it went.
async function tellEnded(id, runId) {
  const run = state.runs.find((r) => r.id === runId);
  if (!run) return;
  const result = (run.results || {})[String(id)];
  const why = (result && result.message) || run.error || "the run stopped before it finished";
  if (run.what === "form") {
    await tellFormRead(id, Boolean(result && result.state === "read"), why);
    return;
  }
  if (run.what === "revise") {
    const made = result && ["revised", "added"].includes(result.state);
    const r = state.review;
    if (r && r.id === id && r.adding) {
      // A piece the form also asked for: say how it went, and show it once it's written.
      const added = r.adding;
      const what = addedWhat(added);
      r.adding = null;
      r.done = made ? `Added your ${what}: the preview shows ${added.more || added.piece === "references" ? "them" : "it"}` : null;
      if (made) r.piece = added.piece;
      const error = $("#review-add-error");
      error.textContent = made ? "" : `Couldn't add your ${what}: ${why}`;
      error.hidden = made;
      await reloadReview();
    } else if (r && r.id === id) {
      // The review is open over the page's banner: say how it went inside it.
      r.done = made ? "Made your change: the preview shows it" : null;
      const error = $("#review-error");
      error.textContent = made ? "" : `Couldn't make your change: ${why}`;
      error.hidden = made;
      await reloadReview();
    } else if (made) toast(`Made your change to #${id}'s packet`);
    else showError(`Couldn't change #${id}'s packet: ${why}`);
    return;
  }
  // A review open on the packet a build may have rewritten shows it as it is now.
  if (state.review && state.review.id === id) {
    state.review.done = null; // what it said of an earlier change is no longer what it shows
    await reloadReview();
  }
  const unread = (run.unread || {})[String(id)];
  if (result && result.state === "built" && unread) {
    showError(
      `#${id}'s packet is ready, but the form at its apply link couldn't be read: ${unread}. ` +
        "Open the form, and add anything it asks for in Review.",
    );
  } else if (result && result.state === "built") toast(`#${id}'s packet is ready: press Review to check it`);
  else if (result && result.state === "skipped") toast(`Skipped #${id}: ${result.message}`);
  else if (result || run.state === "failed") showError(`Couldn't build #${id}'s packet: ${why}`);
}

function activeKey(active) {
  return JSON.stringify([...active].map(([id, a]) => [id, a.state, a.run.step, a.run.ask]));
}

async function refreshRuns() {
  if (state.locked) return;
  const data = await readLatest(runsSeen, () => api("/api/runs"));
  if (!data) return; // the page already shows newer runs than this answer's
  const { runs } = data;
  const before = state.active;
  const active = activeJobs(runs);
  state.runs = runs;
  state.active = active;
  for (const [id, a] of active) {
    const was = before.get(id);
    if (a.state === "waiting" && !(was && was.state === "waiting" && was.run.ask === a.run.ask)) {
      toast(`#${id}: the AI has questions for you. Press Answer questions in its row.`);
    }
  }
  const q = state.questions;
  if (q && !(active.get(q.id) && active.get(q.id).state === "waiting")) closeQuestions();
  const ended = [...before.keys()].filter((id) => !active.has(id));
  if (ended.length) await loadJobs(); // a build ended: its job may be ready now
  else if (activeKey(before) !== activeKey(active)) renderGrid();
  for (const id of ended) await tellEnded(id, before.get(id).run.id);
  renderReviewBusy();
}

let pollTimer;
function schedulePoll() {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(async () => {
    try {
      await Promise.all([refreshRuns(), refreshScan(), refreshDiscover(), loadCompanies()]);
    } catch (e) {
      if (e.status === 401) return; // signed out: api opened the sign-in page
      // the server may be restarting; try again next time
    }
    schedulePoll();
  }, state.active.size || companiesBusy() || discoverBusy() ? POLL_ACTIVE : POLL_IDLE);
}

// --- the Companies tab: the companies your profile picked, edited in place ---

// How a company stands (the server's status word): a label and its badge's look.
const COMPANY_STATUS = {
  unchecked: ["Unchecked", "skipped"],
  queued: ["Queued", "queued"],
  scanning: ["Scanning…", "running"],
  scanned: ["Scanned", "done"],
  no_board: ["No job board", "skipped"],
  failed: ["Scan failed", "failed"],
  not_scanned: ["Not scanned yet", "idle"],
  unlisted: ["Not on your list", "idle"],
};
const COMPANY_BUSY = new Set(["queued", "scanning"]);

function companyKey(name) {
  return String(name || "").replace(/\s+/g, " ").trim().toLowerCase();
}

function companiesBusy() {
  return state.companies.some((c) => COMPANY_BUSY.has(c.status));
}

// What a company's status adds: its last scan's message, else what it means, and when.
function companyDetail(c) {
  const when = c.scanned_at ? new Date(c.scanned_at * 1000).toLocaleDateString() : "";
  const what =
    c.message ||
    (c.status === "unchecked" ? "skipped in scans; its jobs are hidden from Jobs" : "") ||
    (c.status === "unlisted" ? "found in your jobs; add it to scan it" : "") ||
    (c.status === "scanned" && !c.scanned_at && c.last_found ? `jobs found ${c.last_found}` : "");
  return [what, when].filter(Boolean).join(" · ");
}

function renderCompanies() {
  // A redraw while you type a note would lose it: wait until you leave the box. A ticked
  // checkbox keeps focus but holds nothing to lose, so its row redraws at once.
  const focus = document.activeElement;
  const typing = focus && focus.closest && focus.tagName === "TEXTAREA" && focus.closest("#company-list");
  if (typing) {
    state.companiesStale = true;
    return;
  }
  state.companiesStale = false;
  const q = state.companyQuery.trim().toLowerCase();
  const shown = state.companies.filter(
    (c) => !q || [c.name, c.type, c.why, c.notes, c.careers].some((v) => String(v || "").toLowerCase().includes(q)),
  );
  // By name, with the ones that aren't on the list after them.
  const unlisted = (c) => Number(c.listed === false);
  shown.sort(
    (a, b) =>
      unlisted(a) - unlisted(b) || a.name.localeCompare(b.name, undefined, { sensitivity: "base", numeric: true }),
  );
  const rows = shown.map(companyRow);
  if (!rows.length) {
    const text = state.companies.length
      ? "No companies match this filter."
      : "No companies yet: add one above, or pick them in your Profile.";
    rows.push(el("tr", {}, el("td", { class: "empty", colspan: 8, text })));
  }
  $("#company-list").replaceChildren(...rows);
  showCompanyWidths();
  const checked = state.companies.filter((c) => c.selected).length;
  const total = plural(state.companies.length, "company", "companies");
  $("#companies-status").textContent =
    (shown.length === state.companies.length ? total : `${shown.length} of ${total} shown`) + ` · ${checked} checked`;
  $("#companies-count").textContent = state.companies.length ? String(state.companies.length) : "";
}

// One column's cells in the Companies table, its header first. The header (index.html) names each
// column's key, in the order companyRow draws them.
function companyCells(key) {
  const heads = [...document.querySelectorAll("#company-grid thead th")];
  const at = heads.findIndex((th) => th.dataset.key === key);
  if (at < 0) return [];
  const rows = [...document.querySelectorAll("#company-list tr[data-company]")];
  return [heads[at], ...rows.map((tr) => tr.children[at])];
}

// Draw every column at the width the person gave it.
function showCompanyWidths() {
  for (const th of document.querySelectorAll("#company-grid thead th")) {
    const { key } = th.dataset;
    showWidth(key, (state.companyWidths || {})[key], COMPANIES_TABLE);
  }
}

// The account's own widths, from the first load: only then can its columns be resized, since a
// save replaces every width kept.
function startCompanyWidths(widths) {
  if (state.companyWidths) return;
  state.companyWidths = { ...widths };
  for (const th of document.querySelectorAll("#company-grid thead th")) {
    th.append(columnHandle(th.dataset.key, th.textContent.trim() || "the buttons", COMPANIES_TABLE));
  }
}

function companyRow(c) {
  const [label, look] = COMPANY_STATUS[c.status] || [c.status, "queued"];
  const detail = companyDetail(c);
  const name = WEB_LINK.test(c.careers || "")
    ? el("a", { href: c.careers, target: "_blank", rel: "noopener noreferrer", title: "Open its careers page", text: c.name })
    : c.name;
  const notes = el("textarea", {
    class: "company-notes",
    rows: 1,
    maxlength: 4000,
    "aria-label": `Notes on ${c.name}`,
    placeholder: "Add a note…",
    onchange: (e) => companyChange("/api/companies/notes", { name: c.name, notes: e.target.value }, `Saved your notes on ${c.name}`, false),
    onblur: () => state.companiesStale && setTimeout(renderCompanies, 0),
  });
  notes.value = c.notes || "";
  const buttons = [];
  if (c.listed === false) {
    buttons.push(
      el("button", {
        type: "button",
        class: "add-to-list",
        title: "Add it to your companies, checked, and scan it",
        text: "Add to list",
        onclick: () =>
          companyChange("/api/companies/add", { name: c.name }, (d) =>
            d.added
              ? `Added ${c.name}` + (d.queued && d.queued.length ? ": scanning it for jobs now" : "")
              : `${c.name} was already listed: it is checked now`,
          ),
      }),
    );
  }
  if (c.selected && state.canRescan) {
    buttons.push(
      el("button", {
        type: "button",
        class: "rescan",
        disabled: COMPANY_BUSY.has(c.status),
        title: "Scan its careers site for jobs again now",
        text: "Rescan",
        onclick: () => rescanCompany(c),
      }),
    );
    buttons.push(
      el("button", {
        type: "button",
        class: "refresh-company",
        disabled: COMPANY_BUSY.has(c.status),
        title: "Refresh this company's jobs",
        text: "Refresh",
        onclick: () => refreshCompany(c),
      }),
    );
  }
  buttons.push(
    el("button", {
      type: "button",
      class: "remove",
      title: c.listed === false ? "Delete its untouched jobs and notes" : "Take it off your companies for good",
      text: "Remove",
      onclick: () => removeCompany(c),
    }),
  );
  return el(
    "tr",
    { "data-company": companyKey(c.name), class: c.selected || c.listed === false ? undefined : "dim" },
    el(
      "td",
      { class: "center" },
      c.listed === false
        ? null
        : el("input", {
            type: "checkbox",
            checked: c.selected,
            "aria-label": `Scan ${c.name} and show its jobs`,
            title: c.selected ? "Untick to skip it in scans and hide its jobs" : "Tick to scan it and show its jobs",
            onchange: (e) => {
              const on = e.target.checked;
              const what = on ? "checked: its jobs show on Jobs again" : "unchecked: its jobs are hidden from Jobs";
              companyChange("/api/companies/select", { name: c.name, selected: on }, `${c.name} ${what}`);
            },
          }),
    ),
    el("td", { class: "c-title" }, name, c.custom ? el("span", { class: "muted small", text: " (added by you)" }) : null),
    el(
      "td",
      { class: "company-status" },
      el("span", { class: `badge ${look}`, text: label }),
      detail ? el("span", { class: "muted small", text: ` ${detail}` }) : null,
      boardLine(c),
      leftOutLine(c),
      skippedLine(c),
    ),
    el("td", { class: "num", title: c.jobs ? `${c.new_jobs} new` : undefined, text: String(c.jobs) }),
    el("td", { text: c.type || "" }),
    el("td", { class: "c-why", text: c.why || "" }),
    el("td", { class: "c-notes" }, notes),
    el("td", { class: "actions" }, el("div", { class: "row-actions" }, buttons)),
  );
}

// --- a company's job board link, added in place ---

// The row's line under its status when its last scan found no job board, or failed (its link may
// be the wrong one): a button that asks for the link.
function boardLine(c) {
  if (c.status !== "no_board" && c.status !== "failed") return null;
  const label = c.source ? "Change job board link" : "Add job board link";
  return el(
    "div",
    { class: "small" },
    el("button", {
      type: "button",
      class: "link board-link",
      title: "Paste the page that lists its open jobs, and scan it",
      "aria-label": `${label} for ${c.name}`,
      text: label,
      onclick: () => openBoard(c),
    }),
  );
}

let boardFor = ""; // the company the Job board link dialog is open for

function openBoard(c) {
  boardFor = c.name;
  $("#board-title").textContent = `Job board link for ${c.name}`;
  $("#board-url").value = WEB_LINK.test(c.careers || "") ? c.careers : "";
  openDialog($("#board-dialog"));
  $("#board-url").select();
}

async function saveBoard(event) {
  event.preventDefault();
  const url = $("#board-url").value.trim();
  if (!url || $("#board-save").disabled) return;
  const name = boardFor;
  $("#board-save").disabled = true;
  const data = await companyChange(
    "/api/companies/board",
    { name, url },
    (d) => `Saved ${name}'s job board link` + (d.queued && d.queued.length ? ": scanning it for jobs now" : ""),
    false,
  );
  $("#board-save").disabled = false;
  if (data && boardFor === name) closeDialog($("#board-dialog"));
}

// --- the jobs a company's last scan left out for their link (the server's left_out) ---

// Each reason with the jobs left out for it, in the order the scan found them: [[reason, jobs]].
function leftOutGroups(jobs) {
  const groups = new Map();
  for (const j of jobs) {
    if (!groups.has(j.reason)) groups.set(j.reason, []);
    groups.get(j.reason).push(j);
  }
  return [...groups];
}

// The row's line under its status: how many jobs were left out, by reason, and a button that
// lists them. Nothing when the last scan left none out.
function leftOutLine(c) {
  const jobs = Array.isArray(c.left_out) ? c.left_out : [];
  if (!jobs.length) return null;
  const reasons = leftOutGroups(jobs).map(([reason, list]) => `${reason} (${list.length})`);
  return el(
    "div",
    { class: "left-out small" },
    el("button", {
      type: "button",
      class: "link left-out-open",
      title: "See each one, and add any you want anyway",
      text: `${plural(jobs.length, "job")} left out for their link`,
      onclick: () => openLeftOut(c),
    }),
    el("span", { class: "muted", text: reasons.join(", ") }),
  );
}

// The row's line on the matches its last scan skipped because the person removed them, with a
// button that puts them back. Nothing once none of them is removed any more.
function skippedLine(c) {
  const ids = skippedRemoved(c);
  if (!ids.length) return null;
  return el(
    "div",
    { class: "left-out small" },
    el("span", {
      class: "muted",
      text: `${plural(ids.length, "match", "matches")} skipped because you removed ${ids.length === 1 ? "it" : "them"} `,
    }),
    restoreSkippedButton(ids, { "aria-label": `Restore ${plural(ids.length, "skipped job")} at ${c.name}` }),
  );
}

// Why a reason's jobs may still be worth a look, where the reason says so.
const LEFT_OUT_NOTES = {
  "link couldn't be checked":
    "Their pages couldn't be read (some sites turn scans away), so these jobs may still be open: open a link to see for yourself.",
};

function leftOutItem(c, j) {
  const url = String(j.url || "");
  const title = j.title || "Untitled job";
  return el(
    "li",
    {},
    el(
      "span",
      { class: "removed-name" },
      WEB_LINK.test(url)
        ? el("a", { href: url, target: "_blank", rel: "noopener noreferrer", text: title })
        : el("span", { text: title }),
      url ? el("span", { class: "muted small left-out-url", text: url }) : null,
      el("span", { class: "muted small", text: j.reason }),
    ),
    el("button", {
      type: "button",
      class: "restore add-left-out",
      title: "Open Add job with this job filled in",
      "aria-label": `Add ${title} anyway`,
      text: "Add anyway",
      onclick: () => {
        closeDialog($("#left-out-dialog"));
        addJobDialog({ company: c.name, title: j.title, url });
      },
    }),
  );
}

function openLeftOut(c) {
  const jobs = Array.isArray(c.left_out) ? c.left_out : [];
  $("#left-out-title").textContent = `Jobs left out at ${c.name}`;
  $("#left-out-groups").replaceChildren(
    ...leftOutGroups(jobs).flatMap(([reason, list]) => [
      el("h3", { text: `${reason[0].toUpperCase()}${reason.slice(1)} (${list.length})` }),
      LEFT_OUT_NOTES[reason] ? el("p", { class: "muted small", text: LEFT_OUT_NOTES[reason] }) : null,
      el("ul", { class: "removed-list" }, list.map((j) => leftOutItem(c, j))),
    ].filter(Boolean)),
  );
  openDialog($("#left-out-dialog"));
}

// Send one change and show the list the server answers with; reload the jobs it may have
// shown or hidden (jobs: false for a note, which changes none).
async function companyChange(path, body, done, jobs = true) {
  try {
    const began = ++clock;
    const data = await api(path, body);
    let finished = false;
    if (changeAnswered(companiesSeen, began)) finished = showCompanies(data.companies || []);
    else loadCompanies(); // another answer came meanwhile: this list may be older
    if (jobs) changeAnswered(jobsSeen, clock);
    toast(typeof done === "function" ? done(data) : done);
    if (jobs || finished) await loadJobs();
    schedulePoll(); // poll at the busy pace while a company it queued is scanned
    return data;
  } catch (e) {
    const names = body.names || [];
    const several = names.length > 3 ? plural(names.length, "company", "companies") : names.join(", ");
    const target = body.name || body.url || body.careers || several || "companies";
    showError(`Couldn't change ${target}: ${e.message}`);
    renderCompanies(); // the box or note back as the server has it
    return null;
  }
}

function rescanCompany(c) {
  companyChange("/api/companies/rescan", { names: [c.name] }, `Rescanning ${c.name} for jobs`, false);
}

function refreshCompany(c) {
  companyChange("/api/companies/refresh", { name: c.name }, `Refreshing ${c.name} for jobs`, false);
}

function refreshCheckedCompanies() {
  return companyChange(
    "/api/companies/refresh",
    { all: true },
    "Refreshing checked companies in the background",
    false,
  );
}

function removeCompany(c) {
  const jobs = c.untouched_jobs ? ` Its ${plural(c.untouched_jobs, "untouched job")} will be deleted;` : "";
  const ok = window.confirm(
    `Remove ${c.name}${c.listed === false ? "" : " from your companies"}?${jobs} jobs you've built, applied to, moved on, corrected or added your own details to stay. ` +
      "This can't be undone, but you can add the company again.",
  );
  if (!ok) return;
  companyChange(
    "/api/companies/remove",
    { name: c.name },
    (d) => `Removed ${c.name}: ${plural(d.deleted_jobs || 0, "job")} deleted, ${d.kept_jobs || 0} kept`,
  );
}

async function addCompany(event) {
  event.preventDefault();
  const name = $("#company-add-name").value.trim();
  const careers = $("#company-add-careers").value.trim();
  if (!name && !careers) return;
  const data = await companyChange("/api/companies/add", { name, careers }, (d) => {
    const label = (d.company && d.company.name) || name || careers;
    return d.added
      ? `Added ${label}` + (d.queued && d.queued.length ? ": scanning it for jobs now" : "")
      : `${label} was already listed: it is checked now`;
  });
  if (data) {
    $("#company-add-name").value = "";
    $("#company-add-careers").value = "";
  }
}

// --- Find more companies: the AI's search for ones beyond the page's, to add the ones you pick ---

let moreTimer;
let moreAsked = 0; // only the latest read asked for is shown; a search started or a close ends it

function stopMore() {
  clearTimeout(moreTimer);
  moreAsked += 1;
}

async function openMore() {
  state.more = null;
  openDialog($("#more-dialog"));
  showAiSetup("more-ai-setup", state.ai ? "" : "Finding more companies needs AI: connect yours first.");
  renderMore();
  await refreshMore();
}

function closeMore() {
  stopMore();
  closeDialog($("#more-dialog"));
}

function followMore() {
  if (state.more.state === "running" && $("#more-dialog").hasAttribute("open")) {
    moreTimer = setTimeout(refreshMore, POLL_ACTIVE);
  }
}

// The search as the server has it now; while it runs and the dialog is open, again shortly. A
// read that fails is asked again a few times (failed: how many just did, in a row).
async function refreshMore(failed = 0) {
  stopMore();
  const asked = moreAsked;
  try {
    const more = await api("/api/companies/more");
    if (asked !== moreAsked) return;
    state.more = more;
  } catch (e) {
    if (asked !== moreAsked) return;
    if (pollAgain(e, failed)) {
      moreTimer = setTimeout(() => refreshMore(failed + 1), retryWait(POLL_ACTIVE, failed));
      return;
    }
    const companies = state.more ? state.more.companies : [];
    state.more = { state: "failed", error: e.message, companies }; // so it can be started again
  }
  renderMore();
  followMore();
}

async function startMore(event) {
  event.preventDefault();
  if (!state.ai || (state.more && state.more.state === "running")) return;
  stopMore();
  $("#more-start").disabled = true;
  try {
    state.more = await api("/api/companies/more", { count: Number($("#more-count").value) });
  } catch (e) {
    state.more = { state: "failed", error: e.message, companies: state.more ? state.more.companies : [] };
  }
  stopMore(); // a read asked for before the search started may hold the one before it
  renderMore();
  followMore();
}

function morePicked() {
  const companies = state.more ? state.more.companies : [];
  return companies.map((c) => c.name).filter((name) => !state.moreUnticked.has(companyKey(name)));
}

function moreSummary(more) {
  if (!more) return "Loading…";
  if (more.state === "running") {
    return "Looking for more companies… This can take a few minutes. You can close this and come back.";
  }
  if (more.state === "failed") return more.error || "Couldn't find more companies.";
  if (more.companies.length) {
    return `${plural(more.companies.length, "company", "companies")} found. Untick any you don't want.`;
  }
  return more.state === "done" ? "No companies left to add. Press Find to look for more." : "";
}

function moreItem(c) {
  const key = companyKey(c.name);
  return el(
    "li",
    {},
    el("input", {
      type: "checkbox",
      "data-name": c.name,
      "aria-label": `Add ${c.name}`,
      checked: !state.moreUnticked.has(key),
      onchange: (e) => {
        if (e.target.checked) state.moreUnticked.delete(key);
        else state.moreUnticked.add(key);
        renderMoreAdd();
      },
    }),
    el(
      "span",
      { class: "removed-name" },
      WEB_LINK.test(c.careers || "")
        ? el("a", { href: c.careers, target: "_blank", rel: "noopener noreferrer", title: "Open its careers page", text: c.name })
        : el("span", { text: c.name }),
      el("span", { class: "muted small", text: [c.type, c.why].filter(Boolean).join(" · ") }),
    ),
  );
}

function renderMoreAdd() {
  const n = morePicked().length;
  $("#more-add").disabled = !n;
  $("#more-add").textContent = n ? `Add ${plural(n, "company", "companies")}` : "Add companies";
}

function renderMore() {
  const more = state.more;
  $("#more-start").disabled = !state.ai || Boolean(more && more.state === "running");
  $("#more-status").textContent = moreSummary(more);
  $("#more-status").className = more && more.state === "failed" ? "survey-error" : "muted";
  const companies = more ? more.companies : [];
  $("#more-list").hidden = !companies.length;
  $("#more-list").replaceChildren(...companies.map(moreItem));
  renderMoreAdd();
}

async function addMore() {
  const names = morePicked();
  if (!names.length) return;
  $("#more-add").disabled = true;
  const data = await companyChange("/api/companies/more/add", { names }, (d) =>
    d.added.length
      ? `Added ${plural(d.added.length, "company", "companies")}` + (d.queued.length ? ": scanning for jobs now" : "")
      : "Those companies were already on your list",
  );
  if (data) {
    stopMore();
    state.more = data.more;
  }
  renderMore();
  if (data && !data.more.companies.length && data.more.state !== "running") closeMore();
  else if (data) followMore();
}

async function loadCompanies() {
  if (state.locked) return;
  let data;
  try {
    data = await readLatest(companiesSeen, () => api("/api/companies"));
  } catch (e) {
    showError(`Couldn't load your companies: ${e.message}`);
    return;
  }
  if (!data) return;
  state.canRescan = data.can_rescan !== false;
  startCompanyWidths(data.widths);
  if (showCompanies(data.companies || [])) await loadJobs();
}

// Show the server's companies. True when one that was being scanned is done: the jobs it found
// go on the Jobs tab.
function showCompanies(companies) {
  const wasBusy = new Set(state.companies.filter((c) => COMPANY_BUSY.has(c.status)).map((c) => companyKey(c.name)));
  state.companies = companies;
  renderCompanies();
  renderScanSummary(); // its restore button is for the jobs still removed
  return companies.some((c) => wasBusy.has(companyKey(c.name)) && !COMPANY_BUSY.has(c.status));
}

// --- Interview Prep: each tracked job's stage, upcoming interviews, the interviews it has had
// and practice questions and advice (interview_api.py's endpoints). Every job, interview and AI
// text goes in as text (el's text, textContent), never as markup.

const STAGES = ["applied", "screening", "interviewing", "offer", "rejected", "withdrawn"];
const AI_SETUP_REQUIRED = "ai_setup_required"; // interview_api.SETUP_REQUIRED
const UPCOMING_FIELDS = [
  ["scheduled_at", "Date and time"],
  ["round", "Round"],
  ["format", "Format"],
  ["interviewer", "Interviewer"],
  ["notes", "Notes"],
];
const PRIOR_FIELDS = [
  ["occurred_at", "Date"],
  ["outcome", "Outcome"],
  ["round", "Round"],
  ["interviewer", "Interviewer"],
  ["notes", "Notes"],
];
const FIELD_HINTS = {
  round: "e.g. Phone screen, Onsite",
  format: "e.g. Video call, In person",
  interviewer: "Who you'll meet",
  outcome: "e.g. Moved on, Offer, No",
};

function stageLabel(stage) {
  return stage ? stage[0].toUpperCase() + stage.slice(1) : "Not set";
}

// An interview's stored date or date and time ("2026-12-20T14:30:00") as it reads on the page.
function interviewWhen(value) {
  const m = /^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}))?/.exec(String(value || ""));
  if (!m) return String(value || "");
  return m[2] && m[2] !== "00:00" ? `${m[1]} ${m[2]}` : m[1];
}

// The same value for a date-and-time box ("YYYY-MM-DDTHH:MM").
function localInput(value) {
  const m = /^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}))?/.exec(String(value || ""));
  return m ? `${m[1]}T${m[2] || "00:00"}` : "";
}

// Interviews in time order. A time with no UTC offset is read as UTC and a date alone as its
// midnight, whatever zone the browser is in: the order db.py's _interview_order gives the store.
function chronological(rows, key) {
  const at = (row) => {
    const m = /^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}(?::\d{2})?)([+-]\d{2}:\d{2})?)?/.exec(String(row[key] || ""));
    return m ? Date.parse(`${m[1]}T${m[2] || "00:00"}${m[3] || "Z"}`) : -Infinity;
  };
  return [...rows].sort((a, b) => at(a) - at(b) || a.id - b.id);
}

function jobName(job) {
  return `#${job.id} ${job.company} — ${job.title}`;
}

async function loadInterviews() {
  if (state.locked) return;
  try {
    const data = await readLatest(interviewsSeen, () => api("/api/interviews"));
    if (!data) return;
    state.interviews.stages = data.stages && data.stages.length ? data.stages : STAGES;
    state.interviews.jobs = data.jobs || [];
    state.interviews.others = data.others || [];
  } catch (e) {
    showError(`Couldn't load your interviews: ${e.message}`);
    return;
  }
  renderInterviews();
}

function renderInterviews() {
  const iv = state.interviews;
  const pick = $("#interview-track-job");
  const stagePick = $("#interview-track-stage");
  const picked = iv.others.some((job) => String(job.id) === pick.value) ? [pick.value, stagePick.value] : null;
  pick.replaceChildren(
    el("option", { value: "", text: iv.others.length ? "Pick a job to track…" : "Every job is tracked" }),
    ...iv.others.map((job) => el("option", { value: job.id, text: jobName(job) })),
  );
  pick.value = picked ? picked[0] : "";
  $("#interview-track").disabled = !iv.others.length;
  stagePick.replaceChildren(...iv.stages.map((s) => el("option", { value: s, text: stageLabel(s) })));
  if (picked && iv.stages.includes(picked[1])) stagePick.value = picked[1];
  $("#interviews-empty").hidden = iv.jobs.length > 0;
  const list = $("#interview-list");
  const focus = document.activeElement;
  const again = list.contains(focus) ? sameControl(list, focus) : null;
  redrawAround(list, el("div", {}, ...iv.jobs.map(interviewCard)));
  if (again && document.activeElement !== focus) again()?.focus();
}

// Give shown the children of fresh, leaving in place each form and "add" section it already has
// (matched by data-keep, as are the elements around them): what has been typed, the caret and
// the focus stay as they are, since the boxes never leave the page.
function redrawAround(shown, fresh) {
  const kept = new Map([...shown.children].filter((c) => c.dataset.keep).map((c) => [c.dataset.keep, c]));
  const next = [...fresh.children].map((child) => {
    const was = kept.get(child.dataset.keep);
    if (!was) return child;
    if (!was.closest("form, details")) redrawAround(was, child);
    return was;
  });
  for (const child of [...shown.children]) if (!next.includes(child)) child.remove();
  next.forEach((child, i) => {
    if (shown.children[i] !== child) shown.insertBefore(child, shown.children[i] || null);
  });
}

// Finds, after a redraw, the control that had the focus: itself if it is still shown, else the
// one drawn in its place (its job's or interview's control of that class).
function sameControl(list, control) {
  const job = control.closest("article")?.getAttribute("data-id");
  const interview = control.closest("li")?.getAttribute("data-interview");
  return () => {
    if (list.contains(control)) return control;
    const card = list.querySelector(`article[data-id="${job}"]`);
    const within = interview ? card?.querySelector(`li[data-interview="${interview}"]`) : card;
    return within?.querySelector(`${control.tagName}[class="${control.className}"]`);
  };
}

// Empty and close the "add" section a form was just saved from: the redraw puts a new one there.
function clearSaved(form) {
  delete form.closest("details").dataset.keep;
  renderInterviews();
}

function interviewCard(job) {
  return el(
    "article",
    { class: "interview-job", "data-id": job.id, "data-keep": `job-${job.id}` },
    el(
      "header",
      { class: "interview-job-head" },
      el("h3", { text: `${job.company} — ${job.title}` }),
      el("label", { class: "interview-stage" }, el("span", { text: "Stage" }), stagePicker(job)),
    ),
    el(
      "div",
      { class: "interview-columns", "data-keep": "columns" },
      upcomingSection(job),
      priorSection(job),
    ),
    prepSection(job),
  );
}

function stagePicker(job) {
  const select = el(
    "select",
    { class: "stage-picker", "aria-label": `Stage of ${jobName(job)}` },
    job.stage ? null : el("option", { value: "", text: "Not set" }),
    ...state.interviews.stages.map((s) => el("option", { value: s, text: stageLabel(s) })),
  );
  select.value = job.stage || "";
  select.addEventListener("change", () => saveStage(job, select.value));
  return select;
}

async function saveStage(job, stage) {
  try {
    const data = await api("/api/interviews/stage", { job_id: job.id, stage });
    changeAnswered(interviewsSeen, clock);
    job.stage = data.stage;
    toast(`${jobName(job)} is at ${stageLabel(data.stage)}`);
  } catch (e) {
    showError(`Couldn't set the stage: ${e.message}`);
  }
  await loadInterviews();
}

async function trackJob(event) {
  event.preventDefault();
  const id = Number($("#interview-track-job").value);
  if (!id) return;
  const job = state.interviews.others.find((j) => j.id === id) || { id, company: "", title: "" };
  await saveStage(job, $("#interview-track-stage").value);
}

// A form of labeled boxes, one per field ([key, label]), filled from values; send gets what
// was typed ({key: text}) and the form, and the button is off until it is done, so pressing
// twice saves once.
function interviewForm(kind, fields, values, submitText, send, cancel) {
  const boxes = {};
  const rows = fields.map(([key, label]) => {
    let box;
    if (key === "notes") box = el("textarea", { rows: 2, maxlength: 2000 });
    else if (key === "scheduled_at") box = el("input", { type: "datetime-local", required: true });
    else if (key === "occurred_at") box = el("input", { type: "date", required: true });
    else box = el("input", { type: "text", maxlength: 200, placeholder: FIELD_HINTS[key] });
    box.setAttribute("data-field", key);
    box.value = key === "scheduled_at" ? localInput(values[key]) : String(values[key] || "");
    boxes[key] = box;
    return el("label", { class: `field f-${key}` }, el("span", { text: label }), box);
  });
  const submit = el("button", { type: "submit", class: "primary", text: submitText });
  const form = el(
    "form",
    { class: `interview-form ${kind}`, "data-keep": kind },
    ...rows,
    el(
      "div",
      { class: "interview-form-actions" },
      submit,
      cancel ? el("button", { type: "button", class: "cancel", text: "Cancel", onclick: cancel }) : null,
    ),
  );
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (submit.disabled) return;
    submit.disabled = true;
    try {
      await send(Object.fromEntries(Object.entries(boxes).map(([k, box]) => [k, box.value])), form);
    } finally {
      submit.disabled = false;
    }
  });
  return form;
}

function upcomingSection(job) {
  const rows = chronological(job.upcoming || [], "scheduled_at");
  const editing = state.interviews.editing;
  return el(
    "section",
    { class: "interview-upcoming", "data-keep": "upcoming" },
    el("h4", { text: "Upcoming interviews" }),
    rows.length
      ? el(
          "ul",
          { class: "interview-entries", "data-keep": "entries" },
          ...rows.map((iv) =>
            el(
              "li",
              { class: "interview-entry", "data-interview": iv.id, "data-keep": `interview-${iv.id}` },
              editing === iv.id
                ? interviewForm("edit-upcoming", UPCOMING_FIELDS, iv, "Save", (v) => saveUpcoming(job, iv, v), () => {
                    state.interviews.editing = null;
                    renderInterviews();
                  })
                : [
                    ...interviewLines(iv, iv.scheduled_at),
                    el("button", {
                      type: "button",
                      class: "edit-upcoming",
                      text: "Edit",
                      "aria-label": `Edit the interview on ${interviewWhen(iv.scheduled_at)}`,
                      onclick: () => {
                        state.interviews.editing = iv.id;
                        renderInterviews();
                      },
                    }),
                  ],
            ),
          ),
        )
      : el("p", { class: "muted small", text: "No upcoming interviews." }),
    el(
      "details",
      { class: "interview-add", "data-keep": "add" },
      el("summary", { text: "Add an upcoming interview" }),
      interviewForm("new-upcoming", UPCOMING_FIELDS, {}, "Add interview", (v, form) => saveUpcoming(job, null, v, form)),
    ),
  );
}

// An interview's when, round and format, interviewer, outcome and notes, as lines of text.
function interviewLines(iv, when) {
  const kind = [iv.round, iv.format].filter(Boolean).join(" · ");
  return [
    el("span", { class: "interview-when", text: interviewWhen(when) }),
    kind ? el("span", { class: "interview-kind", text: kind }) : null,
    iv.interviewer ? el("span", { class: "interview-who", text: `Interviewer: ${iv.interviewer}` }) : null,
    iv.outcome ? el("span", { class: "interview-outcome", text: `Outcome: ${iv.outcome}` }) : null,
    iv.notes ? el("p", { class: "interview-notes", text: iv.notes }) : null,
  ];
}

async function saveUpcoming(job, iv, values, form) {
  const path = iv ? "/api/interviews/upcoming/edit" : "/api/interviews/upcoming";
  const body = iv ? { id: iv.id, ...values } : { job_id: job.id, ...values };
  try {
    await api(path, body);
    changeAnswered(interviewsSeen, clock);
    if (!iv) clearSaved(form);
    else if (state.interviews.editing === iv.id) state.interviews.editing = null;
    toast(iv ? "Interview updated" : "Interview added");
  } catch (e) {
    showError(`Couldn't save the interview: ${e.message}`);
    return;
  }
  await loadInterviews();
}

function priorSection(job) {
  const rows = chronological(job.prior || [], "occurred_at");
  return el(
    "section",
    { class: "interview-prior", "data-keep": "prior" },
    el("h4", { text: "Interview history" }),
    rows.length
      ? el(
          "ol",
          { class: "interview-entries interview-history" },
          ...rows.map((iv) => el("li", { class: "interview-entry", "data-interview": iv.id }, ...interviewLines(iv, iv.occurred_at))),
        )
      : el("p", { class: "muted small", text: "No interviews logged yet." }),
    el(
      "details",
      { class: "interview-add", "data-keep": "add" },
      el("summary", { text: "Log an interview you've had" }),
      interviewForm("log-prior", PRIOR_FIELDS, {}, "Log interview", (v, form) => logPrior(job, v, form)),
    ),
  );
}

async function logPrior(job, values, form) {
  try {
    await api("/api/interviews/prior", { job_id: job.id, ...values });
    changeAnswered(interviewsSeen, clock);
    clearSaved(form);
    toast("Interview logged");
  } catch (e) {
    showError(`Couldn't log the interview: ${e.message}`);
    return;
  }
  await loadInterviews();
}

function prepSection(job) {
  const busy = state.interviews.busy.has(job.id);
  const prep = job.prep;
  return el(
    "section",
    { class: "interview-prep" },
    el("h4", { text: "Practice questions and prep advice" }),
    el(
      "div",
      { class: "prep-actions" },
      el("button", {
        type: "button",
        class: "primary prep-generate",
        text: busy ? "Working…" : "Generate",
        title: "Generate practice questions and prep advice for this job",
        disabled: busy || Boolean(prep),
        onclick: () => makePrep(job, false),
      }),
      el("button", {
        type: "button",
        class: "prep-refresh",
        text: "Refresh",
        title: "Ask your AI for new practice questions and advice",
        disabled: busy || !prep,
        onclick: () => makePrep(job, true),
      }),
      prep && prep.generated_at ? el("span", { class: "muted small", text: `Generated ${interviewWhen(prep.generated_at)}` }) : null,
    ),
    prep ? prepBody(prep) : el("p", { class: "muted small", text: "No practice questions yet." }),
  );
}

function prepBody(prep) {
  const questions = prep.questions || [];
  const advice = prep.advice || [];
  return el(
    "div",
    { class: "prep-body" },
    el(
      "ol",
      { class: "prep-questions" },
      ...questions.map((q) =>
        el(
          "li",
          {},
          el("p", { class: "prep-question", text: q.question }),
          q.category ? el("span", { class: "prep-category", text: q.category }) : null,
          q.why ? el("p", { class: "muted small", text: `Why they may ask: ${q.why}` }) : null,
          q.tips ? el("p", { class: "small", text: `Tips: ${q.tips}` }) : null,
        ),
      ),
    ),
    advice.length
      ? el("div", { class: "prep-advice" }, el("h5", { text: "Advice" }), el("ul", {}, ...advice.map((a) => el("li", { text: a }))))
      : null,
  );
}

async function makePrep(job, refresh) {
  const busy = state.interviews.busy;
  if (busy.has(job.id)) return;
  busy.add(job.id);
  renderInterviews();
  try {
    const data = await api(refresh ? "/api/interviews/prep/refresh" : "/api/interviews/prep", { job_id: job.id });
    changeAnswered(interviewsSeen, clock);
    const shown = state.interviews.jobs.find((j) => j.id === job.id);
    if (shown) shown.prep = data.prep;
    showInterviewAiSetup("");
  } catch (e) {
    if (e.code === AI_SETUP_REQUIRED) showInterviewAiSetup(e.message);
    else showError(`Couldn't get practice questions: ${e.message}`);
  } finally {
    busy.delete(job.id);
    renderInterviews();
  }
}

// The "set up your AI" prompt, with the server's reason (message), or hidden with "".
function showInterviewAiSetup(message) {
  $("#interview-ai-setup").hidden = !message;
  $("#interview-ai-setup-text").textContent = message || "";
  $("#interview-ai-setup-open").hidden = Boolean(state.portal); // it opens the Profile's panel
  const link = message && aiSetupLink("", "Open the account page");
  $("#interview-ai-setup-link").replaceChildren(...(link ? [link] : []));
}

// --- wiring ---

// The page's views: Jobs and Companies are tabs, Profile ("setup") and Data are items in the account
// menu. Every button that opens one has data-tab; the shown one is marked selected (a tab) or
// current (a menu item).
function showTab(name) {
  if (state.locked && name !== "setup") return; // nothing to look at before the profile is set up
  for (const button of document.querySelectorAll("[data-tab]")) {
    const on = button.dataset.tab === name;
    if (button.getAttribute("role") === "tab") button.setAttribute("aria-selected", String(on));
    else button.setAttribute("aria-current", on ? "page" : "false");
  }
  for (const section of document.querySelectorAll(".tab")) {
    section.hidden = section.id !== `tab-${name}`;
  }
  if (name === "setup" && state.opened && window.refreshProfile) window.refreshProfile();
  if (name === "companies" && state.opened) loadCompanies();
  if (name === "interviews" && state.opened) loadInterviews();
}

// Hide every view but Profile (back to it), or show them all. onboarding.js calls this with
// whether the profile is set up; the page starts locked, so Jobs, Companies and Data never
// show before it is: not even their buttons.
function lockTabs(locked) {
  state.locked = locked;
  for (const button of document.querySelectorAll("[data-tab]")) {
    button.hidden = locked && button.dataset.tab !== "setup";
  }
  showDownload();
  if (locked) showTab("setup");
  else openJobs();
}

// Load the jobs and their runs and start the polls, once: the first time the page is both started
// and unlocked, whichever comes last.
function openJobs() {
  if (state.opened || state.locked || !state.started) return;
  state.opened = true;
  loadJobs();
  loadCompanies();
  Promise.all([refreshRuns(), refreshScan(), refreshDiscover()]).catch(() => {}).finally(schedulePoll);
}

// The Data page's Download my data shows once the profile is set up and the account has
// something to put in the zip (the server says which in the jobs view's has_data); until then
// the page says there is nothing to download.
function showDownload() {
  const ready = !state.locked && state.hasData;
  $("#download-data").hidden = !ready;
  $("#no-data").hidden = ready;
}

// --- the account menu: the profile picture at the top right opens Profile, Data and Sign out ---

function menuItems() {
  return [...document.querySelectorAll("#account-menu [role=menuitem]")].filter((item) => !item.hidden);
}

function openMenu() {
  $("#account-menu").hidden = false;
  $("#account-button").setAttribute("aria-expanded", "true");
  const first = menuItems()[0];
  if (first) first.focus();
}

// Close the menu; back: put the keyboard back on the profile picture.
function closeMenu(back = false) {
  if ($("#account-menu").hidden) return;
  $("#account-menu").hidden = true;
  $("#account-button").setAttribute("aria-expanded", "false");
  if (back) $("#account-button").focus();
}

function wireMenu() {
  const button = $("#account-button");
  const menu = $("#account-menu");
  const report = $("#menu-report-bug");
  report.href = REPORT_BUG_URL;
  report.hidden = false;
  report.addEventListener("click", () => closeMenu());
  button.addEventListener("click", () => (menu.hidden ? openMenu() : closeMenu()));
  for (const item of document.querySelectorAll("[data-tab]")) {
    if (item.getAttribute("role") !== "menuitem") continue;
    item.addEventListener("click", () => {
      showTab(item.dataset.tab);
      closeMenu();
    });
  }
  menu.addEventListener("keydown", (e) => {
    const items = menuItems();
    const at = items.indexOf(document.activeElement);
    const moves = { ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: items.length - 1 };
    if (e.key === "Escape") {
      e.preventDefault();
      closeMenu(true);
    } else if (e.key === "Tab") {
      closeMenu();
    } else if (e.key in moves && items.length) {
      e.preventDefault();
      items[(moves[e.key] + items.length) % items.length].focus();
    }
  });
  document.addEventListener("click", (e) => {
    if (!$("#account").contains(e.target)) closeMenu();
  });
}

// On a server with accounts of its own (auth.provider "app"), the menu offers the Account page,
// and Sign out ends this browser's session there and goes back to the sign-in page. A refused
// one (a page opened before the server restarted has an old token) stays here and says so.
// Behind Cloudflare Access, Sign out stays Access's own logout link.
function wireSignIn(auth) {
  if (auth.provider !== "app") return;
  $("#menu-account").hidden = false;
  $("#menu-sign-out").addEventListener("click", async (e) => {
    e.preventDefault();
    try {
      await api("/api/auth/signout", {});
    } catch (err) {
      if (err.status === 401) return; // signed out already: api opened the sign-in page
      showError("Sign out didn't work, so you may still be signed in. Reload the page and try again.");
      return;
    }
    location.assign("/signin");
  });
}

// The setup survey's company pull, still adding jobs: onboarding.js hands over each snapshot
// as {done, total, jobs} (companies checked, companies in all, jobs saved so far), or null
// once there is no pull running. The Jobs tab says how far it has got, and an empty table
// says jobs are on their way rather than pointing at Scan.
function showPullProgress(progress) {
  state.pull = progress || null;
  const line = $("#pull-progress");
  if (line) {
    line.hidden = !state.pull;
    line.textContent = state.pull
      ? `Checking your companies: ${state.pull.done} of ${state.pull.total}, ${plural(state.pull.jobs, "job")} so far`
      : "";
  }
  if (state.columns.length && !state.jobs.length) renderGrid(); // the empty table's text; not before jobs load
}

window.showTab = showTab;
window.lockTabs = lockTabs;
window.showPullProgress = showPullProgress;

function wire() {
  for (const button of document.querySelectorAll("[role=tab]")) {
    button.addEventListener("click", () => showTab(button.dataset.tab));
  }
  wireMenu();
  $("#banner-close").addEventListener("click", () => ($("#banner").hidden = true));
  for (const id of DIALOGS) $(id).addEventListener("close", returnBanner);
  let searchTimer;
  $("#search").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.query = e.target.value;
      renderGrid();
    }, 120);
  });
  $("#show-filtered").addEventListener("change", (e) => {
    state.showFiltered = e.target.checked;
    renderGrid();
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest("#col-help")) closeHelp();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeHelp();
  });
  $("#grid-wrap").addEventListener("scroll", closeHelp);
  $("#refresh").addEventListener("click", () => {
    loadJobs();
    refreshRuns().catch(() => {});
    refreshScan().catch(() => {});
    refreshDiscover().catch(() => {});
  });
  $("#discover-jobs").addEventListener("click", openDiscoverDialog);
  $("#discover-cancel").addEventListener("click", closeDiscoverDialog);
  $("#discover-form").addEventListener("submit", startDiscover);
  $("#scan-selected").addEventListener("click", () => scanSelected().catch(() => {}));
  $("#refresh-checked-companies").addEventListener("click", () => refreshCheckedCompanies());
  $("#company-add-form").addEventListener("submit", addCompany);
  $("#find-more").addEventListener("click", () => openMore());
  $("#more-form").addEventListener("submit", startMore);
  $("#more-add").addEventListener("click", () => addMore());
  $("#more-close").addEventListener("click", closeMore);
  $("#more-dialog").addEventListener("close", stopMore);
  $("#companies-refresh").addEventListener("click", () => loadCompanies());
  $("#interview-track-form").addEventListener("submit", trackJob);
  $("#interviews-refresh").addEventListener("click", () => loadInterviews());
  $("#interview-ai-setup-open").addEventListener("click", () => showTab("setup"));
  let companyTimer;
  $("#company-search").addEventListener("input", (e) => {
    clearTimeout(companyTimer);
    companyTimer = setTimeout(() => {
      state.companyQuery = e.target.value;
      renderCompanies();
    }, 120);
  });
  $("#add-job").addEventListener("click", () => addJobDialog());
  $("#add-job-cancel").addEventListener("click", closeAddJobDialog);
  $("#questions-form").addEventListener("submit", (e) => {
    e.preventDefault();
    sendAnswers(false);
  });
  $("#questions-skip").addEventListener("click", () => sendAnswers(true));
  $("#questions-later").addEventListener("click", closeQuestions);
  $("#questions-dialog").addEventListener("close", () => (state.questions = null));
  $("#review-form").addEventListener("submit", revisePiece);
  $("#review-approve").addEventListener("click", approvePacket);
  $("#packet-revise-form").addEventListener("submit", revisePacket);
  $("#packet-upload").addEventListener("change", (event) => {
    const input = event.target;
    const file = input.files && input.files[0];
    if (file) uploadResume(file);
    input.value = ""; // the same file can be chosen again
  });
  $("#packet-source").addEventListener("change", () => state.review && renderPacketBuild(state.review));
  $("#packet-generate").addEventListener("click", buildPacket);
  $("#packet-question-add").addEventListener("click", addPacketQuestion);
  $("#packet-question-new").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      addPacketQuestion();
    }
  });
  $("#packet-answer").addEventListener("click", answerQuestions);
  $("#review-undo").addEventListener("click", undoPiece);
  $("#review-replace-file").addEventListener("change", (event) => {
    const input = event.target;
    replacePiece(input.files && input.files[0]);
    input.value = ""; // the same file can be chosen again
  });
  $("#review-remove").addEventListener("click", removePiece);
  $("#review-add-form").addEventListener("submit", addPiece);
  $("#review-add-piece").addEventListener("change", (e) => {
    if (!state.review) return;
    state.review.addPiece = e.target.value;
    $("#review-add-error").hidden = true;
    fillAddDetails(state.review);
    renderAddDetails();
  });
  $("#review-add-check").addEventListener("click", checkForm);
  $("#review-add-browser").addEventListener("click", readFormInBrowser);
  $("#review-close").addEventListener("click", closeReview);
  $("#review-done").addEventListener("click", closeReview);
  $("#review-applied").addEventListener("click", markReviewedApplied);
  $("#review-with-pdfs").addEventListener("change", (e) => {
    if (!state.review) return;
    state.review.withPdfs = e.target.checked;
    renderReview();
  });
  $("#review-dialog").addEventListener("close", () => (state.review = null));
  $("#add-job-form").addEventListener("submit", addJob);
  $("#apply-form").addEventListener("submit", startApply);
  $("#apply-cancel").addEventListener("click", () => closeDialog($("#apply-dialog")));
  $("#apply-dialog").addEventListener("close", () => (state.applying = null));
  $("#apply-selected").addEventListener("click", () => applyTo(buildableSelected()));
  $("#rebuild-selected").addEventListener("click", () => applyTo(rebuildableSelected(), true));
  $("#apply-essays-only").addEventListener("change", renderApplyMode);
  $("#apply-link").addEventListener("input", applyLinkTyped);
  $("#remove-selected").addEventListener("click", () => removeSelected());
  $("#removed-jobs").addEventListener("click", () => openRemoved());
  $("#restore-selected").addEventListener("click", () => restoreJobs(tickedRemoved()));
  $("#removed-close").addEventListener("click", () => closeDialog($("#removed-dialog")));
  $("#removed-dialog").addEventListener("close", () => (state.removedList = null));
  $("#check-links").addEventListener("click", () => openLinks());
  $("#links-start").addEventListener("click", () => startLinks());
  $("#links-close").addEventListener("click", closeLinks);
  $("#left-out-close").addEventListener("click", () => closeDialog($("#left-out-dialog")));
  $("#links-dialog").addEventListener("close", stopLinks);
  $("#board-form").addEventListener("submit", saveBoard);
  $("#board-cancel").addEventListener("click", () => closeDialog($("#board-dialog")));
  $("#toast-action").addEventListener("click", pressToast);
  $("#order-reset").addEventListener("click", resetOrder);
  $("#cell-reset").addEventListener("click", () => {
    const cell = state.cell;
    const job = cell && state.jobs.find((j) => j.id === cell.id);
    const col = cell && columnOf(cell.key);
    const fields = job && col ? editedFields(job, col.key) : [];
    if (fields.length) unmarkEdited(job, col, fields);
  });
  wireColumnMenu();
  wireCellMenu();
  const grid = $("#grid-wrap");
  wireDrag(grid);
  grid.addEventListener("click", (e) => {
    if (e.target.closest("button, input, select, label")) return;
    const cell = cellAt(e.target); // a link still opens; its cell is selected too
    if (cell) selectCell(cell);
  });
  grid.addEventListener("dblclick", (e) => {
    if (e.target.closest("button, input, select, label, a")) return;
    const cell = cellAt(e.target);
    if (!cell) return;
    selectCell(cell);
    editCell(cell, e.target.closest("td[data-col]"));
  });
  grid.addEventListener("contextmenu", (e) => {
    if (e.target.closest("input, select, textarea, .multi-edit")) return;
    const td = e.target.closest("td[data-col]");
    const cell = td && cellAt(td);
    if (cell) openCellMenu(cell, td, e);
  });
  grid.addEventListener("keydown", (e) => {
    if (e.target.closest("input, button, select")) return;
    const moves = { ArrowUp: [-1, 0], ArrowDown: [1, 0], ArrowLeft: [0, -1], ArrowRight: [0, 1] };
    if (e.altKey && (e.key === "ArrowUp" || e.key === "ArrowDown")) {
      e.preventDefault();
      if (e.shiftKey) resizeSelectedRow(e.key === "ArrowUp" ? -KEY_STEP : KEY_STEP);
      else moveSelectedRow(e.key === "ArrowUp" ? -1 : 1);
    } else if (moves[e.key]) {
      e.preventDefault();
      if (e.target !== grid) grid.focus({ preventScroll: true }); // off a link: Enter is the cell's now
      moveCell(...moves[e.key]);
    } else if (e.key === "Enter" && e.target.closest("a")) {
      // the browser follows the link
    } else if (e.key === "Enter" && state.cell && columnOf(state.cell.key)?.edit) {
      e.preventDefault();
      editCell(state.cell);
    } else if (isMenuKey(e) && state.cell) {
      openCellMenu(state.cell, cellElement(state.cell), e);
    }
  });
}

async function start() {
  try {
    const auth = await api("/api/auth/me");
    $("#signed-in-email").textContent = auth.user.email || auth.user.common_name || "";
    wireSignIn(auth);
    wire();
    window.jobPipeline = { scanSelected, loadJobs, loadCompanies, loadInterviews, refreshRuns, refreshScan, refreshDiscover, startDiscover };
    state.ai = auth.ai !== false;
    state.agent = canBuild(auth);
    if (auth.builders) state.builders = auth.builders;
    showCell();
    if (!(await finishSignIn())) loadAiKey();
    state.started = true;
    openJobs(); // now if onboarding.js has already unlocked the page, else when it does
  } catch (e) {
    showError(`Couldn't open the app: ${e.message}`);
  }
}

start();
