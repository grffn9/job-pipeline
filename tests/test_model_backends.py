"""Tests for `model-backends` integration: per-user isolation, credential validation/switching,
routing through `model-backends`, no prompts in usage logs, and `/account` AI provider controls."""

from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace

import pytest
from cryptography.fernet import Fernet

from job_pipeline import accounts, agent, ai_adapters, llm, model_backends, router, ui
from job_pipeline.llm import LLMError
from job_pipeline.router import BackendSpec, Router

SECRET = Fernet.generate_key().decode("ascii")
ANTHROPIC_KEY = "sk-ant-api03-" + "a" * 40
OPENAI_KEY = "sk-proj-" + "b" * 40
OPENROUTER_KEY = "sk-or-v1-" + "c" * 64


def test_model_backends_bridge_exposes_catalog_and_validates_keys(model_backends_on):
    catalog = model_backends.catalog()
    ids = [p["id"] for p in catalog]
    assert ids == ["claude", "anthropic", "openrouter", "copilot", "openai", "gemini"]
    assert model_backends.validate_key("anthropic", f"  {ANTHROPIC_KEY}\n") == ANTHROPIC_KEY
    with pytest.raises(model_backends.ModelBackendsError) as exc:
        model_backends.validate_key("openai", ANTHROPIC_KEY)
    assert exc.value.kind == "wrong_key"
    assert "Anthropic" in str(exc.value)


def test_for_user_isolates_user_credentials_and_drops_host_logins(tmp_path, model_backends_on):
    connections = {
        "accounts": [
            {"id": "claude-api", "label": "Claude API", "kind": "api", "limits": []},
            {"id": "openai-api", "label": "OpenAI API", "kind": "api", "limits": []},
            {
                "id": "copilot",
                "label": "Copilot",
                "kind": "subscription",
                "limits": [],
                "liveUsage": {"source": "copilot"},
            },
        ],
        "backends": [
            {
                "id": "claude-api",
                "label": "Claude",
                "account": "claude-api",
                "adapter": "anthropic",
                "model": "claude-sonnet-5-5",
                "apiKeyEnv": "ANTHROPIC_API_KEY",
            },
            {
                "id": "openai-api",
                "label": "OpenAI",
                "account": "openai-api",
                "adapter": "openai",
                "baseUrl": "https://api.openai.com/v1",
                "apiKeyEnv": "OPENAI_API_KEY",
                "model": "gpt-6-luna",
            },
            {
                "id": "copilot-cli",
                "label": "Copilot",
                "account": "copilot",
                "adapter": "copilot",
                "model": "gpt-6.2-sol",
            },
        ],
    }
    bound = model_backends.for_user(connections, {"keys": {"OPENAI_API_KEY": OPENAI_KEY}})
    assert [b["id"] for b in bound["backends"]] == ["openai-api"]
    assert bound["backends"][0]["apiKey"] == OPENAI_KEY
    assert [a["id"] for a in bound["accounts"]] == ["openai-api"]


