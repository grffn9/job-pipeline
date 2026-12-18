"""A person's AI from their profile in the portal (central_ai), asked of a fake ai-profiles
server on this computer: no test reaches a real one, or a real provider."""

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

from job_pipeline import accounts, agent, central_ai, cli, llm, model_backends, pages, ui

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
    with socket.create_server(("127.0.0.1", 0)) as listener:

        def trickle():
            conn, _ = listener.accept()
            with conn:
                conn.recv(9999)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\n")
                for _ in range(8):  # each well inside the limit, together far past it
                    time.sleep(0.3)
                    conn.sendall(b" ")

        threading.Thread(target=trickle, daemon=True).start()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        started = time.monotonic()
        with pytest.raises(central_ai.ProfileUnreachable):
            central_ai.Profiles(url, TOKEN, timeout=0.5, clock=clock).of(EMAIL)
        assert time.monotonic() - started < 1.5


# --- an account whose AI is in its profile ---


@pytest.fixture
def ada(tmp_path, profiles):
    """Ada's credential, with nothing saved in this app."""
    return credential(tmp_path, profiles)


def credential(folder, profiles, secret=SECRET, email=EMAIL):
    env = {accounts.SECRET_VAR: secret} if secret else {}
    return central_ai.credential(folder, email, profiles, env)


def saved_here(cred) -> dict:
    """What this app's own encrypted file holds, read without the profile."""
    return accounts.Credential(cred.path.parent, SECRET)._read()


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


def test_with_no_profile_the_account_has_no_ai(ada):
    assert not ada.saved() and ada.providers() == []


def test_a_key_saved_here_wins_and_the_profile_fills_in_the_rest(service, ada):
    service.answer(ANTHROPIC, OPENAI)
    ada.save(OWN_ANTHROPIC)
    assert ada.keys() == {"anthropic": OWN_ANTHROPIC, "openai": PROFILE_OPENAI}
    assert ada.profile()["providers"] == ["openai"]
    assert saved_here(ada) == {"anthropic": OWN_ANTHROPIC}
    ada.remove("anthropic")
    assert ada.keys() == {"anthropic": PROFILE_ANTHROPIC, "openai": PROFILE_OPENAI}
    assert not ada.path.exists()


def test_a_provider_picked_here_wins_over_the_profiles_and_copies_no_key(service, ada):
    service.answer(ANTHROPIC, OPENAI, preferred="openai")
    ada.set_preferred("anthropic")
    assert ada.preferred_provider() == "anthropic"
    assert saved_here(ada) == {"_preferred": "anthropic"}
    ada.save(OWN_GEMINI, "gemini")
    ada.remove("gemini")
    assert ada.preferred_provider() == "anthropic"
    ada.set_preferred(None)
    assert ada.preferred_provider() == "openai" and not ada.path.exists()


def test_removing_the_active_key_here_leaves_the_profiles_choice(service, ada):
    service.answer(OPENAI, preferred="openai")
    ada.save(OWN_ANTHROPIC)
    ada.save(OWN_GEMINI, "gemini")
    ada.set_preferred("anthropic")
    ada.remove("anthropic")
    assert ada.preferred_provider() == ada.active_provider() == "openai"


def test_a_profile_is_read_without_the_servers_secret_but_saving_here_needs_it(
    service, tmp_path, profiles
):
    service.answer(ANTHROPIC)
    ada = credential(tmp_path, profiles, secret=None)
    assert ada.available() and not ada.can_save()
    assert ada.key() == PROFILE_ANTHROPIC and ada.environ()["ANTHROPIC_API_KEY"]
    with pytest.raises(accounts.CredentialError, match=accounts.SECRET_VAR):
        ada.save(OWN_ANTHROPIC)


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


def test_in_an_outage_the_ai_connected_here_still_works(service, ada, clock):
    service.answer(OPENAI)
    ada.save(OWN_ANTHROPIC)
    service.answer(status=503)
    clock.now += central_ai.KEPT + 1
    assert ada.keys() == {"anthropic": OWN_ANTHROPIC}
    assert ada.profile() == {
        "providers": [], "page": "", "error": central_ai.UNREACHABLE, "unreadable": "",
    }  # fmt: skip


