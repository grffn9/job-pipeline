// The Account page (/account) of a server with accounts of its own: who is signed in, Sign
// out, AI provider connections (connect, validate, switch, remove via model-backends), and
// Change your password; for the server's owner, People: everyone's sign-in, with invite codes to
// make an account, reset codes for a forgotten password, and turning a sign-in off or removing it.
// Every value is set as text.
"use strict";

const TOKEN = document.querySelector('meta[name="job-pipeline-token"]').content;
const AI_CONNECT_PARAM = "ai_connect";
const $ = (sel) => document.querySelector(sel);

const aiState = {
  view: null,
  fields: null, // each provider's key field and cap form as shown (providerCard)
  busy: false,
  claudeLogin: null,
  claudeTerm: null,
  claudeTimer: null,
  deviceLogin: null,
  deviceTimer: null,
};
let sendsMail = false; // whether this server emails codes (/api/auth/me)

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
  if (resp.status === 401) {
    location.assign("/signin");
    const error = new Error(data.error || "You're signed out.");
    error.status = resp.status;
    throw error;
  }
  if (!resp.ok) throw new Error(data.error || `${resp.status} ${resp.statusText}`);
  return data;
}

function showError(message) {
  const box = $("#account-error");
  box.textContent = message || "";
  box.hidden = !message;
}

function aiError(message) {
  const box = $("#ai-key-error");
  box.textContent = message || "";
  box.hidden = !message;
}

function aiNotice(message) {
  const box = $("#ai-key-notice");
  box.textContent = message || "";
  box.hidden = !message;
}

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "onclick" || k === "onsubmit") node.addEventListener(k.slice(2), v);
    else if (k === "class") node.className = v;
    else if (k in node && k !== "list" && k !== "type") node[k] = v;
    else node.setAttribute(k, String(v));
  }
  for (const child of children) {
    if (child !== null && child !== undefined && child !== false) node.append(child);
  }
  return node;
}

