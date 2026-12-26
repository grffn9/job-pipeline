// Runs ui_files/signin.js in Node against a tiny fake sign-in page and server, then prints what
// each address opens as JSON. Used by tests/test_signin_js.py; reads its setup from stdin:
//   {script, hash, signed_in, mail, actions: [{type: {form, name, value}} | {paste: hash}, ...]}
// `hash` is the address's fragment as the page loads, and "paste" changes it as a link pasted into
// the open tab does. The output has an entry for the page as loaded and one after each paste:
// {mode: the form shown, fields: {form: {name: value}}, went: where the page sent the browser}.
"use strict";

const vm = require("node:vm");

const FIELDS = {
  signin: ["email", "password"],
  signup: ["name", "email", "password", "confirm", "code"],
  reset: ["email", "code", "password", "confirm"],
  forgot: ["email"],
};

async function main() {
  let input = "";
  for await (const chunk of process.stdin) input += chunk;
  const { script, hash = "", signed_in: signedIn = false, mail = false, actions = [] } = JSON.parse(input);
  const simple = (extra) => ({ addEventListener() {}, focus() {}, dataset: {}, hidden: false, textContent: "", ...extra });
  const forms = Object.entries(FIELDS).map(([mode, names]) =>
    simple({ dataset: { mode }, hidden: mode !== "signin", elements: names.map((name) => simple({ name, value: "" })) }),
  );
  const form = (mode) => forms.find((f) => f.dataset.mode === mode);
  const others = new Map();
  const querySelector = (sel) => {
    if (sel.startsWith("meta")) return { content: "t" };
    const [, mode, name] = /^#form-(\w+)(?: input(?:\[name=(\w+)\])?)?$/.exec(sel) || [];
    if (mode && sel.includes(" ")) return form(mode)?.elements.find((e) => !name || e.name === name) || null;
    if (mode) return form(mode) || null;
    if (sel === "form[data-mode]:not([hidden])") return forms.find((f) => !f.hidden);
    if (!others.has(sel)) others.set(sel, simple());
    return others.get(sel);
  };
  const went = [];
  const location = { hash, search: "", assign: (url) => went.push(url), replace: (url) => went.push(url) };
  const listeners = {};
  vm.runInNewContext(script, {
    document: { querySelector, querySelectorAll: (sel) => (sel === "form[data-mode]" ? forms : []) },
    window: { addEventListener: (type, fn) => void (listeners[type] ||= []).push(fn) },
    location,
    history: { replaceState() {} },
    fetch: async (path) => ({ ok: path !== "/api/auth/me" || signedIn, status: 200, json: async () => ({ mail }) }),
    URLSearchParams,
  });
  const settle = async () => {
    for (let i = 0; i < 5; i++) await new Promise((resolve) => setImmediate(resolve));
  };
  const seen = () => ({
    mode: forms.filter((f) => !f.hidden).map((f) => f.dataset.mode).join(),
    fields: Object.fromEntries(
      forms.map((f) => [f.dataset.mode, Object.fromEntries(f.elements.map((e) => [e.name, e.value]))]),
    ),
    went: [...went],
  });
  await settle();
  const out = [seen()];
  for (const { type, paste } of actions) {
    if (type) {
      form(type.form).elements.find((e) => e.name === type.name).value = type.value;
      continue;
    }
    location.hash = paste;
    for (const fn of listeners.hashchange || []) fn({ type: "hashchange" });
    await settle();
    out.push(seen());
  }
  process.stdout.write(JSON.stringify(out));
}

main().catch((e) => {
  process.stderr.write(String(e && e.stack ? e.stack : e));
  process.exit(1);
});