def test_saving_in_an_outage_keeps_the_other_keys_saved_here(service, ada):
    service.answer(status=503)
    ada.save(OWN_ANTHROPIC)
    ada.save(OWN_GEMINI, "gemini")
    assert saved_here(ada) == {"anthropic": OWN_ANTHROPIC, "gemini": OWN_GEMINI}


@pytest.mark.parametrize("secret", [None, "b2xkLXNlY3JldC1tYWRlLWZvci10aGVzZS10ZXN0cyE="])
def test_keys_saved_here_that_cant_be_read_dont_hide_the_profiles(
    service, tmp_path, profiles, secret
):
    credential(tmp_path, profiles).save(OWN_GEMINI, "gemini")
    ada = credential(tmp_path, profiles, secret=secret)
    service.answer(OPENAI)
    assert ada.keys() == {"openai": PROFILE_OPENAI}
    assert ada.environ()["OPENAI_API_KEY"] == PROFILE_OPENAI
    assert "can't" in ada.profile()["unreadable"]


def test_keys_saved_here_that_cant_be_read_are_an_error_with_nothing_in_the_profile(
    service, tmp_path, profiles, clock
):
    credential(tmp_path, profiles).save(OWN_GEMINI, "gemini")
    ada = credential(tmp_path, profiles, secret=None)
    with pytest.raises(accounts.CredentialError, match=accounts.SECRET_VAR):
        ada.keys()
    service.answer(status=503)
    clock.now += central_ai.KEPT + 1
    with pytest.raises(central_ai.ProfileUnreachable):  # the profile may have AI
        ada.keys()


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
    ws.credential.save(OWN_GEMINI, "gemini")  # which can't build one
    assert ws.may_run_agent()
    ws.credential._profiles._copies.clear()
    service.answer(status=503)
    for run in (["apply", "1", *ws.apply_args], ["read-form", "1"]):
        ws.runs.submit([1], run)
        assert ws.runs.wait_idle(10)
    assert [r["error"] for r in ws.runs.snapshot()] == [central_ai.UNREACHABLE] * 2
    assert server.launched == []
    ws.scan_run.start(["Fidelity"])  # which Gemini can do
    assert ws.scan_run.wait_idle(10) and len(server.launched) == 1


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


# --- the Profile page's panel ---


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


def card(view, provider) -> dict:
    return next(p for p in view["providers"] if p["id"] == provider)


def test_the_panel_says_which_ai_comes_from_the_profile(service, site):
    service.answer(OPENAI)
    view = ask(site, "GET", "/api/ai-key")[1]
    assert view["profile"] == {"page": "https://portal.example/profile"}
    openai, gemini = card(view, "openai"), card(view, "gemini")
    assert openai["connected"] and openai["from_profile"] and openai["methods"] == ["key"]
    assert not gemini["connected"] and not gemini["from_profile"]
    own = "sk-proj-" + "o" * 40
    status, view = ask(site, "POST", "/api/ai-key", {"key": own, "provider": "openai"})
    assert status == 200 and not card(view, "openai")["from_profile"]
    assert site.app.workspace_for(ADA).credential.keys() == {"openai": own}


def test_without_the_servers_secret_the_panel_offers_no_way_to_save(service, site, monkeypatch):
    service.answer(OPENAI)
    site.app.workspace_for(ADA).credential._fernet = None
    view = ask(site, "GET", "/api/ai-key")[1]
    assert view["available"] and card(view, "openai")["from_profile"]
    assert all(p["methods"] == [] for p in view["providers"])
    assert view["can_save"] is False  # nor to pick a provider, which is saved too


def test_the_panel_says_keys_saved_here_cant_be_read_beside_the_profiles(service, site):
    service.answer(OPENAI)
    cred = site.app.workspace_for(ADA).credential
    cred.path.write_bytes(b"encrypted under an older secret")
    view = ask(site, "GET", "/api/ai-key")[1]
    assert "connect them again" in view["error"]
    assert card(view, "openai")["connected"] and card(view, "openai")["from_profile"]


def test_in_an_outage_the_panel_and_apply_say_the_profile_cant_be_reached(service, site):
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


def test_in_an_outage_with_ai_connected_here_the_panel_still_says_so(service, site):
    service.answer(status=503)
    ask(site, "POST", "/api/ai-key", {"key": OWN_ANTHROPIC, "provider": "anthropic"})
    view = ask(site, "GET", "/api/ai-key")[1]
    assert view["error"] == central_ai.UNREACHABLE and card(view, "anthropic")["connected"]
