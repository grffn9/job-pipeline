"use strict";

const { isDeepStrictEqual } = require("node:util");
const fs = require("node:fs");
const vm = require("node:vm");

class Element {
  constructor(tag) {
    this.tag = tag;
    this.attrs = {};
    this.children = [];
    this.listeners = {};
    this.textContent = "";
    this.hidden = false;
    this.value = "";
  }

  setAttribute(name, value) {
    this.attrs[name] = value;
  }

  addEventListener(event, handler) {
    this.listeners[event] = handler;
  }

  append(child) {
    this.children.push(child);
  }

  replaceChildren(...children) {
    this.children = children;
  }

  *walk() {
    yield this;
    for (const child of this.children) {
      if (child instanceof Element) yield* child.walk();
    }
  }
}

async function main() {
  const { html, script, requests, actions, search = "" } = JSON.parse(fs.readFileSync(0, "utf8"));
  const elements = new Map(
    [...html.matchAll(/<([a-z][a-z0-9]*)\b([^>]*?)\sid="([^"]+)"([^>]*)>/g)].map(([, tag, before, id, after]) => {
      const element = new Element(tag);
      element.hidden = /\bhidden\b/.test(before + after);
      return ["#" + id, element];
    }),
  );
  const token = "page-token";
  elements.set('meta[name="job-pipeline-token"]', { content: token });
  const assigned = []; // where the page sent the browser
  const location = { pathname: "/account", search, hash: "", assign: (url) => assigned.push(url) };
  const errors = [];
  const fetch = async (path, options = {}) => {
    const { method = "GET", body, headers } = options;
    const actual = [method, path];
    if (method === "POST") actual.push(JSON.parse(body), headers["X-Job-Pipeline-Token"]);
    const request = requests.shift();
    if (!request || !isDeepStrictEqual(actual, request.call)) {
      errors.push(`Unexpected request: ${method} ${path}`);
      throw new Error(errors.at(-1));
    }
    const status = request.status || 200;
    return { status, ok: status < 400, json: async () => request.reply };
  };
  vm.runInNewContext(script, {
    document: { querySelector: (sel) => elements.get(sel), createElement: (tag) => new Element(tag) },
    window: { location, history: { replaceState() {} } },
    location,
    URLSearchParams,
    fetch,
    setTimeout: () => 0, // no poll comes back
    clearTimeout() {},
  });

  const settle = () => new Promise((resolve) => setImmediate(resolve));
  const providers = elements.get("#ai-providers");
  const view = () => ({
    text: ["#ai-key-status", "#ai-key-error", "#ai-key-notice"].map((id) => {
      const node = elements.get(id);
      return node.hidden ? "" : node.textContent;
    }),
    providers: Object.fromEntries(providers.children.map((card) => [
      card.attrs["data-provider"],
      [...card.walk()].filter((node) => node.textContent).map((node) => node.textContent),
    ])),
    // what each card's first field (its key, or Claude's code) holds
    typed: Object.fromEntries(providers.children.map((card) => [
      card.attrs["data-provider"],
      [...card.walk()].find((node) => node.tag === "input")?.value ?? "",
    ])),
  });
  await settle();
  if (errors.length) throw new Error(errors.join("\n"));
  if (elements.get("#account-error").textContent) {
    throw new Error(elements.get("#account-error").textContent);
  }
  const views = [view()];
  for (const { provider, button, key, cap, press, typing, send } of actions) {
    if (press) { // a button of the page's own, by its id
      elements.get("#" + press).listeners.click();
      await settle();
      const error = elements.get("#account-error");
      views.push({ assigned: [...assigned], error: error.hidden ? "" : error.textContent });
      continue;
    }
    const card = providers.children.find((node) => node.attrs["data-provider"] === provider);
    const nodes = [...card.walk()];
    if (typing !== undefined) { // type in the card's first field without sending it
      nodes.find((node) => node.tag === "input").value = typing;
      continue;
    }
    if (send) { // submit the card's first form as it is
      nodes.find((node) => node.tag === "form").listeners.submit({ preventDefault() {} });
      await settle();
      views.push(view());
      continue;
    }
    const control = nodes.find((node) => node.tag === "button" && node.textContent === button);
    if (!control) throw new Error(`Missing ${button} for ${provider}`);
    if (cap !== undefined) { // the cap form: an amount, or null for No cap
      const form = nodes.find((node) => node.tag === "form" && node.attrs.className.includes("ai-cap-form"));
      const [amount, none] = [...form.walk()].filter((node) => node.tag === "input");
      if (cap === null) none.attrs.checked = none.checked = true;
      else amount.value = cap;
      form.listeners.submit({ preventDefault() {} });
      await settle();
    } else if (key) {
      const input = nodes.find((node) => node.tag === "input");
      input.value = key;
      nodes.find((node) => node.tag === "form").listeners.submit({ preventDefault() {} });
      await settle();
      if (input.value) throw new Error("The password field still contains the saved key");
    } else {
      control.listeners.click();
      await settle();
    }
    views.push(view());
  }
  if (errors.length || requests.length) throw new Error(errors.join("\n") || "Missing requests");
  process.stdout.write(JSON.stringify(views));
}

main().catch((error) => {
  process.stderr.write(error.stack);
  process.exitCode = 1;
});
