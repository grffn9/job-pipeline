"""No key or token reaches an error, so none reaches a page, the server's log or a ledger.

Providers do quote keys: Google names a suspended one in full. Every provider here is a small
server on this computer that repeats the key it was sent, and every key is made up.
"""

from __future__ import annotations

import errno
import http.server
import io
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path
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

from job_pipeline import (
    accounts,
    agent,
    ai_adapters,
    ai_usage,
    cli,
    llm,
    model_backends,
    onboarding,
    redact,
    router,
    service_tokens,
)
from job_pipeline.company_book import CompanyBook
from job_pipeline.llm import LLMError
from job_pipeline.router import BackendSpec, Router

KEY = "made-up-Key_0123456789abcdefghijklmnopqrstuv"
# One with the shape of a Gemini key, which no variable or saved key holds: one since replaced.
OLD_KEY = "AIzaSy" + "Made0Up_Key-" * 2 + "xyz12"
PLAN_TOKEN = "sk-ant-oat01-" + "Made0Up_" * 10  # what Claude Code signs in to a plan with
# The random part of an OpenAI key: "OpenAI" in base64 between two halves, 20 characters each once
# and 58 or 74 since.
OPENAI_PART = "Made0UpKeys4Made0UpK" + "T3BlbkFJ" + "eys4Made0UpKeys4Made"
OPENAI_LONG = "Made0Up_Key-" * 6 + "T3BlbkFJ" + "Made0Up_Key-" * 6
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


def bare_env(**extra: str) -> dict[str, str]:
    """The least a fake CLI needs to start: it never gets this computer's own variables."""
    return {k: os.environ[k] for k in ("PATH", "SYSTEMROOT") if k in os.environ} | extra


def failed(run, *args) -> LLMError:
    with pytest.raises(LLMError) as raised:
        run(*args)
    return raised.value


# --- redact.keys ---


def test_a_key_is_found_as_it_is_in_a_url_and_in_json():
    key = 'abc+def/ghi="jkl"'
    text = f"{key} ?key=abc%2Bdef%2Fghi%3D%22jkl%22 {json.dumps({'key': key})} is not set"
    assert redact.keys(text, [f" {key}\n"]) == '[key] ?key=[key] {"key": "[key]"} is not set'
    short, long = "made-up-key-12345", "made-up-key-12345-more"
    assert redact.keys(f"{long}, {short}", [short, long]) == "[key], [key]"


def test_every_variable_a_key_or_sign_in_is_kept_in_is_known():
    known = {*llm.API_KEY_VARS, *agent.SERVER_SIGN_INS, *agent.COPILOT_TOKENS}
    assert known | set(service_tokens.APP_SECRET_VARS) == set(redact.KEY_VARS)
    secrets = {accounts.SECRET_VAR, "GITHUB_APP_CLIENT_SECRET", "SMTP_PASSWORD"}
    assert set(service_tokens.APP_SECRET_VARS) == secrets
    assert redact.env_keys({"GEMINI_API_KEY": KEY, "PATH": "/bin"}) == [KEY]


def test_text_is_left_alone_without_a_key_or_with_a_local_servers_stand_in():
    text = "model not found, try `ollama pull`; LM Studio (lm-studio): a degree is not-needed"
    stand_ins = ["", None, " ", "ollama", "lm-studio", "not-needed"]
    assert redact.keys(text, [*stand_ins, KEY]) == text


SHAPED = {
    "anthropic": "sk-ant-api03-Made0Up_Key-abcdefg",
    "openrouter": "sk-or-v1-" + "0a1b2c3d" * 8,
    "copilot": "github_pat_11MADEUP0_" + "aB3" * 15,
    "openai": "sk-proj-" + OPENAI_PART,
    "gemini": OLD_KEY,
    "deepseek": "sk-" + "0a1b2c3d4e5f6a7b" * 2,
    "groq": "gsk_" + "Made0UpKeys4" * 4 + "aB3c",
    "xai": "xai-" + "Made0UpKeys4" * 6 + "aB3c",
    "mistral": "Made0UpKeys4" * 2 + "aBcDeF12",  # built, so no scanner takes it for a real one
}