function when(iso) {
  if (!iso) return "never";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

function showCode(what, code, hash) {
  $("#code-what").textContent = what;
  $("#code-value").textContent = code;
  $("#code-link").textContent = `${location.origin}/signin#${hash}=${encodeURIComponent(code)}`;
  $("#code-box").hidden = false;
  $("#mail-done").hidden = true;
}

// Make an invite or reset code for email ("invite" or "reset") and show it, or have the server
// mail its link; a mail that fails shows a code to hand over instead.
async function giveCode(kind, email, mail) {
  const data = await act(() => api(`/api/users/${kind}`, mail ? { email, mail } : { email }));
  if (!data) return false;
  if (data.mailed) {
    $("#code-box").hidden = true;
    $("#mail-done").textContent = `Emailed ${kind === "invite" ? "an invite" : "a reset link"} to ${email}.`;
    $("#mail-done").hidden = false;
    return true;
  }
  showCode(`${kind === "invite" ? "Invite" : "Reset"} code for ${email}:`, data.code, kind);
  if (data.mail_error) showError(`${data.mail_error} Send them the code below yourself.`);
  return true;
}

function showVerified(verified) {
  $("#verify").hidden = !sendsMail;
  $("#verify-send").hidden = verified;
  $("#verify-status").textContent = verified
    ? "Your email is verified."
    : "Your email isn't verified, so the sign-in page can't email you a link if you forget your password.";
}

// Finish a mailed verification link (/account#verify=CODE).
async function finishVerifying() {
  const code = /^#verify=([\w-]+)$/.exec(location.hash)?.[1];
  if (!code) return;
  window.history.replaceState(null, "", location.pathname);
  if (await act(() => api("/api/auth/verify", { code }))) showVerified(true);
}

async function act(work) {
  showError("");
  try {
    const data = await work();
    if (data && data.users) showPeople(data);
    return data;
  } catch (e) {
    showError(e.message);
    return null;
  }
}

function personActions(user) {
  if (user.owner) return [el("span", { className: "muted small", textContent: "Owner (you)" })];
  const reset = el("button", {
    type: "button",
    textContent: "Reset password",
    onclick: () => giveCode("reset", user.email, false),
  });
  const mail = sendsMail && el("button", {
    type: "button",
    textContent: "Email reset link",
    onclick: () => giveCode("reset", user.email, true),
  });
  const toggle = el("button", {
    type: "button",
    textContent: user.disabled ? "Turn sign-in on" : "Turn sign-in off",
    onclick: () => {
      if (!user.disabled && !confirm(`Turn off ${user.email}'s sign-in? They are signed out now.`)) return;
      act(() => api("/api/users/disable", { email: user.email, disabled: !user.disabled }));
    },
  });
  const remove = el("button", {
    type: "button",
    className: "danger",
    textContent: "Remove sign-in",
    onclick: () => {
      if (!confirm(`Remove ${user.email}'s sign-in? Their jobs and files stay on the server.`)) return;
      act(() => api("/api/users/remove", { email: user.email }));
    },
  });
  return [reset, mail, toggle, remove].filter(Boolean);
}

function showPeople(data) {
  $("#people-lead").textContent = "People need an invite code from you to create an account.";
  $("#people-rows").replaceChildren(
    ...data.users.map((u) =>
      el(
        "tr",
        {},
        el("td", { textContent: u.name }),
        el("td", { textContent: u.email }),
        el("td", { textContent: when(u.last_sign_in) }),
        el("td", { textContent: u.disabled ? "Turned off" : "Active" }),
        el("td", {}, el("div", { className: "people-actions" }, ...personActions(u))),
      ),
    ),
  );
  $("#invites-title").hidden = data.invites.length === 0;
  $("#invites").replaceChildren(
    ...data.invites.map((i) =>
      el(
        "li",
        {},
        el("span", { textContent: `${i.email} ` }),
        el("span", { className: "muted small", textContent: `(until ${when(i.expires)}) ` }),
        el("button", {
          type: "button",
          textContent: "Cancel invite",
          onclick: () => act(() => api("/api/users/cancel-invite", { email: i.email })),
        }),
      ),
    ),
  );
}

// --- Your AI: connect, validate, switch, and remove providers ---

function providerUses(p) {
  if (p.packets && p.web) return "Builds application packets, searches the web, and runs every AI step.";
  if (p.packets) return "Builds application packets and runs setup drafts and AI-checked scans, without web search.";
  if (p.web) return "Runs every AI step except building application packets.";
  return "Runs setup drafts and AI-checked scans, without web search or application packets.";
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
    className: "ai-cap-input",
    min: "0.01",
    max: "100000",
    step: "0.01",
    inputMode: "decimal",
    disabled: none,
    value: amount == null ? "" : String(amount),
    "aria-label": `Monthly cap on ${p.label} in US dollars`,
  });
  const box = el("input", {
    type: "checkbox",
    className: "ai-cap-box",
    checked: none,
    "aria-label": `No cap on ${p.label}`,
  });
  box.addEventListener("change", () => (input.disabled = box.checked));
  return el(
    "form",
    {
      className: "ai-key-form ai-cap-form",
      noValidate: true,
      onsubmit: (e) => {
        e.preventDefault();
        saveAiCap(p, box.checked ? null : input.value);
      },
    },
    el("span", { className: "ai-key-label", textContent: "Monthly spending cap" }),
    el("p", { className: "muted small ai-cap-status", textContent: status }),
    el("span", {}, "$ ", input),
    el("label", { className: "ai-cap-none" }, box, " No cap"),
    el("button", { type: "submit", textContent: "Save cap" }),
  );
}

