"""How each kind of AI backend runs one prompt: a logged-in CLI, or an API with a key.

Every adapter takes the prompt and whether to search the web, and returns the model's text as
a Reply, which also says how many tokens (and web searches) the call used, for the budgets. A
failure is an LLMError, whose `used` says the same of a failed call that reported it; a rate or
usage limit is a LimitError, so the router pauses that account and moves on without counting it.
Keys are read from the environment at call time and never put in an error message, even when the
provider's own words quote one (_keyless).
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from email.utils import parsedate_to_datetime
from http.client import HTTPException

from . import http, model_backends, redact  # noqa: F401  (verifies TLS with the OS trust store)
from .llm import DEFAULT_MODELS, Backend, LLMError, claude_plan_env

# Set by router.Router.run around each call: the account whose own AI the call runs on (its
# `forUser` UserAi; None for the server's own AI).
RUN_USER: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "job_pipeline_mb_user", default=None
)

TIMEOUT = 600  # seconds for one call; a web-search task can take minutes
MAX_TOKENS = 32000  # streamed, so a long company list and its thinking fit
MAX_CONTINUATIONS = 5  # resumes of a server-side web search that paused its turn
WEB_SEARCHES = 10  # web searches the Claude API may run for one prompt
# Where an account's own Anthropic key goes, whatever ANTHROPIC_BASE_URL the server's calls use.
ANTHROPIC_URL = "https://api.anthropic.com"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"
DECISION_TIMEOUT = 15  # seconds a decision model gets before the top score runs instead


class LimitError(LLMError):
    """The provider refused for a rate or usage limit: worth trying another model. retry_after
    is the seconds until the limit resets, when the provider said."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class Reply(str):
    """A model's text, plus what the call used: tokens in and out, and web searches, and the
    USD the provider says it billed (usd; None when it doesn't say, so the price table is used)."""

    input_tokens: int = 0
    output_tokens: int = 0
    searches: int = 0
    usd: float | None = None

    @classmethod
    def of(cls, text: str, input_tokens=0, output_tokens=0, searches=0, usd=None) -> Reply:
        reply = cls(text)
        reply.input_tokens = int(input_tokens or 0)
        reply.output_tokens = int(output_tokens or 0)
        reply.searches = int(searches or 0)
        reply.usd = _billed(usd)
        return reply


class Recalled(str):
    """A web task's answer from a backend that couldn't search the web: what the model already
    knew (router.BackendSpec.recall), for callers that must not take it as looked up."""


def _billed(value) -> float | None:
    """A reply's reported cost in USD, or None when it isn't a usable amount."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if 0 <= value < float("inf") else None


def _after(error: LLMError, used: Reply) -> LLMError:
    """error, carrying what its call used before it failed."""
    error.used = used
    return error


class Answers(dict):
    """A decision model's answers, plus the input tokens it billed."""

    input_tokens: int = 0


def retry_after(value) -> float | None:
    """Seconds from a Retry-After header: a number of seconds, or an HTTP date."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        return max(0.0, parsedate_to_datetime(str(value)).timestamp() - time.time())
    except (TypeError, ValueError, IndexError):
        return None


class MissingError(LLMError):
    """The backend can't run here: no CLI installed or signed in, or no key set."""


def api_key(env: str, given: str = "") -> str:
    """given (an account's own key, see router.Router.load), else env from the environment."""
    key = given.strip() or (os.environ.get(env, "").strip() if env else "")
    if not key:
        raise MissingError(f"{env or 'an API key'} is not set")
    return key


def _own_claude_api_env(spec) -> dict[str, str] | None:
    """The bridge's environment for a call on an account's own Anthropic key (spec.key): none of
    the ANTHROPIC_ settings there, such as a gateway's address and headers, which are the
    server's or its packet agent's, and Anthropic's own address. None for any other call: this
    process's environment."""
    if spec.adapter != "anthropic" or not spec.key.strip():
        return None
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("ANTHROPIC_")}
    return env | {"ANTHROPIC_BASE_URL": ANTHROPIC_URL}


def keys_in_use(spec) -> list[str | None]:
    """Every key and token a call on spec may carry: its own, its account's and this process's."""
    user = RUN_USER.get() or {}
    return [
        spec.key,
        os.environ.get(spec.api_key_env) if spec.api_key_env else None,
        *redact.env_keys(spec.login),
        *(user.get("keys") or {}).values(),
        user.get("copilotToken"),
        *redact.env_keys(os.environ),
    ]


