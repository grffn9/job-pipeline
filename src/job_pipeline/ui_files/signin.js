// The sign-in page (/signin) of a server with accounts of its own: sign in, make an account
// (with the owner's invite code unless sign-up is open), or set a new password with a reset
// code. The page opens in the mode its address names: #signup, #reset, or #invite=CODE /
// #reset=CODE from a link the owner sent, with the code filled in. Each success signs the
// browser in (the server sets its session cookie) and opens the app.
"use strict";

const TOKEN = document.querySelector('meta[name="job-pipeline-token"]').content;
const MODES = {
  signin: { title: "Sign in", lead: "Welcome back. Sign in to see your jobs." },
  signup: { title: "Create your account", lead: "Make an account to start finding jobs." },
  reset: { title: "Set a new password", lead: "Enter the reset code the server's owner gave you." },
};

const $ = (sel) => document.querySelector(sel);

async function post(path, body) {
  const resp = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Job-Pipeline-Token": TOKEN },
    body: JSON.stringify(body),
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

function showError(message) {
  const box = $("#auth-error");
  box.textContent = message || "";
  box.hidden = !message;
}

function show(mode, focus = true) {
  if (!(mode in MODES)) mode = "signin";
  for (const form of document.querySelectorAll("form[data-mode]")) {
    form.hidden = form.dataset.mode !== mode;
  }
  for (const line of document.querySelectorAll("[data-show]")) {
    line.hidden = !line.dataset.show.split(" ").includes(mode);
  }
  $("#auth-title").textContent = MODES[mode].title;
  $("#auth-lead").textContent = MODES[mode].lead;
  document.title = `${MODES[mode].title} · job-pipeline`;
  showError("");
  const first = $(`#form-${mode} input`);
  if (focus && first) first.focus();
}

// The mode and code the address names: "#signup", "#reset", "#invite=CODE", "#reset=CODE".
function fromAddress() {
  const hash = location.hash.replace(/^#/, "");
  const [name, code = ""] = hash.split("=", 2);
  if (name === "invite") return { mode: "signup", code: decodeURIComponent(code) };
  return { mode: name in MODES ? name : "signin", code: decodeURIComponent(code) };
}

function values(form) {
  return Object.fromEntries([...form.elements].filter((e) => e.name).map((e) => [e.name, e.value]));
}

// Where to go once signed in: the app, carrying an AI provider's sign-in that came back here
// (its redirect arrives without the SameSite=Strict session cookie) for the app to finish.
function appAddress() {
  return new URLSearchParams(location.search).has("ai_connect") ? `/${location.search}` : "/";
}

async function submit(form, send) {
  showError("");
  const button = form.querySelector("button[type=submit]");
  button.disabled = true;
  try {
    await send(values(form));
    location.assign(appAddress());
  } catch (e) {
    showError(e.message);
    button.disabled = false;
  }
}

function samePasswords(v) {
  if (v.password !== v.confirm) throw new Error("The two passwords don't match.");
}

function wire() {
  $("#form-signin").addEventListener("submit", (e) => {
    e.preventDefault();
    submit(e.target, (v) => post("/api/auth/signin", { email: v.email, password: v.password }));
  });
  $("#form-signup").addEventListener("submit", (e) => {
    e.preventDefault();
    submit(e.target, (v) => {
      samePasswords(v);
      return post("/api/auth/signup", { name: v.name, email: v.email, password: v.password, code: v.code });
    });
  });
  $("#form-reset").addEventListener("submit", (e) => {
    e.preventDefault();
    submit(e.target, (v) => {
      samePasswords(v);
      return post("/api/auth/reset", { email: v.email, code: v.code, password: v.password });
    });
  });
  for (const link of document.querySelectorAll("[data-go]")) {
    link.addEventListener("click", (e) => {
      e.preventDefault();
      history.replaceState(null, "", `#${link.dataset.go}`);
      show(link.dataset.go);
    });
  }
}

async function start() {
  if (appAddress() !== "/") {
    // This page's own requests carry the session cookie: still signed in, go straight on.
    try {
      if ((await fetch("/api/auth/me")).ok) {
        location.replace(appAddress());
        return;
      }
    } catch {
      // signed out, or the server is unreachable: the form below signs in first
    }
  }
  wire();
  const { mode, code } = fromAddress();
  if (code) $(`#form-${mode} input[name=code]`).value = code;
  show(mode);
  try {
    const resp = await fetch("/api/auth/options");
    const options = await resp.json();
    // Open sign-up needs no invite code: leave its field out.
    const open = options.sign_up === "open";
    $("#signup-code").hidden = open;
    $("#signup-code-hint").hidden = open;
  } catch {
    // the code field stays: the server says if it isn't needed
  }
}

start();
