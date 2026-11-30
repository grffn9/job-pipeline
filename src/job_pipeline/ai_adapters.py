"""How each kind of AI backend runs one prompt: a logged-in CLI, or an API with a key.

Every adapter takes the prompt and whether to search the web, and returns the model's text as
a Reply, which also says how many tokens (and web searches) the call used, for the budgets. A
failure is an LLMError; a rate or usage limit is a LimitError, so the router pauses that account
and moves on without counting it. Keys are read from the environment at call time and never put
in an error message.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from http.client import HTTPException

from . import http  # noqa: F401  (verifies TLS with the OS trust store, as every fetch here does)
from .llm import Backend, LLMError

TIMEOUT = 600  # seconds for one call; a web-search task can take minutes
MAX_TOKENS = 32000  # streamed, so a long company list and its thinking fit
MAX_CONTINUATIONS = 5  # resumes of a server-side web search that paused its turn
WEB_SEARCHES = 10  # web searches the Claude API may run for one prompt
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


def _billed(value) -> float | None:
    """A reply's reported cost in USD, or None when it isn't a usable amount."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if 0 <= value < float("inf") else None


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


# ---------------------------------------------------------------- CLI


def run_cli(spec, prompt: str, web: bool) -> str:
    """The CLI backends job-pipeline always had, in their no-tools (or web-only) modes."""
    backend = Backend(spec.cli, spec.model or None, env=spec.login)
    try:
        return backend.run(prompt, web=web)
    except LLMError as e:
        if any(t in str(e) for t in ("not found", "no Gemini CLI found", "isn't signed in")):
            raise MissingError(str(e)) from None
        raise


# ---------------------------------------------------------------- Claude API


def run_anthropic(spec, prompt: str, web: bool) -> str:
    """One Messages API call, streamed, with the server-side web search tool when web is set.
    A paused turn (the search loop hit its limit) is resumed; a refusal is an error, so the
    router moves the task to another model."""
    import anthropic

    client = anthropic.Anthropic(api_key=api_key(spec.api_key_env, spec.key), timeout=TIMEOUT)
    messages: list[dict] = [{"role": "user", "content": prompt}]
    request: dict = {"model": spec.model, "max_tokens": spec.max_tokens or MAX_TOKENS}
    if web:
        tool = spec.web_tool or "web_search_20260209"
        request["tools"] = [{"type": tool, "name": "web_search", "max_uses": WEB_SEARCHES}]
    if spec.effort:
        request["output_config"] = {"effort": spec.effort}
    used = {"input_tokens": 0, "output_tokens": 0, "searches": 0}
    try:
        for _ in range(MAX_CONTINUATIONS):
            with client.messages.stream(messages=messages, **request) as stream:
                message = stream.get_final_message()
            usage = getattr(message, "usage", None)
            used["input_tokens"] += getattr(usage, "input_tokens", 0) or 0
            used["output_tokens"] += getattr(usage, "output_tokens", 0) or 0
            tools = getattr(usage, "server_tool_use", None)
            used["searches"] += getattr(tools, "web_search_requests", 0) or 0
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
        if "credit balance" in e.message.lower():  # out of prepaid credit: a limit, not a bug
            raise LimitError(
                f"the Claude API account is out of credit: {e.message[:200]}"
            ) from None
        raise LLMError(f"{spec.model} failed (HTTP {e.status_code}): {e.message[:300]}") from None
    except anthropic.APIConnectionError as e:
        raise LLMError(f"couldn't reach the Claude API: {type(e).__name__}") from None
    if message.stop_reason == "refusal":
        details = message.stop_details
        category = getattr(details, "category", None) if details else None
        raise LLMError(f"{spec.model} declined the request ({category or 'no category'})")
    if message.stop_reason == "max_tokens":
        raise LLMError(f"{spec.model} ran out of output tokens")
    text = "".join(block.text for block in message.content if block.type == "text")
    if not text.strip():
        raise LLMError(f"{spec.model} returned nothing")
    return Reply.of(text, **used)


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
        detail = " ".join(str(detail).split())[:300]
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


def run_openai(spec, prompt: str, web: bool) -> str:
    """Chat completions on OpenAI or any host that speaks its API, with the backend's extra
    body (OpenRouter's provider settings). Web search only on a backend marked web, through
    OpenRouter's web plugin."""
    if web and not spec.web:
        raise LLMError(f"{spec.model} has no web search here")
    body: dict = {**spec.extra_body, "model": spec.model,
                  "messages": [{"role": "user", "content": prompt}]}  # fmt: skip
    if web:
        body["plugins"] = [{"id": "web"}]
    if spec.effort:
        body["reasoning_effort"] = spec.effort
    reply = _post(
        f"{spec.base_url.rstrip('/')}/chat/completions",
        body,
        {"Authorization": f"Bearer {api_key(spec.api_key_env, spec.key)}"},
        spec.label or spec.model,
    )
    try:
        choice = reply["choices"][0]
        text = choice["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        raise LLMError(f"{spec.model} sent a reply with no message") from None
    if choice.get("finish_reason") == "content_filter":
        raise LLMError(f"{spec.model} declined the request")
    if not text.strip():
        raise LLMError(f"{spec.model} returned nothing")
    usage = reply.get("usage") or {}
    return Reply.of(
        text,
        usage.get("prompt_tokens"),
        usage.get("completion_tokens"),
        1 if web else 0,
        usage.get("cost"),  # OpenRouter's billed USD, web searches included
    )


def run_gemini(spec, prompt: str, web: bool) -> str:
    """generateContent on the Gemini API, grounded in Google Search when web is set."""
    body: dict = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
    if web:
        body["tools"] = [{"google_search": {}}]
    if spec.effort:
        body["generationConfig"] = {"thinkingConfig": {"thinkingLevel": spec.effort}}
    model = urllib.parse.quote(spec.model, safe="")
    reply = _post(
        f"{GEMINI_URL}/models/{model}:generateContent",
        body,
        {"x-goog-api-key": api_key(spec.api_key_env, spec.key)},
        spec.label or spec.model,
    )
    if block := (reply.get("promptFeedback") or {}).get("blockReason"):
        raise LLMError(f"{spec.model} blocked the request ({block})")
    candidates = reply.get("candidates") or []
    if not candidates:
        raise LLMError(f"{spec.model} returned nothing")
    if candidates[0].get("finishReason") == "SAFETY":
        raise LLMError(f"{spec.model} declined the request (safety filters)")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    if not text.strip():
        raise LLMError(f"{spec.model} returned nothing")
    usage = reply.get("usageMetadata") or {}
    out = (usage.get("candidatesTokenCount") or 0) + (usage.get("thoughtsTokenCount") or 0)
    return Reply.of(text, usage.get("promptTokenCount"), out)


# ---------------------------------------------------------------- decision models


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
    if not isinstance(answers, dict):
        raise LLMError(f"{spec.label or spec.model} sent no answers")
    out = Answers(answers)
    out.input_tokens = int((reply.get("usage") or {}).get("input_tokens") or 0)
    return out


DECIDERS = {"decisions": run_decision}

ADAPTERS = {
    "cli": run_cli,
    "anthropic": run_anthropic,
    "openai": run_openai,
    "gemini": run_gemini,
}
