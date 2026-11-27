// job-pipeline ui: the Jobs tab, each Apply's progress and questions, and the review of a
// built packet. Job data comes from scraped postings (and the questions and documents from
// an agent that read them), so it is only ever set as text (textContent, attributes), never
// parsed as markup.
"use strict";

const TOKEN = document.querySelector('meta[name="job-pipeline-token"]').getAttribute("content");
const HIDDEN_KEY = "job-pipeline.hidden-columns";
const ORDER_KEY = "job-pipeline.column-order"; // the column keys in the order you put them
const CUSTOM_STATUSES_KEY = "job-pipeline.custom-statuses";
const NUMERIC = new Set(["rank", "id", "effort", "benefits", "growth", "mission", "balance", "essays", "similar_to"]);
const WEB_LINK = /^https?:\/\/\S+$/i;
// What you track yourself, edited in place (status has its own picker); the server checks dates.
const EDITABLE = new Set(["submitted", "network", "interview", "notes"]);
const DATES = new Set(["submitted", "interview"]);
const EDIT_HINT = "Double-click or press Enter to edit";
const POLL_ACTIVE = 2000;
const POLL_IDLE = 10000;

const state = {
  columns: [], // in the order shown: the server's, rearranged as you saved (orderColumns)
  serverColumns: [], // in the server's order, for the Columns menu's Reset
  jobs: [],
  statuses: [],
  ai: true, // whether this account may use AI: the server's, or its own key (Apply builds with it)
  ownKey: false, // whether this server can keep the account's own AI key
  sort: null, // {key, dir: 1 | -1}; null = rank order
  query: "",
  statusFilter: new Set(),
  hideFiltered: false,
  hidden: loadHidden(),
  dragging: null, // the key of the column whose header is being dragged
  selected: new Set(),
  active: new Map(), // job id -> {state: "queued" | "running" | "waiting", run}: its run now
  runs: [], // the account's apply runs, as /api/runs last gave them
  questions: null, // the questions open now: {run, ask, id, boxes}
  answered: new Set(), // "run:ask" rounds sent, which read as running until the run moves on
  review: null, // the packet open for review: {id, data, piece}
  scan: null,
  pull: null, // the setup survey's running company pull: {done, total, jobs}, from onboarding.js
  cell: null, // {id, key}: the selected cell
  visible: [], // jobs shown, in order
  shown: [], // columns shown, in order
  locked: true, // only Profile shows until the profile is set up (onboarding.js unlocks it)
  started: false, // start() has signed in and wired the page
  opened: false, // Jobs and its runs have been loaded and their polls started (openJobs)
  hasData: false, // the account has something for Download my data (the jobs view's has_data)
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

async function api(path, body) {
  const opts =
    body === undefined
      ? {}
      : {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Job-Pipeline-Token": TOKEN },
          body: JSON.stringify(body),
        };
  const resp = await fetch(path, opts);
  let data = {};
  try {
    data = await resp.json();
  } catch {
    // not JSON: the status line says what happened
  }
  if (!resp.ok) throw new Error(data.error || `${resp.status} ${resp.statusText}`);
  return data;
}

function loadHidden() {
  try {
    const list = JSON.parse(localStorage.getItem(HIDDEN_KEY) || "[]");
    return new Set(Array.isArray(list) ? list : []);
  } catch {
    return new Set();
  }
}

function saveHidden() {
  localStorage.setItem(HIDDEN_KEY, JSON.stringify([...state.hidden]));
}

function loadOrder() {
  try {
    const list = JSON.parse(localStorage.getItem(ORDER_KEY) || "[]");
    return Array.isArray(list) ? list.filter((k) => typeof k === "string") : [];
  } catch {
    return [];
  }
}

// The server's columns in the order you saved: the saved columns take the places the server
// gives them, in your order, and a column added since keeps the server's place for it.
function orderColumns(columns) {
  const keys = new Set(columns.map((c) => c.key));
  const saved = loadOrder().filter((k) => keys.has(k));
  const placed = new Set(saved);
  const byKey = new Map(columns.map((c) => [c.key, c]));
  let next = 0;
  return columns.map((c) => (placed.has(c.key) ? byKey.get(saved[next++]) : c));
}

// Swap two columns (shown or hidden), save the order and redraw the table and the menu.
function swapColumns(a, b) {
  const i = state.columns.findIndex((c) => c.key === a);
  const j = state.columns.findIndex((c) => c.key === b);
  if (i < 0 || j < 0 || i === j) return;
  const cols = [...state.columns];
  [cols[i], cols[j]] = [cols[j], cols[i]];
  state.columns = cols;
  localStorage.setItem(ORDER_KEY, JSON.stringify(cols.map((c) => c.key)));
  renderColumnToggles();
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

function showError(message) {
  $("#banner-text").textContent = message;
  $("#banner").hidden = false;
}

let toastTimer;
function toast(message) {
  const box = $("#toast");
  box.textContent = message;
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (box.hidden = true), 4000);
}

function letter(i) {
  let s = "";
  for (let n = i + 1; n > 0; n = Math.floor((n - 1) / 26)) {
    s = String.fromCharCode(65 + ((n - 1) % 26)) + s;
  }
  return s;
}

function plural(n, one, many = one + "s") {
  return `${n} ${n === 1 ? one : many}`;
}

// --- cell values ---

function variantText(v, withLink) {
  const parts = [v.title, v.location];
  if (withLink) parts.push(v.url);
  return parts.filter(Boolean).join(" — ") || v.url || "";
}

function display(job, key, full = false) {
  const v = job[key];
  switch (key) {
    case "locations":
    case "countries":
      return (v || []).join("; ");
    case "variants":
      return (v || []).map((x) => variantText(x, full)).join("; ");
    case "form_read":
      return v ? "Yes" : "No";
    case "essays":
      return job.form_read ? String(v ?? "") : "";
    case "benefits": // kinds of benefit the posting lists; blank when it lists none
    case "growth": // kinds of career-growth signal it lists; blank when it lists none
    case "mission": // fit with the person's causes, 1-5; blank when there is no signal
      return v ? String(v) : "";
    case "balance": // signals for minus against work-life balance; blank when there are none
      return v > 0 ? `+${v}` : v ? String(v) : "";
    case "similar_to":
      return v ? `#${v}` : "";
  }
  if (v === null || v === undefined) return "";
  if (typeof v === "object") return JSON.stringify(v);
  return String(v);
}

function sortValue(job, key) {
  if (key === "pay") return job.pay_sort ?? null; // annual USD minimum; other pay sorts last
  if (key === "where") return job.where_sort ?? null; // best place first, as the location rank key
  if (key === "essays") return job.form_read ? job.essays : null;
  if (["benefits", "growth", "mission"].includes(key)) return job[key] || null; // no signal sorts last
  if (key === "culture") return job.culture_sort ?? null; // the score; the cell shows its label
  if (key === "stability") return job.stability_sort ?? null; // stable first; blank sorts last
  if (key === "title_fit") return job.title_fit_sort ?? null; // your title order, not A to Z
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

function canSelect(job) {
  return state.ai && job.can_apply && !state.active.has(job.id);
}

// --- the Jobs tab ---

function visibleJobs() {
  const q = state.query.trim().toLowerCase();
  let rows = state.jobs.filter(
    (j) =>
      (state.statusFilter.size === 0 || state.statusFilter.has(j.status)) &&
      (!state.hideFiltered || !j.filtered) &&
      (!q || state.columns.some((c) => display(j, c.key, true).toLowerCase().includes(q))),
  );
  if (state.sort) rows = [...rows].sort(compare);
  return rows;
}

function renderGrid() {
  state.shown = state.columns.filter((c) => !state.hidden.has(c.key));
  state.visible = visibleJobs();
  const cols = state.shown;
  const letters = el(
    "tr",
    { class: "letters" },
    el("th", { class: "corner sticky-0" }),
    el("th", { class: "sticky-1" }),
    el("th", { class: "sticky-2" }),
    cols.map((c, i) => el("th", { text: letter(i) })),
  );
  const heads = el(
    "tr",
    { class: "heads" },
    el("th", { class: "corner sticky-0", text: "#" }),
    el("th", { class: "sticky-1 center" }, selectAllBox()),
    el("th", { class: "sticky-2", text: "Apply" }),
    cols.map(headerCell),
  );
  $("#grid thead").replaceChildren(letters, heads);
  const body = state.visible.map((job, i) => rowFor(job, i, cols));
  if (!body.length) {
    const text = state.jobs.length
      ? "No jobs match these filters."
      : state.pull
        ? "No jobs yet: they'll show up here as your companies are checked."
        : "No jobs yet: press Scan selected companies to find some, or Add job to enter one.";
    body.push(el("tr", {}, el("td", { class: "empty", colspan: cols.length + 3, text })));
  }
  const open = editing;
  const caret = open && [open.input.selectionStart, open.input.selectionEnd];
  redrawing = true; // removing the open editor blurs it: that isn't the person leaving it
  try {
    $("#grid tbody").replaceChildren(...body);
  } finally {
    redrawing = false;
  }
  if (open) keepEditor(open, caret);
  renderChips();
  renderStatus();
  showCell();
}

// A redraw (a finished scan, run or pull reloads the table at any time) puts the open cell
// editor back in its cell as it was: what has been typed, the caret and the focus.
function keepEditor(open, [start, end]) {
  const td = cellElement(open);
  if (!td) {
    open.close(); // its job or column is gone: there is nothing left to save it to
    return;
  }
  td.replaceChildren(open.input);
  open.input.focus();
  open.input.setSelectionRange(start, end);
}

function selectAllBox() {
  const selectable = state.visible.filter(canSelect);
  const box = el("input", {
    type: "checkbox",
    id: "select-all",
    "aria-label": "Select every new job shown",
    title: "Select every new job shown",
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

// A column's header: press it to sort, or drag it onto another header to swap the two (the
// Columns menu's arrows do the same from the keyboard).
function headerCell(col) {
  const on = state.sort && state.sort.key === col.key;
  const arrow = on ? (state.sort.dir === 1 ? " ▲" : " ▼") : "";
  const th = el(
    "th",
    {
      "aria-sort": on ? (state.sort.dir === 1 ? "ascending" : "descending") : "none",
      "data-key": col.key,
      draggable: "true",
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
        th.classList.add("over");
      },
      ondragleave: () => th.classList.remove("over"),
      ondrop: (e) => {
        e.preventDefault();
        th.classList.remove("over");
        const from = state.dragging;
        state.dragging = null;
        if (from !== null) swapColumns(from, col.key);
      },
    },
    el("span", { class: "col-grip", "aria-hidden": "true", title: "Drag onto another column to swap them", text: "⠿" }),
    el("button", {
      type: "button",
      class: "sort",
      title: `Sort by ${col.label} (again: reverse, then rank order)`,
      text: col.label + arrow,
      onclick: () => cycleSort(col.key),
    }),
  );
  return th;
}

function cycleSort(key) {
  if (!state.sort || state.sort.key !== key) state.sort = { key, dir: 1 };
  else if (state.sort.dir === 1) state.sort = { key, dir: -1 };
  else state.sort = null;
  renderGrid();
}

function rowFor(job, i, cols) {
  const classes = [job.filtered ? "dim" : "", job.similar_to ? "similar" : ""].filter(Boolean);
  const tr = el("tr", { class: classes.join(" ") || undefined, "data-id": job.id });
  if (job.filtered) tr.title = `Filtered out by your prefs: ${job.filtered}`;
  const box = el("input", {
    type: "checkbox",
    "data-id": job.id,
    "aria-label": `Select #${job.id}`,
    disabled: !canSelect(job),
    checked: state.selected.has(job.id),
    onchange: (e) => {
      if (e.target.checked) state.selected.add(job.id);
      else state.selected.delete(job.id);
      renderStatus();
    },
  });
  tr.append(
    el("td", { class: "rownum sticky-0", text: String(i + 1) }),
    el("td", { class: "sticky-1 center" }, box),
    el("td", { class: "sticky-2 actions" }, actionsFor(job)),
  );
  cols.forEach((col, ci) => tr.append(cellFor(job, col, ci)));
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
  } else {
    const why = job.can_apply && state.ai ? "" : applyBlocked(job);
    out.push(
      el("button", {
        type: "button",
        class: "apply",
        disabled: !job.can_apply || !state.ai,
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
  return out;
}

function applyBlocked(job) {
  if (!state.ai) {
    return state.ownKey
      ? "Apply needs AI: save your own Anthropic API key in your Profile, or ask the server's owner"
      : "Apply uses the server's AI account, which your account isn't allowed to use: ask the server's owner";
  }
  if (job.status === "ready") return "Its packet is built: Review it, then submit it";
  return `Status is ${job.status}: only new jobs are built`;
}

function cellFor(job, col, ci) {
  const text = display(job, col.key);
  const classes = [`c-${col.key}`];
  if (NUMERIC.has(col.key)) classes.push("num");
  if (EDITABLE.has(col.key)) classes.push("editable");
  if (state.cell && state.cell.id === job.id && state.cell.key === col.key) classes.push("sel");
  const td = el("td", { class: classes.join(" "), "data-col": ci });
  const link = (col.key === "title" || col.key === "url") && WEB_LINK.test(job.url || "");
  if (link && text) {
    td.append(el("a", { href: job.url, target: "_blank", rel: "noopener noreferrer", text }));
  } else if (col.key === "status") {
    td.append(statusPicker(job));
  } else {
    td.textContent = text;
  }
  if (text) td.title = display(job, col.key, true);
  else if (EDITABLE.has(col.key)) td.title = EDIT_HINT;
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

// --- editing what you track: status, dates, network and notes ---

async function saveEdit(job, fields, done) {
  // The server checks each value (a bad date saves nothing) and answers with what it stored;
  // marking a job applied fills in its submitted date.
  try {
    const { job: stored } = await api("/api/update", { id: job.id, ...fields });
    Object.assign(job, stored);
    toast(done);
  } catch (e) {
    showError(`Couldn't update #${job.id}: ${e.message}`);
  }
  renderGrid();
}

// The cell editor open now ({id, key, input, close}), which renderGrid keeps open, and
// whether renderGrid is replacing the rows (so the editor's blur isn't the person leaving it).
let editing = null;
let redrawing = false;

function editCell(cell, td = cellElement(cell)) {
  const job = cell && state.jobs.find((j) => j.id === cell.id);
  const col = cell && state.columns.find((c) => c.key === cell.key);
  if (!job || !col || !td || !EDITABLE.has(col.key) || td.querySelector("input")) return;
  const before = display(job, col.key);
  const input = el("input", {
    type: "text",
    class: "cell-edit",
    "aria-label": `${col.label} for #${job.id}`,
    placeholder: DATES.has(col.key) ? "YYYY-MM-DD" : undefined,
    title: "Enter saves, Escape cancels",
  });
  input.value = before;
  let finished = false;
  const close = () => {
    finished = true;
    if (editing && editing.input === input) editing = null;
  };
  const finish = async (save) => {
    if (finished) return;
    close();
    const value = input.value.trim();
    // A reload while it was open replaced the job's object: save to the one shown now.
    const current = state.jobs.find((j) => j.id === job.id) || job;
    if (save && value !== before) {
      await saveEdit(current, { [col.key]: value }, `Saved #${job.id}'s ${col.label.toLowerCase()}`);
    } else {
      renderGrid();
    }
    $("#grid-wrap").focus(); // the arrow keys move from this cell again
  };
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === "Escape") {
      e.preventDefault();
      finish(e.key === "Enter");
    }
  });
  input.addEventListener("blur", () => {
    if (!redrawing) finish(true);
  });
  editing = { id: job.id, key: col.key, input, close };
  td.replaceChildren(input);
  input.focus();
  input.select();
}

function renderChips() {
  const counts = new Map();
  for (const j of state.jobs) counts.set(j.status, (counts.get(j.status) || 0) + 1);
  const chip = (label, value, n) =>
    el("button", {
      type: "button",
      class: "chip",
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
  const picked = [...state.selected].filter((id) => state.jobs.some((j) => j.id === id && canSelect(j)));
  state.selected = new Set(picked);
  const button = $("#apply-selected");
  button.disabled = picked.length === 0;
  button.textContent = picked.length ? `Apply to ${plural(picked.length, "job")}` : "Apply to selected";
  const all = $("#select-all");
  if (all) {
    const selectable = state.visible.filter(canSelect);
    all.checked = selectable.length > 0 && selectable.every((j) => state.selected.has(j.id));
  }
  const hiddenCols = state.columns.length - state.shown.length;
  $("#status-left").textContent =
    `${state.visible.length} of ${plural(state.jobs.length, "job")} shown` +
    (picked.length ? ` · ${picked.length} selected` : "") +
    (hiddenCols ? ` · ${plural(hiddenCols, "column")} hidden` : "");
  $("#jobs-count").textContent = state.jobs.length ? String(state.jobs.length) : "";
}

// The Columns menu: each column, in the table's order, with a box to show it and arrows that
// swap it with its neighbour (the keyboard's way to move columns; dragging headers is the other).
function renderColumnToggles(focus) {
  const last = state.columns.length - 1;
  const rows = state.columns.map((col, i) => {
    const move = (dir, to, text) =>
      el("button", {
        type: "button",
        class: "column-move",
        "data-dir": dir,
        "aria-label": `Move ${col.label} ${dir}`,
        title: `Move ${col.label} ${dir}`,
        disabled: to < 0 || to > last,
        text,
        onclick: () => {
          swapColumns(col.key, state.columns[to].key);
          focusMove(col.key, dir);
        },
      });
    return el(
      "div",
      { class: "column-row", "data-key": col.key },
      el(
        "label",
        { class: "toggle" },
        el("input", {
          type: "checkbox",
          checked: !state.hidden.has(col.key),
          onchange: (e) => {
            if (e.target.checked) state.hidden.delete(col.key);
            else state.hidden.add(col.key);
            saveHidden();
            renderGrid();
          },
        }),
        ` ${col.label}`,
      ),
      move("left", i - 1, "←"),
      move("right", i + 1, "→"),
    );
  });
  $("#column-toggles").replaceChildren(...rows);
}

// After a move redraws the menu, keep focus on the moved column's arrow (or its other arrow,
// once it has reached the end), so it can be pressed again.
function focusMove(key, dir) {
  const row = $("#column-toggles").querySelector(`div[data-key="${key}"]`);
  if (!row) return;
  const button = row.querySelector(`button[data-dir="${dir}"]`);
  const other = row.querySelector(`button[data-dir="${dir === "left" ? "right" : "left"}"]`);
  (button && !button.disabled ? button : other)?.focus();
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
    return;
  }
  const row = state.visible.indexOf(job) + 1;
  const ci = state.shown.indexOf(col);
  const ref = ci >= 0 && row > 0 ? `${letter(ci)}${row} · ` : "";
  $("#cell-ref").textContent = `${ref}#${job.id} ${col.label}`;
  $("#cell-value").textContent = display(job, col.key, true);
  $("#cell-value").classList.remove("muted");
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

// --- actions ---

async function applyTo(jobs) {
  const ids = jobs.map((j) => j.id);
  const names = jobs.slice(0, 12).map((j) => `  #${j.id} ${j.company} — ${j.title}`);
  if (jobs.length > 12) names.push(`  …and ${jobs.length - 12} more`);
  const ok = window.confirm(
    `Build ${ids.length === 1 ? "an application packet" : `${ids.length} application packets`} for:\n\n` +
      `${names.join("\n")}\n\nThey're built in the background, one packet at a time, and each ` +
      "row shows how its packet is going. Each takes minutes and uses your agent's plan. If the AI " +
      "has questions for you, the row asks you to answer them. You review and submit each one yourself.",
  );
  if (!ok) return;
  try {
    const { run } = await api("/api/apply", { ids });
    ids.forEach((id) => state.selected.delete(id));
    const which = run.ids.map((id) => `#${id}`).join(", ");
    toast(`Building ${run.ids.length === 1 ? "the packet" : "packets"} for ${which}: each row shows how it's going`);
    await refreshRuns();
    schedulePoll(); // poll at the active pace now, not after the idle wait already scheduled
  } catch (e) {
    showError(`Couldn't start apply: ${e.message}`);
  }
}

function openDialog(dialog) {
  if (typeof dialog.showModal === "function") dialog.showModal();
  else dialog.setAttribute("open", "");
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

async function openReview(job) {
  try {
    const data = await api(`/api/review/${job.id}`);
    state.review = { id: job.id, data, piece: data.pieces.length ? data.pieces[0].piece : null };
    $("#review-request").value = "";
    $("#review-error").hidden = true;
    renderReview();
    openDialog($("#review-dialog"));
  } catch (e) {
    showError(`Couldn't open #${job.id}'s packet: ${e.message}`);
  }
}

async function reloadReview() {
  const r = state.review;
  if (!r) return;
  try {
    const data = await api(`/api/review/${r.id}`);
    if (state.review !== r) return; // closed or another opened meanwhile
    r.data = data;
    if (!data.pieces.some((p) => p.piece === r.piece)) r.piece = data.pieces.length ? data.pieces[0].piece : null;
    renderReview();
  } catch (e) {
    showError(`Couldn't reload #${r.id}'s packet: ${e.message}`);
  }
}

function renderReview() {
  const r = state.review;
  if (!r) return;
  const { data } = r;
  $("#review-title").textContent = `#${data.id} ${data.company} — ${data.title}`;
  const link = $("#review-link");
  link.hidden = !data.url;
  if (data.url) link.setAttribute("href", data.url);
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
          renderReview();
        },
      }),
    ),
  );
  const piece = data.pieces.find((p) => p.piece === r.piece);
  $("#review-preview").replaceChildren(
    ...(piece
      ? piece.text.split("\n").map((line) => el("p", { class: line.trim() ? undefined : "blank", text: line }))
      : [el("p", { class: "muted", text: "This packet has no documents to review yet." })]),
  );
  const file = $("#review-file");
  file.hidden = !piece;
  if (piece) {
    file.setAttribute("href", `/api/packet/${data.id}/${encodeURIComponent(piece.file)}`);
    file.setAttribute("download", piece.file);
    file.textContent = `Download ${piece.file}`;
  }
  $("#review-zip").setAttribute("href", `/api/review/${data.id}/packet.zip`);
  $("#review-form").hidden = !piece;
  $("#review-request-label").textContent = piece ? `Ask the AI to change your ${piece.label.toLowerCase()}` : "";
  $("#review-applied").hidden = data.status !== "ready";
  renderReviewBusy();
}

// While a run is working on the packet open for review (a revision, say), the review says
// what it is doing and takes no other change.
function renderReviewBusy() {
  const r = state.review;
  if (!r) return;
  const a = state.active.get(r.id);
  const busy = $("#review-busy");
  busy.hidden = !a;
  busy.textContent = a ? runWords(a) : "";
  $("#review-revise").disabled = Boolean(a) || !state.ai;
  $("#review-revise").title = state.ai ? "" : applyBlocked({ status: "ready" });
  $("#review-request").disabled = Boolean(a);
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
  try {
    await api("/api/review/revise", { id: r.id, piece: r.piece, request });
    $("#review-request").value = "";
    toast("The AI is making your change: the review shows it once it's done");
    await refreshRuns();
    schedulePoll();
  } catch (e) {
    error.textContent = `Couldn't ask for that change: ${e.message}`;
    error.hidden = false;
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
    renderScanButton();
    schedulePoll();
    toast("Scanning your selected companies in the background");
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
      : "Scan selected companies";
  if (scan && scan.state === "unavailable") button.title = "Scanning is not configured for this server";
  else if (scan && scan.companies) button.title = scan.companies.join(", ");
  else button.title = "Scan the companies selected in Setup";
}

async function refreshScan() {
  const next = await api("/api/scan");
  const before = state.scan && state.scan.state;
  state.scan = next;
  renderScanButton();
  const wasBusy = before === "running" || before === "queued";
  if (wasBusy && (next.state === "done" || next.state === "failed") && !state.locked) {
    await loadJobs();
    toast(next.state === "done" ? "Scan complete: jobs are ranked below" : "Scan finished with errors; try it again");
  }
}

function addJobDialog() {
  const dialog = $("#add-job-dialog");
  $("#add-job-error").hidden = true;
  $("#add-job-form").reset();
  if (typeof dialog.showModal === "function") dialog.showModal();
  else dialog.setAttribute("open", "");
  $("#add-company").focus();
}

function closeAddJobDialog() {
  const dialog = $("#add-job-dialog");
  if (typeof dialog.close === "function") dialog.close();
  else dialog.removeAttribute("open");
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
      notes: $("#add-notes").value,
    });
    closeAddJobDialog();
    await loadJobs();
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
    const data = await api("/api/jobs");
    const first = !state.columns.length;
    Object.assign(state, {
      columns: orderColumns(data.columns),
      serverColumns: data.columns,
      jobs: data.jobs,
      statuses: data.statuses,
      ai: data.ai !== false,
      hasData: data.has_data === true,
    });
    showDownload();
    if (first) renderColumnToggles();
    $("#banner").hidden = true;
    renderGrid();
  } catch (e) {
    showError(`Couldn't load jobs: ${e.message}`);
  }
}

// --- the account's own AI key: sent once when saved, never shown or sent back ---

function showAiKey(view) {
  state.ownKey = view.available;
  $("#ai-key").hidden = !view.available;
  if (!view.available) return;
  $("#ai-key-status").textContent = view.saved
    ? "Your own Anthropic API key is saved. Apply, AI-checked scans and setup drafts use it, billed to your Anthropic account. Paste a new key to replace it."
    : "Apply, AI-checked scans and setup drafts can run on your own Anthropic API key, billed to your Anthropic account. It is stored encrypted and never shown again.";
  $("#ai-key-remove").hidden = !view.saved;
  $("#ai-key-save").textContent = view.saved ? "Replace key" : "Save key";
  const error = $("#ai-key-error");
  error.textContent = view.error || "";
  error.hidden = !view.error;
}

async function loadAiKey() {
  try {
    showAiKey(await api("/api/ai-key"));
  } catch {
    $("#ai-key").hidden = true;
  }
}

async function aiKeyChanged(request, done) {
  const error = $("#ai-key-error");
  error.hidden = true;
  for (const b of [$("#ai-key-save"), $("#ai-key-remove")]) b.disabled = true;
  try {
    showAiKey(await request());
    $("#ai-key-input").value = "";
    state.ai = (await api("/api/auth/me")).ai !== false;
    if (state.columns.length) renderGrid();
    toast(done);
  } catch (e) {
    error.textContent = e.message;
    error.hidden = false;
  } finally {
    for (const b of [$("#ai-key-save"), $("#ai-key-remove")]) b.disabled = false;
  }
}

function saveAiKey(e) {
  e.preventDefault();
  const key = $("#ai-key-input").value.trim();
  if (!key) {
    $("#ai-key-error").textContent = "Paste your Anthropic API key first";
    $("#ai-key-error").hidden = false;
    return;
  }
  aiKeyChanged(() => api("/api/ai-key", { key }), "Saved your AI key");
}

function removeAiKey() {
  aiKeyChanged(() => api("/api/ai-key/remove", {}), "Removed your AI key");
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

// A job's run has finished with it: say how it went.
async function tellEnded(id, runId) {
  const run = state.runs.find((r) => r.id === runId);
  if (!run) return;
  const result = (run.results || {})[String(id)];
  const why = (result && result.message) || run.error || "the run stopped before it finished";
  if (run.what === "revise") {
    if (result && result.state === "revised") toast(`Made your change to #${id}'s packet`);
    else showError(`Couldn't change #${id}'s packet: ${why}`);
    if (state.review && state.review.id === id) await reloadReview();
    return;
  }
  if (result && result.state === "built") toast(`#${id}'s packet is ready: press Review to check it`);
  else if (result && result.state === "skipped") toast(`Skipped #${id}: ${result.message}`);
  else if (result || run.state === "failed") showError(`Couldn't build #${id}'s packet: ${why}`);
}

function activeKey(active) {
  return JSON.stringify([...active].map(([id, a]) => [id, a.state, a.run.step, a.run.ask]));
}

async function refreshRuns() {
  if (state.locked) return;
  const { runs } = await api("/api/runs");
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
      await Promise.all([refreshRuns(), refreshScan()]);
    } catch {
      // the server may be restarting; try again next time
    }
    schedulePoll();
  }, state.active.size ? POLL_ACTIVE : POLL_IDLE);
}

