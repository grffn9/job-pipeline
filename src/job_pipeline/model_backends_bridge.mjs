/**
 * Thin Node.js ESM bridge to `model-backends` for job-pipeline's Python modules.
 *
 * Reads one JSON request on stdin and writes one JSON response on stdout.
 * Never logs prompts or secrets, and keeps no usage ledger: job-pipeline's router records spend
 * and decides which account a limit pauses.
 */

// MODEL_BACKENDS_ENTRY (set by model_backends.py) names a local checkout's build when one is
// used; otherwise the package installed beside job-pipeline from package.json.
import { spawn, spawnSync } from "node:child_process";

const {
  BackendError,
  ConnectError,
  PROVIDER_CATALOG,
  checkCallbackState,
  checkKey,
  claudeCliLogin,
  copilotCliLogin,
  defaultAdapters,
  exchangeOpenRouterCode,
  forUser,
  openRouterClaudeEnv,
  pollDeviceSignIn,
  refreshGitHubToken,
  runWithFallback,
  startDeviceSignIn,
  startOpenRouterSignIn,
  validateKey,
} = await import(process.env.MODEL_BACKENDS_ENTRY || "model-backends");

async function readStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) {
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString("utf8");
}

function toConnections(raw) {
  const accounts = new Map();
  for (const acc of raw?.accounts ?? []) {
    accounts.set(acc.id, {
      id: acc.id,
      label: acc.label ?? acc.id,
      kind: acc.kind ?? "api",
      limits: acc.limits ?? [],
      limitScope: acc.limitScope ?? "account",
    });
  }
  const backends = (raw?.backends ?? []).map((b) => ({
    id: b.id,
    label: b.label ?? b.id,
    account: b.account ?? b.id,
    adapter: b.adapter,
    model: b.model ?? "",
    efforts: b.efforts ?? [],
    price: b.price ?? { input: 0, output: 0 },
    requiresEnv: b.requiresEnv ?? (b.apiKeyEnv && b.adapter !== "anthropic" ? [b.apiKeyEnv] : []),
    env: b.env ?? {},
    ...(b.command ? { command: b.command } : {}),
    ...(b.baseUrl ? { baseUrl: b.baseUrl } : {}),
    ...(b.apiKeyEnv ? { apiKeyEnv: b.apiKeyEnv } : {}),
    ...(b.extraBody ? { extraBody: b.extraBody } : {}),
    ...(b.apiKey ? { apiKey: b.apiKey } : {}),
    ...(b.login ? { login: b.login } : {}),
  }));
  return { accounts, backends };
}

// ---------------------------------------------------------------- web search and CLI runs
// model-backends' adapters run tool-free. A task that needs the provider's own web search (the
// Claude API's search tool, Gemini's Google Search grounding) or a CLI's browsing tools runs
// here instead, still in this process and with the account's own key or sign-in from the request.

function failure(kind, error, retryAfterMs) {
  return {
    ok: false,
    kind,
    error,
    ...(retryAfterMs !== undefined ? { retryAfterMs } : {}),
  };
}

/** A provider's words, cut short, without the key: some quote it, and a cut would leave half. */
function quoted(text, key) {
  return (key ? String(text).replaceAll(key, "[key]") : String(text)).slice(0, 300);
}

/** A Retry-After header (seconds or a date) in milliseconds, or undefined. */
function retryAfterMs(value) {
  if (!value) return undefined;
  const seconds = Number(value);
  if (Number.isFinite(seconds)) return Math.max(0, seconds * 1000);
  const when = Date.parse(value);
  return Number.isNaN(when) ? undefined : Math.max(0, when - Date.now());
}

/**
 * Refusal categories billed even when Claude declines before any output. In any other, the reply
 * reports its tokens but isn't billed for them (platform.claude.com, "Refusals and fallback
 * pricing"). ai_adapters.py has the same list.
 */
const BILLED_REFUSALS = ["bio", "frontier_llm", "reasoning_extraction"];

