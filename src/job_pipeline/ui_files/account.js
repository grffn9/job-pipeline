// The Account page (/account) of a server with accounts of its own: who is signed in, Sign
// out, and Change your password; for the server's owner, People: everyone's sign-in, with
// invite codes to make an account, reset codes for a forgotten password, and turning a
// sign-in off or removing it. Every value is set as text.
"use strict";

const TOKEN = document.querySelector('meta[name="job-pipeline-token"]').content;
const $ = (sel) => document.querySelector(sel);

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
    throw new Error(data.error || "You're signed out.");
  }
  if (!resp.ok) throw new Error(data.error || `${resp.status} ${resp.statusText}`);
  return data;
}

function showError(message) {
  const box = $("#account-error");
  box.textContent = message || "";
  box.hidden = !message;
}

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "onclick") node.addEventListener("click", v);
    else node[k] = v;
  }
  node.append(...children);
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
    onclick: async () => {
      const data = await act(() => api("/api/users/reset", { email: user.email }));
      if (data) showCode(`Reset code for ${user.email}:`, data.code, "reset");
    },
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
  return [reset, toggle, remove];
}

function showPeople(data) {
  $("#people-lead").textContent = data.open_sign_up
    ? "Anyone who can reach this server can create an account. Invite codes are optional."
    : "People need an invite code from you to create an account.";
  $("#people-rows").replaceChildren(
    ...data.users.map((u) =>
      el(
        "tr",
        {},
        el("td", { textContent: u.name }),
        el("td", { textContent: u.email }),
        el("td", { textContent: when(u.last_sign_in) }),
        el("td", { textContent: u.disabled ? "Turned off" : "Active" }),
        el("td", { className: "people-actions" }, ...personActions(u)),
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

function wire() {
  $("#sign-out").addEventListener("click", async () => {
    await act(() => api("/api/auth/signout", {}));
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
    const email = $("#invite-email").value.trim();
    const data = await act(() => api("/api/users/invite", { email }));
    if (data) {
      showCode(`Invite code for ${email}:`, data.code, "invite");
      $("#invite-email").value = "";
    }
  });
}

async function start() {
  wire();
  try {
    const me = await api("/api/auth/me");
    $("#me-name").textContent = me.user.name || "";
    $("#me-email").textContent = me.user.email || "";
    if (me.owner) {
      $("#people").hidden = false;
      showPeople(await api("/api/users"));
    }
  } catch (e) {
    showError(`Couldn't open your account: ${e.message}`);
  }
}

start();