// --- wiring ---

function showTab(name) {
  if (state.locked && name !== "setup") return; // nothing to look at before the profile is set up
  for (const button of document.querySelectorAll("[role=tab]")) {
    button.setAttribute("aria-selected", String(button.dataset.tab === name));
  }
  for (const section of document.querySelectorAll(".tab")) {
    section.hidden = section.id !== `tab-${name}`;
  }
}

// Hide every tab but Profile (back to it), or show them all. onboarding.js calls this with
// whether the profile is set up; the page starts locked, so Jobs never shows before it is: not
// even its tab button.
function lockTabs(locked) {
  state.locked = locked;
  for (const button of document.querySelectorAll("[role=tab]")) {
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
  Promise.all([refreshRuns(), refreshScan()]).catch(() => {}).finally(schedulePoll);
}

// Download my data shows once the profile is set up and the account has something to put in
// the zip (the server says which in the jobs view's has_data).
function showDownload() {
  $("#download-data").hidden = state.locked || !state.hasData;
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
  $("#banner-close").addEventListener("click", () => ($("#banner").hidden = true));
  let searchTimer;
  $("#search").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.query = e.target.value;
      renderGrid();
    }, 120);
  });
  $("#hide-filtered").addEventListener("change", (e) => {
    state.hideFiltered = e.target.checked;
    renderGrid();
  });
  $("#refresh").addEventListener("click", () => {
    loadJobs();
    refreshRuns().catch(() => {});
    refreshScan().catch(() => {});
  });
  $("#scan-selected").addEventListener("click", () => scanSelected().catch(() => {}));
  $("#add-job").addEventListener("click", addJobDialog);
  $("#add-job-cancel").addEventListener("click", closeAddJobDialog);
  $("#questions-form").addEventListener("submit", (e) => {
    e.preventDefault();
    sendAnswers(false);
  });
  $("#questions-skip").addEventListener("click", () => sendAnswers(true));
  $("#questions-later").addEventListener("click", closeQuestions);
  $("#questions-dialog").addEventListener("close", () => (state.questions = null));
  $("#review-form").addEventListener("submit", revisePiece);
  $("#review-close").addEventListener("click", closeReview);
  $("#review-done").addEventListener("click", closeReview);
  $("#review-applied").addEventListener("click", markReviewedApplied);
  $("#review-dialog").addEventListener("close", () => (state.review = null));
  $("#add-job-form").addEventListener("submit", addJob);
  $("#ai-key-form").addEventListener("submit", saveAiKey);
  $("#ai-key-remove").addEventListener("click", removeAiKey);
  $("#apply-selected").addEventListener("click", () => {
    applyTo(state.jobs.filter((j) => state.selected.has(j.id) && canSelect(j)));
  });
  $("#columns-all").addEventListener("click", () => {
    state.hidden.clear();
    saveHidden();
    renderColumnToggles();
    renderGrid();
  });
  $("#columns-reset").addEventListener("click", () => {
    state.hidden.clear();
    state.sort = null;
    saveHidden();
    localStorage.removeItem(ORDER_KEY);
    state.columns = [...state.serverColumns];
    renderColumnToggles();
    renderGrid();
  });
  const grid = $("#grid-wrap");
  grid.addEventListener("click", (e) => {
    if (e.target.closest("button, input")) return;
    const cell = cellAt(e.target); // a link still opens; its cell is selected too
    if (cell) selectCell(cell);
  });
  grid.addEventListener("dblclick", (e) => {
    if (e.target.closest("button, input, select, a")) return;
    const cell = cellAt(e.target);
    if (!cell) return;
    selectCell(cell);
    editCell(cell, e.target.closest("td[data-col]"));
  });
  grid.addEventListener("keydown", (e) => {
    if (e.target.closest("input, button")) return;
    const moves = { ArrowUp: [-1, 0], ArrowDown: [1, 0], ArrowLeft: [0, -1], ArrowRight: [0, 1] };
    if (moves[e.key]) {
      e.preventDefault();
      moveCell(...moves[e.key]);
    } else if (e.key === "Enter" && state.cell && EDITABLE.has(state.cell.key)) {
      e.preventDefault();
      editCell(state.cell);
    }
  });
}

async function start() {
  try {
    const auth = await api("/api/auth/me");
    $("#signed-in-email").textContent = auth.user.email || auth.user.common_name || "";
    wire();
    window.jobPipeline = { scanSelected, loadJobs, refreshRuns };
    state.ai = auth.ai !== false;
    showCell();
    loadAiKey();
    state.started = true;
    openJobs(); // now if onboarding.js has already unlocked the page, else when it does
  } catch (e) {
    showError(`Couldn't open the app: ${e.message}`);
  }
}

start();
