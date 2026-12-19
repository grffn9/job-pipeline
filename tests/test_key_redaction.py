"""No key or token reaches an error, so none reaches a page, the server's log or a ledger.

Providers do quote keys: Google names a suspended one in full. Every provider here is a small
server on this computer that repeats the key it was sent, and every key is made up.
"""

from __future__ import annotations

import http.server
import json
import logging
import sys
import threading
from types import SimpleNamespace

import pytest
from test_byo_ai_routing import (  # noqa: F401  (host_ai_env, provider and web are fixtures)
    KEY_A,
    A,
    ask,
    folder_of,
    host_ai_env,
    provider,
    web,
)

from job_pipeline import agent, ai_adapters, llm, model_backends, redact, router
from job_pipeline.llm import LLMError
from job_pipeline.router import BackendSpec, Router

KEY = "made-up-Key_0123456789abcdefghijklmnopqrstuv"
FRAGMENT = 8  # enough of a key to be worth hiding
KINDS = {400: LLMError, 401: LLMError, 402: ai_adapters.LimitError, 403: LLMError,
         429: ai_adapters.LimitError, 500: LLMError}  # fmt: skip


def suspended(key: str) -> str:
    return f"Permission denied: Consumer 'api_key:{key}' has been suspended."


def assert_no_key(text: str, key: str = KEY) -> None:
    for at in range(len(key) - FRAGMENT + 1):
        assert key[at : at + FRAGMENT] not in text, f"part of the key is in: {text}"