def _keyless(run):
    """run (an adapter) with the keys it used taken out of what it raises or answers: a
    provider or CLI may quote one, and a CLI may print its complaint as its answer."""

    @functools.wraps(run)
    def keyless(spec, *args, **kwargs):
        try:
            out = run(spec, *args, **kwargs)
        except LLMError as e:
            e.args = (redact.keys(str(e), keys_in_use(spec)),)
            raise
        if not isinstance(out, str) or (clean := redact.keys(out, keys_in_use(spec))) == out:
            return out
        if not isinstance(out, Reply):
            return clean
        return Reply.of(clean, out.input_tokens, out.output_tokens, out.searches, out.usd)

    return keyless


def _mb_used(res: dict, searches: int = 0, text: str = "") -> Reply:
    """text with what the bridge says a call used; billedUsd is the provider's own figure."""
    return Reply.of(
        text, res.get("inputTokens"), res.get("outputTokens"), searches, res.get("billedUsd")
    )


def _mb_error(e: model_backends.ModelBackendsError) -> LLMError:
    """A bridge error from `run` as the LimitError, MissingError or LLMError it stands for."""
    msg = str(e)
    low = msg.lower()
    if e.kind == "rate_limit":
        return LimitError(msg, e.retry_after)
    signed_out = ("is not set", "not found", "not installed", "sign in", "not logged in", "login")
    if e.kind == "auth" and any(t in low for t in signed_out):
        return MissingError(msg)
    if e.kind == "unavailable" and any(
        t in low for t in ("could not start", "not found", "isn't installed")
    ):
        return MissingError(msg)
    return LLMError(msg)


def _mb_run(
    spec,
    prompt: str,
    web: bool = False,
    *,
    key: str = "",
    max_tokens: int = 0,
    searches: int = 0,
) -> Reply:
    """Execute one backend call through `model-backends`, mapping errors to LLMError/LimitError.
    On an account's own AI (RUN_USER) the backend is bound to that account by `forUser`, which
    gives it only the account's own key or CLI sign-in and refuses it when they don't open it,
    so nothing falls back to the server's keys or CLI logins. model-backends gets no usage ledger
    of its own: it would pause the whole account for a limit the router pauses only searches for."""
    mb_backend = model_backends.backend_to_mb(spec, web=web)
    if key:
        mb_backend["apiKey"] = key
    mb_account = {
        "id": mb_backend["account"],
        "label": mb_backend["account"],
        "kind": "subscription" if spec.adapter == "cli" else "api",
        "limits": [],
        "limitScope": "account",
    }
    try:
        res = model_backends.run(
            [mb_backend],
            [mb_account],
            prompt,
            effort=getattr(spec, "effort", "") or "",
            max_output_tokens=max_tokens,
            user=RUN_USER.get(),
            timeout=TIMEOUT,
            # the CLI inherits the bridge's environment
            env=claude_plan_env(spec.login) if spec.cli == "claude" else _own_claude_api_env(spec),
        )
    except model_backends.ModelBackendsError as e:
        # its searches are billed only if the provider got as far as reporting usage
        used = _mb_used(e.used, searches if e.used else 0)
        raise _after(_mb_error(e), used) from None
    reply = _mb_used(res, searches, str(res.get("text") or ""))
    if not reply.strip():
        raise _after(LLMError(f"{spec.model or spec.id} returned nothing"), reply)
    return reply


def _mb_web(provider: str, spec, prompt: str, key: str, **extra) -> Reply:
    """One web-search call through the bridge (model_backends.web_run), which makes it with the
    account's own key: the Messages API's search tool, or Gemini's Google Search grounding. The
    bridge's errors become LLMError, LimitError (a limit or out of credit) or MissingError."""
    try:
        res = model_backends.web_run(
            provider,
            key=key,
            model=spec.model,
            prompt=prompt,
            effort=spec.effort or "",
            what=spec.label or spec.model,
            timeout=TIMEOUT,
            env=_own_claude_api_env(spec),
            **extra,
        )
    except model_backends.ModelBackendsError as e:
        limited = e.kind == "rate_limit"
        error = LimitError(str(e), e.retry_after) if limited else LLMError(str(e))
        raise _after(error, _mb_used(e.used, e.used.get("searches", 0))) from None
    reply = _mb_used(res, res.get("searches", 0), str(res.get("text") or ""))
    if not reply.strip():
        raise _after(LLMError(f"{spec.model} returned nothing"), reply)
    return reply