def test_a_key_is_known_by_its_shape_when_nobody_names_it():
    """Every kind of key an account can save, and what a sign-in makes instead of a key."""
    pasted = {p.id for p in accounts.PROVIDERS.values() if p.pasted}
    assert set(SHAPED) == pasted
    for provider_id, key in SHAPED.items():
        assert accounts.PROVIDERS[provider_id].pattern.fullmatch(key), provider_id
        assert len(key) >= redact.SHORTEST_KEY
    tokens = [
        PLAN_TOKEN,
        PLAN_TOKEN.replace("oat", "ort"),
        "ghu_" + "aB3" * 12,
        "ghr_" + "c4D" * 25,
        "gho_" + "aBc" * 12,  # about 1 in 600 has no digit in it
        "sk-" + "Made0UpKeys4" * 4,
        "sk-proj-" + "Made0Up_Key-" * 4 + "Made0UpKeys4Made0UpKeys4",
        "sk-svcacct-" + OPENAI_LONG,
        "sk-admin-" + "Made0Up_Key-" * 4 + "Made0UpKeys4Made0UpKeys4",
        "sk-None-" + OPENAI_PART,  # one of a person's own, not a project's
        "sk-None-" + OPENAI_LONG,
        "sk-my-service-" + OPENAI_PART,  # a service's, from when they were named after it
        "sk-a_service-2-" + OPENAI_LONG,
    ]
    before = ["key ", "'api_key:", "?k%3D", '["', "\\n", "\\t", "\\u000a", "\\x0a", "\\x1b[0m"]
    colours = ["\x1b[31m", "\x1b[1;31m", "\x1b[m", "\\u001b[31m"]
    for key in (*SHAPED.values(), *tokens):
        for start in (*before, *colours):
            assert redact.keys(f"{start}{key} off", ()) == f"{start}[key] off", (start, key)
        said = json.dumps({"error": f"Invalid token:\n{key}\nAsk for a new one"})
        assert redact.keys(said, ()) == said.replace(key, "[key]")


@pytest.mark.parametrize(
    "text",
    [
        "Led task-or-project-based-work-for-12-clients across the region",
        "https://jobs.example.com/sk-bratislava-software-engineer-2026",
        "https://jobs.example.com/sk/Senior-Software-Engineer-Platform-2026",
        "risk-Management-Framework-800-37-certification, desk-Based-Assessments-2024",
        "https://jobs.example.com/regina-sk-R2026-Data-Scientist-Canada",
        "https://jobs.example.com/job/sk-Bratislava-Senior-Data-Engineer-2026",
        "https://jobs.example.com/sk-or-cz-Remote-Data-Engineer-R2026",
        "https://jobs.example.com/sk-admin-assistant-Bratislava-Full-Time-R2026",
        "https://jobs.example.com/sk-proj-manager-construction-bratislava",
        "https://jobs.example.com/sk-proj-manager-telecommunications-R2026-104233",
        "https://jobs.example.com/sk-proj-lead-3fa85f64-5717-4562-b3fc-2c963f66afa6",
        "https://jobs.example.com/sk-svcacct-manager-telecommunications",
        "https://jobs.example.com/sk-or-telecommunications-engineer-bratislava",
        "https://jobs.example.com/ca-sk-or-internationalization-lead",
        "https://jobs.example.com/sk-admin-telecommunications-2026",
        "https://example.com/task-da39a3ee5e6b4b0d3255bfef95601890afd80709",
        "highs_and_lows_of_the_2025_market, roughs_",
        "https://jobs.example.com/xai-Senior-Engineer-R2026, gsk_ and xai- start keys",
        "build " + "3fa85f6457174562" * 2 + ", md5 " + "D41D8CD98F00B204" * 2,
        "https://jobs.example.com/job/Senior-Engineer_Abc" + "1234567890" * 2 + "123456789",
        "SoftwareEngineerMachineLearning2026 and requisitionNumberR2026123",
        "sk-ant-... is what a key starts with; AIza too",
    ],
)
def test_ordinary_text_that_looks_a_little_like_a_key_is_left_alone(text):
    assert redact.keys(text, ()) == text


