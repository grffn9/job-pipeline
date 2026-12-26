// The sign-in page (/signin) of a server with accounts of its own: sign in, make an account
// (with the owner's invite code), or set a new password with a reset
// code. The page opens in the mode its address names: #signup, #reset, or #invite=CODE /
// #reset=CODE from a link the owner or the server sent, with the code filled in. Each success
// signs the browser in (the server sets its session cookie) and opens the app. On a server that
// sends email, #forgot asks for a reset link; and a mailed #verify=CODE link, which belongs to
// the Account page, lands here first (it arrives without the SameSite=Strict session cookie)
// and goes on there once signed in.
"use strict";

const TOKEN = document.querySelector('meta[name="job-pipeline-token"]').content;
const MODES = {
  signin: { title: "Sign in", lead: "Welcome back. Sign in to see your jobs." },
  signup: { title: "Create your account", lead: "Make an account to start finding jobs." },
  reset: { title: "Set a new password", lead: "Enter the reset code you were given or emailed." },
  forgot: { title: "Forgot your password?", lead: "Enter your account's email to get a reset link." },
};
const VERIFY_LEAD = "Sign in to verify your email.";
let sendsMail = false; // whether this server emails reset links (/api/auth/options)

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

// The links to the page's other modes; the ones for email only on a server that sends it.
function showLinks(mode) {
  for (const line of document.querySelectorAll("[data-show]")) {
    line.hidden =
      !line.dataset.show.split(" ").includes(mode) || ("mail" in line.dataset && !sendsMail);
  }
  $("#reset-lead").textContent = sendsMail ? "Have a code?" : "Forgot your password?";
}

function show(mode, focus = true) {
  if (!(mode in MODES) || (mode === "forgot" && !sendsMail)) mode = "signin";
  for (const form of document.querySelectorAll("form[data-mode]")) {
    form.hidden = form.dataset.mode !== mode;
  }
  showLinks(mode);
  $("#auth-title").textContent = MODES[mode].title;
  $("#auth-lead").textContent = mode === "signin" && verifying() ? VERIFY_LEAD : MODES[mode].lead;
  document.title = `${MODES[mode].title} · Job Pipeline`;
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

// A mailed verification link's fragment ("#verify=CODE"), or "".
let verifyLink = "";
const verifying = () => verifyLink !== "";

// Where to go once signed in: the Account page for a verification link, else the app, carrying an AI provider's sign-in that came back here
// (its redirect arrives without the SameSite=Strict session cookie) for the app to finish.
function appAddress() {
  if (verifying()) return `/account${verifyLink}`;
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
  $("#form-forgot").addEventListener("submit", async (e) => {
    e.preventDefault();
    const button = e.target.querySelector("button[type=submit]");
    showError("");
    $("#forgot-done").hidden = true;
    button.disabled = true;
    try {
      await post("/api/auth/forgot", { email: values(e.target).email });
      $("#forgot-done").hidden = false;
    } catch (err) {
      showError(err.message);
    }
    button.disabled = false;
  });
  for (const link of document.querySelectorAll("[data-go]")) {
    link.addEventListener("click", (e) => {
      e.preventDefault();
      history.replaceState(null, "", `#${link.dataset.go}`);
      show(link.dataset.go);
    });
  }
  // A link pasted into a tab already on this page changes only the address's fragment, so the
  // browser loads nothing. (The page's own links replace the address without this event.)
  window.addEventListener("hashchange", openAddress);
  $("#script-note").hidden = true; // the forms work from here on
}

// Open the form the address names, its code filled in; what is typed in the others stays.
async function openAddress() {
  verifyLink = location.hash.startsWith("#verify=") ? location.hash : "";
  const { mode, code } = fromAddress();
  const box = $(`#form-${mode} input[name=code]`); // only sign-up and reset take a code
  if (code && box) box.value = code;
  show(mode);
  if (appAddress() !== "/") {
    // This page's own requests carry the session cookie: still signed in, go straight on.
    try {
      if ((await fetch("/api/auth/me")).ok) {
        location.replace(appAddress());
        return true;
      }
    } catch {
      // signed out, or the server is unreachable: the form signs in first
    }
  }
  return false;
}

async function start() {
  // Before anything is waited for: the form is on screen already, and until it is wired its
  // button does nothing.
  wire();
  if (await openAddress()) return; // signed in already: on its way to the app
  try {
    sendsMail = (await (await fetch("/api/auth/options")).json()).mail === true;
  } catch {
    // unreachable: the page works as it does without email
  }
  if (!sendsMail) return;
  // the person may be typing by now: only #forgot, which had to wait for this, changes the form
  if (location.hash === "#forgot") show("forgot");
  else showLinks(document.querySelector("form[data-mode]:not([hidden])").dataset.mode);
}

start();