/** Add what one Messages API turn (none, if it never began) is billed for to `used`. */
function countTurn(used, message) {
  const unbilled =
    message?.stop_reason === "refusal" &&
    !message.content?.length &&
    !BILLED_REFUSALS.includes(message.stop_details?.category);
  if (unbilled) return;
  used.inputTokens += message?.usage?.input_tokens ?? 0;
  used.outputTokens += message?.usage?.output_tokens ?? 0;
  used.searches += message?.usage?.server_tool_use?.web_search_requests ?? 0;
}

/** Both web calls add what they use to `used` as they go, so a failed one still reports it.
 * This one's turns share one deadline, short of the time web_run waits for the bridge (it kills
 * it then, with nothing reported): the SDK's own timeout ends once a turn's reply begins. */
async function webAnthropic(req, used) {
  const { default: Anthropic } = await import("@anthropic-ai/sdk");
  const client = new Anthropic({
    apiKey: req.key,
    timeout: req.timeoutMs ?? 600_000,
    ...(req.baseUrl ? { baseURL: req.baseUrl } : {}),
  });
  let messages = [{ role: "user", content: req.prompt ?? "" }];
  const params = {
    model: req.model,
    max_tokens: req.maxTokens || 32000,
    tools: [{ type: req.webTool, name: "web_search", max_uses: req.searches }],
    ...(req.effort ? { output_config: { effort: req.effort } } : {}),
  };
  const maxTurns = req.maxContinuations || 5;
  const deadline = AbortSignal.timeout(req.timeoutMs ?? 600_000);
  let message;
  try {
    for (let turn = 0; turn < maxTurns; turn += 1) {
      const stream = client.messages.stream({ ...params, messages }, { signal: deadline });
      try {
        message = await stream.finalMessage();
      } catch (error) {
        countTurn(used, stream.currentMessage); // what it had reported when it broke off
        throw error;
      }
      countTurn(used, message);
      if (message.stop_reason !== "pause_turn") break;
      messages = [...messages, { role: "assistant", content: message.content }];
      if (turn === maxTurns - 1) {
        return failure("unavailable", `${req.model} kept pausing its web search`);
      }
    }
  } catch (error) {
    if (deadline.aborted) return failure("timeout", `${req.model} timed out`);
    const status = error?.status;
    const detail = quoted(error?.message ?? error, req.key);
    if (status === 429) {
      return failure(
        "rate_limit",
        `${req.model} hit a rate limit (HTTP ${status})`,
        retryAfterMs(error.headers?.get?.("retry-after")),
      );
    }
    if (status === 401 || status === 403) {
      return failure("auth", `${req.keyName || "the API key"} was refused (HTTP ${status})`);
    }
    if (status && /credit balance/i.test(detail)) {
      return failure("rate_limit", `the Claude API account is out of credit: ${detail}`);
    }
    if (status) return failure("unavailable", `${req.model} failed (HTTP ${status}): ${detail}`);
    return failure("unavailable", `couldn't reach the Claude API: ${error?.name ?? "error"}`);
  }
  if (message.stop_reason === "refusal") {
    const category = message.stop_details?.category;
    return failure("refused", `${req.model} declined the request (${category || "no category"})`);
  }
  if (message.stop_reason === "max_tokens") {
    return failure("unavailable", `${req.model} ran out of output tokens`);
  }
  const text = (message.content ?? [])
    .filter((block) => block.type === "text")
    .map((block) => block.text)
    .join("");
  return { ok: true, text, ...used };
}