@pytest.mark.parametrize(
    "start",
    ["sk-", "sk-or-", "sk-admin-", "-ghu_", "AIza", "sk-ant-", "gsk_", "xai-", "aB3"]
    + ["sk-proj-", "sk-svcacct-", "sk-proj-telecommunicat-", "sk-T3BlbkF", "T3BlbkFJ-"],
)
def test_text_made_to_look_like_the_start_of_many_keys_is_still_quick_to_clean(start):
    """An agent's log can hold anything, such as what a posting told it to print."""
    began = time.perf_counter()
    redact.keys(start * (90_000 // len(start)), ())
    assert time.perf_counter() - began < 5  # milliseconds; it was half a minute


def test_an_answer_keeps_the_words_a_local_servers_stand_in_key_uses(monkeypatch):
    """A server run on LM Studio or the like has a word for its key, which answers may use."""
    monkeypatch.setenv("OPENAI_API_KEY", "lm-studio")
    monkeypatch.setenv("GEMINI_API_KEY", "not-needed")
    answer = '{"titles": ["LM Studio support (lm-studio)"], "note": "A degree is not-needed"}'
    spec = BackendSpec(id="t", adapter="openai", account="a", label="T", model="m", key="lm-studio")
    assert ai_adapters._keyless(lambda spec: answer)(spec) == answer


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
    env = bare_env(ANTHROPIC_API_KEY=KEY)
    logs = tmp_path / "logs"
    done = agent.run_headless([sys.executable, "-c", script], "p", tmp_path, logs, 60, env)
    assert (done.returncode, done.out.strip()) == (1, "key [key]")
    assert done.err.strip() == "Invalid API key [key]"
    for log in logs.iterdir():
        assert_no_key(log.read_text(encoding="utf-8"))


def test_a_plans_sign_in_token_is_taken_out_though_no_variable_holds_it(tmp_path, monkeypatch):
    """Claude Code keeps a Pro or Max sign-in in its own folder, so only its shape is known."""
    script = f"import sys; print('token {PLAN_TOKEN} expired', file=sys.stderr); sys.exit(1)"
    logs = tmp_path / "logs"
    done = agent.run_headless(
        [sys.executable, "-c", script], "p", tmp_path, logs, 60, bare_env(CLAUDE_CONFIG_DIR="x")
    )
    assert done.err.strip() == "token [key] expired"
    assert_no_key((logs / "agent.err.log").read_text(encoding="utf-8"), PLAN_TOKEN)

    backend = llm.Backend("claude", env={})
    monkeypatch.setattr(llm.Backend, "_cmd", lambda *a: ["claude"])
    monkeypatch.setattr(llm.Backend, "_exec", lambda *a: (1, "", f"token {PLAN_TOKEN} expired"))
    with pytest.raises(LLMError, match=r"token \[key\] expired"):
        backend.run("p")


def interrupted_run(tmp_path, monkeypatch, before: str = "") -> list[str]:
    """What the logs hold after a run is interrupted once its agent has printed its key to both,
    to the first after the text before."""
    script = (
        f"import os, sys, time; k = os.environ['ANTHROPIC_API_KEY']; print({before!r} + 'key', k, "
        "flush=True); print('bad key', k, file=sys.stderr, flush=True); time.sleep(60)"
    )
    logs = tmp_path / "logs"
    said = [logs / "agent.out.log", logs / "agent.err.log"]

    def interrupted(proc, timeout, idle=None):
        while not all(KEY in log.read_text(encoding="utf-8") for log in said):
            assert proc.poll() is None
            time.sleep(0.02)
        raise KeyboardInterrupt

    monkeypatch.setattr(agent, "_wait", interrupted)
    with pytest.raises(KeyboardInterrupt):
        agent.run_headless(
            [sys.executable, "-c", script], "p", tmp_path, logs, 60, bare_env(ANTHROPIC_API_KEY=KEY)
        )
    return [log.read_text(encoding="utf-8").strip() for log in said]


def test_an_interrupted_run_leaves_no_key_in_its_logs(tmp_path, monkeypatch):
    """Ctrl+C, or the stop signal hangup_interrupts turns into one, after the agent printed it."""
    assert interrupted_run(tmp_path, monkeypatch) == ["key [key]", "bad key [key]"]


def test_an_interrupted_run_ends_without_reading_a_log_too_big_to_read(tmp_path, monkeypatch):
    """Whoever pressed Ctrl+C isn't kept waiting for one, and the other is still cleaned."""
    monkeypatch.setattr(redact, "BIGGEST_FILE", 1000)
    out, err = interrupted_run(tmp_path, monkeypatch, before="x" * 1000)
    assert out == "x" * 1000 + f"key {KEY}"
    assert err == "bad key [key]"


def killed_runs_logs(folder) -> list:
    """The logs of runs that were killed before they could clean up, in an account's folder."""
    logs = [
        folder / "applications" / "Acme" / ".work" / "resume" / "agent.err.log",
        folder / "applications" / "Acme" / ".work" / "agent.out.log",
        folder / "runs" / "2026-12-18" / "read-form-3-101500" / "agent_read" / "agent.err.log",
    ]
    for log in logs:
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(f"refused {KEY}, then {OLD_KEY}\n", encoding="utf-8")
    return logs


def test_the_logs_a_killed_run_left_are_cleaned(tmp_path):
    logs = killed_runs_logs(tmp_path)
    document = tmp_path / "applications" / "Acme" / "notes.md"
    document.write_text(f"my own note: {OLD_KEY}", encoding="utf-8")
    args = tmp_path / "applications", tmp_path / "runs", {"ANTHROPIC_API_KEY": KEY}
    agent.clean_logs(*args)
    assert {log.read_text(encoding="utf-8") for log in logs} == {"refused [key], then [key]\n"}
    assert OLD_KEY in document.read_text(encoding="utf-8")  # only logs are touched
    agent.clean_logs(tmp_path / "none", tmp_path / "none")  # an account with no packets yet


def test_cleaning_a_log_never_writes_through_a_link(tmp_path):
    """An agent could leave a link where its log was: what it names isn't ours to change."""
    secret = tmp_path / "outside.env"
    secret.write_text(f"ANTHROPIC_API_KEY={KEY}", encoding="utf-8")
    work = tmp_path / "applications" / "Acme" / ".work"
    work.mkdir(parents=True)
    try:
        (work / "agent.out.log").symlink_to(secret)
    except OSError:
        pytest.skip("symlinks can't be made here")
    agent.clean_logs(tmp_path / "applications", tmp_path / "runs", {"ANTHROPIC_API_KEY": KEY})
    assert redact.clean_file(work / "agent.out.log", [KEY]) is None
    assert secret.read_text(encoding="utf-8") == f"ANTHROPIC_API_KEY={KEY}"


def test_cleaning_never_follows_a_linked_folder(tmp_path, caplog):
    """A log's own folder can be the link, and then the log itself looks like an ordinary file."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "agent.out.log").write_text(KEY, encoding="utf-8")
    logs = killed_runs_logs(tmp_path)
    try:
        (logs[1].parent / "letter").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks can't be made here")
    agent.clean_logs(tmp_path / "applications", tmp_path / "runs", {"ANTHROPIC_API_KEY": KEY})
    assert (outside / "agent.out.log").read_text(encoding="utf-8") == KEY
    assert "[key]" in logs[0].read_text(encoding="utf-8")
    assert "didn't clean 1 file(s)" in caplog.text


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="links can't be refused here")
@pytest.mark.parametrize("when", ["read", "written"])
def test_a_log_swapped_for_a_link_as_it_is_opened_is_not_followed(tmp_path, monkeypatch, when):
    log, secret = tmp_path / "agent.out.log", tmp_path / "outside.env"
    for file in (log, secret):
        file.write_text(f"ANTHROPIC_API_KEY={KEY}, and more", encoding="utf-8")
    opened = os.open

    def swapped(path, flags, *args, **kw):
        if os.fspath(path) == str(log) and bool(flags & os.O_WRONLY) == (when == "written"):
            log.unlink()
            log.symlink_to(secret)
        return opened(path, flags, *args, **kw)

    monkeypatch.setattr(redact.os, "open", swapped)
    if when == "read":  # or what it holds would be taken for what the agent said
        with pytest.raises(OSError):
            redact.clean_file(log, [KEY])
    else:
        assert redact.clean_file(log, [KEY]) == "ANTHROPIC_API_KEY=[key], and more"
    assert log.is_symlink()
    assert secret.read_text(encoding="utf-8") == f"ANTHROPIC_API_KEY={KEY}, and more"


def start_clean_up(tmp_path) -> None:
    """What `job-pipeline ui` does before its page is up, with its folders in tmp_path."""
    cli._clean_saved(tmp_path / "profiles", tmp_path / "server-runs" / "ai-usage.jsonl")


def in_time(run, seconds: float = 20.0):
    """What run returns, failing instead of waiting for good when it never does."""
    done = []
    thread = threading.Thread(target=lambda: done.append(run()), daemon=True)
    thread.start()
    thread.join(seconds)
    assert done, "still waiting, or it raised"
    return done[0]


needs_pipes = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes here")


@needs_pipes
def test_a_pipe_where_a_log_should_be_never_holds_the_server_up(tmp_path, caplog):
    """Opening one waits for good for something to write to it, with the only slot held or
    before the page is up. The logs beside it are still cleaned."""
    account = tmp_path / "profiles" / "someone"
    logs = killed_runs_logs(account)
    os.mkfifo(account / "applications" / "Acme" / ".work" / "agent.z.log")
    (account / "applications" / "Acme" / ".work" / "agent.folder.log").mkdir()
    os.mkfifo(account / "runs" / "2026-12-18" / "read-form-3-101500" / "agent_read" / "agent.a.log")
    in_time(lambda: agent.clean_logs(account / "applications", account / "runs"))
    in_time(lambda: start_clean_up(tmp_path))
    for log in logs:
        assert_no_key(log.read_text(encoding="utf-8"), OLD_KEY)
    assert "didn't clean 2 file(s)" in caplog.text


@needs_pipes
def test_a_log_swapped_for_a_pipe_as_it_is_opened_is_left_alone(tmp_path, monkeypatch):
    log = tmp_path / "agent.out.log"
    log.write_text(KEY, encoding="utf-8")
    opened = os.open

    def swapped(path, *args, **kw):
        if os.fspath(path) == str(log):
            log.unlink()
            os.mkfifo(log)
        return opened(path, *args, **kw)

    monkeypatch.setattr(redact.os, "open", swapped)
    assert in_time(lambda: [redact.clean_file(log, [KEY])]) == [None]


@needs_pipes
def test_an_agent_that_swaps_its_own_log_for_a_pipe_still_ends_its_run(tmp_path):
    logs = tmp_path / "logs"
    script = "import os, sys; os.unlink(sys.argv[1]); os.mkfifo(sys.argv[1])"
    argv = [sys.executable, "-c", script, str(logs / "agent.out.log")]
    done = in_time(lambda: agent.run_headless(argv, "p", tmp_path, logs, 60, bare_env()))
    assert (done.returncode, done.out) == (0, "")


def test_a_log_too_big_to_read_is_skipped(tmp_path, monkeypatch, caplog):
    """A file can say it holds a terabyte and take no room at all."""
    monkeypatch.setattr(redact, "BIGGEST_FILE", 1000)
    logs = killed_runs_logs(tmp_path)
    big, most = logs[0].with_name("agent.big.log"), logs[0].with_name("agent.most.log")
    big.write_text(OLD_KEY.ljust(1001), encoding="utf-8")
    most.write_text(OLD_KEY.ljust(1000), encoding="utf-8")
    agent.clean_logs(tmp_path / "applications", tmp_path / "runs")
    for log in (*logs, most):
        assert_no_key(log.read_text(encoding="utf-8"), OLD_KEY)
    assert big.read_text(encoding="utf-8") == OLD_KEY.ljust(1001)
    assert "didn't clean 1 file(s)" in caplog.text


def test_nothing_one_log_does_keeps_the_others_from_being_cleaned(tmp_path, monkeypatch, caplog):
    """Not every failure is an OSError: one within the size limit can still be too much."""
    logs = killed_runs_logs(tmp_path)
    logs[0].write_text("too much", encoding="utf-8")
    cleaned = redact.keys

    def keys(text, secrets):
        if text == "too much":
            raise MemoryError
        return cleaned(text, secrets)

    monkeypatch.setattr(redact, "keys", keys)
    agent.clean_logs(tmp_path / "applications", tmp_path / "runs")
    for log in logs[1:]:
        assert "[key]" in log.read_text(encoding="utf-8")
    assert "didn't clean 1 file(s)" in caplog.text


def test_a_log_that_can_be_read_but_not_written_is_counted(tmp_path, caplog):
    logs = killed_runs_logs(tmp_path)
    logs[0].chmod(0o444)
    if os.access(logs[0], os.W_OK):
        pytest.skip("this user may write to any file")
    try:
        agent.clean_logs(tmp_path / "applications", tmp_path / "runs")
    finally:
        logs[0].chmod(0o644)  # or Windows can't remove it
    assert OLD_KEY in logs[0].read_text(encoding="utf-8")
    assert "[key]" in logs[1].read_text(encoding="utf-8")
    assert "didn't clean 1 file(s)" in caplog.text


def test_cleaning_stops_when_it_has_taken_long_enough(tmp_path, monkeypatch, caplog):
    """However many files an agent leaves, each within the size that is read."""
    killed_runs_logs(tmp_path)
    monkeypatch.setattr(redact, "CLEAN_SECONDS", -1)
    monkeypatch.setattr(redact, "_open_plain", lambda *a: pytest.fail("out of time"))
    agent.clean_logs(tmp_path / "applications", tmp_path / "runs")
    assert caplog.text.count("stopped cleaning") == 2


@pytest.mark.parametrize("each", [5, 1])  # out of time in the run records, or in the logs
def test_the_start_waits_for_one_clean_up_however_many_accounts_have_big_files(
    tmp_path, monkeypatch, caplog, each
):
    """Each account and kind of file once had its own 10 seconds, which added up to minutes."""
    accounts_ = [tmp_path / "profiles" / name for name in "abcd"]
    surveys = [file for account in accounts_ for file in save_failures(OLD_KEY, account)]
    records = [file for account in accounts_ for file in run_records(account)]
    for account in accounts_:
        log = killed_runs_logs(account)[0]
    log.with_name("agent.more.log").write_text(OLD_KEY, encoding="utf-8")
    now, opened = [0.0], redact._open_plain

    def slow(path, flags):
        now[0] += each if flags == os.O_RDONLY else 0
        return opened(path, flags)

    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(redact, "_open_plain", slow)
    monkeypatch.setattr(redact, "time", clock)
    monkeypatch.setattr(cli, "time", clock, raising=False)
    start_clean_up(tmp_path)
    assert 30 < now[0] <= 30 + each  # the file it was reading when the time ran out, and no more
    assert caplog.text.count("stopped cleaning") == 2  # in that folder, and what comes after it
    for file in surveys:  # the pages and the export show these, so no account's logs go first
        assert_no_key(file.read_text(encoding="utf-8"), OLD_KEY)
    assert "[key]" in records[0].read_text(encoding="utf-8")


def test_cleaning_a_file_changes_nothing_else_in_it(tmp_path):
    log = tmp_path / "agent.out.log"
    log.write_bytes(f"caf\u00e9\r\nkey {KEY}\r\n\nend".encode())
    assert redact.clean_file(log, [KEY]) == "caf\u00e9\nkey [key]\n\nend"
    assert log.read_bytes() == "caf\u00e9\r\nkey [key]\r\n\nend".encode()


def test_a_full_disk_never_costs_a_file_what_it_holds(tmp_path, monkeypatch, caplog):
    """A run's record cut short, or emptied, would be worse than a key left in it."""
    account = tmp_path / "profiles" / "someone"
    files = [*run_records(account), *killed_runs_logs(account)]
    before = {file: file.read_bytes() for file in files}

    class Full(io.BufferedWriter):
        def write(self, data):
            raise OSError(errno.ENOSPC, "No space left on device")

    opened = os.fdopen
    monkeypatch.setattr(
        redact.os,
        "fdopen",
        lambda fd, mode: Full(io.FileIO(fd, mode)) if "w" in mode else opened(fd, mode),
    )
    start_clean_up(tmp_path)
    assert {file: file.read_bytes() for file in files} == before
    assert {p for p in account.rglob("*") if p.is_file()} == set(files)  # no half-made ones
    counts = re.findall(r"didn't clean (\d+) file", caplog.text)
    assert sum(map(int, counts)) == len(files)


def test_a_run_record_is_replaced_whole_with_the_same_permissions(tmp_path):
    """By a new file: whoever has the old one open still reads all of it."""
    records = run_records(tmp_path / "profiles" / "someone")
    modes = {}
    for record, mode in zip(records, (0o640, 0o600, 0o644, 0o664, 0o640), strict=True):
        record.chmod(mode)
        modes[record] = record.stat().st_mode  # Windows keeps only whether it can be written
    inodes = {record: record.stat().st_ino for record in records}
    start_clean_up(tmp_path)
    assert {record: record.stat().st_mode for record in records} == modes
    for record in records:
        assert "[key]" in record.read_text(encoding="utf-8")
        assert record.stat().st_ino != inodes[record]


def test_what_a_run_still_going_adds_to_a_record_is_kept(tmp_path, monkeypatch, caplog):
    """A build outlives the server that started it, and may write as the next one starts."""
    ledger = tmp_path / "server-runs" / "ai-usage.jsonl"
    ai_usage.Ledger(ledger).pause("acct", 600, suspended(OLD_KEY))
    cleaned = redact.keys

    def keys(text, secrets):
        ai_usage.Ledger(ledger).spend("acct", "b", 0.25)
        return cleaned(text, secrets)

    monkeypatch.setattr(redact, "keys", keys)
    start_clean_up(tmp_path)
    assert ai_usage.Ledger(ledger).spent("acct", 600) == 0.25
    assert "didn't clean 1 file(s)" in caplog.text
    monkeypatch.setattr(redact, "keys", cleaned)  # the run has ended by the next start
    start_clean_up(tmp_path)
    assert ai_usage.Ledger(ledger).spent("acct", 600) == 0.25
    assert ai_usage.Ledger(ledger).paused("acct")["reason"] == suspended("[key]")


def test_no_program_it_starts_gets_the_apps_own_secrets(monkeypatch):
    """The secret opens every account's saved keys, so neither a CLI nor the bridge, whose CLIs
    inherit its environment, may have it."""
    own = dict.fromkeys(service_tokens.APP_SECRET_VARS, KEY)
    assert llm.cli_env(environ=own | {"PATH": "/bin"}) == {"PATH": "/bin"}
    seen = {}

    def run(argv, env, **kw):
        seen.update(env)
        said = {"ok": False, "kind": "auth", "error": suspended(KEY)}
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(said))

    monkeypatch.setattr(model_backends.shutil, "which", lambda name: "node")
    monkeypatch.setattr(model_backends, "entry", lambda: "model-backends")
    monkeypatch.setattr(model_backends.subprocess, "run", run)
    with pytest.raises(model_backends.ModelBackendsError) as raised:
        model_backends.call("run", env=own | {"PATH": "/bin"})
    assert set(seen) == {"PATH", model_backends.ENTRY_VAR}
    assert_no_key(str(raised.value))  # and it is still taken out, should one be quoted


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


# --- failures an earlier version saved with the key in them ---


LISTED = "Fidelity"  # a company on the list test_onboarding's answers give, so its row is shown


def save_failures(key: str, folder=None) -> list:
    """A company pull and a commute draft that failed, saved whole; the files they are in."""
    store = onboarding.Onboarding((folder or folder_of(A)) / "onboarding")
    book = CompanyBook(store.folder, survey=store)
    failure = {"state": "failed", "jobs": None, "source": None, "message": suspended(key)}
    book.save_notes(LISTED, "Ask about the team")
    book.record_scan(LISTED, failure)  # last: the next write would clean it
    store.save_commute("Worcester, MA", error=suspended(key))
    files = [book.path, store.path]
    for file in files:
        assert key in file.read_text(encoding="utf-8")
    return files


def run_records(folder) -> list:
    """What the runs of a version that kept errors whole left in an account's runs folder: the
    pause in its AI ledger, two runs' output, one's progress and the other's summary."""
    day = folder / "runs" / "2026-12-01" / "ui"
    status = {"jobs": [{"id": 3, "state": "failed", "message": f"Invalid key:\n{OLD_KEY}"}]}
    records = {
        folder / "runs" / "ai-usage.jsonl": json.dumps({"reason": suspended(OLD_KEY)}) + "\n",
        day / "101500-run1.log": f"error: {suspended(OLD_KEY)}\n",
        day / "101500-run1" / "status.json": json.dumps(status),
        day / "101600-scan.log": f"failed: {OLD_KEY}\n",
        day / "101600-scan.summary.json": json.dumps({"companies": [{"message": OLD_KEY}]}),
    }
    for path, text in records.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
    return list(records)


@pytest.fixture
def saved_before(host_ai_env):  # noqa: F811
    """Failures, ledgers and logs from before the server starts: A's, and the server's ledger."""
    files = save_failures(OLD_KEY)
    logs = [*killed_runs_logs(folder_of(A)), *run_records(folder_of(A)), cli._ai_ledger()]
    ai_usage.Ledger(logs[-1]).pause("acct", 600, suspended(OLD_KEY))
    return SimpleNamespace(files=files, logs=logs)


def assert_shown_without(site, key: str) -> None:
    """The Companies and Setup pages each show their failure, with [key] in place of the key."""
    for path in ("/api/companies", "/api/onboarding"):
        status, _, body = ask(site, A, "GET", path)
        assert status == 200, (path, body)
        told = json.dumps(body)
        assert suspended("[key]") in told, path
        assert_no_key(told, key)


def test_the_server_cleans_saved_failures_and_logs_when_it_starts(saved_before, web):  # noqa: F811
    for file in (*saved_before.files, *saved_before.logs):
        text = file.read_text(encoding="utf-8")
        assert "[key]" in text, file
        assert_no_key(text, OLD_KEY)
    kept = CompanyBook(saved_before.files[0].parent).entry(LISTED)
    assert kept["notes"] == "Ask about the team"
    assert kept["scan"]["state"] == "failed" and kept["scan"]["message"] == suspended("[key]")
    assert_shown_without(web, OLD_KEY)


@pytest.mark.parametrize("key", [OLD_KEY, KEY])
def test_a_saved_failure_is_shown_without_the_key(web, monkeypatch, key):  # noqa: F811
    """One of any shape while the server holds it, and one of a known shape after that."""
    if key == KEY:
        monkeypatch.setenv("GEMINI_API_KEY", KEY)
    save_failures(key)
    assert_shown_without(web, key)


def test_files_with_no_key_in_them_are_not_written_again(tmp_path):
    folder = tmp_path / "profiles" / "someone"
    store = onboarding.Onboarding(folder / "onboarding")
    store.save_commute("Worcester, MA", error="the AI gave no tiers")
    book = CompanyBook(store.folder, survey=store)
    book.record_scan("Acme", {"state": "failed", "message": "HTTP 500: try again"})
    ai_usage.Ledger(folder / "runs" / "ai-usage.jsonl").pause("acct", 600, "HTTP 429: wait")
    files = [p for p in folder.rglob("*") if p.is_file() and p.suffix != ".lock"]
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in files}
    start_clean_up(tmp_path)
    assert {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in files} == before
    assert len(files) == 3
    start_clean_up(tmp_path / "none")