# ---------------------------------------------------------------- CLI

# What a CLI backend that names no model runs on through model-backends, which refuses one with
# none. Claude Code's "default" is the default of the account it is signed in to, as with no
# --model, except that it passes over a model saved in its settings or ANTHROPIC_MODEL.
MB_DEFAULT_MODELS = {**DEFAULT_MODELS, "claude": "default"}


@_keyless
def run_cli(spec, prompt: str, web: bool) -> str:
    """The CLI backends job-pipeline always had, in their no-tools (or web-only) modes. Claude
    Code and Copilot run through model-backends when it is here; a web task, which its CLI
    adapters don't offer (they run tool-free), and the Gemini CLI run through the bridge's
    CLI runner (llm.Backend.run)."""
    if not web and spec.cli in ("claude", "copilot") and model_backends.available():
        named = spec if spec.model else replace(spec, model=MB_DEFAULT_MODELS[spec.cli])
        return _mb_run(named, prompt, web=False)
    backend = Backend(spec.cli, spec.model or None, env=spec.login)
    try:
        return backend.run(prompt, web=web)
    except LLMError as e:
        if any(t in str(e) for t in ("not found", "no Gemini CLI found", "isn't signed in")):
            raise MissingError(str(e)) from None
        raise


# ---------------------------------------------------------------- Claude API


# Refusal categories billed even when Claude declines before any output. In any other, the reply
# reports its tokens but isn't billed for them (platform.claude.com, "Refusals and fallback
# pricing"). The bridge has the same list.
BILLED_REFUSALS = ("bio", "frontier_llm", "reasoning_extraction")


def _refusal_category(message) -> str | None:
    details = message.stop_details
    return getattr(details, "category", None) if details else None


def _count(used: dict, message) -> None:
    """Add what one Messages API turn is billed for to used."""
    if (
        message.stop_reason == "refusal"
        and not message.content
        and _refusal_category(message) not in BILLED_REFUSALS
    ):
        return
    usage = getattr(message, "usage", None)
    used["input_tokens"] += getattr(usage, "input_tokens", 0) or 0
    used["output_tokens"] += getattr(usage, "output_tokens", 0) or 0
    tools = getattr(usage, "server_tool_use", None)
    used["searches"] += getattr(tools, "web_search_requests", 0) or 0


@_keyless
def run_anthropic(spec, prompt: str, web: bool) -> str:
    """One Messages API call, streamed, with the server-side web search tool when web is set.
    A paused turn (the search loop hit its limit) is resumed; a refusal is an error, so the
    router moves the task to another model."""
    key = api_key(spec.api_key_env, spec.key)
    if model_backends.available():
        if not web:
            return _mb_run(
                spec, prompt, web=False, key=key, max_tokens=spec.max_tokens or MAX_TOKENS
            )
        # model-backends' adapters have no server-side web search tool: the bridge makes it.
        return _mb_web(
            "anthropic",
            spec,
            prompt,
            key,
            max_tokens=spec.max_tokens or MAX_TOKENS,
            searches=WEB_SEARCHES,
            web_tool=spec.web_tool or "web_search_20260209",
            key_name=spec.api_key_env,
        )
    used = {"input_tokens": 0, "output_tokens": 0, "searches": 0}
    try:
        return Reply.of(_claude_text(spec, prompt, web, key, used), **used)
    except LLMError as e:
        raise _after(e, Reply.of("", **used)) from None