def test_router_and_ai_adapters_route_through_model_backends_without_logging_prompts(
    tmp_path, model_backends_on
):
    seen: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length))
            seen.append({"auth": self.headers.get("Authorization"), "body": body})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            chunk = json.dumps({"choices": [{"delta": {"content": '{"ok": true}'}}]})
            usage = json.dumps(
                {"choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 7}}
            )
            self.wfile.write(f"data: {chunk}\n\ndata: {usage}\n\ndata: [DONE]\n\n".encode())

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        ledger_file = tmp_path / "ai-usage.jsonl"
        secret_prompt = "Classify this secret prompt xyz-123"
        spec = BackendSpec(
            id="local-openai",
            adapter="openai",
            account="openai-api",
            label="Local OpenAI",
            model="gpt-test",
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key_env="OPENAI_API_KEY",
            key=OPENAI_KEY,
            sandboxed=True,
            price_input=1.0,
            price_output=2.0,
            skills={"classify": 9},
        )
        r = Router(
            {"classify": router.Task("classify")},
            [spec],
            adapters={"openai": ai_adapters.run_openai},
            account_kinds={"openai-api": "api"},
            ledger=router.Ledger(ledger_file),
        )
        out = r.run(secret_prompt, task="classify")
        assert out == '{"ok": true}'
        assert out.input_tokens == 11
        assert out.output_tokens == 7
        assert seen[0]["auth"] == f"Bearer {OPENAI_KEY}"

        # The router's ledger is the only one kept, and it never stores prompt text or keys.
        assert not list(tmp_path.glob("*.db*"))
        kept = ledger_file.read_text(encoding="utf-8")
        assert '"account":"openai-api"' in kept
        assert secret_prompt not in kept and OPENAI_KEY not in kept
    finally:
        server.shutdown()
        server.server_close()


def _checked_by_model_backends(monkeypatch, refused=False):
    """Fake model-backends' checkKey (which would ask the provider): accepted, or refused."""
    checked = []

    def check_key(provider_id, key, timeout=10.0):
        checked.append(provider_id)
        if refused:
            raise model_backends.ModelBackendsError("refused", f"the provider refused {key}")
        return True

    def no_direct_check(request, timeout=None):
        raise AssertionError("keys are checked through model-backends")

    monkeypatch.setattr(model_backends, "check_key", check_key)
    monkeypatch.setattr(accounts, "urlopen", no_direct_check)
    return checked


def test_credential_validate_and_switch_preferred_provider(tmp_path, monkeypatch, fake_bridge):
    checked = _checked_by_model_backends(monkeypatch)
    cred = accounts.Credential(tmp_path / "acct", SECRET)
    cred.save(ANTHROPIC_KEY, "anthropic")
    cred.save(OPENROUTER_KEY, "openrouter")
    cred.save(OPENAI_KEY, "openai")

    assert cred.validate("openrouter") is True
    assert checked == ["anthropic", "openrouter", "openai", "openrouter"]
    assert cred.active_provider() == "anthropic"
    assert cred.agent_provider() == "anthropic"

    assert cred.set_preferred("openrouter") == "openrouter"
    assert cred.preferred_provider() == "openrouter"
    assert cred.active_provider() == "openrouter"
    assert cred.agent_provider() == "openrouter"
    assert cred.environ()[accounts.OWN_PROVIDER_VAR] == "openrouter"

    r = Router.load(own=cred.own_env(), own_provider=cred.preferred_provider())
    assert r.ranked("classify")[0].account == "openrouter"
    assert r.ranked("suggest_companies", web=True)[0].account == "openrouter"

    # Switching to OpenAI prefers it on plain tasks while still falling back for web search.
    cred.set_preferred("openai")
    r_openai = Router.load(own=cred.own_env(), own_provider=cred.preferred_provider())
    assert r_openai.ranked("classify")[0].account == "openai-api"
    assert r_openai.ranked("suggest_companies", web=True)[0].account in (
        "anthropic",
        "claude-api",
        "openrouter",
    )

    # Removing the preferred provider clears the preference.
    cred.remove("openai")
    assert cred.preferred_provider() is None
    assert cred.active_provider() is None

    # Refused credential fails validation cleanly.
    _checked_by_model_backends(monkeypatch, refused=True)
    with pytest.raises(accounts.CredentialError, match="refused"):
        cred.validate("openrouter")


def test_account_page_and_routes_support_connect_validate_switch_and_remove(
    tmp_path, monkeypatch, fake_bridge
):
    from test_ui_sign_in import call, invited, sign_up_owner, start, workspace

    checked = _checked_by_model_backends(monkeypatch)
    from job_pipeline.auth.users import UserStore

    store = UserStore(tmp_path / "users.db", owner="owner@example.com")
    spaces = {}

    def workspace_for(user):
        email = user["email"]
        if email not in spaces:
            ws = workspace(tmp_path / email)
            ws.ai = email == "owner@example.com"
            ws.credential = accounts.Credential(tmp_path / email, SECRET)
            spaces[email] = ws
        return spaces[email]

    app = ui.App(workspace_for=workspace_for, suggest=lambda *a: [], users=store, local_owner=True)
    server, port = start(app)
    try:
        site = type("S", (), {"app": app, "port": port, "host": f"127.0.0.1:{port}"})()
        owner_cookie = sign_up_owner(site)
        friend_cookie = invited(site, owner_cookie, "friend@example.com")

        # /account HTML and account.js expose connect, validate, switch, remove controls.
        status, _, acct_html = call(site, "GET", "/account", cookie=friend_cookie)
        assert status == 200 and 'id="ai-key"' in acct_html and 'id="ai-providers"' in acct_html
        status, _, acct_js = call(site, "GET", "/account.js", cookie=friend_cookie)
        assert status == 200
        for endpoint in ("/api/ai-key/validate", "/api/ai-key/switch", "/api/ai-key/remove"):
            assert endpoint in acct_js

        # Non-AI actions work while AI actions refuse with setup prompt before connecting AI.
        for step, val in (("fields", ["AI"]), ("titles", ["AI Engineer"])):
            status, _, _ = call(
                site,
                "POST",
                "/api/onboarding/answer",
                {"step": step, "value": val},
                cookie=friend_cookie,
            )
            assert status == 200
        status, _, err = call(site, "POST", "/api/onboarding/companies", {}, cookie=friend_cookie)
        assert status == 403 and "connect your own" in err["error"]

        # Connect two providers, validate, switch, and remove via the API.
        status, _, saved = call(
            site,
            "POST",
            "/api/ai-key",
            {"key": ANTHROPIC_KEY, "provider": "anthropic"},
            cookie=friend_cookie,
        )
        assert status == 200 and saved["saved"] is True and saved["checked"] is True
        status, _, saved2 = call(
            site,
            "POST",
            "/api/ai-key",
            {"key": OPENROUTER_KEY, "provider": "openrouter"},
            cookie=friend_cookie,
        )
        assert status == 200 and saved2["active_provider"] == "anthropic"

        status, _, val = call(
            site,
            "POST",
            "/api/ai-key/validate",
            {"provider": "openrouter"},
            cookie=friend_cookie,
        )
        assert status == 200 and val["checked"] is True and val["validated"] == "openrouter"
        assert OPENROUTER_KEY not in json.dumps(val)
        assert checked == ["anthropic", "openrouter", "openrouter"]

        for endpoint in ("/api/ai-key/validate", "/api/ai-key/switch", "/api/ai-key/remove"):
            status, _, own = call(
                site,
                "POST",
                endpoint,
                {"provider": "openrouter", "email": "friend@example.com"},
                cookie=owner_cookie,
            )
            assert status == (200 if endpoint.endswith("/remove") else 400)
            assert OPENROUTER_KEY not in json.dumps(own)
        assert spaces["owner@example.com"].credential.providers() == []
        assert spaces["friend@example.com"].credential.key("openrouter") == OPENROUTER_KEY
        assert spaces["friend@example.com"].credential.active_provider() == "anthropic"

        status, _, _ = call(
            site,
            "POST",
            "/api/ai-key",
            {"key": OPENROUTER_KEY, "provider": "openrouter"},
            cookie=owner_cookie,
        )
        assert status == 200
        status, _, owner_removed = call(
            site,
            "POST",
            "/api/ai-key/remove",
            {"provider": "openrouter", "email": "friend@example.com"},
            cookie=owner_cookie,
        )
        assert status == 200 and owner_removed["active_provider"] is None
        assert spaces["owner@example.com"].credential.providers() == []
        assert spaces["friend@example.com"].credential.key("openrouter") == OPENROUTER_KEY

        _checked_by_model_backends(monkeypatch, refused=True)
        status, _, refused = call(
            site,
            "POST",
            "/api/ai-key/validate",
            {"provider": "openrouter"},
            cookie=friend_cookie,
        )
        assert status == 400 and "OpenRouter refused" in refused["error"]
        assert OPENROUTER_KEY not in json.dumps(refused)

        status, _, switched = call(
            site,
            "POST",
            "/api/ai-key/switch",
            {"provider": "openrouter"},
            cookie=friend_cookie,
        )
        assert status == 200 and switched["active_provider"] == "openrouter"
        assert any(p["id"] == "openrouter" and p["active"] for p in switched["providers"])

        status, _, removed = call(
            site,
            "POST",
            "/api/ai-key/remove",
            {"provider": "openrouter"},
            cookie=friend_cookie,
        )
        assert status == 200 and removed["active_provider"] is None
        assert [p["id"] for p in removed["providers"] if p["connected"]] == ["anthropic"]
        assert all(not p["active"] for p in removed["providers"])
        status, _, reloaded = call(site, "GET", "/api/ai-key", cookie=friend_cookie)
        assert status == 200 and reloaded["active_provider"] is None
    finally:
        server.shutdown()
        server.server_close()


def _checkout(folder):
    (folder / "dist").mkdir(parents=True)
    (folder / "dist" / "index.js").write_text("export const x = 1;\n", encoding="utf-8")
    (folder / "node_modules").mkdir()
    return folder


def test_entry_prefers_a_local_dev_checkout_then_the_installed_package(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(model_backends, "_dev_folders", lambda: [home / "dev"])
    monkeypatch.delenv(model_backends.LOCAL_VAR, raising=False)
    monkeypatch.delenv("NODE_PATH", raising=False)
    installed = tmp_path / "repo" / "node_modules"
    monkeypatch.setattr(model_backends, "REPO_NODE_MODULES", installed)
    assert model_backends.entry() is None

    (installed / "model-backends").mkdir(parents=True)
    (installed / "model-backends" / "package.json").write_text("{}", encoding="utf-8")
    assert model_backends.entry() == "model-backends"  # from GitHub, by package.json

    local = _checkout(home / "dev" / "model-backends")
    assert model_backends.entry() == (local / "dist" / "index.js").resolve().as_uri()

    chosen = _checkout(tmp_path / "elsewhere")
    monkeypatch.setenv(model_backends.LOCAL_VAR, str(chosen))
    assert model_backends.entry() == (chosen / "dist" / "index.js").resolve().as_uri()


def test_entry_skips_an_unbuilt_local_checkout(tmp_path, monkeypatch):
    monkeypatch.delenv(model_backends.SWITCH_VAR, raising=False)
    home = tmp_path / "home"
    (home / "dev" / "model-backends" / "node_modules").mkdir(parents=True)  # no dist yet
    monkeypatch.setattr(model_backends, "_dev_folders", lambda: [home / "dev"])
    monkeypatch.delenv(model_backends.LOCAL_VAR, raising=False)
    monkeypatch.delenv("NODE_PATH", raising=False)
    monkeypatch.setattr(model_backends, "REPO_NODE_MODULES", tmp_path / "none")
    assert model_backends.entry() is None
    assert not model_backends.available()


def _cli_spec(cli, **kw):
    return BackendSpec(
        id=f"{cli}-cli",
        adapter="cli",
        account=cli,
        label=cli,
        cli=cli,
        model="m",
        sandboxed=True,
        skills={"classify": 9},
        **kw,
    )


def test_for_user_binds_cli_backends_to_the_accounts_own_sign_ins(model_backends_on):
    host = {"CLAUDE_CONFIG_DIR": "/srv/host-claude"}
    claude = model_backends.backend_to_mb(_cli_spec("claude", login=host))
    copilot = model_backends.backend_to_mb(_cli_spec("copilot"))
    accts = [{"id": a, "label": a, "kind": "subscription"} for a in ("claude", "copilot")]
    connections = {"accounts": accts, "backends": [claude, copilot]}

    user = model_backends.user_for(
        {},
        {"claude": {"CLAUDE_CONFIG_DIR": "/data/profiles/friend/claude"}},
        environ={"CLAUDE_CONFIG_DIR": "/srv/host-claude", "COPILOT_GITHUB_TOKEN": "gho_host"},
    )
    assert user == {"keys": {}, "claudeConfigDir": "/data/profiles/friend/claude"}
    bound = model_backends.for_user(connections, user)
    # Copilot isn't the account's: the host's token never reaches it, so it isn't offered.
    assert [b["id"] for b in bound["backends"]] == ["claude-cli"]
    login = bound["backends"][0]["login"]
    assert login["CLAUDE_CONFIG_DIR"] == "/data/profiles/friend/claude"
    for host_sign_in in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        assert login[host_sign_in] == ""  # removed from the CLI's environment

    bound = model_backends.for_user(connections, {"keys": {}, "copilotToken": "gho_friend"})
    assert [b["id"] for b in bound["backends"]] == ["copilot-cli"]
    assert bound["backends"][0]["login"]["COPILOT_GITHUB_TOKEN"] == "gho_friend"
    assert bound["backends"][0]["login"]["GH_TOKEN"] == ""


def test_a_run_on_an_accounts_own_ai_never_falls_back_to_the_hosts_cli(model_backends_on):
    # The host's Claude Code is signed in, but the account connected no Claude plan of its own:
    # model-backends refuses rather than run the host's CLI (which would never be started).
    claude = model_backends.backend_to_mb(_cli_spec("claude"))
    with pytest.raises(model_backends.ModelBackendsError, match="No connected AI provider"):
        model_backends.run(
            [claude],
            [{"id": "claude", "label": "claude", "kind": "subscription"}],
            "hello",
            user={"keys": {"OPENAI_API_KEY": OPENAI_KEY}},
            timeout=30,
        )


# A Claude Code that writes down its arguments and prompt, and answers as `--output-format json`
# does. Its reply is the file beside it.
FAKE_CLAUDE = """#!/bin/sh
here=$(dirname "$0")
echo "$CLAUDE_CONFIG_DIR|$*" >> "$here/said.txt"
cat > /dev/null
cat "$here/reply.json"
"""
CLAUDE_ANSWER = {
    "type": "result", "subtype": "success", "is_error": False, "result": '{"ok": true}',
    "usage": {"input_tokens": 7, "output_tokens": 3},
}  # fmt: skip
CLAUDE_LIMIT = {
    "type": "result", "subtype": "success", "is_error": True,
    "result": "You've hit your session limit",
}  # fmt: skip


@pytest.fixture
def fake_claude(model_backends_on, tmp_path, monkeypatch):
    """The real bridge and package, with FAKE_CLAUDE first on PATH: gives its folder."""
    if os.name == "nt":
        pytest.skip("the fake claude is a shell script")
    monkeypatch.setitem(ai_adapters.ADAPTERS, "cli", ai_adapters.run_cli)  # conftest fakes it
    monkeypatch.delenv("JOB_PIPELINE_CLAUDE_MODEL", raising=False)
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "claude").write_text(FAKE_CLAUDE, encoding="utf-8")
    (folder / "claude").chmod(0o755)
    (folder / "reply.json").write_text(json.dumps(CLAUDE_ANSWER), encoding="utf-8")
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return folder


def _claude_router(tmp_path, own: bool) -> Router:
    """The bundled list's router with Claude Code alone: an account's own plan, or the server's."""
    login = {"claude": {"CLAUDE_CONFIG_DIR": str(tmp_path / "pat")}}
    given = {"own": {}, "own_logins": login} if own else {"own": None}
    r = Router.load(ledger=tmp_path / "ai-usage.jsonl", **given)
    r.backends = [b for b in r.backends if b.id == "claude-cli"]
    return r


@pytest.mark.parametrize("own", [True, False], ids=["own plan", "server's sign-in"])
def test_the_real_package_runs_every_tool_free_task_on_claude_code_alone(
    fake_claude, tmp_path, own
):
    # The bundled list names no model for Claude Code, and the package starts none without one.
    r = _claude_router(tmp_path, own)
    tasks = [t.name for t in r.tasks.values() if not t.web]
    assert "classify" in tasks and "read_posting" in tasks
    for task in tasks:
        out = r.run("p", task=task)
        assert out == '{"ok": true}'
        assert (out.input_tokens, out.output_tokens) == (7, 3)
    said = (fake_claude / "said.txt").read_text("utf-8").splitlines()
    assert len(said) == len(tasks)
    for line in said:
        folder, args = line.split("|", 1)
        assert "--model default " in args  # the account's own default, as with no --model
        if own:
            assert folder == str(tmp_path / "pat")


def test_the_real_package_runs_claude_code_on_the_model_the_server_names(
    fake_claude, tmp_path, monkeypatch
):
    monkeypatch.setenv("JOB_PIPELINE_CLAUDE_MODEL", "sonnet")
    _claude_router(tmp_path, own=True).run("p", task="classify")
    assert "--model sonnet " in (fake_claude / "said.txt").read_text("utf-8")


def test_a_claude_code_limit_through_the_real_package_pauses_the_plan(fake_claude, tmp_path):
    (fake_claude / "reply.json").write_text(json.dumps(CLAUDE_LIMIT), encoding="utf-8")
    r = _claude_router(tmp_path, own=True)
    with pytest.raises(LLMError, match="session limit"):
        r.run("p", task="classify")
    assert r.ledger.paused("claude-code")  # the key every earlier version used
    assert _claude_router(tmp_path, own=True).ranked("classify") == []


@pytest.mark.parametrize(
    ("cli", "model", "sent"),
    [
        ("claude", "", "default"),
        ("claude", "opus", "opus"),
        ("copilot", "", llm.DEFAULT_MODELS["copilot"]),
        ("copilot", "m", "m"),
    ],
)
def test_a_cli_with_no_model_goes_to_model_backends_with_its_default(fake_bridge, cli, model, sent):
    fake_bridge.handlers["run"] = lambda **kw: {"text": "ok"}
    spec = replace(_cli_spec(cli), model=model)
    assert ai_adapters.run_cli(spec, "p", False) == "ok"
    (request,) = fake_bridge.sent("run")
    (backend,) = request["connections"]["backends"]
    assert backend["model"] == sent


def test_a_claude_web_task_with_no_model_still_leaves_it_to_the_cli(fake_bridge, monkeypatch):
    monkeypatch.setattr(llm.shutil, "which", lambda name: f"/bin/{name}")
    fake_bridge.handlers["cli_exec"] = lambda **kw: {"code": 0, "stdout": "ok"}
    assert ai_adapters.run_cli(replace(_cli_spec("claude"), model=""), "p", True) == "ok"
    assert "--model" not in fake_bridge.sent("cli_exec")[0]["argv"]


def test_router_binds_each_call_on_an_accounts_own_ai_to_that_account(
    tmp_path, monkeypatch, fake_bridge
):
    calls = []

    def fake_run(backends, accounts_, prompt, **kw):
        calls.append({"backends": backends, "user": kw.get("user")})
        return {"ok": True, "text": '{"ok": true}', "inputTokens": 3, "outputTokens": 2}

    monkeypatch.setattr(model_backends, "run", fake_run)
    folder = str(tmp_path / "friend" / "claude")
    logins = {"claude": {"CLAUDE_CONFIG_DIR": folder, "ANTHROPIC_API_KEY": ""}}
    own = Router.load(ledger=tmp_path / "ai-usage.jsonl", own={}, own_logins=logins)
    assert own.user == {"keys": {}, "claudeConfigDir": folder}
    own.adapters = {"cli": ai_adapters.run_cli}
    spec = next(b for b in own.backends if b.adapter == "cli" and b.cli == "claude")
    monkeypatch.setattr(own, "ranked", lambda task, web=False: [spec])

    assert own.run("a private prompt", task="classify") == '{"ok": true}'
    assert calls[0]["user"] == {"keys": {}, "claudeConfigDir": folder}
    assert calls[0]["backends"][0]["adapter"] == "claude-cli"
    assert ai_adapters.RUN_USER.get() is None  # reset after the call

    # The server's own AI (no account's keys) isn't bound to anyone.
    host = Router.load(own=None)
    assert host.user is None


def test_api_adapters_route_through_model_backends_and_web_search_through_the_bridge(
    monkeypatch, fake_bridge
):
    runs = []

    def fake_run(backends, accounts_, prompt, **kw):
        runs.append(backends[0])
        return {"ok": True, "text": "answer", "inputTokens": 1, "outputTokens": 1}

    monkeypatch.setattr(model_backends, "run", fake_run)
    webs = []

    def fake_web(provider_id, **kw):
        webs.append((provider_id, kw))
        return {"text": "found", "inputTokens": 5, "outputTokens": 6, "searches": 2}

    fake_bridge.handlers["web_run"] = lambda **kw: fake_web(kw.pop("provider"), **kw)

    def no_direct_call(*args, **kwargs):
        raise AssertionError("routed through model-backends, not called directly")

    monkeypatch.setattr(ai_adapters, "_post", no_direct_call)
    common = dict(sandboxed=True, skills={"classify": 9}, model="m")
    anthropic_spec = BackendSpec(
        id="a", adapter="anthropic", account="claude-api", api_key_env="ANTHROPIC_API_KEY",
        key=ANTHROPIC_KEY, **common,
    )  # fmt: skip
    gemini_spec = BackendSpec(
        id="g", adapter="gemini", account="gemini-api", api_key_env="GEMINI_API_KEY",
        key="AIza" + "d" * 35, **common,
    )  # fmt: skip
    openrouter_spec = BackendSpec(
        id="o", adapter="openai", account="openrouter", api_key_env="OPENROUTER_API_KEY",
        key=OPENROUTER_KEY, base_url="https://openrouter.ai/api/v1", web=True, **common,
    )  # fmt: skip
    assert ai_adapters.run_anthropic(anthropic_spec, "p", False) == "answer"
    assert ai_adapters.run_gemini(gemini_spec, "p", False) == "answer"
    assert ai_adapters.run_openai(openrouter_spec, "p", True) == "answer"
    assert [(b["adapter"], b["apiKey"]) for b in runs] == [
        ("anthropic", ANTHROPIC_KEY),
        ("gemini", "AIza" + "d" * 35),
        ("openai", OPENROUTER_KEY),
    ]
    assert runs[2]["extraBody"]["plugins"] == [{"id": "web"}]  # OpenRouter's web search

    # model-backends' adapters have no web search for the Claude and Gemini APIs: the bridge
    # makes those calls (with the account's own key), not this process.
    found = ai_adapters.run_anthropic(anthropic_spec, "p", True)
    assert found == "found" and (found.input_tokens, found.output_tokens) == (5, 6)
    assert found.searches == 2
    ai_adapters.run_gemini(gemini_spec, "p", True)
    assert [(p, kw["key"]) for p, kw in webs] == [
        ("anthropic", ANTHROPIC_KEY),
        ("gemini", "AIza" + "d" * 35),
    ]
    assert webs[0][1]["webTool"] == "web_search_20260209"
    assert webs[1][1]["url"] == ai_adapters.GEMINI_URL
    assert len(runs) == 3


def test_a_web_call_through_the_bridge_maps_its_errors(fake_bridge):
    spec = BackendSpec(
        id="a", adapter="anthropic", account="claude-api", api_key_env="ANTHROPIC_API_KEY",
        key=ANTHROPIC_KEY, sandboxed=True, skills={"classify": 9}, model="m",
    )  # fmt: skip

    def limited(**kw):
        raise model_backends.ModelBackendsError("rate_limit", "m hit a rate limit", 7.0)

    fake_bridge.handlers["web_run"] = limited
    with pytest.raises(ai_adapters.LimitError) as limit:
        ai_adapters.run_anthropic(spec, "p", True)
    assert limit.value.retry_after == 7.0

    def refused(**kw):
        raise model_backends.ModelBackendsError("refused", "m declined the request (x)")

    fake_bridge.handlers["web_run"] = refused
    with pytest.raises(ai_adapters.LLMError, match="declined"):
        ai_adapters.run_anthropic(spec, "p", True)


def test_the_switch_turns_model_backends_off(monkeypatch, model_backends_on):
    assert model_backends.available()
    monkeypatch.setenv(model_backends.SWITCH_VAR, "off")
    assert not model_backends.available()


# ---------------------------------------------------------------- the bridge's own errors


def test_a_failing_bridge_does_not_make_a_valid_key_look_wrong(fake_bridge):
    def crashed(**kw):
        raise model_backends.ModelBackendsError("unavailable", "model-backends crashed")

    fake_bridge.handlers["validate_key"] = crashed
    assert accounts._validate_key(f" {ANTHROPIC_KEY} ", accounts.provider("anthropic")) == (
        ANTHROPIC_KEY
    )  # its shape is checked here instead
    with pytest.raises(accounts.CredentialError, match="OpenAI key, not an Anthropic|looks like"):
        accounts._validate_key(OPENAI_KEY, accounts.provider("anthropic"))
    with pytest.raises(accounts.CredentialError, match="isn't an Anthropic API key"):
        accounts._validate_key("nope", accounts.provider("anthropic"))

    def timed_out(**kw):
        raise model_backends.ModelBackendsError("timeout", "model-backends validate timed out")

    fake_bridge.handlers["validate_key"] = timed_out
    assert accounts._validate_key(OPENAI_KEY, accounts.provider("openai")) == OPENAI_KEY


def test_a_wrong_key_the_bridge_names_is_still_refused(fake_bridge):
    def wrong(**kw):
        raise model_backends.ModelBackendsError(
            "wrong_key", "That looks like an OpenAI key, not an Anthropic one: connect it"
        )

    fake_bridge.handlers["validate_key"] = wrong
    with pytest.raises(accounts.CredentialError, match="looks like an OpenAI key"):
        accounts._validate_key(OPENAI_KEY, accounts.provider("anthropic"))


def test_an_openrouter_agent_environment_survives_a_failing_bridge(tmp_path, fake_bridge):
    def crashed(**kw):
        raise model_backends.ModelBackendsError("unavailable", "model-backends crashed")

    fake_bridge.handlers["user_env"] = crashed
    cred = accounts.Credential(tmp_path / "acct", SECRET)
    cred.save(OPENROUTER_KEY, "openrouter")
    env = cred.environ()
    assert env["ANTHROPIC_BASE_URL"] == accounts.OPENROUTER_ANTHROPIC_URL
    assert env["ANTHROPIC_AUTH_TOKEN"] == OPENROUTER_KEY
    assert env["ANTHROPIC_API_KEY"] == ""


# ---------------------------------------------------------------- the CLIs through the bridge


def test_cli_backends_run_through_the_bridge_with_the_accounts_own_sign_in(
    monkeypatch, fake_bridge
):
    monkeypatch.setattr(llm.shutil, "which", lambda name: f"/usr/bin/{name}")
    seen = []

    def exec_(**kw):
        seen.append(kw)
        return {"code": 0, "timedOut": False, "stdout": "an answer", "stderr": ""}

    fake_bridge.handlers["cli_exec"] = exec_
    own = {"CLAUDE_CONFIG_DIR": "/data/profiles/friend/claude"}
    backend = llm.Backend("claude", "m", env=own)
    assert backend.run("a private prompt", web=True) == "an answer"
    sent = seen[0]
    assert sent["input"] == "a private prompt"  # on stdin, never in argv
    assert "a private prompt" not in " ".join(sent["argv"])
    assert "WebSearch" in " ".join(sent["argv"])
    assert sent["cliEnv"]["CLAUDE_CONFIG_DIR"] == "/data/profiles/friend/claude"
    assert sent["verbatim"] is False


def test_a_cli_tool_run_through_the_bridge_keeps_its_errors(monkeypatch, fake_bridge):
    monkeypatch.setattr(llm.shutil, "which", lambda name: f"/usr/bin/{name}")
    result = {"code": 1, "timedOut": False, "stdout": "", "stderr": "Please log in first"}
    fake_bridge.handlers["cli_exec"] = lambda **kw: dict(result)
    with pytest.raises(llm.LLMError, match="isn't signed in"):
        llm.Backend("claude").run("p")
    result.update(code=2, stderr="boom")
    with pytest.raises(llm.LLMError, match="exited 2: boom"):
        llm.Backend("claude").run("p")
    result.update(code=0, timedOut=True)
    with pytest.raises(llm.LLMError, match="timed out"):
        llm.Backend("claude", timeout=5).run("p")

    def crashed(**kw):
        raise model_backends.ModelBackendsError("unavailable", "could not start claude")

    fake_bridge.handlers["cli_exec"] = crashed
    with pytest.raises(llm.LLMError, match="couldn't run through model-backends"):
        llm.Backend("claude").run("p")


def test_run_cli_sends_web_tasks_and_the_gemini_cli_through_the_bridge(monkeypatch, fake_bridge):
    monkeypatch.setattr(llm.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(llm, "_find_gemini", lambda: ("gemini", "/usr/bin/gemini"))
    argvs = []

    def exec_(**kw):
        argvs.append(kw["argv"])
        return {"code": 0, "timedOut": False, "stdout": "text", "stderr": ""}

    fake_bridge.handlers["cli_exec"] = exec_

    def no_direct(*a, **k):
        raise AssertionError("started the CLI directly")

    monkeypatch.setattr(llm, "run_cli_process", no_direct)
    monkeypatch.setattr(
        model_backends, "run", lambda *a, **k: pytest.fail("a web task isn't a tool-free run")
    )
    claude = _cli_spec("claude")
    gemini = _cli_spec("gemini")
    assert ai_adapters.run_cli(claude, "p", True) == "text"
    assert ai_adapters.run_cli(gemini, "p", False) == "text"
    assert "/usr/bin/claude" in argvs[0][0] and "WebSearch" in " ".join(argvs[0])
    assert argvs[1][0] == "/usr/bin/gemini"


def test_a_windows_cmd_shim_goes_to_the_bridge_as_written(fake_bridge):
    seen = []
    fake_bridge.handlers["cli_exec"] = lambda **kw: (
        seen.append(kw) or {"code": 0, "timedOut": False, "stdout": "ok", "stderr": ""}
    )
    command = 'cmd.exe /d /s /c "\\"C:\\Program Files\\x\\claude.cmd\\" -p"'
    assert model_backends.cli_exec(command, "hi", env={"A": "1"}) == (0, "ok", "")
    assert seen[0]["argv"] == [
        "cmd.exe", "/d", "/s", "/c", '"\\"C:\\Program Files\\x\\claude.cmd\\" -p"',
    ]  # fmt: skip
    assert seen[0]["verbatim"] is True


# ---------------------------------------------------------------- the bridge process itself


def test_the_bridge_call_sends_secrets_on_stdin_and_maps_its_replies(monkeypatch):
    sent = {}

    class Done:
        returncode = 0
        stderr = ""
        stdout = json.dumps({"ok": True, "key": "k"})

    def fake_run(argv, **kw):
        sent.update(argv=argv, **kw)
        return Done()

    monkeypatch.setattr(model_backends.shutil, "which", lambda name: "/usr/bin/node")
    monkeypatch.setattr(model_backends, "entry", lambda: "model-backends")
    monkeypatch.setattr(model_backends.subprocess, "run", fake_run)
    assert model_backends.validate_key("anthropic", ANTHROPIC_KEY) == "k"
    assert ANTHROPIC_KEY not in " ".join(sent["argv"])
    assert ANTHROPIC_KEY in sent["input"]
    assert sent["env"][model_backends.ENTRY_VAR] == "model-backends"

    Done.stdout = json.dumps(
        {"ok": False, "kind": "rate_limit", "error": "slow down", "retryAfterMs": 2500}
    )
    with pytest.raises(model_backends.ModelBackendsError) as limited:
        model_backends.call("run")
    assert (limited.value.kind, limited.value.retry_after) == ("rate_limit", 2.5)

    Done.stdout = "not json"
    with pytest.raises(model_backends.ModelBackendsError) as bad:
        model_backends.call("run")
    assert bad.value.kind == "unavailable"

    def slow(argv, **kw):
        raise model_backends.subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr(model_backends.subprocess, "run", slow)
    with pytest.raises(model_backends.ModelBackendsError) as timed:
        model_backends.call("run")
    assert timed.value.kind == "timeout"


# ---------------------------------------------------------------- the real bridge (Node)


def test_the_real_bridge_runs_a_cli_with_the_prompt_on_stdin(model_backends_on):
    node = shutil.which("node")
    code, out, err = model_backends.cli_exec(
        [node, "-e", "process.stdin.pipe(process.stdout); console.error(process.env.WHO)"],
        "hello from stdin",
        env={"WHO": "the account", "PATH": ""},
    )
    assert (code, out) == (0, "hello from stdin")
    assert err.strip() == "the account"  # exactly the environment it was given
    code, _, _ = model_backends.cli_exec([node, "-e", "process.exit(3)"], "", env={})
    assert code == 3
    with pytest.raises(TimeoutError):
        model_backends.cli_exec([node, "-e", "setTimeout(()=>{}, 20000)"], "", env={}, timeout=1)


# ---------------------------------------------------------------- a CLI that runs past its limit

# What the bridge imports in place of model-backends, which cli_exec needs nothing of.
BRIDGE_NAMES = """BackendError ConnectError PROVIDER_CATALOG checkCallbackState checkKey
claudeCliLogin copilotCliLogin defaultAdapters exchangeOpenRouterCode forUser openRouterClaudeEnv
pollDeviceSignIn refreshGitHubToken runWithFallback startDeviceSignIn startOpenRouterSignIn
validateKey""".split()

# As npm's shim does: starts the program, which holds the same pipes, and waits for it.
STUCK_SHIM = """
import pathlib, subprocess, sys
program = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
pathlib.Path(__file__).with_name("program.pid").write_text(str(program.pid))
program.wait()
"""

# Stands in for Windows' own: /T ends the program too, but only while the shim still runs.
TASKKILL = """
import os, pathlib, signal, sys
here = pathlib.Path(__file__).parent
here.joinpath("taskkill.log").write_text(" ".join(sys.argv[1:]))
shim = int(sys.argv[sys.argv.index("/PID") + 1])
os.kill(shim, 0)
if "/T" in sys.argv:
    os.kill(int(here.joinpath("program.pid").read_text()), signal.SIGKILL)
"""


def _running(pid: int) -> bool:
    """Whether the process still runs (one that ended but was never reaped doesn't)."""
    done = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return done.stdout.strip()[:1] not in ("", "Z")


@pytest.mark.skipif(os.name == "nt", reason="fakes Windows with POSIX scripts")
@pytest.mark.parametrize("windows", [False, True], ids=["posix", "windows"])
@pytest.mark.parametrize(
    "bridge", [False, pytest.param(True, marks=pytest.mark.node)], ids=["direct", "bridge"]
)
def test_a_timed_out_cli_leaves_nothing_running(monkeypatch, tmp_path, bridge, windows):
    """The shim's program is stopped too, soon after the limit. Windows is faked: its platform
    name, and a taskkill of ours on PATH."""
    for name, code in (("claude", STUCK_SHIM), ("taskkill", TASKKILL)):
        path = tmp_path / name
        path.write_text(f"#!{sys.executable}\n{code}", encoding="utf-8")
        path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(agent, "WINDOWS", windows)
    if bridge:
        if not shutil.which("node"):
            pytest.skip("Node isn't installed here")
        fake = "".join(f"export const {name} = class {{}};\n" for name in BRIDGE_NAMES)
        if windows:
            fake += 'Object.defineProperty(process, "platform", { value: "win32" });\n'
        entry = tmp_path / "model-backends.mjs"
        entry.write_text(fake, encoding="utf-8")
        monkeypatch.setattr(model_backends, "entry", entry.as_uri)
        monkeypatch.delenv(model_backends.SWITCH_VAR, raising=False)
        assert model_backends.available()

    started = time.monotonic()
    with pytest.raises(LLMError, match="timed out after 3s"):
        llm.Backend("claude", timeout=3).run("p")
    took = time.monotonic() - started
    program = int((tmp_path / "program.pid").read_text())
    deadline = time.monotonic() + 5
    while (left := _running(program)) and time.monotonic() < deadline:
        time.sleep(0.1)
    if left:
        os.kill(program, signal.SIGKILL)
    assert not left
    assert took < 15  # the bridge call itself gives up at 18
    killed = tmp_path / "taskkill.log"
    assert killed.exists() == windows
    if windows:
        assert re.fullmatch(r"/T /F /PID \d+", killed.read_text())


def _serve(handler):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_the_real_bridge_makes_a_gemini_web_search_call(model_backends_on):
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            seen.append((self.path, self.headers.get("x-goog-api-key"), body))
            reply = {
                "candidates": [{"content": {"parts": [{"text": "grounded"}]}}],
                "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 2},
            }
            if self.headers.get("x-goog-api-key") == "limited":
                self.send_response(429)
                self.send_header("Retry-After", "3")
                reply = {"error": {"message": "slow   down"}}
            else:
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(reply).encode())

    server = _serve(Handler)
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/v1beta"
        res = model_backends.web_run(
            "gemini", key="AIza" + "e" * 35, model="g-1", prompt="find it", effort="low", url=url
        )
        assert (res["text"], res["inputTokens"], res["outputTokens"]) == ("grounded", 4, 2)
        path, key, body = seen[0]
        assert path == "/v1beta/models/g-1:generateContent" and key == "AIza" + "e" * 35
        assert body["tools"] == [{"google_search": {}}]
        assert body["generationConfig"] == {"thinkingConfig": {"thinkingLevel": "low"}}
        with pytest.raises(model_backends.ModelBackendsError) as limited:
            model_backends.web_run("gemini", key="limited", model="g-1", prompt="p", url=url)
        assert (limited.value.kind, limited.value.retry_after) == ("rate_limit", 3.0)
        assert "slow down" in str(limited.value)
    finally:
        server.shutdown()
        server.server_close()


def _sse(events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def test_the_real_bridge_makes_a_claude_web_search_call(model_backends_on):
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            seen.append((dict(self.headers), body))
            if body["messages"][-1]["role"] == "user" and len(body["messages"]) == 1:
                stop, text = "pause_turn", "searching"  # the search loop paused: resume it
            else:
                stop, text = "end_turn", "the answer"
            events = [
                {
                    "type": "message_start",
                    "message": {
                        "id": "m",
                        "type": "message",
                        "role": "assistant",
                        "model": "m",
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": 10, "output_tokens": 1},
                    },
                },  # fmt: skip
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": text},
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop, "stop_sequence": None},
                    "usage": {
                        "output_tokens": 5,
                        "server_tool_use": {"web_search_requests": 1},
                    },
                },
                {"type": "message_stop"},
            ]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(_sse(events))

    server = _serve(Handler)
    try:
        res = model_backends.web_run(
            "anthropic",
            key=ANTHROPIC_KEY,
            model="m",
            prompt="find it",
            max_tokens=100,
            searches=3,
            web_tool="web_search_20260209",
            base_url=f"http://127.0.0.1:{server.server_address[1]}",
        )
        assert res["text"] == "the answer"
        assert (res["inputTokens"], res["outputTokens"], res["searches"]) == (20, 10, 2)
        assert len(seen) == 2 and seen[0][0]["authorization"] == f"Bearer {ANTHROPIC_KEY}"
        assert seen[0][1]["tools"] == [
            {"type": "web_search_20260209", "name": "web_search", "max_uses": 3}
        ]
        assert seen[1][1]["messages"][-1]["role"] == "assistant"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("limited_by", ["web", "plain"])
