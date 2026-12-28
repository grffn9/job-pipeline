import contextlib
import inspect
import io
import os
import re
import socket
import socketserver
import sqlite3
from pathlib import Path

import pytest

from job_pipeline import (
    accounts,
    agent,
    ai_adapters,
    cli,
    codex_agent,
    gemini_agent,
    link_check,
    llm,
    model_backends,
    packet_api,
    pages,
    plans_agent,
)
from job_pipeline.auth import users


@pytest.fixture(autouse=True)
def empty_prefs(tmp_path_factory, monkeypatch):
    """Point JOB_PIPELINE_PREFS at an empty prefs file so no test reads the real prefs.yaml.

    The file lives in its own temp folder, so tests that own tmp_path see nothing extra there.
    """
    path = tmp_path_factory.mktemp("prefs") / "prefs.yaml"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("JOB_PIPELINE_PREFS", str(path))
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DEV_AUTH_EMAIL", "test@example.com")
    return path


@pytest.fixture(autouse=True)
def isolated_root(tmp_path_factory, monkeypatch):
    """Resolve the project folder (runs/, backups, jobs.db, .env, applications/, resume/,
    applicant.yaml, browser-profile/, profiles/) to an empty temp folder, so no test writes
    backups, reports, packets or survey answers into the real project or reads your resume,
    prompts or profile. Tests that need their own root still patch cli.ROOT themselves."""
    root = tmp_path_factory.mktemp("root")
    monkeypatch.setattr(cli, "ROOT", root)
    for var in (
        "JOB_PIPELINE_DB",
        "JOB_PIPELINE_SOURCES",
        "JOB_PIPELINE_COMPANIES",
        "JOB_PIPELINE_PROMPTS_DIR",
        "PROMPTS_DIR",
        "JOB_PIPELINE_RESUME_DIR",
        "JOB_PIPELINE_RESUME_LINKS",
        "JOB_PIPELINE_APPLICATIONS",
        "JOB_PIPELINE_APPLICANT",
        "JOB_PIPELINE_BROWSER",
        "JOB_PIPELINE_BROWSER_PROFILE",
        "JOB_PIPELINE_BROWSER_SANDBOX",
        "JOB_PIPELINE_PROFILES",
        "JOB_PIPELINE_RUNS",
        "JOB_PIPELINE_POSTINGS",
        "JOB_PIPELINE_ONBOARDING",
        "JOB_PIPELINE_PRIVATE",
        "AI_ALLOWED_EMAILS",
        "JOB_PIPELINE_SECRET_KEY",
        "JOB_PIPELINE_OWN_AI_KEY",
        "JOB_PIPELINE_OWN_AI_CAP",
        "AUTH_PROVIDER",
        "SIGN_UP",
        "SMTP_HOST",
        "SMTP_PORT",
        "SMTP_SECURITY",
        "SMTP_USERNAME",
        "SMTP_PASSWORD",
        "SMTP_FROM",
        "APP_URL",
        "OWNER_EMAIL",
        "AI_PROFILE_URL",
        "AI_PROFILE_TOKEN",
        "AI_PROFILE_PAGE",
        "SHARED_AI_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)
    return root


@pytest.fixture(autouse=True)
def no_sandbox_probe(monkeypatch):
    """Don't run bubblewrap or sandbox-exec before a faked agent run: tests fake the programs on
    PATH, so there is none to run. test_agent.py's `linux` fixture turns the probe back on."""
    monkeypatch.setattr(agent, "LINUX", False)
    monkeypatch.setattr(agent, "check_seatbelt", lambda argv: None)


@pytest.fixture
def plans_here(no_sandbox_probe, monkeypatch):
    """A server that can run the packet agent on the owner's plans; elsewhere none can, with
    LINUX off above. Nothing is sandboxed: tests fake what would run."""
    monkeypatch.setattr(plans_agent, "unavailable", lambda environ=None: "")


@pytest.fixture(autouse=True)
def no_codex(monkeypatch):
    """A server without the Codex CLI, whatever this machine has installed; `codex_here` is one
    that can run it."""
    monkeypatch.setattr(codex_agent, "unavailable", lambda environ=None: "it isn't installed")


@pytest.fixture
def codex_here(no_codex, monkeypatch):
    """A server that can run the Codex agent (no CLI is run: tests fake what would)."""
    monkeypatch.setattr(codex_agent, "unavailable", lambda environ=None: "")


@pytest.fixture(autouse=True)
def no_gemini(monkeypatch):
    """A server without Gemini CLI, whatever this machine has installed; `gemini_here` is one that
    can run it."""
    monkeypatch.setattr(gemini_agent, "unavailable", lambda environ=None: "it isn't installed")


@pytest.fixture
def gemini_here(no_gemini, monkeypatch):
    """A server that can run Gemini CLI as the packet agent (tests fake what would run)."""
    monkeypatch.setattr(gemini_agent, "unavailable", lambda environ=None: "")


@pytest.fixture(autouse=True)
def no_real_ai(monkeypatch):
    """Keep every test off real AI models: --llm auto is the default, and this machine may have
    a signed-in CLI or a key in its environment. A routed call fails unless a test fakes it."""

    def refuse(spec, prompt, web):
        raise llm.LLMError(f"tests never call a real AI ({spec.id})")

    def refuse_decision(spec, state, questions):
        raise llm.LLMError(f"tests never call a real AI ({spec.id})")

    def key_accepted(request, timeout=None):  # saving a key checks it: Anthropic accepts it
        return io.BytesIO(b'{"data": []}')

    monkeypatch.setattr(accounts, "urlopen", key_accepted)
    for name in list(ai_adapters.ADAPTERS):
        monkeypatch.setitem(ai_adapters.ADAPTERS, name, refuse)
    for name in list(ai_adapters.DECIDERS):
        monkeypatch.setitem(ai_adapters.DECIDERS, name, refuse_decision)
    for var in (*llm.API_KEY_VARS, "JOB_PIPELINE_AI_MODELS", "JOB_PIPELINE_AI_LEDGER"):
        monkeypatch.delenv(var, raising=False)
    # model-backends would reach the real providers from Node, past the fakes above: these tests
    # run the direct path a server without Node or model-backends takes. Tests of the
    # model-backends path turn it back on (the model_backends_on fixture).
    monkeypatch.setenv(model_backends.SWITCH_VAR, "off")


@pytest.fixture(autouse=True)
def links_open(monkeypatch):
    """Have every job's link open its posting, so no scan or discovery test asks the made-up
    sites its jobs link to. A test of dead links fakes link_check.problem itself."""
    monkeypatch.setattr(link_check, "problem", lambda job, *, listed=False: "")


@pytest.fixture
def posting_read(monkeypatch):
    """Have the packet handlers read every job's posting, for tests that call them without
    read_posting: with no posting they write nothing."""
    find = packet_api._posting_text
    monkeypatch.setattr(
        packet_api,
        "_posting_text",
        lambda body, row, folder, read: find(body, row, folder, read or (lambda row: "A posting.")),
    )


@pytest.fixture
def no_proxy(monkeypatch):
    """The HTTP helpers without any proxy the developer's machine has."""
    from job_pipeline import http

    monkeypatch.setattr("urllib.request.getproxies", dict)
    http._opener.cache_clear()
    yield
    http._opener.cache_clear()


@pytest.fixture
def localhost_is_public(monkeypatch, no_proxy):
    """Let the HTTP helpers and the link check ask a test's own server on localhost, which
    they refuse (addresses.py)."""
    from job_pipeline import addresses

    monkeypatch.setattr(addresses, "is_public_ip", lambda ip: ip == "127.0.0.1")
    monkeypatch.setattr(addresses, "is_public_url", lambda url: True)
    monkeypatch.setattr(link_check, "is_public_url", lambda url: True)


@pytest.fixture
def local_site_is_public(monkeypatch, no_proxy):
    """Let the browser agent's browser open a test's own server on this computer, under either of
    its names, which browser_proxy refuses."""
    from job_pipeline import addresses

    monkeypatch.setattr(addresses, "is_public_ip", lambda ip: ip in ("127.0.0.1", "::1"))
    monkeypatch.setattr(addresses, "is_public_url", lambda url: True)


@pytest.fixture
def model_backends_on(monkeypatch):
    """Route through model-backends, as a server with Node and the package installed does.
    Skipped where Node or the package isn't installed (`npm ci`)."""
    monkeypatch.delenv(model_backends.SWITCH_VAR, raising=False)
    if not model_backends.available():
        pytest.skip("model-backends isn't installed here: run `npm ci` (Node 24+)")


class FakeBridge:
    """Stands in for the Node bridge (model_backends.call), so a test of the model-backends path
    needs neither Node nor the package, and no real key. `handlers` maps an action to a function
    of the request's fields that returns the reply's fields (or raises ModelBackendsError);
    `calls` is every (action, fields) the app sent. The defaults answer as model-backends does
    for a key's shape and for a key it accepts. A `run` on a backend with no model is refused, as
    model-backends' checkBackend does."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.handlers: dict = {
            "validate_key": self._validate_key,
            "check_key": lambda **kw: {"status": "accepted"},
            "user_env": self._user_env,
        }

    @staticmethod
    def _validate_key(provider, key, **kw):
        wanted = accounts.provider(provider)
        if not wanted.pattern.fullmatch(key.strip()):
            raise model_backends.ModelBackendsError(
                "wrong_key", f"That isn't {wanted.label} key: make one at {wanted.key_url}"
            )
        return {"key": key.strip()}

    @staticmethod
    def _user_env(openrouterKey="", **kw):
        out = {}
        if openrouterKey:
            out["openrouterClaude"] = {
                "ANTHROPIC_BASE_URL": "https://openrouter.ai/api",
                "ANTHROPIC_AUTH_TOKEN": openrouterKey,
                "ANTHROPIC_API_KEY": "",
            }
        return out

    def __call__(self, action, *, timeout=60.0, env=None, **payload):
        self.calls.append((action, payload))
        if action == "run" and not any(b["model"] for b in payload["connections"]["backends"]):
            raise model_backends.ModelBackendsError("unavailable", "No backend is available")
        handler = self.handlers.get(action)
        if handler is None:
            raise model_backends.ModelBackendsError("unavailable", f"no fake for {action}")
        return {"ok": True, **handler(**payload)}

    def sent(self, action):
        return [payload for name, payload in self.calls if name == action]


@pytest.fixture
def fake_bridge(monkeypatch):
    """The model-backends path with the Node bridge faked (see FakeBridge): runs anywhere, with
    no Node and no network. The tests that run the real bridge use model_backends_on."""
    monkeypatch.delenv(model_backends.SWITCH_VAR, raising=False)
    bridge = FakeBridge()
    monkeypatch.setattr(model_backends, "available", lambda: True)
    monkeypatch.setattr(model_backends, "call", bridge)
    return bridge


@pytest.fixture(autouse=True)
def cheap_password_hashes(request, monkeypatch):
    """Hash passwords at a token scrypt cost: at the real one (about 50 ms a hash) the sign-in
    tests spent most of their time hashing. A hash still records its cost, so checking it works
    the same. Tests marked real_password_hashes keep the real cost."""
    if not request.node.get_closest_marker("real_password_hashes"):
        monkeypatch.setattr(users, "SCRYPT_N", 2**4)


@pytest.fixture(autouse=True)
def prompt_server_shutdown(monkeypatch):
    """Have a test server's shutdown() wake its serve_forever loop instead of waiting out the
    loop's poll interval (up to 0.5 s; the ui tests' 0.05 s, over 500 of them, was 25 s): it
    sets the loop's stop flag as shutdown() does, then connects once so the loop's wait ends."""
    real = socketserver.BaseServer.shutdown

    def shutdown(self):
        address = getattr(self, "server_address", None)
        if getattr(self, "address_family", None) not in (socket.AF_INET, socket.AF_INET6):
            return real(self)
        self._BaseServer__shutdown_request = True  # what shutdown() itself sets first
        host, port = address[0], address[1]
        host = {"": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
        with contextlib.suppress(OSError), socket.create_connection((host, port), timeout=1):
            pass
        return real(self)

    monkeypatch.setattr(socketserver.BaseServer, "shutdown", shutdown)


@pytest.fixture(autouse=True)
def unsynced_databases(monkeypatch):
    """Open every SQLite database with synchronous=OFF: tests' databases are thrown away, so
    they needn't wait for each commit to reach the disk (a third of the database-heavy tests'
    time on Linux, more where syncing is slower, as on Windows). Locking, transactions and
    errors work as before: one the pragma meets (a file that isn't a database, a database
    locked mid-change) is left for the code under test to meet."""
    real = sqlite3.connect

    def connect(*args, **kwargs):
        conn = real(*args, **kwargs)
        with contextlib.suppress(sqlite3.Error):  # a file that isn't a database fails later
            conn.execute("PRAGMA synchronous=OFF")
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)


@pytest.fixture(autouse=True)
def no_real_exporters(monkeypatch):
    """Keep every test from starting LibreOffice or Word: with no exporter the one-page check
    is skipped, as on a machine without one. A test that wants the check fakes pages.EXPORTERS."""
    monkeypatch.setattr(pages, "EXPORTERS", {})


BROWSER_TIMEOUT = 180  # seconds one browser test may take, setup and teardown included
BROWSER_FIXTURES = {"browser", "page"}
NESTED_PYTEST_HELPERS = {"_run_isolated_pytest"}  # test_ui.py's: runs pytest in a subprocess


@pytest.hookimpl(tryfirst=True)  # before -m picks tests by the markers added here
def pytest_collection_modifyitems(items):
    """Give each browser test a time limit (pytest-timeout), so a Playwright action or wait
    that never returns, as a native drag in headless Chrome on macOS did, fails that test
    instead of hanging the suite. Playwright's own timeouts don't cover a wedged browser. On
    Windows, which has no SIGALRM, the limit ends the run with each thread's stack instead.

    Also mark the kinds of slow test, so `-m "not browser and not node and not nested_pytest"`
    runs the quick rest (see AGENTS.md): browser, a test that starts a browser (Playwright);
    node, one that starts Node (the page harnesses, the real model-backends bridge);
    nested_pytest, one that runs pytest itself in a subprocess."""
    for item in items:
        if BROWSER_FIXTURES & set(item.fixturenames) and not item.get_closest_marker("timeout"):
            item.add_marker(pytest.mark.timeout(BROWSER_TIMEOUT))
        if _starts_a_browser(item):
            item.add_marker(pytest.mark.browser)
        if item.path.name.endswith("_js.py") or "model_backends_on" in item.fixturenames:
            item.add_marker(pytest.mark.node)
        if _runs_pytest(getattr(item, "function", None)):
            item.add_marker(pytest.mark.nested_pytest)


def _starts_a_browser(item) -> bool:
    if item.path.name.endswith("_browser.py"):
        return True
    defs = getattr(getattr(item, "_fixtureinfo", None), "name2fixturedefs", {})
    for name in BROWSER_FIXTURES & set(item.fixturenames):
        func = defs[name][-1].func if defs.get(name) else None
        if func is not None and "playwright" in _code_text(func):
            return True
    return False


def _code_text(func) -> str:
    try:
        return inspect.getsource(func)
    except (OSError, TypeError):
        return ""


def _runs_pytest(func, depth: int = 2) -> bool:
    """Whether func calls a NESTED_PYTEST_HELPERS helper, itself or through a function of its
    module that it calls (as one test that runs two others does)."""
    code = getattr(func, "__code__", None)
    if code is None:
        return False
    if NESTED_PYTEST_HELPERS & set(code.co_names):
        return True
    if depth <= 1:
        return False
    names = func.__globals__
    return any(
        _runs_pytest(names.get(n), depth - 1) for n in code.co_names if callable(names.get(n))
    )


def _fail_if_required(report) -> None:
    """Turn a browser test's skip into a failure where REQUIRE_BROWSER is set, as CI's browser
    job sets it: a browser that doesn't start there must not pass for tests that ran."""
    if os.environ.get("REQUIRE_BROWSER"):
        why = report.longrepr[2] if isinstance(report.longrepr, tuple) else report.longrepr
        report.outcome = "failed"
        report.longrepr = f"REQUIRE_BROWSER is set, but this was skipped: {why}"


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector):
    """A browser test file that skips itself whole (no Playwright) has no tests to mark."""
    outcome = yield
    report = outcome.get_result()
    if report.skipped and collector.path.name.endswith("_browser.py"):
        _fail_if_required(report)


TRACE_DIR = Path(__file__).resolve().parent.parent / "test-traces"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """When a browser test fails, save its Playwright trace and print where it went."""
    outcome = yield
    report = outcome.get_result()
    if report.skipped and item.get_closest_marker("browser"):
        _fail_if_required(report)
    tracer = getattr(item, "browser_tracer", None)
    if call.when in ("setup", "call") and report.failed and tracer is not None:
        name = re.sub(r"[^\w.-]+", "_", item.nodeid)
        for path in tracer.save(TRACE_DIR / name):
            report.sections.append(("Playwright trace", f"{path}  (view: playwright show-trace)"))


@pytest.fixture
def make_link():
    """make_link(link, target): a symbolic link, or a skip where this account can't make one
    (Windows without the privilege)."""

    def make(link: Path, target: Path) -> Path:
        try:
            link.symlink_to(target, target_is_directory=target.is_dir())
        except (OSError, NotImplementedError):
            pytest.skip("symlinks can't be made here")
        return link

    return make
