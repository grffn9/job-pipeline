"""A person's AI from their profile in the portal (central_ai), asked of a fake ai-profiles
server on this computer: no test reaches a real one, or a real provider."""

import contextlib
import json
import logging
import os
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from test_ui import FakeAccess, FakeServer, call, insert, set_up_profile

from job_pipeline import (
    accounts,
    agent,
    ai_adapters,
    central_ai,
    cli,
    llm,
    model_backends,
    pages,
    redact,
    router,
    ui,
)
from job_pipeline.claude_login import ClaudeLogin

REAL_SERVE = ui.serve
TOKEN = "made-up-profile-token"
EMAIL = "ada@example.com"
SECRET = "u0ROuRSRJKBDyfD0kfXzb6k3yVxkFyTA3B8D7RKyQ4M="  # a Fernet key, made for these tests
OWN_ANTHROPIC = "sk-ant-api03-" + "o" * 40  # saved in this app, not in the profile
OWN_GEMINI = "AIza" + "o" * 40
PROFILE_ANTHROPIC = "sk-ant-api03-" + "p" * 40
PROFILE_OPENAI = "sk-proj-" + "p" * 40
PROFILE_COPILOT = "github_pat_" + "p" * 40


def connection(provider, env, key):
    return {"provider": provider, "env": env, "key": key}