def test_only_the_routers_ledger_decides_what_a_limit_pauses(
    tmp_path, model_backends_on, limited_by
):
    """OpenRouter runs web and plain calls through the same adapter: a 429 on a web search
    leaves the account's plain calls running, and one on a plain call pauses them all."""
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            kind = "web" if "plugins" in body else "plain"
            seen.append(kind)
            if kind == limited_by:
                self.send_response(429)
                self.send_header("Retry-After", "600")
                self.end_headers()
                self.wfile.write(b'{"error": {"message": "slow down"}}')
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            chunk = json.dumps({"choices": [{"delta": {"content": '{"ok": true}'}}]})
            self.wfile.write(f"data: {chunk}\n\ndata: [DONE]\n\n".encode())

    server = _serve(Handler)
    try:
        spec = BackendSpec(
            id="or-model",
            adapter="openai",
            account="openrouter",
            label="OR model",
            model="some/model",
            base_url=f"http://127.0.0.1:{server.server_address[1]}/v1",
            api_key_env="OPENROUTER_API_KEY",
            key="sk-or-v1-" + "a" * 40,
            web=True,
            sandboxed=True,
            skills={"classify": 9, "scan_site": 9},
        )
        r = Router(
            {"classify": router.Task("classify"), "scan_site": router.Task("scan_site", web=True)},
            [spec],
            adapters={"openai": ai_adapters.run_openai},
            ledger=router.Ledger(tmp_path / "ai-usage.jsonl"),
        )
        if limited_by == "web":
            with pytest.raises(LLMError, match="429"):
                r.run("find jobs", task="scan_site")
            assert r.run("sort this", task="classify") == '{"ok": true}'
            assert seen == ["web", "plain"]
            assert r.blocked(spec, web=True).startswith("web search paused until ")
        else:
            with pytest.raises(LLMError, match="429"):
                r.run("sort this", task="classify")
            for task in ("classify", "scan_site"):
                with pytest.raises(LLMError, match="paused until"):
                    r.run("p", task=task)
            assert seen == ["plain"]
    finally:
        server.shutdown()
        server.server_close()


