import io
import re
from pathlib import Path

import pytest

from job_pipeline import accounts, ai_adapters, cli, llm, pages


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
        "JOB_PIPELINE_APPLICATIONS",
        "JOB_PIPELINE_APPLICANT",
        "JOB_PIPELINE_BROWSER",
        "JOB_PIPELINE_BROWSER_PROFILE",
        "JOB_PIPELINE_PROFILES",
        "JOB_PIPELINE_RUNS",
        "JOB_PIPELINE_ONBOARDING",
        "JOB_PIPELINE_PRIVATE",
        "AI_ALLOWED_EMAILS",
        "JOB_PIPELINE_SECRET_KEY",
        "JOB_PIPELINE_OWN_AI_KEY",
        "JOB_PIPELINE_OWN_AI_CAP",
        "AUTH_PROVIDER",
        "SIGN_UP",
        "OWNER_EMAIL",
    ):
        monkeypatch.delenv(var, raising=False)
    return root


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
    for var in (
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "JOB_PIPELINE_AI_MODELS",
        "JOB_PIPELINE_AI_LEDGER",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def no_real_exporters(monkeypatch):
    """Keep every test from starting LibreOffice or Word: with no exporter the one-page check
    is skipped, as on a machine without one. A test that wants the check fakes pages.EXPORTERS."""
    monkeypatch.setattr(pages, "EXPORTERS", {})


BROWSER_TIMEOUT = 180  # seconds one browser test may take, setup and teardown included
BROWSER_FIXTURES = {"browser", "page"}


def pytest_collection_modifyitems(items):
    """Give each browser test a time limit (pytest-timeout), so a Playwright action or wait
    that never returns, as a native drag in headless Chrome on macOS did, fails that test
    instead of hanging the suite. Playwright's own timeouts don't cover a wedged browser. On
    Windows, which has no SIGALRM, the limit ends the run with each thread's stack instead."""
    for item in items:
        if BROWSER_FIXTURES & set(item.fixturenames) and not item.get_closest_marker("timeout"):
            item.add_marker(pytest.mark.timeout(BROWSER_TIMEOUT))


TRACE_DIR = Path(__file__).resolve().parent.parent / "test-traces"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """When a browser test fails, save its Playwright trace and print where it went."""
    outcome = yield
    report = outcome.get_result()
    tracer = getattr(item, "browser_tracer", None)
    if call.when in ("setup", "call") and report.failed and tracer is not None:
        name = re.sub(r"[^\w.-]+", "_", item.nodeid)
        for path in tracer.save(TRACE_DIR / name):
            report.sections.append(("Playwright trace", f"{path}  (view: playwright show-trace)"))