def _claude_text(spec, prompt: str, web: bool, key: str, used: dict) -> str:
    """run_anthropic's call through the SDK, adding each turn's usage to used as it ends."""
    import anthropic  # only here: the SDK is thousands of modules, slow to load the first time

    if spec.key.strip():  # an account's own: see _own_claude_api_env
        client = anthropic.Anthropic(api_key=key, timeout=TIMEOUT, base_url=ANTHROPIC_URL)
        # ANTHROPIC_CUSTOM_HEADERS, which the SDK always reads and has no option to leave out
        client._custom_headers = {}
    else:
        client = anthropic.Anthropic(api_key=key, timeout=TIMEOUT)
    messages: list[dict] = [{"role": "user", "content": prompt}]
    request: dict = {"model": spec.model, "max_tokens": spec.max_tokens or MAX_TOKENS}
    if web:
        tool = spec.web_tool or "web_search_20260209"
        request["tools"] = [{"type": tool, "name": "web_search", "max_uses": WEB_SEARCHES}]
    if spec.effort:
        request["output_config"] = {"effort": spec.effort}
    try:
        for _ in range(MAX_CONTINUATIONS):
            with client.messages.stream(messages=messages, **request) as stream:
                try:
                    message = stream.get_final_message()
                except (anthropic.APIStatusError, anthropic.APIConnectionError):
                    # broken off partway: what it had reported by then (nothing, if it hadn't begun)
                    with contextlib.suppress(AssertionError):
                        _count(used, stream.current_message_snapshot)
                    raise
            _count(used, message)
            if message.stop_reason != "pause_turn":
                break
            messages = [*messages, {"role": "assistant", "content": message.content}]
        else:
            raise LLMError(f"{spec.model} kept pausing its web search")
    except anthropic.RateLimitError as e:
        wait = retry_after(e.response.headers.get("retry-after"))
        raise LimitError(f"{spec.model} hit a rate limit (HTTP {e.status_code})", wait) from None
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
        raise LLMError(f"{spec.api_key_env} was refused (HTTP {e.status_code})") from None
    except anthropic.APIStatusError as e:
        said = redact.keys(e.message, [key])
        if "credit balance" in said.lower():  # out of prepaid credit: a limit, not a bug
            raise LimitError(f"the Claude API account is out of credit: {said[:200]}") from None
        raise LLMError(f"{spec.model} failed (HTTP {e.status_code}): {said[:300]}") from None
    except anthropic.APIConnectionError as e:
        raise LLMError(f"couldn't reach the Claude API: {type(e).__name__}") from None
    if message.stop_reason == "refusal":
        category = _refusal_category(message) or "no category"
        raise LLMError(f"{spec.model} declined the request ({category})")
    if message.stop_reason == "max_tokens":
        raise LLMError(f"{spec.model} ran out of output tokens")
    text = "".join(block.text for block in message.content if block.type == "text")
    if not text.strip():
        raise LLMError(f"{spec.model} returned nothing")
    return text


# ---------------------------------------------------------------- HTTP APIs


def _post(url: str, body: dict, headers: dict, what: str, timeout: float = TIMEOUT) -> dict:
    """POST JSON to an AI API and return its JSON reply. One attempt: the router's fallback to
    another model is the retry."""
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "User-Agent": http.USER_AGENT, **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        detail = e.read(2000).decode("utf-8", errors="replace")
        try:
            detail = json.loads(detail).get("error", {}).get("message") or detail
        except (ValueError, AttributeError):
            pass
        sent = [value.removeprefix("Bearer ") for value in headers.values()]  # the key
        detail = redact.keys(" ".join(str(detail).split()), sent)[:300]
        if e.code in (402, 429):  # 402: an OpenRouter account out of credit
            wait = retry_after(e.headers.get("Retry-After") if e.headers else None)
            raise LimitError(
                f"{what} hit a rate or usage limit (HTTP {e.code}): {detail}", wait
            ) from None
        if e.code in (401, 403):
            raise LLMError(f"{what} refused its key (HTTP {e.code}): {detail}") from None
        raise LLMError(f"{what} failed (HTTP {e.code}): {detail}") from None
    except (urllib.error.URLError, TimeoutError, ConnectionError, HTTPException) as e:
        raise LLMError(f"couldn't reach {what}: {type(e).__name__}") from None
    except ValueError:
        raise LLMError(f"{what} replied with something other than JSON") from None