def _claude_turn(stop, usage, *, text="partial", category=None, broken=False):
    """One streamed Messages API turn; broken ends it with an error event instead."""
    start = {"id": "m", "type": "message", "role": "assistant", "model": "m", "content": [],
             "stop_reason": None, "stop_sequence": None,
             "usage": {"input_tokens": usage["input_tokens"], "output_tokens": 0}}  # fmt: skip
    events = [{"type": "message_start", "message": start}]
    if text:
        events += [
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": text}},
            {"type": "content_block_stop", "index": 0},
        ]  # fmt: skip
    if broken:
        error = {"type": "overloaded_error", "message": "Overloaded"}
        return _sse([*events, {"type": "error", "error": error}])
    delta = {"stop_reason": stop, "stop_sequence": None}
    if stop == "refusal":
        delta["stop_details"] = {"type": "refusal", "category": category, "explanation": None}
    return _sse([*events, {"type": "message_delta", "delta": delta, "usage": usage},
                 {"type": "message_stop"}])  # fmt: skip


def _replies(*bodies, content_type="text/event-stream"):
    """A local provider that answers each POST with the next of bodies (an int: that HTTP
    status), repeating the last."""
    left = list(bodies)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = left.pop(0) if len(left) > 1 else left[0]
            self.send_response(body if isinstance(body, int) else 200)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write(b"{}" if isinstance(body, int) else body)

    return _serve(Handler)