async function webGemini(req, used) {
  const body = {
    contents: [{ role: "user", parts: [{ text: req.prompt ?? "" }] }],
    tools: [{ google_search: {} }],
    ...(req.effort ? { generationConfig: { thinkingConfig: { thinkingLevel: req.effort } } } : {}),
  };
  const what = req.what || req.model;
  let response;
  let reply;
  try {
    response = await fetch(`${req.url}/models/${encodeURIComponent(req.model)}:generateContent`, {
      method: "POST",
      headers: { "content-type": "application/json", "x-goog-api-key": req.key },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(req.timeoutMs ?? 600_000),
    });
    reply = await response.json().catch(() => null);
  } catch (error) {
    if (error?.name === "TimeoutError") return failure("timeout", `${what} timed out`);
    return failure("unavailable", `couldn't reach ${what}: ${error?.name ?? "error"}`);
  }
  if (!response.ok) {
    const detail = quoted(String(reply?.error?.message ?? "").replace(/\s+/g, " "), req.key);
    const wait = retryAfterMs(response.headers.get("retry-after"));
    if (response.status === 402 || response.status === 429) {
      return failure(
        "rate_limit",
        `${what} hit a rate or usage limit (HTTP ${response.status}): ${detail}`,
        wait,
      );
    }
    if (response.status === 401 || response.status === 403) {
      return failure("auth", `${what} refused its key (HTTP ${response.status}): ${detail}`);
    }
    return failure("unavailable", `${what} failed (HTTP ${response.status}): ${detail}`);
  }
  if (!reply) return failure("unavailable", `${what} replied with something other than JSON`);
  const block = reply.promptFeedback?.blockReason;
  if (block) return failure("refused", `${req.model} blocked the request (${block})`); // not billed
  const usage = reply.usageMetadata ?? {};
  used.inputTokens = usage.promptTokenCount ?? 0;
  used.outputTokens = (usage.candidatesTokenCount ?? 0) + (usage.thoughtsTokenCount ?? 0);
  const candidate = (reply.candidates ?? [])[0];
  if (!candidate) return failure("unavailable", `${req.model} returned nothing`);
  if (candidate.finishReason === "SAFETY") {
    used.outputTokens = 0; // only the prompt is billed
    return failure("refused", `${req.model} declined the request (safety filters)`);
  }
  const text = (candidate.content?.parts ?? [])
    .filter((part) => !part.thought)
    .map((part) => part.text ?? "")
    .join("");
  return { ok: true, text, ...used };
}

// ---------------------------------------------------------------- what a run used
// runWithFallback reports usage only for a call that succeeds, and model-backends' openai adapter
// leaves out the cost OpenRouter puts in a reply's usage, so `run` notes both for itself.

/** The adapters, noting in `used` the token counts a call reports. */
function metered(adapters, used) {
  const wrap = (adapter) =>
    async function* (backend, input) {
      for await (const event of adapter(backend, input)) {
        if (event.type === "usage") {
          used.inputTokens = event.inputTokens;
          used.outputTokens = event.outputTokens;
        }
        yield event;
      }
    };
  return Object.fromEntries(Object.entries(adapters).map(([name, a]) => [name, wrap(a)]));
}

/** `fetch`, noting in `used` the billed cost (usage.cost, in USD) a streamed reply reports. The
 * reply itself passes through as it came. */
function billing(fetch, used) {
  return async (...args) => {
    const response = await fetch(...args);
    if (!response.ok || !response.body) return response;
    const decoder = new TextDecoder();
    let rest = "";
    const watch = new TransformStream({
      transform(chunk, controller) {
        const lines = (rest + decoder.decode(chunk, { stream: true })).split("\n");
        rest = lines.pop();
        for (const line of lines) {
          if (!line.startsWith("data:")) continue;
          try {
            const cost = JSON.parse(line.slice(5))?.usage?.cost;
            if (typeof cost === "number") used.billedUsd = cost;
          } catch {
            // [DONE], or a keep-alive
          }
        }
        controller.enqueue(chunk);
      },
    });
    return new Response(response.body.pipeThrough(watch), response);
  };
}

const KILL_WAIT_MS = 10_000; // for taskkill or ps, within the 15 s cli_exec waits past the limit

/** Kill a CLI and everything it started, as agent.py's _kill_tree does: on Windows the CLI is
 * often a .cmd shim, and killing it alone leaves the program behind it running. */
