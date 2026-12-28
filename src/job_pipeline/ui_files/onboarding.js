// job-pipeline ui: the Setup tab, a survey asked one question per screen. The server (onboarding.py)
// defines the questions, checks each answer and saves it, so this file only draws screens from
// those definitions. Company suggestions come from an AI: like job data, every answer is only ever
// set as text (textContent, attributes), never parsed as markup.
//
// It uses app.js's helpers ($, el, api, TOKEN, showTab, keepTyping), and keeps its own names
// inside this function so they never clash with app.js's.
"use strict";

(() => {
  const PULL_POLL = 1200;
  const COMMUTE_POLL = 3000;
  const MISSIONS_PATH = "/api/onboarding/missions"; // GET how rating the jobs against new causes stands
  const MISSIONS_POLL = 3000;
  const WEB_URL = /^https?:\/\/[^\s/?#]+\.[^\s/?#]+([/?#]\S*)?$/i; // as onboarding.py checks it
  const ZIP = /^\d{5}(-\d{4})?$/; // as onboarding.py checks it
  const VARIANTS_PATH = "/api/onboarding/variants"; // GET them; POST .../add, /remove or /draft
  const VARIANTS_POLL = 3000;
  const UPLOAD_PATH = "/api/onboarding/files/"; // + the upload step's id: POST its file, GET it back
  const LETTER_DRAFT_PATH = "/api/onboarding/letter-draft"; // GET it; POST .../remove discards it
  const LETTER_DRAFT_NAME = "cover_letter.docx"; // onboarding.LETTER_DRAFT
  const DRAFTED = "Skipped: every letter follows the style drafted for you";
  const AUTOCOMPLETE ={ name: "name", url: "url", email: "email", state: "address-level1", zip: "postal-code" };

  const survey = {
    steps: [],
    answers: {},
    suggested: null, // {basis, companies: [{name, why, type, careers}]}
    basis: null, // what a company list would be drafted from now: stale when it differs
    titlesSuggested: {}, // AI-drafted job titles for fields with no built-in list
    unusedPriorities: [], // ranked priorities that don't rank jobs yet
    needsLastName: false, // the saved basics give one name, from before both were asked
    profileSync: null, // how the last save filled the preferences: {held, changes, notes, error}
    complete: false,
    next: null, // the first question still needed, as the server says: null once set up
    index: 0, // the screen shown: a step's index, or steps.length for the profile page
    editing: null, // the step whose answer is open for editing on the profile page
    opened: "", // that answer as its editor opened (asText), to tell whether it was changed
    noteBox: null, // holds the profile page's note (profileNote)
    labelId: "survey-q", // the id of the heading that names the shown question
    screen: null, // the shown question's {body, value(), valid(), base()?, save()?, refused()?}
    views: 0, // counts the server's views shown: one asked for before the last is out of date
    busy: false,
    pickTimer: null, // submits the shown question a moment after its one choice is picked
    pull: null,
    pullBox: null,
    pullTimer: null,
    pulledJobs: null, // jobs the pull had saved when last seen: more since means reload the Jobs tab
    commute: null, // the commute tiers around the saved home: {state, home, sizes, error}
    commuteBox: null,
    commuteTimer: null,
    commuteAsked: 0, // counts the requests about it: only the latest one's answer is shown
    missions: null, // rating the stored jobs against new causes: {state, rated}
    missionsSeen: 0, // counts its answers: a poll asked before the last one is out of date
    missionsTimer: null,
    variants: {}, // the other ways each job title is written: {title: [variant]}
    variantsDrafting: false, // the AI is drafting some in the background
    variantsBusy: "", // the title whose list the AI is drafting again
    variantsAdding: "", // the title a variant is being typed for
    variantForm: null, // the form it is typed in, kept through each redraw: {title, input, form}
    variantsError: null, // {title, message}: why the last change to a title's list failed
    variantsBox: null,
    variantsTimer: null,
    draftError: "", // why discarding the drafted cover letter style failed
  };

  // Whether step is the skipped cover letter an earlier build drafted a style for: skipping it
  // again keeps that style (the summary's button discards it).
  const keepsDraft = (step) =>
    step.id === "cover_letter" && survey.letterDrafted && survey.answers.cover_letter === null;
  const skipLabel = (step) => (keepsDraft(step) ? "Skip: keep the drafted style" : step.skip_label || "Skip");

  // --- talking to the server ---

  function applyView(view) {
    if (!view) return;
    survey.views += 1;
    Object.assign(survey, {
      steps: view.steps,
      answers: view.answers,
      suggested: view.suggested,
      basis: view.basis || null,
      titlesSuggested: view.titles_suggested || {},
      unusedPriorities: view.unused_priorities || [],
      needsLastName: !!view.needs_last_name,
      profileSync: view.profile_sync || survey.profileSync,
      complete: view.complete,
      next: "next" in view ? view.next : survey.next,
      letterDrafted: !!view.letter_drafted,
    });
    applyVariants(view);
    if (view.mission_rating) sawMissions(view.mission_rating);
    if (view.complete && window.lockTabs) window.lockTabs(false); // set up: Jobs opens
  }

  // Read the jobs table again, in the background: more jobs were saved, or the answers it is
  // ranked by changed.
  function reloadJobs() {
    if (window.jobPipeline && window.jobPipeline.loadJobs) window.jobPipeline.loadJobs().catch(() => {});
  }

  // Newer word of the rating of stored jobs against new causes: once it ends with new scores the
  // jobs table is read again. While it runs, on any screen or tab, look again until it ends.
  function sawMissions(rating) {
    const before = survey.missions;
    survey.missions = rating;
    survey.missionsSeen += 1;
    if (before && before.state === "running" && rating.state === "done" && rating.rated) reloadJobs();
    pollMissions();
  }

  function pollMissions() {
    clearTimeout(survey.missionsTimer);
    if (survey.missions.state !== "running") return;
    survey.missionsTimer = setTimeout(async () => {
      const seen = survey.missionsSeen;
      let view = null;
      try {
        view = await api(MISSIONS_PATH);
      } catch {
        // the server may be restarting; try again next time
      }
      if (seen !== survey.missionsSeen) return; // causes saved meanwhile started their own wait
      if (view) sawMissions(view.mission_rating);
      else pollMissions();
    }, MISSIONS_POLL);
  }

  function applyVariants(view) {
    survey.variants = view.title_variants || survey.variants;
    if ("variants_drafting" in view) survey.variantsDrafting = view.variants_drafting;
  }

  // Send a file's bytes to path (an upload step's, or an experience's attachments); its answer.
  async function uploadFile(path, file) {
    const resp = await fetch(path, {
      method: "POST",
      headers: {
        "Content-Type": "application/octet-stream",
        "X-Job-Pipeline-Token": TOKEN,
        "X-File-Name": encodeURIComponent(file.name),
      },
      body: file,
    });
    let data = {};
    try {
      data = await resp.json();
    } catch {
      // not JSON: the status line says what happened
    }
    if (!resp.ok) throw new Error(data.error || `${resp.status} ${resp.statusText}`);
    return data;
  }

  // --- small helpers ---

  function bytes(n) {
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`;
    return `${(n / 1024 / 1024).toFixed(1)} MB`;
  }

  // node's children become kids, leaving out the null ones (replaceChildren would print "null").
  const fill = (node, ...kids) => node.replaceChildren(...kids.filter((k) => k !== null && k !== undefined));
  const same = (a, b) => a.toLowerCase() === b.toLowerCase();
  const byName = (a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: "base", numeric: true });
  const oneLine = (text) => text.replace(/\s+/g, " ").trim();
  const hostOf = (url) => {
    try {
      return new URL(url).host;
    } catch {
      return "";
    }
  };
  const answered = (step) => Object.prototype.hasOwnProperty.call(survey.answers, step.id);

  // Next (or Save) as the shown question stands. Its choices are off while an answer is saving:
  // the reply moves on, so a change made meanwhile would be shown but never saved.
  function refreshNext() {
    if (!survey.screen) return;
    survey.screen.body.inert = survey.busy;
    const next = $("#survey-next");
    if (next) next.disabled = survey.busy || !survey.screen.valid();
  }

  function showStepError(message) {
    const box = $("#survey-error");
    if (!box) return;
    box.textContent = message;
    box.hidden = !message;
  }

  // An upload to step was refused: say so on that question only, as it may have been left since.
  function showUploadError(step, message) {
    const shown = currentStep(); // compared by id: each reply brings new step objects
    if (shown && shown.id === step.id) showStepError(message);
  }

  function option(label, pressed, onclick, extra = {}) {
    return el("button", {
      type: "button",
      class: "opt",
      "aria-pressed": String(pressed),
      text: label,
      onclick,
      ...extra,
    });
  }

  // A list put in order by dragging an item or with its ↑ and ↓ buttons: the rank steps and
  // the job titles' priority order. draw(items) shows items ({label, num, off, extra}); a move
  // calls onMove(from, to), which reorders and draws again.
  function orderList(ariaLabel, onMove) {
    const list = el("ol", { class: "rank-list", "aria-label": ariaLabel });
    let dragging = null;
    let moves = []; // each drawn item's {up, down} buttons, to keep focus on a moved item

    function focusMoved(to, dir) {
      const buttons = moves[to];
      if (!buttons) return;
      const button = buttons[dir];
      (button.disabled ? buttons[dir === "up" ? "down" : "up"] : button).focus();
    }

    function draw(items) {
      moves = [];
      list.replaceChildren(
        ...items.map((it, i) => {
          const button = (dir, to, text) =>
            el("button", {
              type: "button",
              class: "rank-move",
              "data-dir": dir,
              "aria-label": `Move ${it.label} ${dir}`,
              disabled: to < 0 || to >= items.length,
              text,
              onclick: () => {
                onMove(i, to);
                focusMoved(to, dir);
              },
            });
          const buttons = { up: button("up", i - 1, "↑"), down: button("down", i + 1, "↓") };
          moves.push(buttons);
          const item = el(
            "li",
            {
              class: it.off ? "rank-item off" : "rank-item",
              draggable: "true",
              ondragstart: (e) => {
                dragging = i;
                item.classList.add("dragging");
                e.dataTransfer.effectAllowed = "move";
                e.dataTransfer.setData("text/plain", it.label);
              },
              ondragend: () => {
                dragging = null;
                item.classList.remove("dragging");
              },
              ondragover: (e) => {
                e.preventDefault();
                item.classList.add("over");
              },
              ondragleave: () => item.classList.remove("over"),
              ondrop: (e) => {
                e.preventDefault();
                item.classList.remove("over");
                if (dragging !== null && dragging !== i) onMove(dragging, i);
              },
            },
            el("span", { class: "rank-handle", "aria-hidden": "true", text: "⠿" }),
            el("span", { class: "rank-num", text: it.num }),
            el("span", { class: "rank-label", text: it.label }),
            it.extra || null,
            buttons.up,
            buttons.down,
          );
          return item;
        }),
      );
    }

    return { list, draw };
  }

  // --- the screens, one per kind of question ---

  function multiScreen(step, answer) {
    let chosen = Array.isArray(answer) ? [...answer] : [];
    let showAll = false;
    let drafting = false; // asking an AI for titles in fields with no built-in list
    let draftError = "";
    let typed = ""; // what the box holds, not added yet: saved with the picks
    const has = (x) => chosen.some((c) => same(c, x));
    const withTyped = () => {
      const value = oneLine(typed);
      return value && !has(value) ? [...chosen, value] : chosen;
    };
    const box = el("div", { class: "multi" });
    // An ordered step (the job titles) keeps its picks in the person's order, most wanted first.
    const orderBox = el("div", { class: "pick-order" });
    const picks = step.ordered
      ? orderList(`${step.label}, the one you want most first`, (from, to) => {
          if (to < 0 || to >= chosen.length || from === to) return;
          const [item] = chosen.splice(from, 1);
          chosen.splice(to, 0, item);
          drawOrder();
        })
      : null;
    const fields = () => survey.answers.fields || [];
    const titlesOf = (f) => step.suggestions[f] || survey.titlesSuggested[f] || [];
    const fromFields = () => (step.suggestions ? fields().flatMap(titlesOf) : []);
    const undrafted = () => (step.suggestions ? fields().filter((f) => !titlesOf(f).length) : []);

    async function draftTitles() {
      drafting = true;
      draftError = "";
      draw();
      try {
        const { titles_suggested } = await api("/api/onboarding/titles", {});
        survey.titlesSuggested = titles_suggested || {};
      } catch (e) {
        draftError = `Couldn't suggest titles for ${undrafted().join(", ")}: ${e.message}`;
      }
      drafting = false;
      if (box.isConnected) draw();
    }

    function offered() {
      const suggested = fromFields();
      const base = suggested.length && !showAll ? suggested : step.options;
      const seen = new Set();
      return [...base, ...chosen].filter((o) => !seen.has(o.toLowerCase()) && seen.add(o.toLowerCase()));
    }

    function drawOrder() {
      if (!picks) return;
      if (chosen.length < 2) {
        orderBox.replaceChildren(); // nothing to put in order yet
        return;
      }
      picks.draw(chosen.map((c, i) => ({ label: c, num: String(i + 1) })));
      orderBox.replaceChildren(
        el("p", {
          class: "order-hint",
          text: "Your order: drag a title or use the arrows, the one you want most first.",
        }),
        picks.list,
      );
    }

    function toggle(button, value) {
      if (has(value)) chosen = chosen.filter((c) => !same(c, value));
      else chosen.push(value);
      button.setAttribute("aria-pressed", String(has(value)));
      drawOrder();
      refreshNext();
    }

    function add() {
      if (!oneLine(typed)) return;
      chosen = withTyped();
      typed = "";
      draw();
      $("#survey-custom").focus();
    }

    function draw() {
      const chips = el(
        "div",
        { class: "opts", role: "group", "aria-labelledby": survey.labelId },
        offered().map((o) => {
          const button = option(o, has(o), () => toggle(button, o));
          return button;
        }),
      );
      const more =
        step.suggestions && fromFields().length
          ? el("button", {
              type: "button",
              class: "link",
              text: showAll ? "Show titles for my fields only" : "Show more titles",
              onclick: () => {
                showAll = !showAll;
                draw();
              },
            })
          : null;
      const custom = step.custom
        ? el(
            "div",
            { class: "add-row" },
            el("input", {
              type: "text",
              id: "survey-custom",
              maxlength: 100,
              value: typed,
              placeholder: step.id === "titles" ? "Add a job title" : "Add your own",
              "aria-label": step.id === "titles" ? "Add a job title" : "Add your own",
              oninput: (e) => {
                typed = e.target.value;
                refreshNext();
              },
              onkeydown: (e) => {
                if (e.key === "Enter") {
                  e.preventDefault(); // Enter adds it; Next moves on
                  add();
                }
              },
            }),
            el("button", { type: "button", text: "Add", onclick: add }),
          )
        : null;
      const status = drafting
        ? el(
            "p",
            { class: "survey-note", role: "status" },
            el("span", { class: "spinner", "aria-hidden": "true" }),
            ` Asking an AI for job titles in ${undrafted().join(", ")}…`,
          )
        : draftError
          ? el(
              "div",
              { class: "survey-warn", role: "alert" },
              el("p", { text: draftError }),
              el("button", { type: "button", text: "Try again", onclick: draftTitles }),
            )
          : null;
      fill(box, status, chips, more, custom, picks ? orderBox : null);
      drawOrder();
    }

    if (undrafted().length) setTimeout(draftTitles, 0); // a field the person added: ask the AI
    else draw();
    return { body: box, value: withTyped, valid: () => withTyped().length >= (step.min || 0) };
  }

  function singleScreen(step, answer) {
    let chosen = typeof answer === "string" ? answer : null;
    const box = el(
      "div",
      { class: "opts column", role: "radiogroup", "aria-labelledby": survey.labelId },
      step.options.map((o) =>
        el("button", {
          type: "button",
          class: "opt wide",
          role: "radio",
          "aria-checked": String(chosen === o.value),
          "data-value": o.value,
          text: o.label,
          onclick: () => {
            chosen = o.value;
            for (const b of box.querySelectorAll("[role=radio]")) {
              b.setAttribute("aria-checked", String(b.dataset.value === chosen));
            }
            refreshNext();
            // One pick answers it: on to the next screen. A second pick starts the wait again.
            clearTimeout(survey.pickTimer);
            survey.pickTimer = setTimeout(submitStep, 180);
          },
        }),
      ),
    );
    return { body: box, value: () => chosen, valid: () => chosen !== null };
  }

  function companiesScreen(step, answer) {
    const basis = survey.basis || { titles: survey.answers.titles || [] };
    const typeStep = survey.steps.find((s) => s.id === "company_types");
    const typeLabels = Object.fromEntries(((typeStep && typeStep.options) || []).map((o) => [o.value, o.label]));
    const entry = (c, selected) => ({
      name: c.name,
      why: c.why || "",
      type: c.type || "",
      careers: c.careers || "",
      selected,
      custom: false,
    });
    const fromSuggested = () => (survey.suggested ? survey.suggested.companies.map((c) => entry(c, true)) : []);
    // Kept and saved best match first, which the slider ticks from; shown by name.
    let list = Array.isArray(answer) ? answer.map((c) => ({ ...c })) : fromSuggested();
    // The list as shown first, sent with the save: the server makes only the changes from it, so
    // one changed since (on the Companies tab, in another tab) keeps those changes. A company
    // typed in is left out of it: it is wanted even if it was removed meanwhile.
    const base = list.map((c) => ({ ...c }));
    const typedIn = new Set();
    let loading = false;
    let error = "";
    // How many companies to ask the AI for (1 to suggest_max): the saved number, else the most.
    const suggestMax = step.suggest_max || 100;
    let asked = (survey.basis && survey.basis.count) || suggestMax;
    let note = null; // says when the list no longer matches what it would be drafted from now
    const box = el("div", { class: "companies" });
    const stale = () => {
      if (!survey.suggested || !survey.basis) return false;
      const was = survey.suggested.basis || {};
      const now = { ...survey.basis, count: asked };
      return Object.keys(now).some((k) => JSON.stringify(was[k]) !== JSON.stringify(now[k]));
    };
    // Whether the AI came up with fewer companies than the number it was asked for.
    const short = () => {
      const { basis: was, companies } = survey.suggested || {};
      return Boolean(was && was.count && companies.length < was.count);
    };
    const picked = () => list.filter((c) => c.selected).length;
    let typed = ""; // what the Add a company box holds, not added yet: saved with the list
    const withTyped = () => {
      const name = oneLine(typed);
      if (!name) return list;
      if (!list.some((c) => same(c.name, name))) return [...list, { name, why: "", selected: true, custom: true }];
      return list.map((c) => (same(c.name, name) ? { ...c, selected: true } : c));
    };

    const suggest = () => follow(api("/api/onboarding/companies", { count: asked }));

    async function follow(started) {
      loading = true;
      error = "";
      draw();
      refreshNext();
      try {
        // The AI can take minutes, so the server works in the background and the page asks
        // how it is going until it is done.
        let job = await started;
        while (job.state === "running") {
          await new Promise((resolve) => setTimeout(resolve, 3000));
          if (!box.isConnected) return; // left this step: coming back picks the run up again
          job = await api("/api/onboarding/companies");
        }
        if (job.state === "failed") throw new Error(job.error || "the AI suggested no companies");
        const suggested = job.suggested;
        if (!suggested) throw new Error("the AI suggested no companies");
        survey.suggested = suggested;
        if (survey.basis && suggested.basis) survey.basis = { ...survey.basis, count: suggested.basis.count };
        const before = new Map(list.map((c) => [c.name.toLowerCase(), c]));
        const fresh = suggested.companies.map((c) => {
          const old = before.get(c.name.toLowerCase());
          return entry(c, old ? old.selected : true);
        });
        const names = new Set(fresh.map((c) => c.name.toLowerCase()));
        list = [...fresh, ...list.filter((c) => c.custom && !names.has(c.name.toLowerCase()))];
      } catch (e) {
        error = e.message;
      }
      loading = false;
      if (box.isConnected) {
        draw();
        refreshNext();
      }
    }

    function add() {
      if (!oneLine(typed)) return;
      typedIn.add(oneLine(typed).toLowerCase());
      list = withTyped();
      typed = "";
      draw();
      refreshNext();
      $("#survey-company").focus();
    }

    // Keep the number typed, within 1 to suggestMax, and save it so a reload keeps it (Suggest
    // sends it too, so a save that fails loses nothing but that).
    function setCount(input) {
      const typed = input.value.trim() === "" ? NaN : Math.round(Number(input.value));
      const next = Number.isFinite(typed) ? Math.min(suggestMax, Math.max(1, typed)) : asked;
      input.value = String(next);
      if (next === asked) return;
      asked = next;
      api("/api/onboarding/company-count", { count: asked }).catch(() => {});
      showNote();
    }

    function showNote() {
      if (!note) return;
      fill(
        note,
        !loading && !error && stale()
          ? el(
              "p",
              { class: "survey-note" },
              "Your fields, job titles, company types, home or number of companies changed since these were suggested. ",
              el("button", { type: "button", class: "link", text: "Suggest again", onclick: suggest }),
            )
          : null,
      );
    }

    function selectAll(on) {
      for (const c of list) c.selected = on;
      draw();
      refreshNext();
    }

    function draw() {
      const count = el("span", { class: "muted", text: `${picked()} of ${list.length} selected` });
      // The slider ticks the top n of the AI's suggestions (the list keeps the ranked company
      // mix at any top) and leaves the companies the person added as they are.
      const most = Math.min(step.search_max || 100, list.filter((c) => !c.custom).length);
      const pickedSuggested = () => Math.min(most, list.filter((c) => !c.custom && c.selected).length);
      const reading = el("strong", { text: String(pickedSuggested()) });
      const boxes = [];
      const recount = () => {
        count.textContent = `${picked()} of ${list.length} selected`;
        reading.textContent = String(pickedSuggested());
        if (slider) slider.value = String(pickedSuggested());
        refreshNext();
      };
      const slider = most
        ? el("input", {
            type: "range",
            id: "survey-company-count",
            min: 0,
            max: most,
            step: 1,
            value: pickedSuggested(),
            "aria-label": "Companies to search",
            oninput: (e) => {
              let top = Number(e.target.value);
              list.forEach((c, i) => {
                if (c.custom) return;
                c.selected = top-- > 0;
                boxes[i].checked = c.selected;
                boxes[i].closest("li").className = c.selected ? "on" : "";
              });
              recount();
            },
          })
        : null;
      const shown = list.map((c, i) => ({ c, i })).sort((a, b) => byName(a.c, b.c));
      const rows = shown.map(({ c, i }) => {
        const id = `company-${i}`;
        boxes[i] = el("input", {
          type: "checkbox",
          id,
          checked: c.selected,
          onchange: (e) => {
            c.selected = e.target.checked;
            e.target.closest("li").className = c.selected ? "on" : "";
            recount();
          },
        });
        return el(
          "li",
          { class: c.selected ? "on" : "" },
          boxes[i],
          el(
            "label",
            { for: id },
            el("strong", { text: c.name }),
            c.custom ? el("span", { class: "tag", text: "added by you" }) : null,
            c.type && typeLabels[c.type] ? el("span", { class: "tag", text: typeLabels[c.type] }) : null,
            c.why ? el("span", { class: "why", text: c.why }) : null,
            c.careers && hostOf(c.careers) ? el("span", { class: "why", text: `Careers site: ${hostOf(c.careers)}` }) : null,
          ),
        );
      });
      const titles = (basis.titles || []).slice(0, 3).join(", ") + ((basis.titles || []).length > 3 ? "…" : "");
      const asking = asked === 1 ? "1 company" : `about ${asked} companies`;
      const first = !list.length && !survey.suggested;
      note = el("div");
      showNote();
      fill(box,
        loading
          ? el(
              "p",
              { class: "survey-note", role: "status" },
              el("span", { class: "spinner", "aria-hidden": "true" }),
              ` Asking an AI for ${asking} that hire ${titles || "for your job titles"}, ` +
                "mixed the way you ranked company types. This can take a few minutes.",
            )
          : null,
        error
          ? el(
              "div",
              { class: "survey-warn", role: "alert" },
              el("p", { text: error }),
              el("p", { class: "muted", text: "Try again, or add the companies you want below." }),
              el("button", { type: "button", text: "Try again", onclick: suggest }),
            )
          : null,
        note,
        loading
          ? null
          : el(
              "div",
              { class: "suggest-row" },
              el("label", { for: "survey-suggest-count" }, "Companies to suggest"),
              el("input", {
                type: "number",
                id: "survey-suggest-count",
                min: 1,
                max: suggestMax,
                step: 1,
                value: asked,
                inputmode: "numeric",
                "aria-label": "Companies to suggest",
                onchange: (e) => setCount(e.target),
              }),
              el("button", { type: "button", text: first ? "Suggest companies" : "Suggest again", onclick: suggest }),
              first
                ? el("span", { class: "muted", text: `Choose 1 to ${suggestMax}: fewer is quicker.` })
                : null,
            ),
        !loading && !error && !stale() && short()
          ? el("p", { class: "muted", text: `The AI found ${survey.suggested.companies.length} of the ${asked} companies you asked for. Suggest again to look for more, or add your own.` })
          : null,
        list.length
          ? el(
              "div",
              { class: "list-tools" },
              count,
              el("span", { class: "spacer" }),
              el("button", { type: "button", class: "link", text: "Select all", onclick: () => selectAll(true) }),
              el("button", { type: "button", class: "link", text: "Select none", onclick: () => selectAll(false) }),
            )
          : null,
        slider
          ? el(
              "div",
              { class: "company-slider" },
              el("label", { for: "survey-company-count" }, "Companies to search: ", reading),
              slider,
              el("span", { class: "muted", text: `Ticks your ${most === 1 ? "best match" : `${most} best matches`} or fewer; companies you add stay as you set them.` }),
            )
          : null,
        list.length ? el("ul", { class: "company-list" }, rows) : null,
        el(
          "div",
          { class: "add-row" },
          el("input", {
            type: "text",
            id: "survey-company",
            maxlength: 100,
            value: typed,
            placeholder: "Add a company",
            "aria-label": "Add a company",
            oninput: (e) => {
              typed = e.target.value;
              refreshNext();
            },
            onkeydown: (e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                add();
              }
            },
          }),
          el("button", { type: "button", text: "Add", onclick: add }),
        ),
      );
    }

    draw();
    // A suggestion still running (started before leaving this step) is followed, not restarted.
    api("/api/onboarding/companies")
      .then((job) => {
        if (job && job.state === "running" && !loading) follow(Promise.resolve(job));
      })
      .catch(() => {});
    return {
      body: box,
      value: withTyped,
      base: () => base.filter((c) => !typedIn.has(c.name.toLowerCase()) && !same(c.name, oneLine(typed))),
      valid: () => !loading && withTyped().some((c) => c.selected),
    };
  }

  function fileScreen(step) {
    let uploading = false;
    const box = el("div", { class: "upload" });
    const input = el("input", {
      type: "file",
      id: `survey-file-${step.id}`,
      class: "visually-hidden",
      accept: step.accept.join(","),
      onchange: () => input.files[0] && send(input.files[0]),
    });

    async function send(file) {
      uploading = true;
      showStepError("");
      draw();
      refreshNext();
      try {
        applyView(await uploadFile(`${UPLOAD_PATH}${encodeURIComponent(step.id)}`, file));
      } catch (e) {
        showUploadError(step, `Couldn't upload ${file.name}: ${e.message}`);
      }
      uploading = false;
      input.value = "";
      draw();
      refreshNext();
    }

    function draw() {
      const now = survey.answers[step.id];
      const zone = el(
        "label",
        {
          class: "dropzone",
          for: input.id,
          ondragover: (e) => {
            e.preventDefault();
            zone.classList.add("over");
          },
          ondragleave: () => zone.classList.remove("over"),
          ondrop: (e) => {
            e.preventDefault();
            zone.classList.remove("over");
            const file = e.dataTransfer.files[0];
            if (file) send(file);
          },
        },
        el("strong", { text: uploading ? "Uploading…" : now ? "Replace the file" : "Choose a file" }),
        uploading ? null : el("span", { class: "muted", text: " or drop it here" }),
        el("span", {
          class: "muted small hint",
          text: `${step.accept.join(", ")} · up to ${bytes(step.max_bytes || 0)}`,
        }),
      );
      fill(box,
        now
          ? el(
              "p",
              { class: "file-done" },
              el("span", { class: "tick", "aria-hidden": "true", text: "✓" }),
              el("strong", { text: now.name }),
              el("span", { class: "muted", text: ` · ${bytes(now.size)} saved` }),
            )
          : null,
        now === null
          ? el("p", {
              class: "survey-note",
              text: `${keepsDraft(step) ? `${DRAFTED} (${LETTER_DRAFT_NAME})` : "Skipped: we'll use a standard style"}. Upload a ${step.id === "resume" ? "resume" : "letter"} here to copy its style instead.`,
            })
          : null,
        zone,
        input,
      );
    }

    draw();
    return { body: box, valid: () => !uploading && Boolean(survey.answers[step.id]), save: async () => null };
  }

  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

  // When an experience was, "Jun 2024 to Present" (the server's experience_dates); "" with no dates.
  function datesOf(x) {
    const shown = (text) => {
      if (text === "present") return "Present";
      const [year, month] = (text || "").split("-");
      return month ? `${MONTHS[month - 1]} ${year}` : year;
    };
    const [start, end] = [shown(x.start), shown(x.end)];
    if (start && end) return start === end ? start : `${start} to ${end}`;
    return start ? `From ${start}` : end ? `Until ${end}` : "";
  }

  // The person's experiences: one card each (a title, where and when, what they did, and links and files that
  // show it), starting with one, with more added below. A file is uploaded when it is picked
  // (attachments) and joins the answer when the experiences are saved.
  function experiencesScreen(step, answer) {
    // A date is saved as "2024-06", or "2024" with no month; a current experience's end as "present".
    const readDate = (text) => {
      const [, year, month] = /^(\d{4})(?:-(\d\d))?$/.exec(text || "") || [];
      return { year: year || "", month: month || "" };
    };
    // A month without its year is sent as it is ("-06"), for the server to say what is missing.
    const writeDate = (d) => d.year.trim() + (d.month ? `-${d.month}` : "");
    const blank = () => ({ title: "", company: "", start: readDate(""), end: readDate(""), present: false, description: "", links: [], files: [], skills: [], skillsDraft: "", linkDraft: "" });
    const copy = (x) => ({
      title: typeof x.title === "string" ? x.title : "",
      company: typeof x.company === "string" ? x.company : "",
      start: readDate(x.start),
      end: readDate(x.end),
      present: x.end === "present",
      description: typeof x.description === "string" ? x.description : "",
      links: Array.isArray(x.links) ? x.links.filter((l) => typeof l === "string") : [],
      files: Array.isArray(x.files) ? x.files.filter((f) => f && typeof f === "object").map((f) => ({ ...f })) : [],
      // Each saved skill stays one entry, even with a comma in it ("Planning, scheduling and
      // estimating"): only text typed into the skills box is split at its commas.
      skills: Array.isArray(x.skills) ? x.skills.filter((s) => typeof s === "string" && s.trim()) : [],
      skillsDraft: "",
      linkDraft: "",
    });
    // A card left empty is not an experience: work history is optional.
    const blankItem = (x) =>
      !x.title.trim() && !x.company.trim() && !writeDate(x.start) && !writeDate(x.end) && !x.present && !x.description.trim() && !x.links.length && !x.files.length && !x.skills.length && !(x.skillsDraft || "").trim() && !x.linkDraft.trim();
    const skillsIn = (text) => text.split(",").map((t) => t.trim()).filter(Boolean);
    const withSkills = (have, text) => {
      const out = [...have];
      for (const t of skillsIn(text)) if (!out.some((s) => same(s, t))) out.push(t);
      return out;
    };
    const badLink = (x) => Boolean(x.linkDraft.trim()) && !WEB_URL.test(x.linkDraft.trim());
    const withLink = (x) => {
      const text = x.linkDraft.trim();
      return text && !x.links.some((l) => same(l, text)) ? [...x.links, text] : x.links;
    };
    const items = Array.isArray(answer) ? answer.filter((x) => x && typeof x === "object").map(copy) : [];
    if (!items.length) items.push(blank());
    const max = step.max || 4000;
    const limit = step.limit || 25;
    const linksLimit = step.links_limit || 10;
    const filesLimit = step.files_limit || 10;
    let uploading = 0;
    const box = el("div", { class: "experiences" });

    function redraw(focus) {
      draw();
      refreshNext();
      const target = focus && $(focus);
      if (target) target.focus();
    }

    async function attach(item, file) {
      uploading++;
      showStepError("");
      redraw();
      try {
        item.files.push(await uploadFile("/api/onboarding/attachments", file));
      } catch (e) {
        showUploadError(step, `Couldn't attach ${file.name}: ${e.message}`);
      }
      uploading--;
      if (box.isConnected !== false) redraw();
    }

    function card(item, i) {
      const n = i + 1;
      const id = (part) => `exp-${i}-${part}`;
      const counter = el("span", { class: "muted small", text: `${item.description.length} / ${max}` });
      const about = el("textarea", {
        id: id("description"),
        rows: 5,
        maxlength: max,
        placeholder: step.description_placeholder || "",
        oninput: (e) => {
          item.description = e.target.value;
          counter.textContent = `${item.description.length} / ${max}`;
          refreshNext();
        },
      });
      about.value = item.description;
      const problem = el("span", { class: "field-error", hidden: !item.linkError, text: "Start the link with https://" });
      const link = el("input", {
        type: "url",
        id: id("link"),
        maxlength: 200,
        placeholder: step.link_placeholder || "https://your-work-or-portfolio.com",
        "aria-label": `A link for experience ${n}`,
        disabled: item.links.length >= linksLimit,
        oninput: (e) => {
          item.linkDraft = e.target.value;
          item.linkError = false;
          problem.hidden = true;
          refreshNext();
        },
        onkeydown: (e) => {
          if (e.key === "Enter") {
            e.preventDefault(); // Enter adds the link; Next moves on
            addLink();
          }
        },
      });
      link.value = item.linkDraft;
      function addLink() {
        if (!item.linkDraft.trim()) return;
        if (badLink(item)) {
          item.linkError = true;
          problem.hidden = false;
          return;
        }
        item.links = withLink(item);
        item.linkDraft = "";
        redraw(`#${id("link")}`);
      }
      const skill = el("input", {
        type: "text",
        id: id("skills"),
        maxlength: 300,
        placeholder: "e.g. Blueprint reading, Conduit bending, Oil painting, Python",
        "aria-label": `A skill for experience ${n}`,
        oninput: (e) => {
          item.skillsDraft = e.target.value;
        },
        onkeydown: (e) => {
          if (e.key === "Enter") {
            e.preventDefault(); // Enter adds the skill; Next moves on
            addSkill();
          }
        },
      });
      skill.value = item.skillsDraft;
      function addSkill() {
        item.skills = withSkills(item.skills, item.skillsDraft);
        item.skillsDraft = "";
        redraw(`#${id("skills")}`);
      }
      // A start or end date: its month (which may be left out) and its year.
      const date = (which, name, off) => {
        const d = item[which];
        const month = el(
          "select",
          { id: id(`${which}-month`), "aria-label": `${name} month`, disabled: off, onchange: (e) => (d.month = e.target.value) },
          el("option", { value: "", text: "Month" }),
          MONTHS.map((m, k) => el("option", { value: String(k + 1).padStart(2, "0"), text: m })),
        );
        month.value = off ? "" : d.month;
        return el(
          "div",
          { class: "field", role: "group", "aria-label": `${name} date` },
          el("span", { class: "field-label", text: `${name} (optional)` }),
          el(
            "div",
            { class: "experience-date" },
            month,
            el("input", {
              type: "text",
              inputmode: "numeric",
              id: id(`${which}-year`),
              maxlength: 4,
              placeholder: "Year",
              "aria-label": `${name} year`,
              value: off ? "" : d.year,
              disabled: off,
              oninput: (e) => {
                d.year = e.target.value;
                refreshNext();
              },
            }),
          ),
        );
      };
      const file = el("input", {
        type: "file",
        id: id("file"),
        class: "visually-hidden",
        accept: step.accept.join(","),
        disabled: item.files.length >= filesLimit,
        onchange: () => file.files[0] && attach(item, file.files[0]),
      });
      const remove = (what, list, x) =>
        el("button", {
          type: "button",
          class: "link",
          text: "Remove",
          "aria-label": `Remove ${what}`,
          onclick: () => {
            list.splice(list.indexOf(x), 1);
            redraw();
          },
        });
      return el(
        "section",
        { class: "experience", "aria-labelledby": id("head") },
        el(
          "div",
          { class: "experience-head" },
          el("h2", { id: id("head"), text: `Experience ${n}` }),
          el("span", { class: "spacer" }),
          items.length > 1 ? remove(`experience ${n}`, items, item) : null,
        ),
        el(
          "div",
          { class: "field" },
          el("label", { class: "field-label", for: id("title"), text: "Title" }),
          el("input", {
            type: "text",
            id: id("title"),
            maxlength: 200,
            required: true,
            placeholder: step.title_placeholder || "",
            value: item.title,
            oninput: (e) => {
              item.title = e.target.value;
              refreshNext();
            },
          }),
        ),
        el(
          "div",
          { class: "field" },
          el("label", { class: "field-label", for: id("company"), text: "Company or organization (optional)" }),
          el("input", {
            type: "text",
            id: id("company"),
            maxlength: 200,
            placeholder: step.company_placeholder || "",
            value: item.company,
            oninput: (e) => {
              item.company = e.target.value;
              refreshNext();
            },
          }),
        ),
        el(
          "div",
          { class: "experience-dates" },
          date("start", "Start", false),
          date("end", "End", item.present),
          el(
            "label",
            { class: "experience-present", for: id("present") },
            el("input", {
              type: "checkbox",
              id: id("present"),
              checked: item.present,
              onchange: (e) => {
                item.present = e.target.checked;
                redraw(`#${id("present")}`);
              },
            }),
            "Present (still doing this)",
          ),
        ),
        el(
          "div",
          { class: "field" },
          el("label", { class: "field-label", for: id("description"), text: "What you did" }),
          el("div", { class: "textbox" }, about, counter),
        ),
        el(
          "div",
          { class: "field" },
          el("label", { class: "field-label", for: id("skills"), text: "Skills, tools, or mediums (optional)" }),
          item.skills.length
            ? el(
                "ul",
                { class: "experience-list" },
                item.skills.map((sk) => el("li", {}, el("span", { class: "experience-item", text: sk }), remove(`skill ${sk}`, item.skills, sk))),
              )
            : null,
          el(
            "div",
            { class: "add-row" },
            skill,
            el("button", {
              type: "button",
              text: "Add skill",
              "aria-label": `Add skill to experience ${n}`,
              onclick: addSkill,
            }),
          ),
        ),
        el(
          "div",
          { class: "field" },
          el("label", { class: "field-label", for: id("link"), text: "Links (optional)" }),
          item.links.length
            ? el(
                "ul",
                { class: "experience-list" },
                item.links.map((l) => el("li", {}, el("span", { class: "experience-item", text: l }), remove(`link ${l}`, item.links, l))),
              )
            : null,
          el(
            "div",
            { class: "add-row" },
            link,
            el("button", {
              type: "button",
              text: "Add link",
              "aria-label": `Add link to experience ${n}`,
              disabled: item.links.length >= linksLimit,
              onclick: addLink,
            }),
          ),
          problem,
        ),
        el(
          "div",
          { class: "field" },
          el("span", { class: "field-label", text: "Files (optional)" }),
          item.files.length
            ? el(
                "ul",
                { class: "experience-list" },
                item.files.map((f) =>
                  el(
                    "li",
                    {},
                    el("span", { class: "experience-item", text: f.name }),
                    el("span", { class: "muted small", text: bytes(f.size || 0) }),
                    remove(`file ${f.name}`, item.files, f),
                  ),
                ),
              )
            : null,
          item.files.length < filesLimit
            ? el(
                "label",
                { class: "attach", for: id("file") },
                el("strong", { text: uploading ? "Uploading…" : "Attach a file" }),
                el("span", {
                  class: "muted small hint",
                  text: ` ${step.accept.join(", ")} · up to ${bytes(step.max_bytes || 0)}`,
                }),
              )
            : null,
          file,
        ),
      );
    }

    function draw() {
      fill(
        box,
        ...items.map(card),
        el("button", {
          type: "button",
          class: "add-experience",
          text: "Add another experience",
          disabled: items.length >= limit,
          onclick: () => {
            items.push(blank());
            redraw(`#exp-${items.length - 1}-title`);
          },
        }),
      );
    }

    draw();
    return {
      body: box,
      value: () =>
        items.filter((x) => !blankItem(x)).map((x) => {
          const entry = { title: x.title.trim(), description: x.description.trim(), links: withLink(x), files: x.files };
          const skills = withSkills(x.skills, x.skillsDraft || ""); // a skill typed but not added counts
          if (skills.length) entry.skills = skills;
          const given = { company: x.company.trim(), start: writeDate(x.start), end: x.present ? "present" : writeDate(x.end) };
          for (const [k, text] of Object.entries(given)) if (text) entry[k] = text;
          return entry;
        }),
      valid: () =>
        !uploading &&
        items.length >= (step.min ?? 1) &&
        // A bad link leaves Next on, so that pressing it says what is wrong (refused).
        items.every((x) => blankItem(x) || badLink(x) || (x.title.trim() && x.description.trim() && x.description.length <= max)),
      // Whether a link typed but not added can't be saved: shows each one's error.
      refused: () => {
        const bad = items.filter(badLink);
        if (!bad.length) return false;
        for (const x of bad) x.linkError = true;
        redraw(`#exp-${items.indexOf(bad[0])}-link`);
        return true;
      },
    };
  }

  // Whether an input tagged for an occupation group (creative, trades) is shown: when the
  // person's chosen fields match the group, when no fields are chosen yet, or when it already
  // holds a saved value so it can always be edited.
  function shownFor(step, f, answer) {
    if (!f.for) return true;
    if (answer && answer[f.key]) return true;
    const picked = survey.answers.fields || [];
    if (!picked.length) return true;
    const words = (step.groups || {})[f.for] || [];
    return picked.some((p) => words.some((w) => String(p).toLowerCase().includes(w)));
  }

  function fieldsScreen(step, answer) {
    const value = {};
    const inputs = step.inputs.filter((f) => shownFor(step, f, answer));
    for (const f of inputs) {
      const given = answer && Object.prototype.hasOwnProperty.call(answer, f.key) ? answer[f.key] : undefined;
      value[f.key] = given !== undefined ? given : f.type === "yesno" ? null : "";
    }
    const urlOk = (text) => !text || WEB_URL.test(text);
    // A full name needs a first and a last part (the server checks the same).
    const nameOk = (text) => !text || text.split(/\s+/).length >= 2;
    const formatOk = (f) =>
      f.type === "url"
        ? urlOk(value[f.key])
        : f.type === "zip"
          ? !value[f.key] || ZIP.test(value[f.key])
          : f.type === "name"
            ? nameOk(value[f.key])
            : true;
    const problemText = (f) =>
      f.problem || (f.type === "zip" ? "Use a 5-digit ZIP like 02108" : "Start the link with https://");

    const rows = inputs.map((f) => {
      const id = `survey-${step.id}-${f.key}`;
      if (f.type === "yesno") {
        const choices = [
          ["Yes", true],
          ["No", false],
          [f.unset_label || "Prefer not to say", null],
        ];
        const group = el(
          "div",
          { class: "opts", role: "radiogroup", "aria-labelledby": `${id}-label` },
          choices.map(([label, v]) =>
            el("button", {
              type: "button",
              class: "opt",
              role: "radio",
              "aria-checked": String(value[f.key] === v),
              text: label,
              onclick: (e) => {
                value[f.key] = v;
                for (const b of group.children) b.setAttribute("aria-checked", String(b === e.target));
                refreshNext();
              },
            }),
          ),
        );
        return el("div", { class: "field" }, el("span", { class: "field-label", id: `${id}-label`, text: f.label }), group);
      }
      const problem = el("span", { class: "field-error", hidden: true, text: problemText(f) });
      const input = el("input", {
        type: f.type === "url" || f.type === "email" ? f.type : "text",
        id,
        maxlength: f.type === "zip" ? 10 : 200,
        inputmode: f.type === "zip" ? "numeric" : null,
        placeholder: f.placeholder || "",
        value: value[f.key],
        required: f.required,
        autocomplete: AUTOCOMPLETE[f.type] || (f.key === "city" || f.key === "home" ? "address-level2" : "off"),
        oninput: (e) => {
          value[f.key] = e.target.value.trim();
          problem.hidden = formatOk(f);
          refreshNext();
        },
      });
      return el(
        "div",
        { class: "field" },
        el("label", { class: "field-label", for: id, text: f.label + (f.required ? "" : " (optional)") }),
        input,
        problem,
      );
    });

    return {
      body: el("div", { class: "fields" }, rows),
      value: () => value,
      valid: () =>
        inputs.every((f) => (!f.required || value[f.key]) && formatOk(f)),
    };
  }

  function textScreen(step, answer) {
    let text = typeof answer === "string" ? answer : "";
    const max = step.max || 4000;
    const counter = el("span", { class: "muted small", text: `${text.length} / ${max}` });
    const area = el("textarea", {
      id: `survey-${step.id}`,
      rows: 6,
      maxlength: max,
      placeholder: step.placeholder || "",
      "aria-labelledby": survey.labelId,
      oninput: (e) => {
        text = e.target.value;
        counter.textContent = `${text.length} / ${max}`;
        refreshNext();
      },
    });
    area.value = text;
    return {
      body: el("div", { class: "textbox" }, area, counter),
      value: () => text,
      valid: () => text.length <= max,
    };
  }

  function rankScreen(step, answer) {
    const labels = Object.fromEntries(step.options.map((o) => [o.value, o.label]));
    const values = step.options.map((o) => o.value);
    // A step with a min lets options be switched off ("not interested"): its answer lists only
    // the ones left on, so an older answer that lists every option means all on. A step without
    // one ranks every option: an answer saved before an option was asked keeps its order, with
    // the newer option after it.
    const canLeaveOut = step.min !== undefined;
    const fits =
      Array.isArray(answer) &&
      answer.length > 0 &&
      answer.every((v) => v in labels) &&
      new Set(answer).size === answer.length &&
      (!canLeaveOut || answer.length >= step.min);
    const order = fits ? [...answer, ...values.filter((v) => !answer.includes(v))] : values;
    const off = new Set(fits && canLeaveOut ? values.filter((v) => !answer.includes(v)) : []);
    const kept = () => order.filter((v) => !off.has(v));
    let toggles = {}; // value -> its "not interested" switch, as last drawn
    const ranked = orderList(`${step.label}, most important first`, move);
    const list = ranked.list;

    function move(from, to) {
      if (to < 0 || to >= order.length || from === to) return;
      const [item] = order.splice(from, 1);
      order.splice(to, 0, item);
      draw();
    }

    function toggle(value) {
      if (off.has(value)) off.delete(value);
      else if (kept().length > step.min) off.add(value);
      draw();
      toggles[value].focus(); // the drawn item's switch, now saying the opposite
    }

    function draw() {
      const onList = kept();
      toggles = {};
      ranked.draw(
        order.map((value) => {
          const isOff = off.has(value);
          return {
            label: labels[value],
            num: isOff ? "–" : String(onList.indexOf(value) + 1),
            off: isOff,
            extra: canLeaveOut
              ? (toggles[value] = el("button", {
                  type: "button",
                  class: "rank-toggle",
                  "aria-label": isOff ? `Include ${labels[value]}` : `Not interested in ${labels[value]}`,
                  title: isOff ? "Include this again" : "Leave this out",
                  disabled: !isOff && onList.length <= step.min,
                  text: isOff ? "Include" : "Not interested",
                  onclick: () => toggle(value),
                }))
              : null,
          };
        }),
      );
    }

    draw();
    // The companies are picked: pull their jobs meanwhile. Editing a saved order on the profile
    // only shows the pull as it stands: a new order ranks the same jobs and needs no scan.
    if (step.pull) (survey.editing && answered(step) ? showPull : startPull)();
    return {
      body: el("div", { class: "rank" }, list, step.pull ? pullPanel() : null),
      value: () => kept(),
      valid: () => !canLeaveOut || kept().length >= step.min,
    };
  }

  // The people who can vouch for the person: one card each, starting with one. Who they are and
  // how the person knows them is what the AI picks from for a job whose form asks for references.
  function referencesScreen(step, answer) {
    const KEYS = ["name", "relation", "email", "phone", "role", "company", "closeness", "notes"];
    const read = (x) => Object.fromEntries(KEYS.map((k) => [k, typeof x[k] === "string" ? x[k] : ""]));
    const blankItem = (x) => KEYS.every((k) => !x[k].trim()); // an empty card is no reference
    const complete = (x) => Boolean(x.name.trim() && x.relation.trim() && (x.email.trim() || x.phone.trim()));
    const items = Array.isArray(answer) ? answer.filter((x) => x && typeof x === "object").map(read) : [];
    if (!items.length) items.push(read({}));
    const max = step.max || 1000;
    const limit = step.limit || 25;
    const box = el("div", { class: "experiences" });

    function redraw(focus) {
      draw();
      refreshNext();
      const target = focus && $(focus);
      if (target) target.focus();
    }

    function card(item, i) {
      const n = i + 1;
      const id = (part) => `ref-${i}-${part}`;
      const set = (key) => (e) => {
        item[key] = e.target.value;
        refreshNext();
      };
      const field = (key, label, input) =>
        el("div", { class: "field" }, el("label", { class: "field-label", for: id(key), text: label }), input);
      const line = (key, label, placeholder, type = "text", required = false) =>
        field(
          key,
          label,
          el("input", { type, id: id(key), maxlength: 200, required, placeholder, value: item[key], oninput: set(key) }),
        );
      const closeness = el(
        "select",
        { id: id("closeness"), onchange: set("closeness") },
        el("option", { value: "", text: "Choose one" }),
        (step.closeness || []).map((o) => el("option", { value: o.value, text: o.label })),
      );
      closeness.value = item.closeness;
      const counter = el("span", { class: "muted small", text: `${item.notes.length} / ${max}` });
      const notes = el("textarea", {
        id: id("notes"),
        rows: 4,
        maxlength: max,
        placeholder: "What they saw you do, what they can speak to, or when to contact them",
        oninput: (e) => {
          item.notes = e.target.value;
          counter.textContent = `${item.notes.length} / ${max}`;
          refreshNext();
        },
      });
      notes.value = item.notes;
      return el(
        "section",
        { class: "experience", "aria-labelledby": id("head") },
        el(
          "div",
          { class: "experience-head" },
          el("h2", { id: id("head"), text: `Reference ${n}` }),
          el("span", { class: "spacer" }),
          items.length > 1
            ? el("button", {
                type: "button",
                class: "link",
                text: "Remove",
                "aria-label": `Remove reference ${n}`,
                onclick: () => {
                  items.splice(items.indexOf(item), 1);
                  redraw();
                },
              })
            : null,
        ),
        line("name", "Name", "e.g. Dana Reyes", "text", true),
        line("relation", "How you know them", "e.g. My manager for two years, professor, or client", "text", true),
        el("p", { class: "muted small", text: "Give an email, a phone number, or both." }),
        line("email", "Email", "dana@example.com", "email"),
        line("phone", "Phone", "555-555-0100", "tel"),
        line("role", "Their role (optional)", "e.g. Engineering Manager"),
        line("company", "Their company or organization (optional)", "e.g. Acme Robotics"),
        field("closeness", "How well you know them (optional)", closeness),
        field("notes", "Anything else about them (optional)", el("div", { class: "textbox" }, notes, counter)),
      );
    }

    function draw() {
      fill(
        box,
        ...items.map(card),
        el("button", {
          type: "button",
          class: "add-experience",
          text: "Add another reference",
          disabled: items.length >= limit,
          onclick: () => {
            items.push(read({}));
            redraw(`#ref-${items.length - 1}-name`);
          },
        }),
      );
    }

    draw();
    return {
      body: box,
      value: () =>
        items
          .filter((x) => !blankItem(x))
          .map((x) => Object.fromEntries(KEYS.map((k) => [k, x[k].trim()]).filter(([, text]) => text))),
      valid: () => items.every((x) => blankItem(x) || complete(x)),
    };
  }

  const SCREENS = {
    multi: multiScreen,
    single: singleScreen,
    companies: companiesScreen,
    file: fileScreen,
    fields: fieldsScreen,
    text: textScreen,
    rank: rankScreen,
    experiences: experiencesScreen,
    references: referencesScreen,
  };

  // --- the job pull, shown while ranking priorities and on the summary ---

  function pullPanel() {
    survey.pullBox = el("section", { class: "pull", "aria-live": "polite" });
    drawPull();
    return survey.pullBox;
  }

  function drawPull() {
    const box = survey.pullBox;
    if (!box) return;
    const pull = survey.pull;
    if (!pull) {
      box.replaceChildren(el("p", { class: "muted", text: "Starting to pull jobs from your companies…" }));
      return;
    }
    if (pull.error) {
      box.replaceChildren(el("p", { class: "muted", text: `Jobs aren't being pulled yet: ${pull.error}` }));
      return;
    }
    if (pull.state === "idle") {
      box.replaceChildren(
        el("p", {
          class: "muted",
          text: survey.complete
            ? "Your companies aren't being scanned now. To look for new jobs, scan them from the Companies tab."
            : "Jobs are pulled from your companies while you rank your priorities.",
        }),
      );
      return;
    }
    const all = pull.companies;
    const done = all.filter(checked).length;
    const running = pull.state === "running";
    const fill = el("span");
    fill.style.width = `${all.length ? (100 * done) / all.length : 0}%`; // CSSOM: the CSP blocks style=""
    box.replaceChildren(
      el(
        "div",
        { class: "pull-head" },
        running ? el("span", { class: "spinner", "aria-hidden": "true" }) : null,
        el("strong", {
          text: running
            ? `Pulling jobs from your ${all.length} ${all.length === 1 ? "company" : "companies"}…`
            : `Checked all ${all.length} ${all.length === 1 ? "company" : "companies"}`,
        }),
        el("span", { class: "muted", text: `${done} of ${all.length}` }),
      ),
      el("div", { class: "survey-bar small-bar" }, fill),
      el(
        "ul",
        { class: "pull-list" },
        all.map((c) =>
          el(
            "li",
            {},
            el("span", { class: `badge ${c.state}`, text: c.state }),
            el("span", { class: "pull-name", text: c.name }),
            el("span", { class: "muted", text: c.message }),
          ),
        ),
      ),
      el("p", {
        class: "muted small",
        text: "Each company's jobs that match your job titles and level are saved to your job list. An AI looks up the job board of any company we don't know yet; a company it can't find one for is skipped.",
      }),
    );
  }

  // The jobs a pull has saved so far: each finished company's matches go straight into the
  // job database.
  function pulledJobs(pull) {
    return (pull.companies || []).reduce((n, c) => n + (Number.isInteger(c.jobs) ? c.jobs : 0), 0);
  }

  // How far a running pull has got, for the Jobs tab's progress line: null when none is running.
  function pullProgress(pull) {
    if (pull.error || pull.state !== "running") return null;
    const all = pull.companies || [];
    return { done: all.filter(checked).length, total: all.length, jobs: pulledJobs(pull) };
  }

  function checked(company) {
    return company.state !== "queued" && company.state !== "running";
  }

  // A newer snapshot of the pull: when it has saved more jobs since the last one, reload the
  // Jobs tab so they show while the rest of the companies are still being checked. The first
  // snapshot only sets the count: the Jobs tab loads what was saved before the page opened.
  function sawPull(pull) {
    survey.pull = pull;
    if (window.showPullProgress) window.showPullProgress(pullProgress(pull));
    if (pull.error) return;
    const jobs = pulledJobs(pull);
    const more = survey.pulledJobs !== null && jobs > survey.pulledJobs;
    survey.pulledJobs = jobs;
    if (more) reloadJobs();
  }

  // Poll a running pull until it ends, on any screen or tab: its panel is redrawn while it is
  // shown, and the Jobs tab picks up each company's jobs as they are saved.
  function pollPull() {
    clearTimeout(survey.pullTimer);
    if (!survey.pull || survey.pull.state !== "running") return;
    survey.pullTimer = setTimeout(async () => {
      try {
        sawPull(await api("/api/onboarding/pull"));
      } catch {
        // the server may be restarting; try again next time
      }
      drawPull();
      pollPull();
    }, PULL_POLL);
  }

  async function startPull() {
    try {
      sawPull(await api("/api/onboarding/pull", {}));
    } catch (e) {
      sawPull({ state: "error", error: e.message, companies: [] });
    }
    drawPull();
    pollPull();
  }

  async function showPull() {
    try {
      sawPull(await api("/api/onboarding/pull"));
    } catch (e) {
      sawPull({ state: "error", error: e.message, companies: [] });
    }
    drawPull();
    pollPull();
  }

  // --- the commute tiers drafted around the home, shown on the basics screen and the summary ---

  function commutePanel() {
    survey.commuteBox = el("section", { class: "commute", "aria-live": "polite", hidden: true });
    showCommute();
    return survey.commuteBox;
  }

  function tierSizes(sizes) {
    const places = (n) => (n ? `${n} ${n === 1 ? "place" : "places"}` : "none");
    return Object.entries(sizes || {})
      .map(([tier, n]) => `tier ${tier}: ${places(n)}`)
      .join(", ");
  }

  function drawCommute() {
    const box = survey.commuteBox;
    if (!box) return;
    const c = survey.commute;
    const home = (c && c.home) || "";
    const nearby = `only ${home} counts as nearby`;
    const sizes = tierSizes(c && c.sizes); // "" without tiers for this home
    const button = (text, cls) =>
      el("button", { type: "button", class: cls, text, onclick: redraftCommute });
    let shown = null; // nothing before a home is saved
    if (!home) shown = null;
    else if (c.state === "drafting")
      shown = el(
        "p",
        { class: "survey-note", role: "status" },
        el("span", { class: "spinner", "aria-hidden": "true" }),
        ` Drafting commute tiers around ${home}: the towns near enough to commute to. ` +
          `Until they're ready, ${sizes ? "the earlier tiers are still used" : nearby}.`,
      );
    else if (c.state === "ready" && c.error)
      shown = el(
        "div",
        { class: "survey-warn", role: "alert" },
        el("p", { text: `Couldn't draft commute tiers around ${home} again: ${c.error}` }),
        el("p", { class: "muted", text: `The earlier tiers are still used: ${sizes}.` }),
        button("Try again"),
      );
    else if (c.state === "ready")
      shown = el(
        "p",
        { class: "survey-note" },
        `Commute tiers around ${home} are ready: ${sizes}. Jobs nearer you rank first. `,
        button("Draft again", "link"),
      );
    else if (c.state === "failed")
      shown = el(
        "div",
        { class: "survey-warn", role: "alert" },
        el("p", { text: `Couldn't draft commute tiers around ${home}: ${c.error || "something went wrong"}` }),
        el("p", { class: "muted", text: `Until they're drafted, ${nearby}.` }),
        button("Try again"),
      );
    else if (c.state === "idle")
      shown = el(
        "p",
        { class: "survey-note" },
        `Commute tiers around ${home} haven't been drafted yet, so ${nearby}. `,
        button("Draft them", "link"),
      );
    else if (c.state === "unavailable")
      shown = el("p", { class: "survey-note", text: `For now, ${nearby}. ${c.error}` });
    else if (c.state === "error")
      shown = el("p", { class: "muted", text: `Couldn't check the commute tiers: ${c.error}` });
    box.hidden = !shown;
    fill(box, shown);
  }

  // Ask the server about the commute tiers (with a body: to draft them again) and show its
  // answer, or what failed(error) makes of a failed request, unless something newer was asked
  // meanwhile. Tiers that became ready since the last answer rank the jobs, so the Jobs tab
  // reloads; the first answer only sets where they stand, as in sawPull, and ready with an
  // error means a redraft failed and the tiers are the earlier ones.
  async function askCommute(failed, body) {
    clearTimeout(survey.commuteTimer);
    const asked = ++survey.commuteAsked;
    const before = survey.commute;
    let now;
    try {
      now = await api("/api/onboarding/commute", body);
    } catch (e) {
      now = failed(e);
    }
    if (asked !== survey.commuteAsked) return;
    survey.commute = now;
    const wasReady = before && before.state === "ready" && before.home === now.home;
    if (before && now.state === "ready" && !now.error && !wasReady) reloadJobs();
    drawCommute();
    pollCommute();
  }

  // Poll a running draft until it ends, on any screen or tab: its panel is redrawn while it is
  // shown, and the Jobs tab is ranked by the tiers once they are ready.
  function pollCommute() {
    clearTimeout(survey.commuteTimer);
    if (!survey.commute || survey.commute.state !== "drafting") return;
    // After a failed request the server may be restarting: try again next time.
    survey.commuteTimer = setTimeout(() => askCommute(() => survey.commute), COMMUTE_POLL);
  }

  function showCommute() {
    return askCommute((e) =>
      survey.commute && survey.commute.state === "drafting"
        ? survey.commute // still being waited for: the next poll asks again
        : { state: "error", home: "", error: e.message },
    );
  }

  async function redraftCommute() {
    const before = survey.commute || {};
    survey.commute = { ...before, state: "drafting", error: "" };
    drawCommute();
    const state = before.state === "ready" ? "ready" : "failed"; // tiers it had are still there
    await askCommute((e) => ({ ...before, state, error: e.message }), {});
  }

  // --- the summary ---

  // The summary's sections, in order, by the steps each holds. A step none names goes under
  // "More", so a new question always shows.
  const SECTIONS = [
    ["You", ["personal", "education", "links"]],
    ["The work", ["fields", "titles", "experience", "workplace", "location"]],
    ["Employers", ["company_types", "companies"]],
    ["Experiences and style guides", ["experiences", "resume", "cover_letter", "references"]],
    ["Eligibility and priorities", ["authorization", "priorities", "causes", "extra"]],
  ];
  const COMPANIES_SHOWN = 12;
  const DESCRIPTION_SHOWN = 200; // characters of each experience's description; the editor has it all

  const tag = (text, extra = "") => el("span", { class: `tag${extra}`, text });
  const tags = (texts, extra) => el("span", { class: "tags" }, texts.map((t) => tag(t, extra)));
  const quiet = (text) => el("span", { class: "summary-empty", text });
  const optionLabel = (step, x) => (step.options.find((o) => o.value === x) || { label: x }).label;
  const selectedCompanies = () => (survey.answers.companies || []).filter((c) => c.selected);

  // --- the other ways each job title is written, which scans match too ---

  function variantsPanel() {
    survey.variantsBox = el("div", { class: "variants" });
    drawVariants();
    pollVariants();
    return survey.variantsBox;
  }

  // title's list, or undefined for a title nothing was drafted or added for (any case, as the
  // scan reads them).
  function variantsOf(title) {
    const key = Object.keys(survey.variants).find((t) => same(t, title));
    return key !== undefined && Array.isArray(survey.variants[key]) ? survey.variants[key] : undefined;
  }

  function drawVariants() {
    if (!survey.variantsBox) return;
    keepTyping(survey.variantsBox, () =>
      fill(
        survey.variantsBox,
        el("p", { class: "muted", text: "Scans also match these other ways to write each title:" }),
        ...(survey.answers.titles || []).map(variantsRow),
      ),
    );
  }

  function variantsRow(title) {
    const listed = variantsOf(title);
    const drafting = survey.variantsBusy === title || (survey.variantsDrafting && !listed);
    const error = survey.variantsError;
    const link = (text, label, onclick, extra = {}) =>
      el("button", { type: "button", class: "link", text, "aria-label": label, onclick, disabled: !!survey.variantsBusy, ...extra });
    return el(
      "div",
      { class: "variants-row" },
      el("strong", { text: title }),
      (listed || []).map((v) =>
        el("span", { class: "variant" }, el("span", { text: v }), link("×", `Remove ${v} from ${title}`, () => changeVariants("remove", title, v))),
      ),
      drafting
        ? el("span", { class: "muted", role: "status", text: "Drafting…" })
        : listed && listed.length
          ? null
          : quiet(listed ? "None" : "Not drafted yet"),
      survey.variantsAdding === title
        ? addVariantForm(title)
        : link("Add", `Add another way to write ${title}`, () => {
            const open = survey.variantForm;
            const typed = open ? open.input.value.trim() : "";
            if (typed && !window.confirm(`Discard “${typed}”, typed for ${open.title}?`)) return;
            survey.variantForm = null;
            survey.variantsAdding = title;
            drawVariants();
            $("#variant-new").focus();
          }),
      drafting
        ? null
        : link(listed ? "Draft again" : "Draft", `Draft other ways to write ${title}${listed ? " again" : ""}`, () => changeVariants("draft", title), {
            title: listed ? "Ask the AI again: its list replaces this one, what you added included" : "Ask the AI for them",
          }),
      error && error.title === title ? el("span", { class: "survey-warn", role: "alert", text: error.message }) : null,
    );
  }

  function addVariantForm(title) {
    if (survey.variantForm && survey.variantForm.title === title) return survey.variantForm.form;
    const input = el("input", { id: "variant-new", type: "text", maxlength: "100", "aria-label": `Another way to write ${title}` });
    const add = () => {
      if (input.value.trim()) changeVariants("add", title, input.value);
    };
    const form = el(
      "form",
      {
        class: "variant-add",
        onsubmit: (e) => {
          e.preventDefault();
          add();
        },
      },
      input,
      el("button", { type: "submit", text: "Save", "aria-label": `Save another way to write ${title}` }),
      el("button", {
        type: "button",
        class: "link",
        text: "Cancel",
        "aria-label": `Cancel adding to ${title}`,
        onclick: () => {
          survey.variantsAdding = "";
          survey.variantForm = null;
          survey.variantsError = null;
          drawVariants();
        },
      }),
    );
    survey.variantForm = { title, input, form };
    return form;
  }

  // Add or remove one of title's variants, or have the AI draft its list again. A refused add
  // keeps what was typed, as does any other change made while one is being typed.
  async function changeVariants(action, title, variant) {
    if (survey.variantsBusy) return;
    survey.variantsError = null;
    if (action === "draft") {
      survey.variantsBusy = title;
      drawVariants();
    }
    try {
      applyVariants(await api(`${VARIANTS_PATH}/${action}`, action === "draft" ? { title } : { title, variant }));
      const open = survey.variantForm;
      if (action === "add" && open && open.title === title && open.input.value === variant) {
        survey.variantsAdding = ""; // saved as typed: its box closes
        survey.variantForm = null;
      }
    } catch (e) {
      survey.variantsError = { title, message: `Couldn't change this list: ${e.message}` };
    }
    survey.variantsBusy = "";
    drawVariants();
    const input = $("#variant-new");
    if (action === "add" && survey.variantsError && input) input.focus();
  }

  // While the AI drafts in the background (after the titles are saved), look again until it's done.
  function pollVariants() {
    clearTimeout(survey.variantsTimer);
    if (!survey.variantsDrafting) return;
    survey.variantsTimer = setTimeout(async () => {
      if (!survey.variantsBox || !survey.variantsBox.isConnected) return; // left the page
      try {
        applyVariants(await api(VARIANTS_PATH));
      } catch {
        // the server may be restarting; try again next time
      }
      if (!survey.variantsAdding) drawVariants(); // never under someone typing
      pollVariants();
    }, VARIANTS_POLL);
  }

  // The cover letter style an earlier build drafted for a skipped letter, which every letter
  // follows: a download of it, and a button that discards it so letters use the standard style.
  function letterDraftView() {
    return el(
      "span",
      { class: "summary-file" },
      el("span", { class: "summary-empty", text: DRAFTED }),
      el("a", { href: LETTER_DRAFT_PATH, download: LETTER_DRAFT_NAME, text: `Download ${LETTER_DRAFT_NAME}` }),
      el("button", { type: "button", class: "link", text: "Use a standard style instead", onclick: dropLetterDraft }),
      survey.draftError ? el("span", { class: "survey-warn", role: "alert", text: survey.draftError }) : null,
    );
  }

  async function dropLetterDraft() {
    if (survey.busy) return;
    survey.busy = true;
    survey.draftError = "";
    try {
      applyView(await api(`${LETTER_DRAFT_PATH}/remove`, {}));
    } catch (e) {
      survey.draftError = `Couldn't discard the drafted style: ${e.message}`;
    }
    survey.busy = false;
    render("#edit-cover_letter");
  }

  // text cut to its first max characters, back to the last whole word, with "..." for the rest.
  function shortened(text, max) {
    const chars = [...text.trim()]; // by code point, so an emoji is never cut in half
    if (chars.length <= max) return text;
    const start = chars.slice(0, max).join("");
    const whole = /\s/.test(chars[max]) ? start : start.replace(/\s\S*$/, "");
    return `${whole.trimEnd()}...`;
  }

  // One answer drawn for the summary: tags for picks, a numbered list for a ranking, label and
  // value pairs for a form, the file for an upload. Answer values are only ever set as text.
  function answerView(step) {
    if (!answered(step)) return quiet("Not answered yet");
    const v = survey.answers[step.id];
    switch (step.kind) {
      case "multi":
        return v.length ? tags(v) : quiet("None picked");
      case "single":
        return tags([optionLabel(step, v)]);
      case "companies": {
        const kept = v.filter((c) => c.selected).sort(byName).map((c) => c.name);
        const more = kept.length - COMPANIES_SHOWN;
        return el(
          "div",
          { class: "summary-companies" },
          el("span", { class: "summary-count", text: `${kept.length} selected` }),
          el(
            "span",
            { class: "tags" },
            kept.slice(0, COMPANIES_SHOWN).map((name) => tag(name)),
            more > 0 ? tag(`+${more} more`, " more") : null,
          ),
        );
      }
      case "file":
        if (v) {
          return el(
            "span",
            { class: "summary-file" },
            el("span", { class: "summary-file-name", text: v.name }),
            el("span", { class: "muted", text: bytes(v.size) }),
            el("a", {
              href: `${UPLOAD_PATH}${encodeURIComponent(step.id)}`,
              download: v.name,
              "aria-label": `Download ${v.name}`,
              text: "Download",
            }),
          );
        }
        return keepsDraft(step) ? letterDraftView() : quiet("Skipped: we'll use a standard style");
      case "experiences": {
        const list = (Array.isArray(v) ? v : []).filter((x) => x && typeof x === "object" && x.title);
        if (!list.length) return quiet("None added");
        return el(
          "div",
          { class: "summary-experiences" },
          list.map((x) => {
            const shown = [
              ...(x.skills || []),
              ...(x.links || []).map((l) => hostOf(l) || l),
              ...(x.files || []).map((f) => f.name),
            ];
            return el(
              "div",
              { class: "summary-experience" },
              el("strong", { text: x.title }),
              x.company || datesOf(x)
                ? el("span", { class: "muted small", text: [x.company, datesOf(x)].filter(Boolean).join(" · ") })
                : null,
              x.description ? el("p", { class: "summary-text", text: shortened(x.description, DESCRIPTION_SHOWN) }) : null,
              shown.length ? tags(shown) : null,
            );
          }),
        );
      }
      case "references": {
        const list = (Array.isArray(v) ? v : []).filter((x) => x && typeof x === "object" && x.name);
        if (!list.length) return quiet("None added");
        return el(
          "div",
          { class: "summary-experiences" },
          list.map((x) =>
            el(
              "div",
              { class: "summary-experience" },
              el("strong", { text: x.name }),
              el("span", { class: "muted small", text: [x.relation, x.role, x.company].filter(Boolean).join(" · ") }),
              el("span", { class: "muted small", text: [x.email, x.phone].filter(Boolean).join(" · ") }),
            ),
          ),
        );
      }
      case "fields": {
        const pairs = step.inputs
          .map((f) => {
            const x = v[f.key];
            if (f.type === "yesno") {
              const said = x === true ? "Yes" : x === false ? "No" : f.unset_label || "Not sure";
              return [f.label, el("span", { class: `yesno ${x === true ? "yes" : x === false ? "no" : ""}`, text: said })];
            }
            return x ? [f.label, el("span", { text: x })] : null;
          })
          .filter(Boolean);
        if (!pairs.length) return quiet("Left blank");
        return el(
          "div",
          { class: "summary-pairs" },
          pairs.map(([label, value]) =>
            el("div", { class: "summary-pair" }, el("span", { class: "muted", text: label }), value),
          ),
        );
      }
      case "text":
        return v ? el("p", { class: "summary-text", text: v }) : quiet("Nothing added");
      case "rank": {
        const left = step.min === undefined ? [] : step.options.filter((o) => !v.includes(o.value));
        return el(
          "div",
          { class: "summary-rank" },
          el(
            "ol",
            { class: "summary-ranks" },
            v.map((x, i) =>
              el("li", {}, el("span", { class: "rank-num", text: String(i + 1) }), el("span", { text: optionLabel(step, x) })),
            ),
          ),
          left.length
            ? el(
                "div",
                { class: "summary-left" },
                el("span", { class: "muted", text: "Not interested" }),
                tags(
                  left.map((o) => o.label),
                  " off",
                ),
              )
            : null,
        );
      }
    }
    return el("span", { text: String(v) });
  }

  // The figures at the top of the summary, for the answers there are so far.
  function overview() {
    const stats = [];
    const count = (n, one, many) => stats.push([String(n), n === 1 ? one : many]);
    if (survey.answers.companies) count(selectedCompanies().length, "company", "companies");
    if (survey.answers.titles) count(survey.answers.titles.length, "job title", "job titles");
    if (survey.answers.fields) count(survey.answers.fields.length, "field", "fields");
    const priorities = survey.steps.find((s) => s.id === "priorities");
    const top = (survey.answers.priorities || [])[0];
    if (priorities && top) stats.push([optionLabel(priorities, top), "top priority"]);
    if (!stats.length) return null;
    return el(
      "div",
      { class: "summary-overview" },
      stats.map(([value, label]) =>
        el(
          "div",
          { class: "summary-stat" },
          el("span", { class: "summary-stat-value", text: value }),
          el("span", { class: "summary-stat-label", text: label }),
        ),
      ),
    );
  }

  // A screen's answer as it stands, what is typed but not added yet included, to compare.
  const asText = (screen) => JSON.stringify(screen.value ? screen.value() : null);

  // One answer open for editing in its row: the question's own screen, with Save and Cancel
  // (and Skip for a question that can be skipped). The profile page stays as it is around it.
  function editorForm(step) {
    survey.labelId = "survey-edit-q";
    survey.screen = SCREENS[step.kind](step, survey.answers[step.id]);
    survey.opened = asText(survey.screen);
    const skip = step.optional
      ? el("button", { type: "button", class: "link", text: skipLabel(step), onclick: skipStep })
      : null;
    return el(
      "form",
      {
        class: "summary-editor",
        novalidate: true,
        onsubmit: (e) => {
          e.preventDefault();
          submitStep();
        },
      },
      el("p", { class: "summary-editor-q", id: "survey-edit-q", tabindex: "-1", text: step.question }),
      step.help ? el("p", { class: "survey-help", text: step.help }) : null,
      el("div", { class: "survey-body" }, survey.screen.body),
      el("p", { class: "survey-error", id: "survey-error", role: "alert", hidden: true }),
      el(
        "div",
        { class: "survey-nav" },
        el("button", {
          type: "button",
          text: "Cancel",
          "aria-label": `Cancel editing ${step.label}`,
          onclick: closeEditor,
        }),
        el("span", { class: "spacer" }),
        skip,
        el("button", {
          type: "submit",
          class: "primary",
          id: "survey-next",
          text: "Save",
          "aria-label": `Save ${step.label}`,
        }),
      ),
    );
  }

  function summaryRow(step) {
    if (survey.editing === step.id) {
      return el("div", { class: "editing" }, el("dt", { text: step.label }), el("dd", {}, editorForm(step)));
    }
    const verb = answered(step) ? "Edit" : "Answer";
    return el(
      "div",
      { class: answered(step) ? "" : "missing" },
      el("dt", { text: step.label }),
      el("dd", {}, answerView(step), step.id === "titles" && answered(step) ? variantsPanel() : null),
      el("button", {
        type: "button",
        class: "link",
        id: `edit-${step.id}`,
        text: verb,
        "aria-label": `${verb} ${step.label}`,
        onclick: () => openEditor(step.id),
      }),
    );
  }

  // Read the profile again: the Companies tab, another browser tab or the server's background
  // work may have changed it. True when that's what is now shown; an answer something newer
  // overtook, or that never came, changes nothing.
  async function readAgain() {
    const asked = survey.views;
    try {
      const view = await api("/api/onboarding");
      if (asked !== survey.views || survey.busy) return false;
      applyView(view);
      return true;
    } catch {
      return false;
    }
  }

  // The Profile tab was opened: show the companies as they are now, unless an answer (or
  // another way to write a title) is being typed.
  window.refreshProfile = async () => {
    const idle = () => survey.complete && !survey.busy && !survey.editing && !survey.variantsAdding;
    if (!idle()) return;
    const before = JSON.stringify(survey.answers.companies);
    if ((await readAgain()) && idle() && JSON.stringify(survey.answers.companies) !== before) render();
  };

  // One answer is open at a time: opening another over one that was changed asks first.
  async function openEditor(stepId) {
    if (survey.busy) return;
    const open = survey.editing;
    if (stepId === "companies") await readAgain(); // edit the list as it is now
    if (survey.busy || survey.editing !== open) return; // another was opened meanwhile
    if (open && survey.screen && asText(survey.screen) !== survey.opened) {
      const { label } = currentStep();
      if (!window.confirm(`Discard your unsaved changes to ${label}?`)) return;
    }
    survey.editing = stepId;
    render("#survey-edit-q");
  }

  function closeEditor() {
    const stepId = survey.editing;
    survey.editing = null;
    render(stepId ? `#edit-${stepId}` : null);
  }

  // Every step under its section heading, in the sections' order, then any step none names.
  function summarySections() {
    const byId = new Map(survey.steps.map((s) => [s.id, s]));
    const named = new Set(SECTIONS.flatMap(([, ids]) => ids));
    const groups = SECTIONS.map(([title, ids]) => [title, ids.map((id) => byId.get(id)).filter(Boolean)]);
    groups.push(["More", survey.steps.filter((s) => !named.has(s.id))]);
    return groups
      .filter(([, steps]) => steps.length)
      .map(([title, steps]) => {
        const done = steps.filter(answered).length;
        const all = done === steps.length;
        return el(
          "section",
          { class: `summary-section${all ? " done" : ""}` },
          el(
            "div",
            { class: "summary-head" },
            el("h2", { text: title }),
            el("span", {
              class: "summary-status",
              text: all ? "All answered" : `${done} of ${steps.length} answered`,
            }),
          ),
          el("dl", { class: "summary" }, steps.map(summaryRow)),
        );
      });
  }

  // Replace the values kept in the person's own files with their answers, then rank the jobs
  // table again by them.
  async function useAnswers() {
    if (survey.busy) return;
    survey.busy = true;
    try {
      applyView(await api("/api/onboarding/use-answers", {}));
      reloadJobs();
    } catch (e) {
      survey.profileSync = { ...(survey.profileSync || {}), error: `Couldn't use your answers: ${e.message}` };
    }
    survey.busy = false;
    if (survey.editing || survey.variantsAdding) drawNote(); // never under someone typing
    else render();
  }

  // Draw the note alone, the rest of the profile page left as it is.
  function drawNote() {
    const box = survey.noteBox;
    if (!box) return;
    const at = document.activeElement;
    const focused = at && box.contains(at);
    const note = profileNote();
    box.hidden = !note;
    fill(box, note);
    const target = focused && ($("#use-answers") || $("#survey-edit-q") || $("#survey-q"));
    if (target) target.focus({ preventScroll: true }); // its button is gone
  }

  // What a finished survey couldn't put into the preferences jobs are ranked by: an error,
  // values the person set themselves (kept, with a button to use the answers instead), a name
  // saved without a last name (with a button to add it), and priorities no ranking uses yet. Nothing otherwise: which server files the answers filled
  // in, and the file notes (from_survey's), are the CLI's to print, not the page's.
  function profileNote() {
    const sync = survey.profileSync || {};
    const held = sync.held || [];
    const lines = [];
    if (sync.error) lines.push(sync.error);
    const kept = (sync.changes || []).filter((c) => c.conflict && held.includes(c.file));
    const what = kept.map((c) => `${c.key} (${c.old} → ${c.new})`).join(", ");
    if (kept.length) lines.push(`Your own settings were kept, so these answers aren't used there yet: ${what}.`);
    if (survey.needsLastName) {
      lines.push("Add your last name under About you, so your applications can be filled in with your full name.");
    }
    if (survey.unusedPriorities.length) {
      lines.push(`${survey.unusedPriorities.join(", ")}: saved, but jobs aren't ranked by them yet.`);
    }
    if (!lines.length) return null;
    const buttons = [];
    if (kept.length) {
      buttons.push(
        el("button", {
          type: "button",
          id: "use-answers",
          text: "Use my answers instead",
          title: `Replaces ${what}`,
          "aria-label": `Use my answers instead: replaces ${what}`,
          onclick: useAnswers,
        }),
      );
    }
    if (survey.needsLastName && survey.editing !== "personal") {
      buttons.push(
        el("button", {
          type: "button",
          id: "add-last-name",
          text: "Add my last name",
          onclick: () => openEditor("personal"),
        }),
      );
    }
    return el(
      "div",
      { class: "profile-note" },
      lines.map((text) => el("p", { class: "survey-help", text })),
      buttons,
    );
  }

  // The Profile tab once it is set up: every answer on one page, each edited in place. The
  // questions are never walked through again.
  function profileCard() {
    const editing = survey.steps.find((s) => s.id === survey.editing);
    survey.screen = null;
    survey.labelId = "survey-q";
    const sections = summarySections(); // builds the open editor, if any
    survey.noteBox = el("div");
    drawNote();
    const card = el(
      "div",
      { class: "survey-card profile" },
      el("h1", { class: "survey-q", id: "survey-q", tabindex: "-1", text: "Your profile" }),
      el("p", { class: "survey-help", text: "Your answers are saved. Edit any of them here." }),
      survey.noteBox,
      overview(),
      sections,
      commutePanel(),
      editing && editing.pull ? null : pullPanel(), // the open editor shows the pull itself
      survey.complete
        ? el(
            "div",
            { class: "survey-nav" },
            el("span", { class: "spacer" }),
            el("button", { type: "button", class: "primary", text: "Go to Jobs", onclick: () => showTab("jobs") }),
          )
        : null,
    );
    if (!(editing && editing.pull)) showPull();
    return card;
  }

  // --- moving between screens ---

  function questionCard(step) {
    const i = survey.index;
    const total = survey.steps.length;
    survey.labelId = "survey-q";
    survey.screen = SCREENS[step.kind](step, survey.answers[step.id]);
    const back = el("button", {
      type: "button",
      id: "survey-back",
      text: "Back",
      disabled: i === 0,
      onclick: () => go(i - 1),
    });
    const skip = step.optional
      ? el("button", { type: "button", class: "link", text: skipLabel(step), onclick: skipStep })
      : null;
    const next = el("button", {
      type: "submit",
      class: "primary",
      id: "survey-next",
      text: i === total - 1 ? "Finish" : "Next",
    });
    return el(
      "form",
      {
        class: "survey-card",
        novalidate: true,
        onsubmit: (e) => {
          e.preventDefault();
          submitStep();
        },
      },
      el("p", { class: "survey-kicker", text: `Question ${i + 1} of ${total} · ${step.label}` }),
      el("h1", { class: "survey-q", id: "survey-q", tabindex: "-1", text: step.question }),
      step.help ? el("p", { class: "survey-help", text: step.help }) : null,
      el("div", { class: "survey-body" }, survey.screen.body),
      step.id === "personal" ? commutePanel() : null, // the home saved here sets the commute
      el("p", { class: "survey-error", id: "survey-error", role: "alert", hidden: true }),
      el("div", { class: "survey-nav" }, back, el("span", { class: "spacer" }), skip, next),
    );
  }

  // Draw the shown screen: the questions one at a time while the profile is being set up, the
  // profile page once it is. focus names what gets the focus (the page stays where it was
  // scrolled); without it the screen's heading does and the page goes back to its top.
  function render(focus = null) {
    const total = survey.steps.length;
    const done = survey.steps.filter(answered).length;
    const pct = total ? Math.round((100 * done) / total) : 0;
    const atProfile = survey.index >= total;
    $("#survey-bar span").style.width = `${pct}%`;
    $("#survey-bar").setAttribute("aria-valuenow", String(pct));
    $("#survey-count").textContent = total ? `${done} of ${total} answered` : "";
    $("#setup-count").textContent = survey.complete || !total ? "" : `${done}/${total}`;
    const progress = $("#survey-progress");
    if (progress) progress.hidden = atProfile; // no question count on the profile page
    clearTimeout(survey.pickTimer); // a pick only ever submits the screen it was made on
    survey.pullBox = null; // a running pull's or commute draft's poll carries on: it feeds the Jobs tab
    survey.commuteBox = null;
    clearTimeout(survey.variantsTimer);
    survey.variantsBox = null;
    $("#survey-stage").replaceChildren(atProfile ? profileCard() : questionCard(survey.steps[survey.index]));
    refreshNext();
    const target = (focus && $(focus)) || $("#survey-q");
    if (target) target.focus({ preventScroll: true });
    if (!focus) $("#survey").scrollTop = 0;
  }

  // Show the question at index, or the profile page once the profile is set up: a finished
  // profile is edited in place, never walked through again.
  function go(index) {
    const total = survey.steps.length;
    survey.index = survey.complete ? total : Math.max(0, Math.min(index, total));
    render();
  }

  // On from the question just answered: the next one, or after the last one the first still
  // needed (one added since the person started), or the profile page once it is set up.
  function advance() {
    const total = survey.steps.length;
    if (survey.complete || survey.index + 1 < total) {
      go(survey.index + 1);
      return;
    }
    const needed = survey.steps.findIndex((s) => s.id === survey.next);
    go(needed >= 0 ? needed : total);
  }

  // The reply to a save or skip of step came, sent from screen (in the profile's editor when
  // editing): move on from it, unless Cancel or Back left it meanwhile.
  function moveOn(step, screen, editing) {
    if (survey.screen === screen) {
      if (editing) closeEditor();
      else advance();
    } else if (editing) {
      render(`#edit-${step.id}`); // cancelled after it was sent: show the answer now saved
    } else if (survey.complete) {
      go(survey.index); // the profile page: it is set up
    } else {
      refreshNext(); // stay on the question gone back to
    }
  }

  // The question being answered: the one open on the profile page, else the one shown.
  function currentStep() {
    if (survey.editing) return survey.steps.find((s) => s.id === survey.editing);
    return survey.steps[survey.index];
  }

  async function submitStep() {
    clearTimeout(survey.pickTimer); // this sends the pick itself
    const step = currentStep();
    if (!step || !survey.screen || survey.busy || !survey.screen.valid()) return;
    if (survey.screen.refused && survey.screen.refused()) return;
    const { screen, editing } = survey; // as they are now: Cancel or Back may leave it meanwhile
    const focused = document.activeElement;
    survey.busy = true;
    refreshNext();
    showStepError("");
    try {
      // A file screen's save() answers null (its upload already saved it), so ask survey, not view.
      const view = screen.save
        ? await screen.save()
        : await api("/api/onboarding/answer", {
            step: step.id,
            value: screen.value(),
            ...(screen.base ? { base: screen.base() } : {}),
          });
      applyView(view);
      if (survey.complete && !editing && window.jobPipeline) {
        // The last question set the profile up and the company list is saved, so the server
        // can now run the real scan. It continues in the background.
        window.jobPipeline.scanSelected().catch(() => {});
      }
      // The jobs view is read again for the answers now saved: a new ranking, and Download my
      // data has something to take.
      if (survey.complete) reloadJobs();
      survey.busy = false;
      moveOn(step, screen, editing);
    } catch (e) {
      survey.busy = false;
      refreshNext();
      if (survey.screen !== screen) return; // left meanwhile: "this answer" would be another's
      showStepError(`Couldn't save this answer: ${e.message}`);
      if (focused && screen.body.contains(focused)) focused.focus(); // lost while it was off
    }
  }

  async function skipStep() {
    clearTimeout(survey.pickTimer);
    const step = currentStep();
    if (!step || survey.busy) return;
    const { screen, editing } = survey;
    survey.busy = true;
    refreshNext();
    try {
      applyView(await api("/api/onboarding/skip", { step: step.id }));
      if (survey.complete) reloadJobs();
      survey.busy = false;
      moveOn(step, screen, editing);
    } catch (e) {
      survey.busy = false;
      refreshNext();
      if (survey.screen === screen) showStepError(`Couldn't skip this question: ${e.message}`);
    }
  }

  async function load() {
    try {
      const view = await api("/api/onboarding");
      applyView(view);
      const next = survey.steps.findIndex((s) => s.id === view.next);
      survey.index = next >= 0 && !view.complete ? next : survey.steps.length;
      if (window.lockTabs) window.lockTabs(!view.complete); // only Profile until it is set up
      if (view.complete && window.showTab) window.showTab("jobs");
      render();
    } catch (e) {
      // Jobs stays hidden: it only ever shows once the profile is known to be set up.
      $("#survey-stage").replaceChildren(
        el("p", { class: "survey-warn", role: "alert", text: `Couldn't load the setup questions: ${e.message}` }),
      );
    }
  }

  load();
})();