ANTHROPIC = connection("anthropic", "ANTHROPIC_API_KEY", PROFILE_ANTHROPIC)
OPENAI = connection("openai", "OPENAI_API_KEY", PROFILE_OPENAI)
COPILOT = connection("copilot", "COPILOT_GITHUB_TOKEN", PROFILE_COPILOT)
OPENROUTER = connection("openrouter", "OPENROUTER_API_KEY", "sk-or-v1-" + "a" * 64)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def service():
    """A fake ai-profiles server: answer(...) sets its reply, asked is every request it got."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            server.asked.append((self.path, self.headers, body))
            self.send_response(server.status)
            for name, value in server.headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(server.reply)))
            self.end_headers()
            self.wfile.write(server.reply)

        do_GET = do_POST  # where a followed redirect would arrive

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    server.asked = []

    def answer(*connections, preferred=None, status=200, raw=None, headers=None):
        reply = {"version": 1, "connections": list(connections), "preferred": preferred}
        server.reply = json.dumps(reply).encode() if raw is None else raw
        server.status, server.headers = status, headers or {}

    server.answer = answer
    answer()
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def profiles(service, clock):
    return central_ai.Profiles(service.url, TOKEN, clock=clock)


# --- asking ai-profiles ---


def test_profiles_are_on_only_with_both_the_address_and_the_token():
    url, token = {"AI_PROFILE_URL": "http://ai-profiles:8091"}, {"AI_PROFILE_TOKEN": TOKEN}
    assert central_ai.profiles({}) is None
    assert central_ai.profiles(url) is None and central_ai.profiles(token) is None
    assert central_ai.profiles(url | {"AI_PROFILE_TOKEN": " "}) is None
    assert central_ai.profiles(url | token) is not None


@pytest.mark.parametrize(
    "page, shown",
    [
        ("https://portal.example/profile", "https://portal.example/profile"),
        (None, ""),
        ("javascript:alert(1)", ""),
        ("portal.example", ""),
    ],
)
def test_the_profile_page_is_an_optional_web_address(page, shown):
    env = {"AI_PROFILE_URL": "http://ai-profiles:8091", "AI_PROFILE_TOKEN": TOKEN}
    assert central_ai.profiles(env | ({"AI_PROFILE_PAGE": page} if page else {})).page == shown


def test_a_persons_profile_is_asked_for_by_email_in_the_body(service, profiles):
    service.answer(OPENAI, ANTHROPIC, preferred="openai")
    found = profiles.of(EMAIL)
    assert found.keys == {"anthropic": PROFILE_ANTHROPIC, "openai": PROFILE_OPENAI}
    assert found.preferred == "openai"
    ((path, headers, body),) = service.asked
    assert path == "/v1/ai" and json.loads(body) == {"email": EMAIL}
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert headers["Content-Type"] == "application/json"
    assert PROFILE_OPENAI not in repr(found)


def test_unknown_providers_and_malformed_entries_are_left_out(service, profiles):
    service.answer(
        "nonsense",
        {"provider": ["openai"]},
        connection("grok", "GROK_API_KEY", "xai-" + "p" * 40),
        connection("claude", "", "anything"),
        connection("gemini", "PATH", "AIza" + "p" * 40),
        connection("openrouter", "OPENROUTER_API_KEY", "not one of its keys"),
        connection("openai", "OPENAI_API_KEY", None),
        ANTHROPIC,
        preferred=["anthropic"],
    )
    assert profiles.of(EMAIL) == central_ai.Profile({"anthropic": PROFILE_ANTHROPIC}, None)


def test_a_preferred_provider_that_isnt_connected_is_ignored(service, profiles):
    service.answer(ANTHROPIC, preferred="openai")
    assert profiles.of(EMAIL).preferred is None


def test_a_profile_is_remembered_for_a_minute_per_person(service, profiles, clock):
    service.answer(ANTHROPIC)
    profiles.of(EMAIL)
    service.answer()
    clock.now += 59
    assert profiles.of(EMAIL).keys and len(service.asked) == 1
    assert not profiles.of("bob@example.com").keys
    clock.now += 1
    assert not profiles.of(EMAIL).keys  # disconnected in the portal since


OUTAGES = [
    {"status": 503},
    {"status": 401},
    {"status": 403},
    {"status": 204, "raw": b""},
    {"raw": b"not json"},
    {"raw": b"[]"},
    {"raw": b'{"version": 1}'},
    {"raw": b"[" * 60_000},  # nested too deep to read
]


@pytest.mark.parametrize("outage", OUTAGES)
def test_an_answer_that_isnt_a_profile_is_an_outage_not_an_empty_one(service, profiles, outage):
    service.answer(**outage)
    with pytest.raises(central_ai.ProfileUnreachable, match="can't be reached"):
        profiles.of(EMAIL)


def test_a_redirect_is_an_outage_and_is_never_followed(service, profiles):
    service.answer(status=302, headers={"Location": f"{service.url}/elsewhere"})
    with pytest.raises(central_ai.ProfileUnreachable):
        profiles.of(EMAIL)
    assert [path for path, _, _ in service.asked] == ["/v1/ai"]


def test_an_outage_uses_a_copy_at_most_ten_minutes_old(service, profiles, clock):
    service.answer(ANTHROPIC)
    profiles.of(EMAIL)
    service.answer(status=503)
    clock.now += 600
    assert profiles.of(EMAIL).keys == {"anthropic": PROFILE_ANTHROPIC}
    clock.now += 1
    with pytest.raises(central_ai.ProfileUnreachable):
        profiles.of(EMAIL)


def test_after_a_failure_it_waits_before_asking_again(service, profiles, clock):
    # One page view asks several times, and each could take the whole timeout.
    service.answer(status=503)
    for _ in range(3):
        with pytest.raises(central_ai.ProfileUnreachable):
            profiles.of(EMAIL)
    assert len(service.asked) == 1
    service.answer(ANTHROPIC)
    clock.now += central_ai.RETRY
    assert profiles.of(EMAIL).keys


@pytest.mark.parametrize("token", [TOKEN, "broken\ntoken"])
def test_a_failure_logs_no_key_email_or_token(service, clock, caplog, token):
    profiles = central_ai.Profiles(service.url, token, clock=clock)
    service.answer(raw=json.dumps({"key": PROFILE_ANTHROPIC}).encode())
    with caplog.at_level(logging.DEBUG), pytest.raises(central_ai.ProfileUnreachable) as failed:
        profiles.of(EMAIL)
    said = caplog.text + str(failed.value)
    assert "AI profile" in caplog.text
    assert not any(s in said for s in (PROFILE_ANTHROPIC, EMAIL, TOKEN, "broken"))


def test_nothing_listening_is_an_outage(clock):
    profiles = central_ai.Profiles("http://127.0.0.1:9", TOKEN, timeout=1, clock=clock)
    with pytest.raises(central_ai.ProfileUnreachable):
        profiles.of(EMAIL)


def test_one_persons_requests_wait_for_the_answer_already_on_its_way(service, profiles):
    # On its own, a slow one that failed would throw away the copy a later one had just got.
    service.answer(ANTHROPIC)
    asked, reply, ask = [], threading.Event(), profiles._ask

    def slow(email):
        asked.append(email)
        assert reply.wait(10)
        return ask(email)

    profiles._ask = slow
    found = []
    waiting = [
        threading.Thread(target=lambda: found.append(profiles.of(EMAIL).keys)) for _ in range(3)
    ]
    for thread in waiting:
        thread.start()
    time.sleep(0.2)
    reply.set()
    for thread in waiting:
        thread.join(10)
    assert asked == [EMAIL] and found == [{"anthropic": PROFILE_ANTHROPIC}] * 3


def test_a_reply_that_trickles_in_is_given_up_on(clock):
    given_up = threading.Event()
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(10)

        def trickle():
            conn, _ = listener.accept()
            # The client may close the connection first: its abandoned request has a timeout too.
            with conn, contextlib.suppress(ConnectionError):
                conn.recv(9999)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\n")
                for _ in range(8):  # each well inside the limit, together far past it
                    if given_up.wait(0.3):
                        return
                    conn.sendall(b" ")

        server = threading.Thread(target=trickle, daemon=True)
        server.start()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        started = time.monotonic()
        try:
            with pytest.raises(central_ai.ProfileUnreachable):
                central_ai.Profiles(url, TOKEN, timeout=0.5, clock=clock).of(EMAIL)
            assert time.monotonic() - started < 1.5
        finally:
            given_up.set()
            server.join(15)
        assert not server.is_alive()


# --- an account whose AI is in its profile ---


@pytest.fixture
def ada(tmp_path, profiles):
    """Ada's credential, with nothing saved in this app."""
    return credential(tmp_path, profiles)


def credential(folder, profiles, secret=SECRET, email=EMAIL):
    env = {accounts.SECRET_VAR: secret} if secret else {}
    return central_ai.credential(folder, email, profiles, env)


def test_an_accounts_ai_can_be_its_profiles(service, ada):
    service.answer(ANTHROPIC, OPENAI, preferred="openai")
    assert ada.saved() and ada.providers() == ["anthropic", "openai"]
    assert ada.own_env() == {"ANTHROPIC_API_KEY": PROFILE_ANTHROPIC,
                             "OPENAI_API_KEY": PROFILE_OPENAI}  # fmt: skip
    assert ada.preferred_provider() == ada.active_provider() == "openai"
    assert ada.agent_provider() == "anthropic"
    env = ada.environ()
    assert env["OPENAI_API_KEY"] == PROFILE_OPENAI and env[llm.OWN_PROVIDER_VAR] == "openai"
    assert list(ada.path.parent.iterdir()) == []  # no key reaches the disk