TURN = {"input_tokens": 100, "output_tokens": 20, "server_tool_use": {"web_search_requests": 2}}
USED = {"inputTokens": 100, "outputTokens": 20, "searches": 2}
NOTHING = {"inputTokens": 0, "outputTokens": 0, "searches": 0}


@pytest.mark.parametrize(
    "turns, says, used",
    [
        ([("max_tokens", TURN, {})], "ran out of output tokens", USED),
        ([("pause_turn", TURN, {})], "kept pausing", {k: 5 * n for k, n in USED.items()}),
        ([("pause_turn", TURN, {}), 400], "HTTP 400", USED),
        ([("", TURN, {"broken": True})], "APIError", NOTHING | {"inputTokens": 100}),
        ([("refusal", TURN, {"category": "cyber"})], "declined", USED),
        ([("refusal", TURN, {"category": "bio", "text": ""})], "declined", USED),
        # before any output, only some categories are billed (the pricing page for refusals)
        ([("refusal", TURN, {"category": "cyber", "text": ""})], "declined", NOTHING),
        ([400], "HTTP 400", NOTHING),
    ],
)
def test_the_real_bridge_says_what_a_failed_claude_web_search_used(
    model_backends_on, turns, says, used
):
    bodies = [t if isinstance(t, int) else _claude_turn(t[0], t[1], **t[2]) for t in turns]
    server = _replies(*bodies)
    try:
        with pytest.raises(model_backends.ModelBackendsError, match=says) as failed:
            model_backends.web_run(
                "anthropic", key=ANTHROPIC_KEY, model="m", prompt="p", max_tokens=100, searches=3,
                web_tool="web_search_20260209",
                base_url=f"http://127.0.0.1:{server.server_address[1]}",
            )  # fmt: skip
        assert failed.value.used == used
    finally:
        server.shutdown()
        server.server_close()