@pytest.fixture
def quoting(monkeypatch):
    """A provider that answers every call with `status` and an error quoting the key it got."""
    state = SimpleNamespace(status=403, before="", asked=0)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            state.asked += 1
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            key = self.headers.get("x-goog-api-key") or self.headers.get("x-api-key")
            key = key or (self.headers.get("Authorization") or "").removeprefix("Bearer ")
            error = {"type": "invalid_request_error", "message": state.before + suspended(key)}
            body = json.dumps({"type": "error", "error": error}).encode()
            self.send_response(state.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("x-should-retry", "false")
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setenv("ANTHROPIC_BASE_URL", state.url)  # where the Claude SDKs call
    monkeypatch.setattr(ai_adapters, "GEMINI_URL", state.url)
    yield state
    server.shutdown()
    server.server_close()


def spec_for(adapter: str, quoting, **kw) -> BackendSpec:
    base = {"id": "t", "adapter": adapter, "account": "acct", "label": "Test", "model": "m-1",
            "api_key_env": "T_KEY", "base_url": quoting.url, "key": KEY}  # fmt: skip
    return BackendSpec(**(base | kw))


def failed(run, *args) -> LLMError:
    with pytest.raises(LLMError) as raised:
        run(*args)
    return raised.value


# --- redact.keys ---


def test_a_key_is_found_as_it_is_in_a_url_and_in_json():
    key = 'abc+def/ghi="jkl"'
    text = f"{key} ?key=abc%2Bdef%2Fghi%3D%22jkl%22 {json.dumps({'key': key})} is not set"
    assert redact.keys(text, [f" {key}\n"]) == '[key] ?key=[key] {"key": "[key]"} is not set'
    assert redact.keys("sk-12345-more, sk-12345", ["sk-12345", "sk-12345-more"]) == "[key], [key]"


def test_every_variable_a_key_or_sign_in_is_kept_in_is_known():
    known = {*llm.API_KEY_VARS, *agent.SERVER_SIGN_INS, *agent.COPILOT_TOKENS}
    assert known == set(redact.KEY_VARS)
    assert redact.env_keys({"GEMINI_API_KEY": KEY, "PATH": "/bin"}) == [KEY]


def test_text_is_left_alone_without_a_key_or_with_a_local_servers_stand_in():
    text = "model not found, try `ollama pull`"
    assert redact.keys(text, ["", None, " ", "ollama", KEY]) == text


# --- calls job-pipeline makes to a provider itself ---


@pytest.mark.parametrize("status", KINDS)
@pytest.mark.parametrize("adapter", ["openai", "gemini", "anthropic"])
def test_a_direct_call_that_fails_never_names_the_key(quoting, adapter, status):
    quoting.status = status
    error = failed(getattr(ai_adapters, f"run_{adapter}"), spec_for(adapter, quoting), "p", False)
    assert quoting.asked == 1
    assert_no_key(str(error))
    if adapter == "anthropic" and status == 402:
        assert type(error) is LLMError
    else:
        assert type(error) is KINDS[status]
    if adapter != "anthropic" or status not in (401, 403, 429):  # those don't quote the reply
        assert suspended("[key]") in str(error)


@pytest.mark.parametrize("before", [200, 230, 250, 270, 290])
@pytest.mark.parametrize("adapter", ["openai", "gemini", "anthropic"])
def test_a_key_cut_off_by_a_messages_length_leaves_no_part(quoting, adapter, before):
    quoting.status, quoting.before = 400, "x" * before + " "
    run = getattr(ai_adapters, f"run_{adapter}")
    assert_no_key(str(failed(run, spec_for(adapter, quoting), "p", False)))


def test_an_out_of_credit_claude_account_never_names_the_key(quoting):
    quoting.status, quoting.before = 400, "Your credit balance is too low. "
    error = failed(ai_adapters.run_anthropic, spec_for("anthropic", quoting), "p", False)
    assert isinstance(error, ai_adapters.LimitError) and "out of credit" in str(error)
    assert_no_key(str(error))


def test_a_decision_model_that_fails_never_names_the_key(quoting):
    error = failed(ai_adapters.run_decision, spec_for("decisions", quoting), {}, {})
    assert suspended("[key]") in str(error)
    assert_no_key(str(error))


# --- calls through the Node bridge ---


@pytest.mark.parametrize("status", KINDS)
@pytest.mark.parametrize("before", [0, 250])
def test_the_bridges_web_searches_never_name_the_key(model_backends_on, quoting, status, before):
    quoting.status, quoting.before = status, "x" * before + " "
    for adapter in ("gemini", "anthropic"):
        run = getattr(ai_adapters, f"run_{adapter}")
        assert_no_key(str(failed(run, spec_for(adapter, quoting), "p", True)))


def test_a_call_through_model_backends_never_names_the_key(model_backends_on, quoting, tmp_path):
    quoting.status = 429
    ledger = tmp_path / "mb.db"
    token = ai_adapters.LEDGER_PATH.set(ledger)
    try:
        error = failed(ai_adapters.run_openai, spec_for("openai", quoting), "p", False)
    finally:
        ai_adapters.LEDGER_PATH.reset(token)
    assert isinstance(error, ai_adapters.LimitError) and "[key]" in str(error)
    assert_no_key(str(error))
    stored = b"".join(p.read_bytes() for p in tmp_path.glob("mb.db*")).decode("latin-1")
    assert "has been suspended" in stored
    assert_no_key(stored)


@pytest.mark.parametrize(
    "payload",
    [
        {"key": KEY},
        {"user": {"keys": {"T_KEY": KEY}}},
        {"user": {"copilotToken": KEY}},
        {"connections": {"backends": [{"id": "b", "apiKey": KEY}]}},
        {"connections": {"backends": [{"id": "b", "login": {"COPILOT_GITHUB_TOKEN": KEY}}]}},
        {"cliEnv": {"ANTHROPIC_AUTH_TOKEN": KEY}},
    ],
)
def test_the_bridges_errors_lose_every_key_the_request_carried(monkeypatch, payload):
    """Whatever the bridge or an older model-backends says, and whatever Node prints."""
    monkeypatch.setattr(model_backends.shutil, "which", lambda name: "node")
    monkeypatch.setattr(model_backends, "entry", lambda: "model-backends")
    replies = [
        SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
            {"ok": False, "kind": "auth", "error": suspended(KEY)})),
        SimpleNamespace(returncode=1, stderr="x" * 250 + " " + suspended(KEY), stdout=""),
    ]  # fmt: skip
    for reply in replies:
        monkeypatch.setattr(model_backends.subprocess, "run", lambda *a, r=reply, **kw: r)
        with pytest.raises(model_backends.ModelBackendsError) as raised:
            model_backends.call("run", **payload)
        assert_no_key(str(raised.value))


# --- CLIs and the packet agent, which run on a key or token in their environment ---