@pytest.fixture
def saved_before(tmp_path, monkeypatch):
    """An Anthropic key, the choice to use it and a Claude plan, kept in Ada's folder from before
    her AI came from the portal. Returns the key file."""
    monkeypatch.setattr(accounts, "check_key", lambda *args, **kwargs: True)
    monkeypatch.setattr(ClaudeLogin, "connected", lambda self: True)
    here = accounts.credential(tmp_path, {accounts.SECRET_VAR: SECRET})
    here.save(OWN_ANTHROPIC)
    here.set_preferred("anthropic")
    assert here.providers() == ["claude", "anthropic"]
    return here.path


def test_ai_saved_in_this_app_before_is_kept_but_never_used(service, ada, saved_before):
    kept = saved_before.read_bytes()
    assert not ada.saved() and ada.providers() == [] and ada.logins() == {}
    ada._profiles._copies.clear()
    service.answer(OPENAI, ANTHROPIC, preferred="openai")
    assert ada.keys() == {"anthropic": PROFILE_ANTHROPIC, "openai": PROFILE_OPENAI}
    assert ada.preferred_provider() == "openai" and ada.agent_provider() == "anthropic"
    assert OWN_ANTHROPIC not in ada.environ().values()
    assert saved_before.read_bytes() == kept


def test_in_an_outage_ai_saved_in_this_app_before_is_no_fallback(service, ada, saved_before):
    service.answer(status=503)
    with pytest.raises(central_ai.ProfileUnreachable):
        ada.keys()


@pytest.mark.parametrize("secret", [SECRET, None])
def test_a_profile_is_read_without_the_servers_secret(service, tmp_path, profiles, secret):
    service.answer(ANTHROPIC)
    ada = credential(tmp_path, profiles, secret=secret)
    assert ada.available() and not ada.can_save()
    assert ada.key() == PROFILE_ANTHROPIC and ada.environ()["ANTHROPIC_API_KEY"]


@pytest.mark.parametrize(
    "change",
    [
        lambda cred: cred.save(OWN_GEMINI, "gemini"),
        lambda cred: cred.remove("anthropic"),
        lambda cred: cred.set_preferred("anthropic"),
        lambda cred: cred.start_oauth("openrouter", "https://jobs.example/?ai_connect=openrouter"),
    ],
)
def test_ai_is_only_connected_or_changed_in_the_portal(service, ada, saved_before, change):
    service.answer(ANTHROPIC)
    kept = saved_before.read_bytes()
    with pytest.raises(accounts.CredentialError, match="in the portal"):
        change(ada)
    assert saved_before.read_bytes() == kept


def test_with_no_profile_the_account_has_no_ai(ada):
    assert not ada.saved() and ada.providers() == []