function killTree(child) {
  if (child.exitCode !== null || child.signalCode !== null) return; // its pid may be another's now
  const options = { encoding: "utf8", timeout: KILL_WAIT_MS, windowsHide: true };
  if (process.platform === "win32") {
    spawnSync("taskkill", ["/T", "/F", "/PID", String(child.pid)], options);
  } else {
    const { stdout } = spawnSync("ps", ["-A", "-o", "pid=,ppid="], options);
    const rows = (stdout ?? "").split("\n").map((line) => line.trim().split(/\s+/).map(Number));
    const tree = [child.pid];
    for (const parent of tree) {
      // grows while we walk it: breadth first
      for (const [pid, ppid] of rows) if (ppid === parent && !tree.includes(pid)) tree.push(pid);
    }
    for (const pid of tree.slice(1)) {
      try {
        process.kill(pid, "SIGKILL");
      } catch {
        // gone already
      }
    }
  }
  child.kill("SIGKILL"); // a no-op if it is dead; covers a missing taskkill or ps
}

/** Run a CLI the caller built the command for (its tool flags, folder and environment), with the
 * prompt on stdin, and report its exit code and output. */
function cliExec(req) {
  const [file, ...args] = req.argv ?? [];
  if (!file) return Promise.resolve(failure("bad_request", "cli_exec needs a command"));
  return new Promise((resolve) => {
    let child;
    try {
      child = spawn(file, args, {
        env: req.cliEnv ?? process.env,
        ...(req.cwd ? { cwd: req.cwd } : {}),
        windowsHide: true,
        windowsVerbatimArguments: Boolean(req.verbatim),
        stdio: ["pipe", "pipe", "pipe"],
      });
    } catch (error) {
      resolve(failure("unavailable", `could not start ${file}: ${error?.message ?? error}`));
      return;
    }
    const out = [];
    const err = [];
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      killTree(child);
      // "close" waits for these, which a program that outlived even that would hold open
      child.stdout.destroy();
      child.stderr.destroy();
    }, req.timeoutMs ?? 600_000);
    child.stdout.on("data", (chunk) => out.push(chunk));
    child.stderr.on("data", (chunk) => err.push(chunk));
    child.stdin.on("error", () => {});
    child.on("error", (error) => {
      clearTimeout(timer);
      resolve(failure("unavailable", `could not start ${file}: ${error?.message ?? error}`));
    });
    child.on("close", (code) => {
      clearTimeout(timer);
      resolve({
        ok: true,
        code: code ?? -1,
        timedOut,
        stdout: Buffer.concat(out).toString("utf8"),
        stderr: Buffer.concat(err).toString("utf8"),
      });
    });
    child.stdin.end(req.input ?? "");
  });
}