def test_an_unreadable_file_does_not_stop_the_others_being_cleaned(tmp_path, caplog):
    folder = tmp_path / "profiles" / "someone"
    logs = killed_runs_logs(folder)
    (folder / "onboarding").mkdir()
    (folder / "onboarding" / "answers.json").write_text("{not json", encoding="utf-8")
    (folder / "onboarding" / "companies.json").write_text("[]", encoding="utf-8")
    start_clean_up(tmp_path)
    for log in logs:
        assert_no_key(log.read_text(encoding="utf-8"), OLD_KEY)
    assert caplog.text.count("couldn't clean someone") == 2


@pytest.mark.parametrize("name", ["companies.json", "answers.json"])
@pytest.mark.parametrize(
    "what", [pytest.param("a pipe", marks=needs_pipes), "a link", "a folder", "too big"]
)
def test_a_survey_file_that_is_no_ordinary_file_never_holds_the_server_up(
    tmp_path, monkeypatch, caplog, name, what
):
    """An agent with no sandbox could reach it, and reading a pipe waits for good, with the page
    not up yet. The account's other files and the other accounts are still cleaned."""
    files = [f for a in "ab" for f in save_failures(OLD_KEY, tmp_path / "profiles" / a)]
    [bad] = [f for f in files[:2] if f.name == name]
    files.remove(bad)
    aside = tmp_path / "aside.json"
    if what == "too big":
        monkeypatch.setattr(redact, "BIGGEST_FILE", 100_000)
        bad.write_text(bad.read_text(encoding="utf-8").ljust(100_001), encoding="utf-8")
    else:
        bad.replace(aside)
    if what == "a pipe":
        os.mkfifo(bad)
    elif what == "a folder":
        bad.mkdir()
    elif what == "a link":
        try:
            bad.symlink_to(aside)
        except OSError:
            pytest.skip("symlinks can't be made here")
    in_time(lambda: [start_clean_up(tmp_path)])
    for file in files:
        assert_no_key(file.read_text(encoding="utf-8"), OLD_KEY)
    assert caplog.text.count("couldn't clean a: OnboardingError") == 1
    if what in ("a link", "too big"):  # left as it was
        assert OLD_KEY in bad.read_text(encoding="utf-8")
        assert bad.is_symlink() == (what == "a link")