function showAiKey(view) {
  if (aiState.view && aiState.view.account !== view.account) dropTypedKeys();
  const section = $("#ai-key");
  section.hidden = !view.available;
  if (!view.available) return;
  const providers = view.providers || [];
  const active = providers.find((p) => p.active);
  $("#ai-key-title").textContent = view.ai ? "Your AI" : "Connect your AI to get started";
  let status = active ? `Active provider: ${active.label}.` : "No active provider.";
  if (!providers.some((p) => p.connected)) {
    status += " Connect a provider to use your own AI account.";
  } else if (view.agent === false) {
    status += ` To build application packets too, connect ${view.builders || "Claude, Anthropic, OpenRouter or GitHub Copilot"}.`;
  }
  $("#ai-key-status").textContent = status;
  aiState.view = view;
  renderProviders();
  aiError(view.error || "");
}

function terminalLine(line) {
  const parts = line.split(/(https:\/\/\S+)/).filter((part) => part !== "");
  return el(
    "span",
    {},
    ...parts.map((part) =>
      part.startsWith("https://")
        ? el("a", { href: part, target: "_blank", rel: "noopener noreferrer", textContent: part })
        : part,
    ),
  );
}

function drawTerminal(snap) {
  if (!aiState.claudeTerm || !snap) return;
  aiState.claudeTerm.lines.replaceChildren(
    ...(snap.lines || []).flatMap((line) => [terminalLine(line), "\n"]),
  );
}

function claudeTerminal() {
  if (aiState.claudeTerm) return aiState.claudeTerm.box; // as it is, with a code being pasted in it
  const lines = el("pre", {
    className: "ai-terminal",
    "aria-live": "polite",
    "aria-label": "Claude Code's sign-in",
  });
  const input = el("input", {
    type: "text",
    autocomplete: "off",
    spellcheck: "false",
    maxLength: 2000,
    placeholder: "Paste the code Claude shows you",
    "aria-label": "Type into Claude Code's sign-in",
  });
  const form = el(
    "form",
    {
      className: "ai-key-form",
      onsubmit: (e) => {
        e.preventDefault();
        typeIntoClaude(input);
      },
    },
    input,
    el("button", { type: "submit", className: "primary", textContent: "Send" }),
    el("button", { type: "button", textContent: "Cancel", onclick: cancelClaude }),
  );
  const box = el(
    "div",
    { className: "ai-terminal-box" },
    el("p", {
      className: "muted small",
      textContent: "Open the link Claude Code shows, sign in to Claude there, then paste the code it gives you below.",
    }),
    lines,
    form,
  );
  aiState.claudeTerm = { lines, box };
  drawTerminal(aiState.claudeLogin);
  return box;
}

function deviceBox(d) {
  return el(
    "div",
    { className: "ai-device" },
    el(
      "p",
      {},
      "Go to ",
      el("a", {
        href: d.verification_uri,
        target: "_blank",
        rel: "noopener noreferrer",
        textContent: d.verification_uri,
      }),
      " and enter ",
      el("code", { className: "ai-device-code", textContent: d.user_code }),
      ". This connects once GitHub says you've signed in.",
    ),
    el("button", { type: "button", textContent: "Cancel", onclick: cancelDevice }),
  );
}