async function handle(req) {
  switch (req.action) {
    case "catalog":
      return {
        ok: true,
        providers: PROVIDER_CATALOG.map((p) => ({
          id: p.id,
          label: p.label,
          env: p.env,
          keyUrl: p.keyUrl,
          checkUrl: p.checkUrl,
          auth: p.auth,
          refused: p.refused,
          placeholder: p.placeholder,
          methods: p.methods,
          note: p.note,
        })),
      };

    case "validate_key": {
      const key = validateKey(req.provider, req.key ?? "");
      return { ok: true, key };
    }

    case "check_key": {
      const status = await checkKey(req.provider, req.key ?? "", {
        ...(req.timeoutMs ? { timeoutMs: req.timeoutMs } : {}),
      });
      return { ok: true, status };
    }

    case "start_oauth": {
      const { url, pending } = startOpenRouterSignIn(req.callbackUrl, {
        ...(req.owner ? { owner: req.owner } : {}),
      });
      return { ok: true, url, pending };
    }

    case "finish_oauth": {
      const pending = checkCallbackState(req.pending, req.state ?? "", {
        ...(req.owner ? { owner: req.owner } : {}),
      });
      const key = await exchangeOpenRouterCode(req.code ?? "", pending.verifier);
      const status = await checkKey("openrouter", key);
      return { ok: true, key, status };
    }

    case "start_device": {
      const signIn = await startDeviceSignIn(req.app);
      return { ok: true, signIn };
    }

    case "poll_device": {
      const poll = await pollDeviceSignIn(req.app, req.sign);
      if (poll.state !== "connected") return { ok: true, ...poll };
      const status = await checkKey("copilot", poll.token.accessToken);
      return { ok: true, state: "connected", token: poll.token, status };
    }

    case "refresh_github": {
      const token = await refreshGitHubToken(req.token, req.app);
      return { ok: true, token };
    }

    case "user_env":
      return {
        ok: true,
        ...(req.claudeConfigDir ? { claude: claudeCliLogin(req.claudeConfigDir) } : {}),
        ...(req.copilotToken ? { copilot: copilotCliLogin(req.copilotToken) } : {}),
        ...(req.openrouterKey ? { openrouterClaude: openRouterClaudeEnv(req.openrouterKey) } : {}),
      };

    case "for_user": {
      const bound = forUser(toConnections(req.connections), req.user ?? {});
      return {
        ok: true,
        accounts: [...bound.accounts.values()],
        backends: bound.backends,
      };
    }

    case "run": {
      let connections = toConnections(req.connections);
      if (req.user) {
        connections = forUser(connections, req.user);
      }
      if (!connections.backends.length) {
        throw new BackendError("auth", "No connected AI provider can run this task");
      }
      const used = {};
      if (connections.backends.some((b) => b.adapter === "openai")) {
        globalThis.fetch = billing(globalThis.fetch, used); // this process makes one run
      }
      const controller = new AbortController();
      const timeoutMs = req.timeoutMs ?? 600_000;
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      timer.unref?.();
      try {
        let text = "";
        let done = { inputTokens: 0, outputTokens: 0, usd: 0, backend: "" };
        for await (const event of runWithFallback({
          backends: connections.backends,
          accounts: connections.accounts,
          adapters: metered(defaultAdapters(), used),
          input: {
            messages: [{ role: "user", content: req.prompt ?? "" }],
            attachments: [],
            ...(req.effort ? { effort: req.effort } : {}),
            ...(req.maxOutputTokens ? { maxOutputTokens: req.maxOutputTokens } : {}),
            signal: controller.signal,
          },
          task: req.task ?? "chat",
        })) {
          if (event.type === "text") {
            text += event.text;
          } else if (event.type === "fallback" && event.restart) {
            text = "";
          } else if (event.type === "done") {
            done = {
              inputTokens: event.inputTokens,
              outputTokens: event.outputTokens,
              usd: event.usd,
              backend: event.backend,
            };
          }
        }
        const { billedUsd } = used;
        return { ok: true, text, ...done, ...(billedUsd !== undefined ? { billedUsd } : {}) };
      } catch (error) {
        if (error instanceof Error && Object.keys(used).length) error.used = used;
        throw error;
      } finally {
        clearTimeout(timer);
      }
    }

    case "web_run": {
      const used = { inputTokens: 0, outputTokens: 0, searches: 0 };
      const web = req.provider === "gemini" ? webGemini : webAnthropic;
      const res = await web(req, used);
      return res.ok ? res : { ...res, used };
    }

    case "cli_exec":
      return cliExec(req);

    default:
      return { ok: false, kind: "bad_request", error: `Unknown action: ${String(req.action)}` };
  }
}

try {
  const raw = await readStdin();
  const req = JSON.parse(raw || "{}");
  const res = await handle(req);
  process.stdout.write(JSON.stringify(res));
} catch (error) {
  if (error instanceof ConnectError || error instanceof BackendError) {
    process.stdout.write(
      JSON.stringify({
        ok: false,
        kind: error.kind,
        error: error.message,
        ...(error instanceof BackendError && error.retryAfterMs !== undefined
          ? { retryAfterMs: error.retryAfterMs }
          : {}),
        ...(error.used ? { used: error.used } : {}),
      }),
    );
  } else {
    const message = error instanceof Error ? error.message : String(error);
    process.stdout.write(JSON.stringify({ ok: false, kind: "unavailable", error: message }));
  }
}
