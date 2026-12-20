"""Checks of bring-your-own AI against the real providers: opt-in, never part of a normal run.

test_accounts.py and test_router.py fake every provider call from the providers' docs. These
make the real requests, to pin what the providers actually do:

- each provider refuses a made-up key, with the status check_key reads as a refusal (Gemini's
  is 400), and OpenRouter refuses a made-up sign-in code
- OpenRouter lists every model id the apply agent (accounts.OPENROUTER_AGENT_MODELS) and the
  router's OpenRouter backends use, at the web search price ai_models.yaml charges
- the endpoints Claude Code (OPENROUTER_ANTHROPIC_URL + /v1/messages) and the decision models
  call exist (they answer 401 to no key, not 404)

They send no real key unless you give one. With a key in LIVE_<VAR> (LIVE_ANTHROPIC_API_KEY,
LIVE_OPENAI_API_KEY, LIVE_GEMINI_API_KEY, LIVE_OPENROUTER_API_KEY, LIVE_DEEPSEEK_API_KEY and the
like), its provider's key check must accept it, and with LIVE_OPENROUTER_API_KEY each
OpenRouter text model answers a tiny prompt (one with a web search), reporting what it billed: a
few cents in all. Run them with:

    JOB_PIPELINE_LIVE_PROVIDERS=1 uv run python -m pytest tests/test_live_providers.py -v

What these can't cover: a person signing in to OpenRouter in a browser, and a full apply run;
docs/DEPLOY.md's "Checking bring-your-own AI" lists those steps.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from job_pipeline import accounts, ai_adapters, llm, router

pytestmark = pytest.mark.skipif(
    not os.environ.get("JOB_PIPELINE_LIVE_PROVIDERS"),
    reason="calls the real AI providers: set JOB_PIPELINE_LIVE_PROVIDERS=1",
)


@pytest.fixture(autouse=True)
def real_key_checks(monkeypatch):
    """Undo conftest's no_real_ai for the key checks: these are the real requests."""
    monkeypatch.setattr(accounts, "urlopen", urlopen)


MADE_UP = {  # each matches its provider's pattern, and no provider issued it
    "anthropic": "sk-ant-api03-" + "x" * 90,
    "openrouter": "sk-or-v1-" + "0" * 64,
    "openai": "sk-proj-" + "x" * 60,
    "gemini": "AIza" + "x" * 35,
    "deepseek": "sk-" + "0" * 32,
    "groq": "gsk_" + "x" * 52,
    "xai": "xai-" + "x" * 80,
    "mistral": "x" * 32,
}
MODELS_URL = "https://openrouter.ai/api/v1/models"
REAL_ADAPTERS = dict(ai_adapters.ADAPTERS)  # read before conftest's no_real_ai swaps them out
REAL_DECIDERS = dict(ai_adapters.DECIDERS)


def status(url: str, body: bytes = b"{}") -> int:
    request = Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=30) as reply:
            return reply.status
    except HTTPError as e:
        return e.code


@pytest.fixture(scope="module")
def listed() -> dict[str, dict]:
    with urlopen(MODELS_URL, timeout=30) as reply:
        return {m["id"]: m for m in json.load(reply)["data"]}


def openrouter_backends():
    return [
        b
        for b in router.load_config().backends
        if b.account == "openrouter" and b.adapter == "openai"
    ]


def test_made_up_keys_cover_every_provider():
    assert set(MADE_UP) == set(accounts.PROVIDERS)
    for pid, key in MADE_UP.items():
        assert accounts.PROVIDERS[pid].pattern.fullmatch(key), pid


@pytest.mark.parametrize("pid", sorted(MADE_UP))
def test_each_provider_refuses_a_made_up_key_by_name(pid):
    label = accounts.PROVIDERS[pid].label
    with pytest.raises(accounts.CredentialError, match=f"{label} refused that key"):
        accounts.check_key(MADE_UP[pid], pid)


@pytest.mark.parametrize("pid", sorted(MADE_UP))
def test_each_provider_accepts_a_real_key(pid):
    key = os.environ.get(f"LIVE_{accounts.PROVIDERS[pid].env}", "").strip()
    if not key:
        pytest.skip(f"set LIVE_{accounts.PROVIDERS[pid].env} to check a real key")
    assert accounts.check_key(key, pid) is True