def test_a_copilot_token_from_the_profile_is_used_as_it_is(service, ada, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a profile's token isn't refreshed here")

    monkeypatch.setattr(accounts, "_github_post", refuse)
    ada.github = accounts.GitHubApp("Iv1.test", "secret")
    service.answer(COPILOT)
    assert ada.logins()["copilot"]["COPILOT_GITHUB_TOKEN"] == PROFILE_COPILOT
    assert ada.user_ai() == {"keys": {}, "copilotToken": PROFILE_COPILOT}


def test_an_outage_is_an_error_and_never_an_account_with_no_ai(service, ada):
    service.answer(status=503)
    assert ada.saved()  # so nothing takes it for an account to lend the server's AI to
    for read in (ada.environ, ada.own_env, ada.logins, ada.providers):
        with pytest.raises(central_ai.ProfileUnreachable):
            read()
    assert ada.profile()["error"] == central_ai.UNREACHABLE
    with pytest.raises(llm.AIUnreachable, match="can't be reached"):
        llm.user_backend(ada.path.parent, credential=ada)


def test_a_runs_settings_all_come_from_one_reading_of_the_profile(tmp_path):
    # It can change between two readings: they just connected OpenRouter in the portal.
    before = central_ai.Profile({"openai": PROFILE_OPENAI, "copilot": PROFILE_COPILOT}, "openai")
    after = central_ai.Profile({"openrouter": OPENROUTER["key"]}, "openrouter")
    readings = [before]
    changing = SimpleNamespace(of=lambda email: readings.pop() if readings else after)
    env = credential(tmp_path, changing).environ()
    assert env["OPENAI_API_KEY"] == PROFILE_OPENAI
    assert env["COPILOT_GITHUB_TOKEN"] == PROFILE_COPILOT
    assert (env[llm.OWN_PROVIDER_VAR], env[llm.OWN_AGENT_VAR]) == ("openai", "copilot")


@pytest.mark.parametrize("email", [None, "", "  "])
def test_a_service_tokens_account_has_no_profile(service, tmp_path, profiles, email):
    service.answer(ANTHROPIC)
    cred = credential(tmp_path, profiles, email=email)
    assert not cred.saved() and cred.profile() is None and service.asked == []


def test_without_the_service_an_account_is_as_before(tmp_path):
    cred = credential(tmp_path, None, secret=None)
    assert type(cred) is accounts.Credential and not cred.available()
    assert cred.profile() is None


# --- the app's own tokens for the portal's AI services stay in the server ---

TOKENS = {"AI_PROFILE_TOKEN": TOKEN, "SHARED_AI_TOKEN": "made-up-shared-token"}


@pytest.fixture
def started(monkeypatch):
    """The environment of every process started, with this server holding both tokens."""
    seen = []

    class Done:
        returncode, stdout, stderr = 0, '{"ok": true}', ""

        def __init__(self, argv, *, env=None, **kw):
            seen.append(dict(os.environ) if env is None else env)

        def wait(self, timeout=None):
            return 0

    for name, value in TOKENS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(subprocess, "run", Done)
    monkeypatch.setattr(subprocess, "Popen", Done)
    return seen


def assert_no_tokens(env):
    assert env and not set(TOKENS.values()) & set(env.values())


def test_a_run_gets_the_tokens_blank_so_its_env_file_cant_put_them_back(started, tmp_path):
    ui.launch(["scan"], tmp_path / "run.log", environ={"X": "1"} | TOKENS)
    (env,) = started
    assert env["X"] == "1" and {env[name] for name in TOKENS} == {""}


def test_a_cli_or_an_agent_gets_neither_token():
    for lower in (False, True):  # Windows names keep their own spelling
        env = {(k.lower() if lower else k): v for k, v in TOKENS.items()} | {"PATH": "/bin"}
        assert llm.cli_env(environ=env) == {"PATH": "/bin"}
        assert_no_tokens(agent.child_env(env, "claude"))
        assert_no_tokens(agent.child_env(env, "copilot"))


def test_the_model_backends_bridge_gets_neither_token(started, monkeypatch):
    monkeypatch.setattr(model_backends, "entry", lambda: "model-backends")
    monkeypatch.setattr(model_backends.shutil, "which", lambda name: name)
    model_backends.call("catalog")
    assert_no_tokens(started[0])


def test_a_document_exporter_gets_neither_token(started):
    pages._run(["soffice"], "LibreOffice")
    pages._run(["powershell"], "Word", {**os.environ, "JOB_PIPELINE_DOCX": "x"})
    assert started[1]["JOB_PIPELINE_DOCX"] == "x"
    for env in started:
        assert_no_tokens(env)


# --- `job-pipeline ui` with profiles on ---

ADA, BOB = {"email": EMAIL}, {"email": "bob@example.com"}
HOST_ANTHROPIC = "sk-ant-api03-" + "h" * 40  # the server's own key, lent to Ada below


@pytest.fixture
def server(service, monkeypatch):
    """`job-pipeline ui` asking the fake service, its own AI lent to Ada; runs are recorded."""
    monkeypatch.setenv("AUTH_PROVIDER", "cloudflare")
    monkeypatch.delenv("DEV_AUTH_EMAIL")  # which would turn its check of each sign-in off
    monkeypatch.setenv("CF_ACCESS_TEAM_DOMAIN", "https://team.example")
    monkeypatch.setenv("CF_ACCESS_AUD", "made-up-audience")
    monkeypatch.setenv("ALLOWED_EMAILS", f"{EMAIL},bob@example.com")
    monkeypatch.setenv("AI_PROFILE_URL", service.url)
    monkeypatch.setenv("AI_PROFILE_PAGE", "https://portal.example/profile")
    for name, value in TOKENS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("AI_ALLOWED_EMAILS", EMAIL)
    monkeypatch.setenv("ANTHROPIC_API_KEY", HOST_ANTHROPIC)
    monkeypatch.setenv(accounts.SECRET_VAR, SECRET)
    servers, launched = [], []
    monkeypatch.setattr(ui, "serve", lambda app, port, host="127.0.0.1": servers.append(
        FakeServer(app, port, host)) or servers[-1])  # fmt: skip
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: None)

    def launch(args, log, cwd=None, environ=None):
        launched.append((args, environ))
        return 0

    monkeypatch.setattr(ui, "launch", launch)

    def start():
        assert cli.main(["ui", "--no-browser"]) == 0
        return servers[-1].app

    return SimpleNamespace(start=start, launched=launched)


def test_an_accounts_runs_use_its_profiles_ai_and_none_of_the_servers(service, server):
    service.answer(OPENAI)
    ws = server.start().workspace_for(ADA)
    ws.scan_run.start(["Fidelity"])
    assert ws.scan_run.wait_idle(10)
    ((args, environ),) = server.launched
    assert environ["OPENAI_API_KEY"] == PROFILE_OPENAI and environ[llm.OWN_KEY_VAR] == "1"
    assert environ["ANTHROPIC_API_KEY"] == ""
    assert {environ[name] for name in TOKENS} == {""}
    assert {b.key for b in ws.own_ai().backends} == {PROFILE_OPENAI}


def test_an_outage_never_hands_an_account_to_the_servers_ai(service, server):
    service.answer(status=503)
    ws = server.start().workspace_for(ADA)
    assert ws.ai  # the owner lent her the server's
    with pytest.raises(llm.AIUnreachable):
        ws.own_ai()
    with pytest.raises(llm.AIUnreachable):  # Interview Prep and packet generation
        ws.own_ai_caller()("hello")
    ws.scan_run.start(["Fidelity"])
    ws.runs.submit([1], ["apply", "1", *ws.apply_args])
    assert ws.scan_run.wait_idle(10) and ws.runs.wait_idle(10)
    assert server.launched == []
    assert ws.scan_run.snapshot()["error"] == central_ai.UNREACHABLE
    assert ws.runs.snapshot()[0]["error"] == central_ai.UNREACHABLE