// p's card. fields are the ones it was last shown with ({key, cap, capForm}): its key field, and
// its cap form while the cap is the same, go on the new card as they are, with what is typed in
// them, so that a key being typed is only ever in its own provider's field.
function providerCard(p, fields = {}) {
  const input = fields.key || el("input", {
    type: "password",
    autocomplete: "off",
    spellcheck: "false",
    maxLength: 600,
    placeholder: p.placeholder || "",
    "aria-label": `${p.label} API key`,
  });
  const form = el(
    "form",
    {
      className: "ai-key-form",
      onsubmit: (e) => {
        e.preventDefault();
        saveAiKey(p, input);
      },
    },
    input,
    el("button", {
      type: "submit",
      className: p.connected ? "" : "primary",
      textContent: p.connected ? "Replace key" : "Connect",
    }),
    el("a", {
      href: p.key_url,
      target: "_blank",
      rel: "noopener noreferrer",
      textContent: "Get a key",
    }),
  );
  const methods = p.methods || [];
  const signIn = methods.find((m) => m !== "key");
  let action = null;
  if (!p.connected && signIn === "oauth") {
    action = el("button", {
      type: "button",
      className: "primary ai-sign-in",
      textContent: `Connect with ${p.label}`,
      onclick: () => signInTo(p),
    });
  } else if (!p.connected && signIn === "device") {
    action =
      aiState.deviceLogin?.provider === p.id
        ? deviceBox(aiState.deviceLogin)
        : el("button", {
            type: "button",
            className: "primary ai-sign-in",
            textContent: "Sign in with GitHub",
            onclick: () => signInWithDevice(p),
          });
  } else if (!p.connected && signIn === "terminal") {
    action = aiState.claudeLogin
      ? claudeTerminal()
      : el("button", {
          type: "button",
          className: "primary ai-sign-in",
          textContent: "Sign in to Claude",
          onclick: signInToClaude,
        });
  }
  const keyForm = methods.includes("key") ? form : null;
  const cap = p.connected && p.cap ? JSON.stringify(p.cap) : null;
  const caps = cap && (fields.cap === cap ? fields.capForm : capForm(p));
  aiState.fields.set(p.id, { key: keyForm && input, cap, capForm: caps });
  const unavailable = !p.connected && !methods.length && p.unavailable;
  return el(
    "li",
    {
      className: p.connected ? (p.active ? "ai-provider connected active" : "ai-provider connected") : "ai-provider",
      "data-provider": p.id,
    },
    el(
      "div",
      { className: "ai-provider-head" },
      el("strong", { textContent: p.label }),
      p.connected ? el("span", { className: "ai-badge", textContent: p.active ? "Active" : "Connected" }) : null,
      p.connected && !p.active && aiState.view.can_save !== false
        ? el("button", {
            type: "button",
            className: "ai-switch",
            textContent: "Make active",
            onclick: () => switchAiProvider(p),
          })
        : null,
      p.connected
        ? el("button", {
            type: "button",
            className: "ai-validate",
            textContent: "Validate",
            onclick: () => validateAiKey(p),
          })
        : null,
      p.connected
        ? el("button", {
            type: "button",
            className: "ai-disconnect",
            textContent: "Remove",
            onclick: () => removeAiKey(p),
          })
        : null,
    ),
    el("p", { className: "muted small", textContent: `${p.note} ${providerUses(p)}`.trim() }),
    unavailable ? el("p", { className: "muted small ai-unavailable", textContent: p.unavailable }) : null,
    action,
    action && keyForm && !p.connected ? el("p", { className: "muted small ai-or", textContent: "or paste a key" }) : null,
    keyForm,
    caps,
  );
}

function renderProviders() {
  const shown = aiState.fields || new Map();
  aiState.fields = new Map();
  const box = $("#ai-providers");
  const field = document.activeElement; // before a new card takes it, which ends its focus
  const [start, end] = [field?.selectionStart, field?.selectionEnd];
  box.replaceChildren(...(aiState.view?.providers || []).map((p) => providerCard(p, shown.get(p.id))));
  // A field put back on its card keeps the focus and caret it had.
  if (!field || document.activeElement === field || !box.contains(field)) return;
  field.focus({ preventScroll: true });
  if (typeof start === "number") field.setSelectionRange(start, end);
}

// Another account is signed in now (from another tab): nothing typed for the last one is kept.
function dropTypedKeys() {
  aiState.fields = null;
  aiState.claudeTerm = null;
  $("#ai-providers").replaceChildren();
}