@_keyless
def run_openai(spec, prompt: str, web: bool) -> str:
    """Chat completions on OpenAI or any host that speaks its API, with the backend's extra
    body (OpenRouter's provider settings). Web search only on a backend marked web, through
    OpenRouter's web plugin unless its model searches by itself."""
    if web and not spec.web:
        raise LLMError(f"{spec.model} has no web search here")
    key = api_key(spec.api_key_env, spec.key)
    if model_backends.available():  # web: OpenRouter's web plugin, in extraBody
        return _mb_run(spec, prompt, web=web, key=key, searches=1 if web else 0)
    body: dict = {**spec.extra_body, "model": spec.model,
                  "messages": [{"role": "user", "content": prompt}]}  # fmt: skip
    if web and spec.web_tool != model_backends.BUILTIN_SEARCH:
        body["plugins"] = [{"id": "web"}]
    if spec.effort:
        body["reasoning_effort"] = spec.effort
    reply = _post(
        f"{spec.base_url.rstrip('/')}/chat/completions",
        body,
        {"Authorization": f"Bearer {key}"},
        spec.label or spec.model,
    )
    usage = (reply.get("usage") if isinstance(reply, dict) else None) or {}
    counts = (
        usage.get("prompt_tokens"),
        usage.get("completion_tokens"),
        1 if web else 0,
        usage.get("cost"),  # OpenRouter's billed USD, web searches included
    )
    failed_used = Reply.of("", *counts) if usage else Reply()
    try:
        choice = reply["choices"][0]
        text = choice["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        error = LLMError(f"{spec.model} sent a reply with no message")
        raise _after(error, failed_used) from None
    if choice.get("finish_reason") == "content_filter":
        raise _after(LLMError(f"{spec.model} declined the request"), failed_used)
    if not text.strip():
        raise _after(LLMError(f"{spec.model} returned nothing"), failed_used)
    return Reply.of(text, *counts)


@_keyless
def run_gemini(spec, prompt: str, web: bool) -> str:
    """generateContent on the Gemini API, grounded in Google Search when web is set."""
    key = api_key(spec.api_key_env, spec.key)
    if model_backends.available():
        if not web:
            return _mb_run(spec, prompt, web=False, key=key)
        # model-backends' adapters have no Google Search grounding: the bridge makes the call.
        return _mb_web("gemini", spec, prompt, key, url=GEMINI_URL)
    body: dict = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
    if web:
        body["tools"] = [{"google_search": {}}]
    if spec.effort:
        body["generationConfig"] = {"thinkingConfig": {"thinkingLevel": spec.effort}}
    model = urllib.parse.quote(spec.model, safe="")
    reply = _post(
        f"{GEMINI_URL}/models/{model}:generateContent",
        body,
        {"x-goog-api-key": key},
        spec.label or spec.model,
    )
    if block := (reply.get("promptFeedback") or {}).get("blockReason"):
        raise LLMError(f"{spec.model} blocked the request ({block})")  # not billed
    usage = reply.get("usageMetadata") or {}
    out = (usage.get("candidatesTokenCount") or 0) + (usage.get("thoughtsTokenCount") or 0)
    used = Reply.of("", usage.get("promptTokenCount"), out)
    candidates = reply.get("candidates") or []
    if not candidates:
        raise _after(LLMError(f"{spec.model} returned nothing"), used)
    if candidates[0].get("finishReason") == "SAFETY":
        error = LLMError(f"{spec.model} declined the request (safety filters)")
        raise _after(error, Reply.of("", used.input_tokens))  # its output isn't billed
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    if not text.strip():
        raise _after(LLMError(f"{spec.model} returned nothing"), used)
    return Reply.of(text, used.input_tokens, used.output_tokens)


# ---------------------------------------------------------------- decision models


@_keyless
def run_decision(spec, state: dict, questions: dict) -> dict:
    """Ask a decision model on OpenRouter's Decisions API typed questions about a task; it
    answers each with a choice and its confidence instead of writing text."""
    body = {**spec.extra_body, "model": spec.model, "state": state, "questions": questions}
    reply = _post(
        f"{spec.base_url.rstrip('/')}/decisions",
        body,
        {"Authorization": f"Bearer {api_key(spec.api_key_env, spec.key)}"},
        spec.label or spec.model,
        timeout=DECISION_TIMEOUT,
    )
    answers = reply.get("answers") if isinstance(reply, dict) else None
    usage = (reply.get("usage") if isinstance(reply, dict) else None) or {}
    tokens = int(usage.get("input_tokens") or 0)
    if not isinstance(answers, dict):
        error = LLMError(f"{spec.label or spec.model} sent no answers")
        raise _after(error, Reply.of("", tokens))
    out = Answers(answers)
    out.input_tokens = tokens
    return out


DECIDERS = {"decisions": run_decision}

ADAPTERS = {
    "cli": run_cli,
    "anthropic": run_anthropic,
    "openai": run_openai,
    "gemini": run_gemini,
}