def test_a_ledger_that_is_no_file_never_stops_the_server(tmp_path):
    """JOB_PIPELINE_AI_LEDGER can name anything, such as the whole disk."""
    files = save_failures(OLD_KEY, tmp_path / "profiles" / "a")
    for ledger in (Path(tmp_path.anchor), tmp_path, tmp_path / "none" / "ai-usage.jsonl"):
        cli._clean_saved(tmp_path / "profiles", ledger)
    for file in files:
        assert_no_key(file.read_text(encoding="utf-8"), OLD_KEY)


def deep(levels: int = 200_000) -> str:
    return "[" * levels + "]" * levels


@pytest.mark.parametrize("damage", ["half an emoji", "deep"])
def test_one_accounts_damaged_files_never_stop_the_server_or_the_other_accounts(
    tmp_path, caplog, damage
):
    """Neither is an OSError: text that can't be written, and JSON nested too deep to read."""
    for name in ("a", "b"):
        store = onboarding.Onboarding(tmp_path / "profiles" / name / "onboarding")
        book = CompanyBook(store.folder, survey=store)
        book.save_notes(LISTED, "notes here")
        book.record_scan(LISTED, {"state": "failed", "message": suspended(OLD_KEY)})
        logs = killed_runs_logs(tmp_path / "profiles" / name)
    damaged, other = (tmp_path / "profiles" / n / "onboarding" / "companies.json" for n in "ab")
    text = damaged.read_text(encoding="utf-8")
    notes = {"half an emoji": '"\\ud83d"', "deep": deep()}[damage]
    damaged.write_text(text.replace('"notes here"', notes), encoding="utf-8")
    start_clean_up(tmp_path)
    assert_no_key(other.read_text(encoding="utf-8"), OLD_KEY)
    for log in (*logs, *(tmp_path / "profiles" / "a").glob("applications/*/.work/*.log")):
        assert_no_key(log.read_text(encoding="utf-8"), OLD_KEY)
    error = {"half an emoji": "UnicodeEncodeError", "deep": "RecursionError"}[damage]
    assert f"couldn't clean a: {error}" in caplog.text
    assert_no_key(caplog.text, OLD_KEY)