async function aiKeyChanged(request, done, unchecked = done) {
  if (aiState.busy) return false;
  aiState.busy = true;
  aiError("");
  aiNotice("");
  try {
    const view = await request();
    showAiKey(view);
    aiNotice(view.checked === false ? unchecked : done);
    return true;
  } catch (e) {
    aiError(e.message);
    return false;
  } finally {
    aiState.busy = false;
  }
}

async function saveAiKey(p, input) {
  const key = input.value.trim();
  if (!key) {
    aiError(`Paste your ${p.label} API key first`);
    return;
  }
  if (await aiKeyChanged(
    () => api("/api/ai-key", { key, provider: p.id }),
    `Connected ${p.label}`,
    `Connected ${p.label}. Verification is temporarily unavailable.`,
  )) {
    input.value = "";
  }
}

function validateAiKey(p) {
  return aiKeyChanged(
    () => api("/api/ai-key/validate", { provider: p.id }),
    `Validated ${p.label}`,
    `Couldn't reach ${p.label} to validate the credential. Try again.`,
  );
}

function switchAiProvider(p) {
  return aiKeyChanged(() => api("/api/ai-key/switch", { provider: p.id }), `${p.label} is now active`);
}

function removeAiKey(p) {
  return aiKeyChanged(() => api("/api/ai-key/remove", { provider: p.id }), `Removed ${p.label}`);
}

async function signInTo(p) {
  if (aiState.busy) return;
  aiState.busy = true;
  aiError("");
  aiNotice("");
  try {
    const { url } = await api("/api/ai-key/oauth", { provider: p.id, return_to: "/account" });
    window.location.assign(url);
  } catch (e) {
    aiError(e.message);
  } finally {
    aiState.busy = false;
  }
}

async function finishSignIn() {
  const params = new URLSearchParams(window.location.search || "");
  if (!params.has(AI_CONNECT_PARAM)) return;
  window.history?.replaceState(null, "", window.location.pathname || "/account");
  const code = params.get("code");
  if (!code) {
    aiError("The sign-in was cancelled, so nothing was connected");
    return;
  }
  const label = aiState.view?.providers.find((p) => p.id === params.get(AI_CONNECT_PARAM))?.label || "your AI";
  await aiKeyChanged(
    () => api("/api/ai-key/oauth/finish", { code, state: params.get("state") || "" }),
    `Connected ${label}`,
    `Connected ${label}. Verification is temporarily unavailable.`,
  );
}

async function signInWithDevice(p) {
  if (aiState.busy) return;
  aiState.busy = true;
  aiError("");
  aiNotice("");
  try {
    const d = await api("/api/ai-key/device", { provider: p.id });
    aiState.deviceLogin = { ...d, provider: p.id, label: p.label };
    renderProviders();
    pollDevice();
  } catch (e) {
    aiError(e.message);
  } finally {
    aiState.busy = false;
  }
}

function pollDevice() {
  clearTimeout(aiState.deviceTimer);
  const d = aiState.deviceLogin;
  if (!d) return;
  aiState.deviceTimer = setTimeout(async () => {
    if (aiState.deviceLogin !== d) return;
    try {
      const reply = await api("/api/ai-key/device/poll", {});
      if (reply.state === "connected") {
        aiState.deviceLogin = null;
        showAiKey(reply);
        aiNotice(`Connected ${d.label}`);
        return;
      }
      d.interval = reply.interval || d.interval;
      pollDevice();
    } catch (e) {
      aiState.deviceLogin = null;
      renderProviders();
      aiError(e.message);
    }
  }, (d.interval || 5) * 1000);
}

function cancelDevice() {
  clearTimeout(aiState.deviceTimer);
  aiState.deviceLogin = null;
  renderProviders();
}

async function signInToClaude() {
  if (aiState.busy) return;
  aiState.busy = true;
  aiError("");
  aiNotice("");
  try {
    aiState.claudeLogin = await api("/api/ai-key/claude", {});
    renderProviders();
    pollClaude();
  } catch (e) {
    aiError(e.message);
  } finally {
    aiState.busy = false;
  }
}