def test_an_account_with_nothing_in_its_profile_keeps_the_ai_lent_to_it(server):
    app = server.start()
    assert app.workspace_for(ADA).own_ai() is None and app.workspace_for(ADA).may_use_ai()
    assert not app.workspace_for(BOB).may_use_ai()


def test_ai_gone_since_the_check_never_hands_an_account_to_ai_it_wasnt_lent(
    service, server, monkeypatch
):
    used = []

    def classify(name, types, backend):
        used.append({b.key for b in backend.backends})
        bob.credential._profiles._copies.clear()
        service.answer()  # disconnected in the portal while this one ran
        return types[0]

    monkeypatch.setattr(llm, "classify_company", classify)
    app = server.start()
    bob = app.workspace_for(BOB)
    service.answer(ANTHROPIC)
    bob.onboarding.answer(
        "companies", [{"name": n, "selected": True, "custom": True} for n in ("Acme", "Globex")]
    )
    handler = ui.Handler.__new__(ui.Handler)
    handler.server, handler.user = SimpleNamespace(app=app), BOB
    app.background = lambda work: work()
    handler._classify_typed_in(["Acme", "Globex"])
    assert used == [{PROFILE_ANTHROPIC}]
    with pytest.raises(llm.AISetupRequired):
        bob.own_ai()


def test_a_packet_waiting_when_the_profile_goes_says_so_and_doesnt_start(service, server):
    service.answer(ANTHROPIC)
    ws = server.start().workspace_for(BOB)
    assert ws.may_run_agent()
    ws.credential._profiles._copies.clear()
    service.answer(status=503)
    for run in (["apply", "1", *ws.apply_args], ["read-form", "1"]):
        ws.runs.submit([1], run)
        assert ws.runs.wait_idle(10)
    assert [r["error"] for r in ws.runs.snapshot()] == [central_ai.UNREACHABLE] * 2
    assert server.launched == []


def test_a_service_token_is_never_looked_up(service, server):
    service.answer(OPENAI)
    ws = server.start().workspace_for({"common_name": "bot@example.com"})
    assert not ws.own_key() and service.asked == []


def test_without_cloudflare_access_nobodys_email_is_verified_so_profiles_are_off(
    service, server, monkeypatch, capsys
):
    service.answer(OPENAI)
    monkeypatch.setenv("AUTH_PROVIDER", "app")
    monkeypatch.setenv("OWNER_EMAIL", EMAIL)
    ws = server.start().workspace_for(ADA)
    assert not ws.own_key() and service.asked == []
    assert "AI profiles: off" in capsys.readouterr().out


def test_the_development_bypass_verifies_nobody_so_profiles_are_off(
    service, server, monkeypatch, capsys
):
    service.answer(OPENAI)
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DEV_AUTH_EMAIL", EMAIL)
    ws = server.start().workspace_for(ADA)
    assert not ws.own_key() and service.asked == []
    assert "AI profiles: off" in capsys.readouterr().out


# --- what the page is told ---


@pytest.fixture
def site(server):
    """That server over HTTP, the sign-in faked: the Access header is the signed-in email."""
    app = server.start()
    app.access = FakeAccess()
    http = REAL_SERVE(app, port=0)
    threading.Thread(target=http.serve_forever, args=(0.05,), daemon=True).start()
    yield SimpleNamespace(app=app, port=http.server_address[1])
    http.shutdown()
    http.server_close()


def ask(site, method, path, body=None):
    headers = {ui.cloudflare_access.HEADER: EMAIL, "X-Job-Pipeline-Token": site.app.token}
    status, _, data = call(site, method, path, body, headers)
    assert PROFILE_OPENAI not in json.dumps(data) and TOKEN not in json.dumps(data)
    return status, data


def test_the_page_is_told_its_ai_is_the_portals_and_gets_no_way_to_connect_any(service, site):
    service.answer(OPENAI)
    view = ask(site, "GET", "/api/ai-key")[1]
    assert view["profile"] == {"page": "https://portal.example/profile"}
    assert [p["id"] for p in view["providers"] if p["connected"]] == ["openai"]
    assert view["can_save"] is False and all(p["methods"] == [] for p in view["providers"])
    status, data = ask(site, "POST", "/api/ai-key", {"key": OWN_GEMINI, "provider": "gemini"})
    assert status == 400 and "in the portal" in data["error"]
    assert ask(site, "POST", "/api/ai-key/claude", {})[0] == 409


def test_what_needs_ai_says_to_connect_it_in_the_portal(service, site):
    ws = site.app.workspace_for(ADA)
    set_up_profile(SimpleNamespace(onboarding=ws.onboarding.folder))
    with ws.open_db(create=True) as db:
        job = insert(db, title="Engineer")
    ws.ai = False  # the owner lends her none
    status, data = ask(site, "POST", "/api/apply", {"ids": [job]})
    assert status == 409 and "in your AI profile in the portal" in data["error"]
    ws.credential._profiles._copies.clear()
    service.answer(OPENAI)  # which can't build packets
    status, data = ask(site, "POST", "/api/apply", {"ids": [job]})
    assert status == 403 and "in your AI profile in the portal" in data["error"]