def test_the_real_bridge_says_what_a_claude_web_search_that_timed_out_used(model_backends_on):
    """The turns share one deadline, also over a turn that streams on and on: past it the bridge
    itself answers, with what the turns used, before web_run would kill it."""
    begun = _claude_turn("", TURN, broken=True).split(b"event: error")[0]
    turns, done = [_claude_turn("pause_turn", TURN), begun], threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(turns.pop(0))
            if not turns:  # the second turn never ends
                done.wait(60)

    server = _serve(Handler)
    try:
        with pytest.raises(model_backends.ModelBackendsError, match="m timed out") as late:
            model_backends.web_run(
                "anthropic", key=ANTHROPIC_KEY, model="m", prompt="p", max_tokens=100, searches=3,
                web_tool="web_search_20260209", timeout=3,
                base_url=f"http://127.0.0.1:{server.server_address[1]}",
            )  # fmt: skip
        assert late.value.kind == "timeout"
        assert late.value.used == USED | {"inputTokens": 200}
    finally:
        done.set()
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "reply, used",
    [
        ({"candidates": []}, NOTHING | {"inputTokens": 4, "outputTokens": 5}),
        # a safety stop bills the prompt only, and a blocked prompt nothing (Gemini's billing docs)
        ({"candidates": [{"finishReason": "SAFETY"}]}, NOTHING | {"inputTokens": 4}),
        ({"promptFeedback": {"blockReason": "OTHER"}}, NOTHING),
    ],
)
def test_the_real_bridge_says_what_a_failed_gemini_web_search_used(model_backends_on, reply, used):
    counts = {"promptTokenCount": 4, "candidatesTokenCount": 2, "thoughtsTokenCount": 3}
    server = _replies(
        json.dumps(reply | {"usageMetadata": counts}).encode(), content_type="application/json"
    )
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/v1beta"
        with pytest.raises(model_backends.ModelBackendsError) as failed:
            model_backends.web_run("gemini", key="AIza" + "e" * 35, model="g", prompt="p", url=url)
        assert failed.value.used == used
    finally:
        server.shutdown()
        server.server_close()