def test_what_an_earlier_version_kept_of_a_failed_run_is_cleaned(tmp_path):
    """Its output, its progress, a scan's summary and the AI's pause held the error whole."""
    folder = tmp_path / "profiles" / "someone"
    held = {path: path.read_bytes() for path in run_records(folder)}
    start_clean_up(tmp_path)
    for path, data in held.items():
        assert OLD_KEY.encode() in data
        assert path.read_bytes() == data.replace(OLD_KEY.encode(), b"[key]"), path
    assert {p for p in folder.rglob("*") if p.is_file()} == set(held)


@pytest.mark.parametrize("name", ["ai-usage.jsonl", "usage [1].jsonl"])
def test_the_servers_own_ledger_is_cleaned_wherever_it_is(tmp_path, name):
    """A pause an earlier version stored there with the provider's words whole."""
    path = tmp_path / "elsewhere" / name
    ledger = ai_usage.Ledger(path)
    ledger.spend("acct", "b", 0.5)
    ledger.pause("acct", 600, f"HTTP 429: {suspended(OLD_KEY)}")
    beside = path.with_name("usage 1.jsonl")
    beside.write_text(OLD_KEY, encoding="utf-8")
    cli._clean_saved(tmp_path / "profiles", path)
    assert_no_key(path.read_text(encoding="utf-8"), OLD_KEY)
    assert ai_usage.Ledger(path).paused("acct")["reason"] == f"HTTP 429: {suspended('[key]')}"
    assert ai_usage.Ledger(path).spent("acct", 600) == 0.5
    assert beside.read_text(encoding="utf-8") == OLD_KEY  # nothing else in the folder is read


def test_a_killed_builds_logs_are_cleaned_as_soon_as_it_ends(web, monkeypatch):  # noqa: F811
    """The build's own process is gone, so the server that started it cleans up after it."""
    logs = []

    def killed(args, log, cwd=None, environ=None):
        logs.extend(killed_runs_logs(folder_of(A)))
        return -9

    monkeypatch.setattr(cli.ui, "launch", killed)
    runs = web.app.workspace_for(A).runs
    runs.submit([web.jobs[A["email"]]], ["apply", str(web.jobs[A["email"]])])
    deadline = time.monotonic() + 10
    while runs.snapshot()[-1]["state"] in ("queued", "running"):
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert logs
    for log in logs:
        assert_no_key(log.read_text(encoding="utf-8"), OLD_KEY)