def test_in_an_outage_the_page_and_apply_say_the_profile_cant_be_reached(service, site):
    service.answer(status=503)
    view = ask(site, "GET", "/api/ai-key")[1]
    assert view["error"] == central_ai.UNREACHABLE
    assert not any(p["connected"] for p in view["providers"])
    ws = site.app.workspace_for(ADA)
    set_up_profile(SimpleNamespace(onboarding=ws.onboarding.folder))
    with ws.open_db(create=True) as db:
        job = insert(db, title="Engineer")
    status, data = ask(site, "POST", "/api/apply", {"ids": [job]})
    assert status == 503 and data == {"error": central_ai.UNREACHABLE, "code": "ai_unreachable"}


# --- the owner's own plans, through the server's ai-plans service ---

PLANS_KEY = "plans." + "QWRhTG92ZWxhY2U" * 3 + "." + "0123456789abcdef" * 4
PLANS = connection("plans", "AI_PLANS_KEY", PLANS_KEY)
ANSWER = '{"titles": [1, 2]}'


def test_a_well_formed_plans_entry_is_kept_and_may_be_preferred(service, profiles):
    service.answer(ANTHROPIC, PLANS, preferred="plans")
    found = profiles.of(EMAIL)
    assert found.keys == {"anthropic": PROFILE_ANTHROPIC, "plans": PLANS_KEY}
    assert found.preferred == "plans" and PLANS_KEY not in repr(found)


@pytest.mark.parametrize(
    "entry",
    [
        connection("plans", "OPENAI_API_KEY", PLANS_KEY),  # not its variable
        connection("plans", "", PLANS_KEY),
        connection("ai-plans", "AI_PLANS_KEY", PLANS_KEY),  # not a provider this app knows
        connection("openai", "AI_PLANS_KEY", PLANS_KEY),
        connection("plans", "AI_PLANS_KEY", PLANS_KEY[:-1]),  # a signature one short
        connection("plans", "AI_PLANS_KEY", PLANS_KEY[:-64] + "0123456789ABCDEF" * 4),
        connection("plans", "AI_PLANS_KEY", PLANS_KEY.removeprefix("plans.")),
        connection("plans", "AI_PLANS_KEY", "plans.short." + "0" * 64),
        connection("plans", "AI_PLANS_KEY", "plans.has+slash/" + "a" * 20 + "." + "0" * 64),
        connection("plans", "AI_PLANS_KEY", "plans." + "a" * 701 + "." + "0" * 64),
        connection("plans", "AI_PLANS_KEY", PLANS_KEY + "\n"),
        connection("plans", "AI_PLANS_KEY", PROFILE_OPENAI),
        connection("plans", "AI_PLANS_KEY", None),
    ],
)
def test_a_malformed_plans_entry_is_left_out(service, profiles, entry):
    service.answer(entry, OPENAI, preferred="plans")
    assert profiles.of(EMAIL) == central_ai.Profile({"openai": PROFILE_OPENAI}, None)


def test_the_owners_plans_are_their_own_ai(service, ada):
    service.answer(PLANS, preferred="plans")
    assert ada.saved() and ada.providers() == ["plans"]
    assert ada.own_env() == {"AI_PLANS_KEY": PLANS_KEY}
    assert ada.preferred_provider() == ada.active_provider() == "plans"
    assert ada.agent_provider() is None and not ada.can_run_agent()
    env = ada.environ()
    assert (env["AI_PLANS_KEY"], env[llm.OWN_KEY_VAR], env[llm.OWN_PROVIDER_VAR]) == (
        PLANS_KEY, "1", "plans")  # fmt: skip
    assert llm.own_keys(env)["AI_PLANS_KEY"] == PLANS_KEY  # what the run's router reads
    assert list(ada.path.parent.iterdir()) == []  # no key reaches the disk