def test_openrouter_refuses_a_made_up_sign_in_code():
    with pytest.raises(accounts.CredentialError, match="OpenRouter refused the sign-in"):
        accounts.exchange_code("made-up-code", "v" * 64)


def test_openrouter_lists_every_model_the_agent_uses(listed):
    for variable, model in accounts.OPENROUTER_AGENT_MODELS.items():
        assert model in listed, f"{variable}={model} isn't on OpenRouter"


def test_openrouter_lists_every_router_model_at_the_search_price_charged(listed):
    assert openrouter_backends()
    for b in openrouter_backends():
        assert b.model in listed, f"{b.id}: {b.model} isn't on OpenRouter"
        pricing = listed[b.model]["pricing"]
        assert float(pricing["prompt"]) * 1e6 == pytest.approx(b.price_input, rel=0.01), b.id
        assert float(pricing["completion"]) * 1e6 == pytest.approx(b.price_output, rel=0.01), b.id
        assert float(pricing.get("web_search") or 0) == pytest.approx(b.price_search), b.id


def test_the_endpoints_claude_code_and_the_decision_models_call_exist():
    assert status(f"{llm.OPENROUTER_ANTHROPIC_URL}/v1/messages") == 401
    deciders = [b for b in router.load_config().backends if b.adapter == "decisions"]
    for b in deciders:
        assert status(f"{b.base_url.rstrip('/')}/decisions") == 401, b.id


@pytest.fixture
def openrouter_key() -> str:
    key = os.environ.get("LIVE_OPENROUTER_API_KEY", "").strip()
    if not key:
        pytest.skip("set LIVE_OPENROUTER_API_KEY to run OpenRouter's models")
    return key


@pytest.mark.parametrize("backend", openrouter_backends(), ids=lambda b: b.id)
def test_each_openrouter_model_answers_and_says_what_it_billed(backend, openrouter_key):
    spec = replace(backend, key=openrouter_key)
    out = ai_adapters.run_openai(spec, "Reply with the single word: ok", web=False)
    assert "ok" in out.lower()
    assert out.usd is not None and out.usd > 0


def test_an_openrouter_model_searches_the_web(openrouter_key):
    backend = min(openrouter_backends(), key=lambda b: b.price_output)
    spec = replace(backend, key=openrouter_key)
    out = ai_adapters.run_openai(
        spec, "Search the web: what is the domain of OpenRouter's website? One line.", web=True
    )
    assert "openrouter.ai" in out.lower()
    assert out.usd is not None and out.usd >= backend.price_search * 0.5


def test_an_account_on_openrouter_alone_classifies_and_suggests_companies(
    openrouter_key, monkeypatch, tmp_path
):
    # The router as a scan and the survey's company suggestion use it, on the key alone: its
    # decision models pick the backend, and a web task searches.
    for name, run in REAL_ADAPTERS.items():
        monkeypatch.setitem(ai_adapters.ADAPTERS, name, run)
    for name, run in REAL_DECIDERS.items():
        monkeypatch.setitem(ai_adapters.DECIDERS, name, run)
    own = {"OPENROUTER_API_KEY": openrouter_key}
    r = router.Router.load(ledger=tmp_path / "usage.jsonl", own=own)
    assert {b.account for b in r.backends} == {"openrouter"} and r.deciders
    titles = json.dumps(["Machine Learning Engineer", "Line Cook", "Forward Deployed Engineer"])
    out = r.run(
        "Which of these job titles are early-career AI/ML or forward-deployed roles? Reply with "
        f"a JSON array of the matching titles only.\n{titles}",
        task="classify",
    )
    assert "Line Cook" not in out and "Machine Learning Engineer" in out
    out = r.run(
        "Search the web and name two companies that hire forward-deployed engineers, as a JSON "
        "array of names.",
        web=True,
        task="suggest_companies",
    )
    assert out.strip()
    print("calls", r.calls, "decisions", r.decisions, "failures", r.failures)
    assert sum(r.decisions.values()) >= 1, f"no decision model answered: {r.failures}"