function pollClaude() {
  clearTimeout(aiState.claudeTimer);
  if (aiState.claudeLogin?.state !== "running") return;
  aiState.claudeTimer = setTimeout(async () => {
    try {
      await claudeChanged(await api("/api/ai-key/claude"));
    } catch (e) {
      aiError(e.message);
    }
  }, 1000);
}

async function claudeChanged(snap) {
  aiState.claudeLogin = snap;
  if (snap.state === "running") {
    drawTerminal(snap);
    pollClaude();
    return;
  }
  aiState.claudeLogin = null;
  aiState.claudeTerm = null;
  if (snap.state === "signed-in") {
    showAiKey(await api("/api/ai-key"));
    aiNotice("Connected your Claude plan");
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
  clearTimeout(aiState.claudeTimer);
  try {
    await api("/api/ai-key/claude/cancel", {});
  } catch {
    // it ends on its own after a while
  }
  aiState.claudeLogin = null;
  aiState.claudeTerm = null;
  renderProviders();
}

// typed: the amount in the box, or null for no cap.
async function saveAiCap(p, typed) {
  const monthly = typed === null ? null : Number(typed);
  if (monthly !== null && !(monthly > 0)) {
    aiError(`Type a monthly amount in US dollars for ${p.label}, or tick No cap`);
    return;
  }
  const done = monthly === null ? `Removed the cap on ${p.label}` : `Capped ${p.label} at ${dollars(monthly)} a month`;
  await aiKeyChanged(() => api("/api/ai-key/cap", { monthly_usd: monthly, provider: p.id }), done);
}

function wire() {
  $("#sign-out").addEventListener("click", async () => {
    showError("");
    try {
      await api("/api/auth/signout", {});
    } catch (e) {
      if (e.status === 401) return; // signed out already: api opened the sign-in page
      // refused: a page opened before the server restarted has an old token
      showError("Sign out didn't work, so you may still be signed in. Reload the page and try again.");
      return;
    }
    location.assign("/signin");
  });
  $("#password-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const form = e.target;
    const v = Object.fromEntries(new FormData(form));
    $("#password-done").hidden = true;
    if (v.password !== v.confirm) {
      showError("The two new passwords don't match.");
      return;
    }
    const done = await act(() => api("/api/auth/password", { current: v.current, password: v.password }));
    if (done) {
      form.reset();
      $("#password-done").hidden = false;
    }
  });
  $("#invite-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (await giveCode("invite", $("#invite-email").value.trim(), false)) $("#invite-email").value = "";
  });
  $("#invite-mail").addEventListener("click", async () => {
    if (await giveCode("invite", $("#invite-email").value.trim(), true)) $("#invite-email").value = "";
  });
  $("#verify-send").addEventListener("click", async () => {
    const button = $("#verify-send");
    button.disabled = true;
    if (await act(() => api("/api/auth/verify/send", {}))) {
      $("#verify-status").textContent =
        "A verification link is on its way to your email. It works once, for 24 hours.";
    }
    button.disabled = false;
  });
  $("#script-note").hidden = true; // the forms work from here on
}

async function start() {
  wire();
  try {
    const me = await api("/api/auth/me");
    $("#me-name").textContent = me.user.name || "";
    $("#me-email").textContent = me.user.email || "";
    sendsMail = me.mail === true;
    showVerified(me.verified === true);
    $("#invite-mail").hidden = !sendsMail;
    await finishVerifying();
    try {
      showAiKey(await api("/api/ai-key"));
      await finishSignIn();
    } catch (e) {
      showError(`Couldn't load your AI providers: ${e.message}`);
    }
    if (me.owner) {
      $("#people").hidden = false;
      showPeople(await api("/api/users"));
    }
  } catch (e) {
    showError(`Couldn't open your account: ${e.message}`);
  }
}

start();