@pytest.fixture
def ai_plans(monkeypatch):
    """A fake ai-plans service at AI_PLANS_URL: reply(...) sets its answer, asked is every
    request it got, and the openai adapter is the real one (no model-backends)."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            server.asked.append((self.path, self.headers, json.loads(body)))
            unknown = server.asked[-1][2]["model"] in server.unknown_models
            reply = json.dumps({"error": {}} if unknown else server.reply).encode()
            self.send_response(404 if unknown else server.status)
            for name, value in server.headers.items():
                self.send_header(name, value)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.asked, server.status, server.headers = [], 200, {}
    server.unknown_models = set()
    server.reply = {
        "choices": [{"message": {"role": "assistant", "content": ANSWER}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 5},
    }
    monkeypatch.setenv("AI_PLANS_URL", f"http://127.0.0.1:{server.server_address[1]}/v1")
    monkeypatch.setitem(ai_adapters.ADAPTERS, "openai", ai_adapters.run_openai)
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def test_a_tool_free_task_runs_on_ai_plans_with_the_token(service, ada, ai_plans):
    service.answer(PLANS)
    backend = llm.user_backend(ada.path.parent, credential=ada)
    assert [b.id for b in backend.backends] == ["plans", "plans-web"]
    assert backend.run("Which of these titles fit?", task="classify") == ANSWER
    ((path, headers, body),) = ai_plans.asked
    assert path == "/v1/chat/completions"
    assert headers["Authorization"] == f"Bearer {PLANS_KEY}"
    assert body["model"] == "plans"
    assert body["messages"] == [{"role": "user", "content": "Which of these titles fit?"}]
    assert not {"tools", "plugins", "web_search_options"} & set(body)


def test_ai_plans_errors_never_carry_the_token(service, ada, ai_plans):
    service.answer(PLANS)
    ai_plans.status = 401
    ai_plans.reply = {"error": {"message": f"token {PLANS_KEY} expired", "type": "auth"}}
    backend = llm.user_backend(ada.path.parent, credential=ada)
    with pytest.raises(llm.LLMError) as failed:
        backend.run("Rate these jobs", task="mission")
    assert "refused its key (HTTP 401)" in str(failed.value)
    assert PLANS_KEY not in str(failed.value) and "plans." not in str(failed.value)


def test_a_limit_at_ai_plans_pauses_it_until_its_retry_after(service, ada, ai_plans):
    service.answer(PLANS)
    ai_plans.status, ai_plans.headers = 429, {"Retry-After": "120"}
    ai_plans.reply = {"error": {"message": "every plan is at its limit", "type": "rate_limit"}}
    backend = llm.user_backend(ada.path.parent, credential=ada)
    with pytest.raises(llm.LLMError, match="rate or usage limit"):
        backend.run("Rate these jobs", task="mission")
    assert backend.blocked(backend.backends[0]).startswith("paused until")


def test_on_model_backends_ai_plans_is_an_openai_backend_bound_to_the_person(
    service, ada, fake_bridge, monkeypatch
):
    monkeypatch.setenv("AI_PLANS_URL", "")  # empty: the service on the Docker network
    fake_bridge.handlers["run"] = lambda **kw: {"text": ANSWER, "inputTokens": 3}
    service.answer(PLANS, OPENAI, preferred="plans")
    monkeypatch.setitem(ai_adapters.ADAPTERS, "openai", ai_adapters.run_openai)
    backend = llm.user_backend(ada.path.parent, credential=ada)
    assert backend.run("Pull this posting's fields", task="read_posting") == ANSWER
    (sent,) = fake_bridge.sent("run")
    (plans,) = sent["connections"]["backends"]
    assert (plans["adapter"], plans["model"], plans["apiKeyEnv"], plans["baseUrl"]) == (
        "openai", "plans", "AI_PLANS_KEY", "http://ai-plans:8092/v1")  # fmt: skip
    assert plans["apiKey"] == PLANS_KEY and "extraBody" not in plans
    assert sent["user"]["keys"] == {"AI_PLANS_KEY": PLANS_KEY, "OPENAI_API_KEY": PROFILE_OPENAI}


RECALLED = {"suggest_companies", "draft_commute", "find_board"}


def test_web_tasks_go_to_the_plans_that_search(service, ada, ai_plans):
    service.answer(PLANS)
    backend = llm.user_backend(ada.path.parent, credential=ada)
    for name, task in backend.tasks.items():
        wanted = ["plans"]
        if task.web:
            wanted = ["plans-web", "plans"] if name in RECALLED else ["plans-web"]
        assert [b.id for b in backend.ranked(name)] == wanted
    assert backend.run("Scan this site", task="scan_site") == ANSWER
    ((_, headers, body),) = ai_plans.asked
    assert body["model"] == "plans-web" and headers["Authorization"] == f"Bearer {PLANS_KEY}"
    assert body["messages"][0]["content"] == "Scan this site"
    assert "plugins" not in body  # OpenRouter's, not ai-plans'


def test_on_model_backends_the_plans_search_without_openrouters_plugin(
    service, ada, fake_bridge, monkeypatch
):
    fake_bridge.handlers["run"] = lambda **kw: {"text": ANSWER}
    service.answer(PLANS)
    monkeypatch.setitem(ai_adapters.ADAPTERS, "openai", ai_adapters.run_openai)
    llm.user_backend(ada.path.parent, credential=ada).run("Scan this site", task="scan_site")
    (sent,) = fake_bridge.sent("run")
    (plans,) = sent["connections"]["backends"]
    assert plans["model"] == "plans-web" and "extraBody" not in plans


def test_plans_that_cant_search_still_suggest_companies_of_every_kind(service, ada, ai_plans):
    ai_plans.unknown_models = {"plans-web"}  # an ai-plans from before it had web search
    service.answer(PLANS)
    ai_plans.reply["choices"][0]["message"]["content"] = (
        '[{"name": "Globex", "why": "hires analysts", "careers": "https://globex.com/careers"}]'
    )
    backend = llm.user_backend(ada.path.parent, credential=ada)
    kinds = [("large", "Large companies", 5), ("startup", "Startups", 5)]
    found = llm.suggest_companies(["Finance"], ["Analyst"], backend, company_types=kinds)
    assert [c["name"] for c in found] == ["Globex"]
    recalled = [body for _, _, body in ai_plans.asked if body["model"] == "plans"]
    assert len(recalled) == 4  # each kind, then each again for the companies still missing
    for body in recalled:
        assert body["messages"][0]["content"].startswith(router.NO_WEB_NOTE)
        assert not {"tools", "plugins", "web_search_options"} & set(body)


def test_the_profiles_preferred_provider_comes_first(service, ada):
    service.answer(ANTHROPIC, PLANS, preferred="anthropic")
    first = llm.user_backend(ada.path.parent, credential=ada).ranked("classify")[0]
    assert first.adapter == "anthropic"
    ada._profiles._copies.clear()
    service.answer(ANTHROPIC, PLANS, preferred="plans")
    first = llm.user_backend(ada.path.parent, credential=ada).ranked("classify")[0]
    assert first.id == "plans"
    web = llm.user_backend(ada.path.parent, credential=ada).ranked("suggest_companies")
    # preferred or not, the plans can't search: they come after every model that can
    assert len(web) > 1 and [b.id for b in web].index("plans") == len(web) - 1


def test_nothing_uses_ai_plans_without_the_persons_token(service, ada, monkeypatch):
    monkeypatch.setenv("AI_PLANS_KEY", PLANS_KEY)  # even one set for the server
    server_ai = router.Router.load()
    assert all(b.id != "plans" for t in server_ai.tasks for b in server_ai.ranked(t))
    assert "AI_PLANS_KEY" not in str(server_ai._none_available(server_ai.tasks["classify"]))
    own = router.Router.load(own={"OPENAI_API_KEY": PROFILE_OPENAI})
    assert [b.id for b in own.backends if b.api_key_env == "AI_PLANS_KEY"] == []
    service.answer(OPENAI, preferred="plans")
    backend = llm.user_backend(ada.path.parent, credential=ada)
    assert all(b.id != "plans" for b in backend.backends)
    assert backend.preferred_provider is None


def test_the_plans_token_is_kept_out_of_clis_agents_and_error_text():
    env = {"AI_PLANS_KEY": PLANS_KEY, "PATH": "/bin"}
    assert llm.cli_env(environ=env) == {"PATH": "/bin"}
    for cli_name in ("claude", "copilot"):
        assert PLANS_KEY not in agent.child_env(env, cli_name).values()
        own = env | {llm.OWN_KEY_VAR: "1", llm.OWN_AGENT_VAR: "anthropic"}
        assert PLANS_KEY not in agent.child_env(own, cli_name).values()
    assert redact.keys(f"refused {PLANS_KEY}.", []) == "refused [key]."
    assert redact.env_keys(env) == [PLANS_KEY]


def test_a_plans_key_cant_be_saved_in_this_app(tmp_path):
    here = accounts.credential(tmp_path, {accounts.SECRET_VAR: SECRET})
    with pytest.raises(accounts.CredentialError, match="isn't an AI provider"):
        here.save(PLANS_KEY, "plans")
    with pytest.raises(accounts.CredentialError):
        here.save(PLANS_KEY, "openai")
    assert "plans" not in accounts.PROVIDERS and not here.path.exists()


def test_the_page_calls_the_plans_your_plans_and_never_shows_the_token(service, site):
    service.answer(PLANS, preferred="plans")
    status, view = ask(site, "GET", "/api/ai-key")
    assert status == 200 and PLANS_KEY not in json.dumps(view)
    (plans,) = [p for p in view["providers"] if p["connected"]]
    assert (plans["id"], plans["label"], plans["methods"]) == ("plans", "Your plans", [])
    assert not plans["packets"] and plans["web"]
    assert "This server can't build packets with it: its scripts run only in" in plans["note"]
    assert view["active_provider"] == "plans" and view["ai"] and not view["agent"]


def test_the_plans_dont_show_for_someone_whose_profile_has_none(service, site):
    service.answer(OPENAI)
    view = ask(site, "GET", "/api/ai-key")[1]
    assert "plans" not in [p["id"] for p in view["providers"]]


def test_apply_says_so_where_the_plans_agent_cant_run(service, site):
    ws = site.app.workspace_for(ADA)
    set_up_profile(SimpleNamespace(onboarding=ws.onboarding.folder))
    with ws.open_db(create=True) as db:
        job = insert(db, title="Engineer")
    ws.ai = False  # the owner lends her none of the server's
    service.answer(PLANS)
    status, data = ask(site, "POST", "/api/apply", {"ids": [job]})
    assert status == 403 and "in your AI profile in the portal" in data["error"]


def test_the_plans_build_packets_where_their_agent_can_run(service, ada, plans_here):
    service.answer(PLANS)
    assert ada.agent_provider() == "plans" and ada.can_run_agent()
    env = ada.environ()
    assert env[llm.OWN_AGENT_VAR] == "plans"
    agent.check_own_key(agent.AgentSpec("plans"), env)
    with pytest.raises(llm.LLMError, match="with Your plans, not claude"):
        agent.check_own_key(agent.AgentSpec("claude"), env)
    # the browser agent is Claude Code, which the plans can't sign in
    assert ada.agent_provider(accounts.BROWSER_AGENTS) is None


def test_plans_come_before_a_billed_key_unless_the_person_prefers_it(service, ada, plans_here):
    service.answer(PLANS, ANTHROPIC)
    assert ada.agent_provider() == "plans"
    # reading a form in a browser still runs on the key
    assert ada.environ(accounts.BROWSER_AGENTS)[llm.OWN_AGENT_VAR] == "anthropic"


def test_a_preferred_key_builds_packets_though_there_are_plans(service, ada, plans_here):
    service.answer(PLANS, ANTHROPIC, preferred="anthropic")
    assert ada.agent_provider() == "anthropic"


def test_where_the_plans_agent_cant_run_a_key_builds_packets_as_before(service, ada):
    service.answer(PLANS, ANTHROPIC, preferred="plans")
    assert ada.agent_provider() == "anthropic"


def test_apply_starts_on_the_plans_alone(service, site, plans_here):
    ws = site.app.workspace_for(ADA)
    set_up_profile(SimpleNamespace(onboarding=ws.onboarding.folder))
    with ws.open_db(create=True) as db:
        job = insert(db, title="Engineer")
    ws.ai = False
    service.answer(PLANS)
    view = ask(site, "GET", "/api/ai-key")[1]
    assert view["agent"] and next(p for p in view["providers"] if p["id"] == "plans")["packets"]
    assert ask(site, "POST", "/api/apply", {"ids": [job]})[0] == 202
    assert ws.may_run_agent() and not ws.may_read_in_browser()