def test_a_cli_that_prints_its_token_fails_without_it(monkeypatch):
    backend = llm.Backend("claude", env={"ANTHROPIC_AUTH_TOKEN": KEY})
    monkeypatch.setattr(llm.Backend, "_cmd", lambda *a: ["claude"])
    for code, out, err, said in (
        (1, "", "x" * 470 + " " + KEY, "claude exited 1"),
        (1, "", f"Invalid API key {KEY}", "isn't signed in"),
        (1, f"refused {KEY}", "", r"refused \[key\]"),
    ):
        monkeypatch.setattr(llm.Backend, "_exec", lambda *a, r=(code, out, err): r)
        with pytest.raises(LLMError, match=said) as raised:
            backend.run("p")
        assert_no_key(str(raised.value))
    # A complaint it prints as its answer is quoted by the error that says it isn't JSON.
    monkeypatch.setattr(llm.Backend, "_exec", lambda *a: (0, f"API key {KEY} was refused", ""))
    assert backend.run("p") == "API key [key] was refused"


def test_the_agents_output_and_its_logs_lose_the_key(tmp_path):
    script = (
        "import os, sys; k = os.environ['ANTHROPIC_API_KEY']; "
        "print('key', k); print('Invalid API key', k, file=sys.stderr); sys.exit(1)"
    )
    env = agent.child_env() | {"ANTHROPIC_API_KEY": KEY}
    logs = tmp_path / "logs"
    done = agent.run_headless([sys.executable, "-c", script], "p", tmp_path, logs, 60, env)
    assert (done.returncode, done.out.strip()) == (1, "key [key]")
    assert done.err.strip() == "Invalid API key [key]"
    for log in logs.iterdir():
        assert_no_key(log.read_text(encoding="utf-8"))


# --- what the router keeps and shows ---


def test_the_router_stores_and_shows_a_limit_without_the_key(quoting, tmp_path):
    quoting.status = 429
    ledger = tmp_path / "ai-usage.jsonl"
    spec = spec_for("openai", quoting, skills={"classify": 9})

    def routed() -> Router:
        return Router({"classify": router.Task("classify")}, [spec],
                      adapters={"openai": ai_adapters.run_openai},
                      ledger=router.Ledger(ledger))  # fmt: skip

    assert_no_key(str(failed(lambda: routed().run("p", task="classify"))))
    assert "suspended" in ledger.read_text(encoding="utf-8")
    assert_no_key(ledger.read_text(encoding="utf-8"))

    # A pause an earlier version stored with the key in it.
    router.Ledger(ledger).pause("acct", 600, f"HTTP 429: {suspended(KEY)}")
    again = failed(lambda: routed().run("p", task="classify"))
    assert "paused until" in str(again) and "[key]" in str(again)
    assert_no_key(str(again))
    assert_no_key(json.dumps(routed().status()))


# --- the page and the log ---


def ask_for_a_prep_and_a_packet(site) -> str:
    """Both answers the page gets when the person's own AI fails."""
    job = site.jobs[A["email"]]
    told = []
    for path in ("/api/interviews/prep", "/api/review/generate"):
        status, _, body = ask(site, A, "POST", path, {"job_id": job})
        assert status >= 400, (path, body)
        assert "AI model" in body["error"], (path, body)  # it got as far as the provider
        told.append(json.dumps(body))
    return " ".join(told)


def test_no_key_reaches_the_page_or_the_log_on_a_direct_call(web, quoting, monkeypatch, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(model_backends, "available", lambda: False)
    for status in sorted(KINDS, key=lambda s: s == 429):  # last: it pauses the account
        quoting.status = status
        assert_no_key(ask_for_a_prep_and_a_packet(web), KEY_A)
    assert quoting.asked
    assert caplog.text
    assert_no_key(caplog.text, KEY_A)
    for kept in folder_of(A).rglob("*"):
        if kept.is_file():
            assert KEY_A.encode() not in kept.read_bytes(), kept


def test_no_key_reaches_the_page_or_the_log_through_the_bridge(web, provider, caplog):  # noqa: F811
    """Even from a bridge that quotes it, as with a model-backends older than 0.9.1."""
    caplog.set_level(logging.DEBUG)
    for kind in ("auth", "rate_limit", "unavailable", "bad_request"):

        def refuse(kind=kind, **kw):
            raise model_backends.ModelBackendsError(kind, f"HTTP 403: {suspended(KEY_A)}")

        provider.bridge.handlers |= {"run": refuse, "web_run": refuse}
        told = ask_for_a_prep_and_a_packet(web)
        assert_no_key(told, KEY_A)
    assert caplog.text
    assert_no_key(caplog.text, KEY_A)