def _openrouter_router(server, tmp_path, **kw):
    spec = BackendSpec(
        id="or-model", adapter="openai", account="openrouter", label="OR", model="some/model",
        base_url=f"http://127.0.0.1:{server.server_address[1]}/v1",
        api_key_env="OPENROUTER_API_KEY", key=OPENROUTER_KEY, web=True, sandboxed=True,
        price_input=2, price_output=10, price_search=0.01, skills={"classify": 9, "scan_site": 9},
    )  # fmt: skip
    return Router(
        {"classify": router.Task("classify"), "scan_site": router.Task("scan_site", web=True)},
        [spec],
        adapters={"openai": ai_adapters.run_openai},
        ledger=router.Ledger(tmp_path / "ai-usage.jsonl"),
    )


@pytest.mark.parametrize("task", ["classify", "scan_site"])
@pytest.mark.parametrize("cost, spent", [(0.5, 0.5), (0, 0), (None, 0.003)])
@pytest.mark.parametrize("fails", [False, True])
def test_an_openrouter_replys_billed_cost_is_recorded_through_model_backends(
    tmp_path, model_backends_on, task, cost, spent, fails
):
    usage = {"prompt_tokens": 1000, "completion_tokens": 100}
    if cost is not None:
        usage["cost"] = cost
    elif task == "scan_site":
        spent += 0.01  # the table's price for its search
    chunks = [
        {"choices": [{"delta": {"content": '{"ok": "é"}'}}]},
        {"choices": [], "usage": usage},
        *([{"error": {"message": "upstream died"}}] if fails else []),
    ]
    body = "".join(f"data: {json.dumps(c, ensure_ascii=False)}\r\n\r\n" for c in chunks)
    server = _replies((": OPENROUTER PROCESSING\n\n" + body + "data: [DONE]\n\n").encode())
    try:
        r = _openrouter_router(server, tmp_path)
        if fails:
            with pytest.raises(LLMError, match="upstream died"):
                r.run("p", task=task)
        else:
            assert r.run("p", task=task) == '{"ok": "é"}'
        assert r.ledger.spent("openrouter", 3600) == pytest.approx(spent)
    finally:
        server.shutdown()
        server.server_close()


def test_a_web_search_the_host_refused_costs_nothing(tmp_path, model_backends_on):
    server = _replies(400)
    try:
        r = _openrouter_router(server, tmp_path)
        with pytest.raises(LLMError, match="HTTP 400"):
            r.run("p", task="scan_site")
        assert r.spent == 0
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("kind", ["unavailable", "rate_limit"])
def test_a_failed_bridge_call_carries_what_it_used(fake_bridge, kind):
    def fail(**kw):
        used = {"inputTokens": 100, "outputTokens": 20, "searches": 2, "billedUsd": 0.25}
        raise model_backends.ModelBackendsError(kind, "no", used=used)

    spec = BackendSpec(id="a", adapter="anthropic", model="m", key=ANTHROPIC_KEY)
    fake_bridge.handlers |= {"run": fail, "web_run": fail}
    for web in (False, True):
        with pytest.raises(LLMError) as failed:
            ai_adapters.run_anthropic(spec, "p", web)
        used = failed.value.used
        assert (used.input_tokens, used.output_tokens, used.usd) == (100, 20, 0.25)
        assert used.searches == (2 if web else 0)


def test_an_empty_bridge_reply_carries_what_it_used(fake_bridge):
    empty = {"text": " ", "inputTokens": 100, "outputTokens": 20}
    fake_bridge.handlers |= {"run": lambda **kw: empty, "web_run": lambda **kw: empty}
    spec = BackendSpec(id="a", adapter="anthropic", model="m", key=ANTHROPIC_KEY)
    for web in (False, True):
        with pytest.raises(LLMError, match="returned nothing") as failed:
            ai_adapters.run_anthropic(spec, "p", web)
        assert (failed.value.used.input_tokens, failed.value.used.output_tokens) == (100, 20)
