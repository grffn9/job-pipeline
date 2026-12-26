import io
import json
import math
import sys
import types
import urllib.error
from dataclasses import replace

import pytest

from job_pipeline import ai_adapters, ai_usage, file_lock, llm, router
from job_pipeline.ai_adapters import Answers, LimitError, MissingError, Reply
from job_pipeline.router import BackendSpec, Router, Task

TASKS = {
    "classify": Task("classify", cost_weight=1.5),
    "read_posting": Task("read_posting", untrusted=True, cost_weight=0.5),
    "suggest_companies": Task("suggest_companies", web=True, cost_weight=0.3),
}


def api(bid, skill=8, price=0.0, web=True, sandboxed=True, key="KEY_A", **kw):
    skills = kw.pop("skills", {t: skill for t in TASKS})
    return BackendSpec(id=bid, adapter="fake", label=bid, model=bid, api_key_env=key, web=web,
                       sandboxed=sandboxed, price_output=price, skills=skills, **kw)  # fmt: skip


class Script:
    """A fake adapter: each backend id answers with its reply, or raises its error."""

    def __init__(self, **outcomes):
        self.outcomes, self.calls = outcomes, []

    def __call__(self, spec, prompt, web):
        self.calls.append((spec.id, web))
        out = self.outcomes.get(spec.id, '{"ok": true}')
        if isinstance(out, Exception):
            raise out
        return out


@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setenv("KEY_A", "a")
    monkeypatch.setenv("KEY_B", "b")


def make(backends, script, fallbacks=3):
    return Router(TASKS, backends, fallbacks, adapters={"fake": script})


# ---------------------------------------------------------------- the bundled config


def test_the_bundled_model_list_loads_and_covers_every_task_the_prompts_use():
    c = router.load_config()
    assert set(c.tasks) == {"classify", "enrich", "read_posting", "suggest_titles",
                            "suggest_companies", "draft_commute", "scan_site",
                            "find_board", "mission", "fit", "stability",
                            "company_culture"}  # fmt: skip
    assert c.max_fallbacks == 3 and c.deciders == ("decide-jev", "decide-microsoft")
    for name, task in c.tasks.items():
        able = [b for b in c.backends if name in b.skills and (b.web or not task.web)]
        assert any(b.adapter != "cli" for b in able), f"no API backend can do {name}"
        assert task.about, f"{name} has nothing for the decision model to read"
    adapters = {b.adapter for b in c.backends}
    assert adapters == {"cli", "anthropic", "gemini", "openai", "decisions"}


def test_with_no_key_and_no_cli_a_task_says_what_to_set(monkeypatch):
    monkeypatch.setattr(router.shutil, "which", lambda name: None)
    monkeypatch.setattr(router, "_find_gemini", lambda: None)
    with pytest.raises(llm.LLMError) as e:
        Router.load().run("p", web=True, task="suggest_companies")
    message = str(e.value)
    assert "suggest_companies (it searches the web)" in message
    assert "ANTHROPIC_API_KEY or OPENROUTER_API_KEY in .env" in message
    assert "OPENAI_API_KEY" not in message and "GEMINI_API_KEY" not in message  # no web search
    assert "claude or copilot CLI" in message


def test_with_a_claude_key_the_web_tasks_go_to_the_claude_api(monkeypatch):
    monkeypatch.setattr(router.shutil, "which", lambda name: None)
    monkeypatch.setattr(router, "_find_gemini", lambda: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    r = Router.load()
    assert r.ranked("suggest_companies", web=True)[0].id == "claude-api-opus-5-5"
    assert r.ranked("classify")[0].id == "claude-api-sonnet-5-5"  # bulk: price counts more


def test_a_model_list_of_your_own_is_read_from_the_environment(tmp_path, monkeypatch):
    path = tmp_path / "mine.yaml"
    path.write_text(
        "tasks: {classify: {}}\n"
        "backends:\n"
        "  - {id: mine, adapter: openai, baseUrl: 'http://h/v1', model: '${MY_MODEL:-m1}',\n"
        "     apiKeyEnv: MY_KEY, skills: {classify: 5}}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("JOB_PIPELINE_AI_MODELS", str(path))
    backends = router.load_config().backends
    assert backends[0].model == "m1" and backends[0].api_key_env == "MY_KEY"
    monkeypatch.setenv("MY_MODEL", "m2")
    assert router.load_config().backends[0].model == "m2"


@pytest.mark.parametrize(
    "backend, error",
    [
        ("{id: x, adapter: telepathy, skills: {}}", "unknown adapter"),
        ("{id: x, adapter: cli, cli: bard, skills: {}}", "copilot, gemini or claude"),
        ("{id: x, adapter: gemini, model: g, skills: {}}", "apiKeyEnv"),
        ("{id: x, adapter: openai, model: g, apiKeyEnv: K, skills: {}}", "baseUrl"),
        ("{id: x, adapter: gemini, model: g, apiKeyEnv: K, skills: {dance: 3}}", "unknown dance"),
        ("{id: x, adapter: gemini, model: g, apiKeyEnv: K, skills: {classify: high}}", "number"),
        (
            "{id: x, adapter: decisions, model: d, apiKeyEnv: K, baseUrl: u,"
            " skills: {classify: 1}}",
            "takes no skills",
        ),
    ],
)
def test_a_bad_model_list_is_refused_with_the_reason(tmp_path, backend, error):
    path = tmp_path / "bad.yaml"
    path.write_text(f"tasks: {{classify: {{}}}}\nbackends: [{backend}]\n", encoding="utf-8")
    with pytest.raises(llm.LLMError, match=error):
        router.load_config(path)


def test_auto_takes_no_model_and_anything_else_is_a_cli_chain():
    assert isinstance(router.backend_for("auto"), Router)
    assert isinstance(router.backend_for("copilot,claude"), llm.Chain)
    with pytest.raises(llm.LLMError, match="drop it for --llm auto"):
        router.backend_for("auto", "opus")


# ---------------------------------------------------------------- choosing and falling over


def test_the_best_scoring_backend_runs_first(keys):
    script = Script()
    r = make([api("cheap", skill=7), api("best", skill=9), api("pricey", skill=9, price=50)],
             script)  # fmt: skip
    assert r.run("p", task="classify") == '{"ok": true}'
    assert script.calls == [("best", False)]
    assert [b.id for b in r.ranked("classify")] == ["best", "cheap", "pricey"]


def test_backends_without_a_key_web_search_or_sandbox_are_left_out(keys):
    r = make(
        [
            api("no-key", skill=10, key="UNSET_KEY"),
            api("no-web", skill=10, web=False),
            api("loose", skill=10, sandboxed=False),
            api("fits", skill=5),
        ],
        Script(),
    )
    assert [b.id for b in r.ranked("suggest_companies", web=True)] == ["loose", "fits"]
    assert [b.id for b in r.ranked("read_posting")] == ["no-web", "fits"]
    assert [b.id for b in r.ranked("classify")] == ["no-web", "loose", "fits"]


def test_a_failure_moves_the_task_to_the_next_backend(keys):
    script = Script(first=llm.LLMError("HTTP 500"), second="no json here")
    r = make([api("first", 9), api("second", 8), api("third", 7)], script)
    assert r.run("p", task="classify") == '{"ok": true}'
    assert [c[0] for c in script.calls] == ["first", "second", "third"]
    assert r.usage() == "first 1 calls (1 failed), second 1 calls (1 failed), third 1 calls"


def test_limits_and_missing_backends_never_use_up_the_fallbacks(keys):
    script = Script(a=LimitError("429"), b=MissingError("gone"), c=llm.LLMError("500"))
    backends = [api(x, 9 - i, account=x) for i, x in enumerate("abcd")]
    r = make(backends, script, fallbacks=1)
    assert r.run("p", task="classify") == '{"ok": true}'
    assert [c[0] for c in script.calls] == ["a", "b", "c", "d"]
    assert "b" not in [s.id for s in r.ranked("classify")]  # missing for the rest of the run


def test_repeated_failures_stop_after_max_fallbacks(keys):
    script = Script(**{x: llm.LLMError(f"{x} broke") for x in "abc"})
    r = make([api("a", 9), api("b", 8), api("c", 7)], script, fallbacks=1)
    with pytest.raises(llm.LLMError, match="every AI model failed at classify: a: a broke"):
        r.run("p", task="classify")
    assert [c[0] for c in script.calls] == ["a", "b"]


def test_the_prompt_functions_name_their_task(keys):
    script = Script(only='[{"name": "Acme", "why": "fits", "type": "", "careers": ""}]')
    r = make([api("only", 9)], script)
    companies = llm.suggest_companies(["Finance"], ["Analyst"], r, limit=1)
    assert companies[0]["name"] == "Acme" and script.calls == [("only", True)]
    with pytest.raises(llm.LLMError, match="needs the task's name"):
        r.run("p")


def test_a_web_task_falls_back_to_what_a_model_knows_only_after_every_searching_one(keys):
    recall = frozenset({"suggest_companies"})
    script = Script(search=LimitError("429"), knows='{"ok": 1}')
    r = make([api("knows", 10, web=False, recall=recall, account="k"),
              api("search", 5, account="s")], script)  # fmt: skip
    assert [b.id for b in r.ranked("suggest_companies")] == ["search", "knows"]
    out = r.run("p", task="suggest_companies")
    assert isinstance(out, ai_adapters.Recalled) and script.calls == [
        ("search", True), ("knows", False)]  # fmt: skip


def test_a_decision_model_cant_put_a_model_that_cant_search_first(keys):
    recall = frozenset({"suggest_companies"})
    r = make([api("a"), api("b"), api("knows", 10, web=False, recall=recall)], Script())
    seen = []
    r.deciders = [api("decider")]
    r.decide = {"fake": lambda d, state, q: seen.append(q["backend"]["criteria"]) or Answers()}
    r.run("p", task="suggest_companies")
    assert list(seen[0]) == ["a", "b"]


def test_a_limit_on_a_recalled_answer_pauses_the_whole_account(keys):
    recall = frozenset({"suggest_companies"})
    r = make([api("knows", web=False, recall=recall, account="k")],
             Script(knows=LimitError("429", 60)))  # fmt: skip
    with pytest.raises(llm.LLMError):
        r.run("p", task="suggest_companies")
    assert r.blocked(r.backends[0]).startswith("paused until")


@pytest.mark.parametrize("task", ["classify", "scan_site"])
def test_recall_takes_only_web_tasks_the_backend_has_a_skill_for(tmp_path, task):
    path = tmp_path / "models.yaml"
    path.write_text(
        "tasks: {classify: {}, scan_site: {web: true}}\n"
        "backends:\n  - {id: x, adapter: openai, baseUrl: 'https://x.example', model: m,"
        f" apiKeyEnv: K, recall: [{task}], skills: {{classify: 5}}}}\n",
        encoding="utf-8",
    )
    with pytest.raises(llm.LLMError, match="recall needs web tasks"):
        router.load_config(path)


@pytest.mark.parametrize("source, kept", [("greenhouse", "greenhouse"), ("llm", "none")])
def test_a_recalled_board_is_kept_only_when_it_can_be_probed(keys, source, kept):
    script = Script(knows=json.dumps({"source": source, "careers_url": "https://globex.com/jobs"}))
    r = Router(
        {"find_board": Task("find_board", web=True)},
        [api("knows", web=False, skills={"find_board": 5}, recall=frozenset({"find_board"}))],
        adapters={"fake": script},
    )
    assert llm.find_board("Globex", {}, r)["source"] == kept


# ---------------------------------------------------------------- adapters


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def fake_urlopen(monkeypatch, reply=None, status=None, error_body=b""):
    sent = []

    def urlopen(req, timeout):
        sent.append({"url": req.full_url, "headers": dict(req.header_items()),
                     "body": json.loads(req.data)})  # fmt: skip
        if status:
            raise urllib.error.HTTPError(req.full_url, status, "err", {}, io.BytesIO(error_body))
        return FakeResponse(json.dumps(reply).encode())

    monkeypatch.setattr(ai_adapters.urllib.request, "urlopen", urlopen)
    return sent


def spec(adapter, **kw):
    base = {"id": "t", "adapter": adapter, "label": "Test", "model": "m-1", "api_key_env": "T_KEY"}
    return BackendSpec(**(base | kw))


def test_gemini_sends_the_key_in_a_header_and_grounds_web_tasks(monkeypatch):
    monkeypatch.setenv("T_KEY", "g-secret")
    reply = {"candidates": [{"content": {"parts": [{"thought": True, "text": "hmm"},
                                                     {"text": '{"A": []}'}]}}]}  # fmt: skip
    sent = fake_urlopen(monkeypatch, reply)
    assert ai_adapters.run_gemini(spec("gemini", effort="low"), "p", web=True) == '{"A": []}'
    assert sent[0]["url"].endswith("/models/m-1:generateContent")
    assert "g-secret" not in sent[0]["url"]
    assert sent[0]["headers"]["X-goog-api-key"] == "g-secret"
    assert sent[0]["body"]["tools"] == [{"google_search": {}}]
    assert sent[0]["body"]["generationConfig"] == {"thinkingConfig": {"thinkingLevel": "low"}}


def test_openai_compatible_hosts_get_a_chat_completion(monkeypatch):
    monkeypatch.setenv("T_KEY", "o-secret")
    sent = fake_urlopen(monkeypatch, {"choices": [{"message": {"content": "[1]"}}]})
    out = ai_adapters.run_openai(spec("openai", base_url="https://h/v1/"), "p", web=False)
    assert out == "[1]" and sent[0]["url"] == "https://h/v1/chat/completions"
    assert sent[0]["headers"]["Authorization"] == "Bearer o-secret"
    with pytest.raises(llm.LLMError, match="no web search"):
        ai_adapters.run_openai(spec("openai", base_url="https://h/v1"), "p", web=True)


def test_openrouter_searches_the_web_through_its_web_plugin_and_keeps_no_data(monkeypatch):
    monkeypatch.setenv("T_KEY", "or-secret")
    sent = fake_urlopen(
        monkeypatch,
        {
            "choices": [{"message": {"content": "[1]"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        },
    )
    b = spec("openai", base_url="https://openrouter.ai/api/v1", web=True,
             extra_body={"provider": {"data_collection": "deny"}})  # fmt: skip
    out = ai_adapters.run_openai(b, "p", web=True)
    assert out == "[1]" and out.searches == 1
    assert sent[0]["body"]["plugins"] == [{"id": "web"}]
    assert sent[0]["body"]["provider"] == {"data_collection": "deny"}
    ai_adapters.run_openai(b, "p", web=False)
    assert "plugins" not in sent[1]["body"]


def test_a_reply_that_says_what_it_cost_is_billed_that(monkeypatch):
    # OpenRouter puts what it billed in every reply's usage.cost (its usage accounting docs,
    # 2026-11): web searches included, at whichever engine ran. That beats the price table.
    monkeypatch.setenv("T_KEY", "or-secret")
    usage = {"prompt_tokens": 1000, "completion_tokens": 100, "cost": 0.0123}
    fake_urlopen(monkeypatch, {"choices": [{"message": {"content": "[1]"}}], "usage": usage})
    b = spec("openai", base_url="https://openrouter.ai/api/v1", web=True,
             price_input=2, price_output=10, price_search=0.01)  # fmt: skip
    out = ai_adapters.run_openai(b, "p", web=True)
    assert out.usd == 0.0123 and b.cost(out) == 0.0123


def test_a_reply_without_a_cost_is_priced_from_the_table(monkeypatch):
    monkeypatch.setenv("T_KEY", "k")
    for usage in ({}, {"cost": None}, {"cost": "lots"}, {"cost": -1}, {"cost": True}):
        reply = {"choices": [{"message": {"content": "[1]"}}],
                 "usage": {"prompt_tokens": 1000, "completion_tokens": 100} | usage}  # fmt: skip
        fake_urlopen(monkeypatch, reply)
        b = spec("openai", base_url="https://h/v1", price_input=2, price_output=10)
        out = ai_adapters.run_openai(b, "p", web=False)
        assert out.usd is None and b.cost(out) == pytest.approx(0.003), usage


# OpenRouter's listed per-search price for each model's native web search (its /api/v1/models
# pricing.web_search, read 2026-12-07): its web plugin uses the provider's own search for
# Anthropic and Google models, not Exa's per-result price.
OPENROUTER_SEARCH_PRICES = {
    "anthropic/claude-sonnet-5.5": 0.01,
    "anthropic/claude-haiku-5.5": 0.01,
    "google/gemini-4-hydrogen": 0.014,
}


def test_openrouter_models_are_priced_at_its_listed_web_search_price():
    on_openrouter = {
        b.model: b.price_search
        for b in router.load_config().backends
        if b.account == "openrouter" and b.adapter == "openai"
    }
    assert on_openrouter == OPENROUTER_SEARCH_PRICES


def test_http_errors_say_what_happened_without_the_key(monkeypatch):
    monkeypatch.setenv("T_KEY", "o-secret")
    body = json.dumps({"error": {"message": "quota exceeded"}}).encode()
    fake_urlopen(monkeypatch, status=429, error_body=body)
    with pytest.raises(LimitError, match="quota exceeded") as e:
        ai_adapters.run_openai(spec("openai", base_url="https://h/v1"), "p", web=False)
    assert "o-secret" not in str(e.value)
    fake_urlopen(monkeypatch, status=401, error_body=b"bad key")
    with pytest.raises(llm.LLMError, match="refused its key"):
        ai_adapters.run_gemini(spec("gemini"), "p", web=False)


def test_an_unset_key_is_a_missing_backend(monkeypatch):
    monkeypatch.delenv("T_KEY", raising=False)
    with pytest.raises(MissingError, match="T_KEY is not set"):
        ai_adapters.run_gemini(spec("gemini"), "p", web=False)


class FakeAnthropic:
    """Plays anthropic.Anthropic: messages.stream returns the queued messages in turn."""

    replies: list = []
    requests: list = []

    def __init__(self, api_key, timeout):
        self.api_key = api_key
        self.messages = self

    def stream(self, **request):
        FakeAnthropic.requests.append(request)
        message = FakeAnthropic.replies.pop(0)

        class Stream:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get_final_message(self):
                return message

        return Stream()


def message(stop="end_turn", text='{"ok": 1}', category=None):
    blocks = [types.SimpleNamespace(type="server_tool_use"),
              types.SimpleNamespace(type="text", text=text)]  # fmt: skip
    details = types.SimpleNamespace(category=category) if category else None
    return types.SimpleNamespace(stop_reason=stop, content=blocks, stop_details=details)


def fake_sdk() -> types.ModuleType:
    """Stands in for the anthropic package: FakeAnthropic and the errors run_anthropic catches.
    The real SDK loads thousands of modules on its first import (84 s on one Windows run), and
    these tests replace its client anyway; tests/test_key_redaction.py runs the real one."""
    sdk = types.ModuleType("anthropic")
    sdk.Anthropic = FakeAnthropic
    sdk.APIStatusError = type("APIStatusError", (Exception,), {})
    sdk.APIConnectionError = type("APIConnectionError", (Exception,), {})
    for name in ("RateLimitError", "AuthenticationError", "PermissionDeniedError"):
        setattr(sdk, name, type(name, (sdk.APIStatusError,), {}))
    return sdk


@pytest.fixture
def claude(monkeypatch):
    monkeypatch.setenv("T_KEY", "sk-test")
    monkeypatch.setitem(sys.modules, "anthropic", fake_sdk())
    FakeAnthropic.replies, FakeAnthropic.requests = [], []
    return FakeAnthropic


def test_claude_api_searches_the_web_and_resumes_a_paused_turn(claude):
    claude.replies = [message("pause_turn", text=""), message()]
    out = ai_adapters.run_anthropic(spec("anthropic", effort="medium"), "p", web=True)
    assert out == '{"ok": 1}'
    first, second = claude.requests
    assert first["tools"] == [{"type": "web_search_20260209", "name": "web_search",
                               "max_uses": ai_adapters.WEB_SEARCHES}]  # fmt: skip
    assert first["output_config"] == {"effort": "medium"} and first["model"] == "m-1"
    assert [m["role"] for m in second["messages"]] == ["user", "assistant"]


def test_claude_api_without_web_sends_no_tools_and_a_refusal_fails_over(claude):
    claude.replies = [message("refusal", category="cyber")]
    with pytest.raises(llm.LLMError, match=r"declined the request \(cyber\)"):
        ai_adapters.run_anthropic(spec("anthropic"), "p", web=False)
    assert "tools" not in claude.requests[0]


def test_decision_models_must_be_deciders(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text(
        "router: {decisionBackends: [g]}\ntasks: {classify: {}}\n"
        "backends: [{id: g, adapter: gemini, model: g, apiKeyEnv: K, skills: {classify: 5}}]\n",
        encoding="utf-8",
    )
    with pytest.raises(llm.LLMError, match="not a decider"):
        router.load_config(path)


# ---------------------------------------------------------------- the decision model


JEV = BackendSpec(id="jev", adapter="decisions", label="Jev", model="typesafe/jev-1.14",
                  api_key_env="KEY_B", base_url="https://or/api/alpha",
                  extra_body={"provider": {"data_collection": "deny"}})  # fmt: skip
OTHER = BackendSpec(id="other", adapter="decisions", label="Other", model="m",
                    api_key_env="KEY_B", base_url="https://or/api/alpha")  # fmt: skip


class Decider:
    """A fake decision model: answers with picks in turn (an Exception raises)."""

    def __init__(self, *picks):
        self.picks, self.asked = list(picks), []

    def __call__(self, spec, state, questions):
        self.asked.append((spec.id, state, questions))
        pick = self.picks.pop(0)
        if isinstance(pick, Exception):
            raise pick
        return {"backend": {"type": "choice", "choice": pick, "confidence": 0.8}}


def decided(backends, decider, deciders=(JEV,), script=None, kinds=None):
    script = script or Script()
    r = Router(TASKS, [*backends, *deciders], adapters={"fake": script},
               deciders=tuple(d.id for d in deciders), decide={"decisions": decider},
               account_kinds=kinds or {})  # fmt: skip
    return r, script


def test_the_decision_model_picks_from_the_shortlist_and_the_rest_stay_fallbacks(keys):
    decider = Decider("cheap")
    script = Script(cheap=llm.LLMError("down"))
    r, _ = decided([api("best", 9), api("cheap", 7, account="sub")], decider, script=script,
                   kinds={"sub": "subscription"})  # fmt: skip
    assert r.run("Classify these titles: ...", task="classify") == '{"ok": true}'
    assert [c[0] for c in script.calls] == ["cheap", "best"]  # its pick first, then the scores
    _, state, questions = decider.asked[0]
    excerpt = "Classify these titles: ..."
    assert state == {"task": "classify", "about": "", "searchesTheWeb": False,
                     "promptCharacters": 26, "promptExcerpt": excerpt}  # fmt: skip
    options = questions["backend"]["criteria"]
    assert list(options) == ["best", "cheap"]
    assert "included in a subscription" in options["cheap"]
    assert "ranks it 2 of 2" in options["cheap"]
    assert "paid per token, $0 per million" in options["best"]
    assert r.decisions == {"classify": 1} and r.usage().startswith("jev 1 calls")


def test_a_pasted_posting_never_reaches_the_decision_model(keys):
    decider = Decider("b")
    r, _ = decided([api("a", 9), api("b", 8)], decider)
    r.run("SECRET pasted posting", task="read_posting")
    state = decider.asked[0][1]
    assert "promptExcerpt" not in state and "SECRET" not in json.dumps(decider.asked[0])


def test_a_bad_or_failed_decision_falls_back_to_the_next_decider_then_the_top_score(keys):
    decider = Decider(llm.LLMError("timeout"), "made-up-id")
    r, script = decided([api("a", 9), api("b", 8)], decider, deciders=(JEV, OTHER))
    r.run("p", task="classify")
    assert [a[0] for a in decider.asked] == ["jev", "other"]
    assert script.calls == [("a", False)] and r.decisions == {}
    assert r.failures == {"jev": 1, "other": 1}


def test_no_decision_without_a_key_or_with_one_candidate(keys, monkeypatch):
    decider = Decider("b")
    r, script = decided([api("a", 9)], decider)
    r.run("p", task="classify")
    assert decider.asked == [] and script.calls == [("a", False)]
    monkeypatch.delenv("KEY_B")
    r, script = decided([api("a", 9), api("b", 8)], decider)
    r.run("p", task="classify")
    assert decider.asked == [] and script.calls == [("a", False)]


def switched(backends, decider, provider="openrouter", script=None):
    """A router whose person switched to provider, others still connected; the decision model is
    OpenRouter's, as in the bundled list."""
    jev = replace(JEV, account="openrouter")
    r, script = decided(backends, decider, deciders=(jev,), script=script)
    r.adapters["anthropic"] = script
    r.preferred_provider = provider
    return r, script


def claude_api(bid, skill, **kw):
    return replace(api(bid, skill, account="claude-api", **kw), adapter="anthropic")


def openrouter_api(bid, skill, **kw):
    return api(bid, skill, account="openrouter", **kw)


def test_no_decision_is_bought_on_openrouter_after_switching_to_another_provider(keys):
    decider = Decider("claude-small")
    backends = [openrouter_api("other", 10), claude_api("claude-big", 8),
                claude_api("claude-small", 6)]  # fmt: skip
    r, script = switched(backends, decider, "anthropic")
    r.run("p", task="classify")
    assert decider.asked == [] and "jev" not in r.calls and r.decisions == {}
    assert script.calls == [("claude-big", False)]  # the best score of the one switched to


def test_nor_when_the_provider_switched_to_cant_take_the_task(keys):
    decider = Decider("cheap")
    r, script = switched([openrouter_api("best", 9), api("cheap", 8)], decider, "anthropic")
    r.run("p", task="classify")
    assert decider.asked == [] and script.calls == [("best", False)]


@pytest.mark.parametrize(
    "provider, asks", [("anthropic", False), ("openrouter", True), (None, True)]
)
def test_the_bundled_decision_models_follow_the_provider_an_account_chose(provider, asks):
    own = {"ANTHROPIC_API_KEY": "sk-ant-own", "OPENROUTER_API_KEY": "sk-or-own"}
    r = Router.load(own=own, own_provider=provider)
    script = Script()
    r.adapters = dict.fromkeys(ai_adapters.ADAPTERS, script)
    first = r.ranked("classify")[0].id
    decider = Decider(first)
    r.decide = {"decisions": decider}
    r.run("p", task="classify")
    assert [a[0] for a in decider.asked] == (["decide-jev"] if asks else [])
    assert script.calls == [(first, False)]


def test_without_a_switch_the_decision_model_chooses_among_every_provider(keys):
    decider = Decider("claude")
    backends = [openrouter_api("best", 9), claude_api("claude", 8)]
    r, script = switched(backends, decider, None)
    r.run("p", task="classify")
    assert list(decider.asked[0][2]["backend"]["criteria"]) == ["best", "claude"]
    assert script.calls == [("claude", False)] and r.decisions == {"classify": 1}


def test_the_decision_model_chooses_only_among_openrouters_after_switching_to_it(keys):
    decider = Decider("or-small")
    backends = [claude_api("claude", 10), openrouter_api("or-big", 8),
                openrouter_api("or-small", 6)]  # fmt: skip
    r, script = switched(backends, decider)
    r.run("p", task="classify")
    assert list(decider.asked[0][2]["backend"]["criteria"]) == ["or-big", "or-small"]
    assert script.calls == [("or-small", False)]


def test_a_decision_model_naming_another_provider_is_not_followed(keys):
    backends = [claude_api("claude", 10), openrouter_api("or-big", 8),
                openrouter_api("or-small", 6)]  # fmt: skip
    r, script = switched(backends, Decider("claude"))
    r.run("p", task="classify")
    assert script.calls == [("or-big", False)] and r.decisions == {}


def test_the_only_model_of_the_provider_switched_to_runs_without_a_decision(keys):
    decider = Decider("claude")
    r, script = switched([claude_api("claude", 10), openrouter_api("or", 6)], decider)
    r.run("p", task="classify")
    assert decider.asked == [] and script.calls == [("or", False)]


def test_other_providers_are_chosen_among_when_openrouter_cant_take_the_task(keys):
    decider = Decider("cheap")
    r, script = switched([claude_api("best", 10), api("cheap", 9)], decider)
    r.run("p", task="classify")
    assert list(decider.asked[0][2]["backend"]["criteria"]) == ["best", "cheap"]
    assert script.calls == [("cheap", False)]


def test_other_providers_are_the_fallback_when_the_one_switched_to_fails_or_is_paused(keys):
    script = Script(**{"claude-big": llm.LLMError("down"), "claude-small": LimitError("429")})
    backends = [api("best", 10), api("cheap", 9), claude_api("claude-big", 8),
                claude_api("claude-small", 6)]  # fmt: skip
    r, _ = switched(backends, Decider(), "anthropic", script)
    r.run("p", task="classify")
    assert [c[0] for c in script.calls] == ["claude-big", "claude-small", "best"]
    script.calls.clear()
    r.run("p", task="classify")  # its account is paused now
    assert script.calls == [("best", False)]


def test_a_long_prompt_reaches_the_decision_model_as_an_excerpt():
    text = "start " + "x" * 5000 + " end"
    cut = router.excerpt(text)
    assert len(cut) <= router.EXCERPT_CHARS and cut.startswith("start") and cut.endswith("end")


def test_decisions_go_to_openrouter_with_the_extra_body(monkeypatch):
    monkeypatch.setenv("KEY_B", "or-secret")
    reply = {"answers": {"backend": {"type": "choice", "choice": "a", "confidence": 0.9}}}
    sent = fake_urlopen(monkeypatch, reply)
    answers = ai_adapters.run_decision(JEV, {"task": "classify"}, {"backend": {}})
    assert answers["backend"]["choice"] == "a"
    assert sent[0]["url"] == "https://or/api/alpha/decisions"
    assert sent[0]["headers"]["Authorization"] == "Bearer or-secret"
    assert sent[0]["body"] == {
        "provider": {"data_collection": "deny"},
        "model": "typesafe/jev-1.14",
        "state": {"task": "classify"},
        "questions": {"backend": {}},
    }
    fake_urlopen(monkeypatch, {"usage": {}})
    with pytest.raises(llm.LLMError, match="sent no answers"):
        ai_adapters.run_decision(JEV, {}, {})


# ---------------------------------------------------------------- limits, pauses and budgets


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def limited(backends, script, ledger, limits=None, scoped=frozenset()):
    return Router(TASKS, backends, 3, adapters={"fake": script}, limits=limits or {},
                  model_scoped=scoped, ledger=ledger)  # fmt: skip


def test_a_limit_pauses_the_whole_account_for_every_run_sharing_the_ledger(keys, tmp_path):
    clock = Clock()
    path = tmp_path / "ai-usage.jsonl"
    backends = [api("opus", 9, account="claude"), api("haiku", 8, account="claude"),
                api("flash", 7, account="gemini")]  # fmt: skip
    script = Script(opus=LimitError("429 slow down", retry_after=120))
    r = limited(backends, script, ai_usage.Ledger(path, clock))
    assert r.run("p", task="classify") == '{"ok": true}'
    assert [c[0] for c in script.calls] == ["opus", "flash"]  # haiku shares the paused account
    other = limited(backends, Script(), ai_usage.Ledger(path, clock))  # another run, same file
    assert [b.id for b in other.ranked("classify")] == ["flash"]
    assert other.blocked(backends[1]).startswith("paused until ")
    clock.now += 121
    assert [b.id for b in other.ranked("classify")] == ["opus", "haiku", "flash"]
    assert "prompt" not in path.read_text(encoding="utf-8")  # numbers only, never a prompt


def test_a_limit_with_no_reset_time_pauses_for_an_hour(keys):
    clock = Clock()
    ledger = ai_usage.Ledger(None, clock)
    r = limited([api("a", 9, account="x"), api("b", 8, account="y")],
                Script(a=LimitError("quota")), ledger)  # fmt: skip
    r.run("p", task="classify")
    assert ledger.paused("x")["until"] == clock.now + ai_usage.DEFAULT_PAUSE


def test_a_model_scoped_account_pauses_only_the_model_that_hit_its_limit(keys):
    backends = [api("pro", 9, account="g"), api("lite", 8, account="g")]
    script = Script(pro=LimitError("pro quota reached"))
    r = limited(backends, script, ai_usage.Ledger(), scoped=frozenset({"g"}))
    r.run("p", task="classify")
    assert [c[0] for c in script.calls] == ["pro", "lite"]
    assert [b.id for b in r.ranked("classify")] == ["lite"]


def test_a_limit_hit_while_searching_pauses_only_web_calls(keys):
    clock = Clock()
    ledger = ai_usage.Ledger(None, clock)
    backends = [api("flash", 9, account="g"), api("lite", 8, account="g"),
                api("other", 7, account="o")]  # fmt: skip
    script = Script(flash=LimitError("429 quota", retry_after=600))
    r = limited(backends, script, ledger, scoped=frozenset({"g"}))
    r.run("p", task="suggest_companies")
    assert script.calls == [("flash", True), ("lite", True)]
    assert [b.id for b in r.ranked("suggest_companies")] == ["lite", "other"]
    assert [b.id for b in r.ranked("classify")] == ["flash", "lite", "other"]  # plain still runs
    assert r.blocked(backends[0], web=True).startswith("web search paused until ")
    assert r.blocked(backends[0]) == ""
    row = next(s for s in r.status() if s["id"] == "flash")
    assert row["ready"] and row["why"].startswith("ready, but web search paused until ")
    clock.now += 601
    assert [b.id for b in r.ranked("suggest_companies")] == ["flash", "lite", "other"]


def test_a_limit_on_a_plain_call_pauses_web_calls_too(keys):
    ledger = ai_usage.Ledger()
    backends = [api("opus", 9, account="claude"), api("flash", 7, account="g")]
    r = limited(backends, Script(opus=LimitError("429 slow down")), ledger)
    r.run("p", task="classify")
    assert [b.id for b in r.ranked("suggest_companies")] == ["flash"]
    assert not next(s for s in r.status() if s["id"] == "opus")["ready"]


def test_when_only_web_search_is_resting_the_error_says_so(keys):
    ledger = ai_usage.Ledger()
    ledger.pause("g" + router.WEB_PAUSE, 600, "HTTP 429")
    r = limited([api("flash", 9, account="g")], Script(), ledger)
    with pytest.raises(llm.LLMError, match=r"right now: flash web search paused until \d\d:\d\d"):
        r.run("p", task="suggest_companies")
    assert r.run("p", task="classify") == '{"ok": true}'


def test_spend_is_counted_and_an_account_at_its_budget_is_skipped(keys):
    clock = Clock()
    ledger = ai_usage.Ledger(None, clock)
    priced = api("paid", 9, price=20.0, account="claude", price_input=4.0, price_search=0.01)
    script = Script(paid=Reply.of('{"ok": 1}', 100_000, 10_000, searches=5))
    limits = {"claude": (ai_usage.Limit("month", 1.0),)}
    r = limited([priced, api("free", 5, account="g")], script, ledger, limits)
    r.run("p", task="classify")
    cost = 100_000 * 4 / 1e6 + 10_000 * 20 / 1e6 + 5 * 0.01  # 0.4 + 0.2 + 0.05
    assert ledger.spent("claude", 3600) == pytest.approx(cost)
    assert r.spent == pytest.approx(cost) and r.usage().endswith(f"about ${cost:.4f} spent")
    r.run("p", task="classify")  # 1.30 of 1.00 spent now
    assert r.blocked(priced) == "spent $1.30 of its $1 month budget"
    assert [b.id for b in r.ranked("classify")] == ["free"]
    clock.now += ai_usage.WINDOWS["month"] + 1  # the window rolls on
    assert [b.id for b in r.ranked("classify")] == ["paid", "free"]


@pytest.mark.parametrize("kind", [llm.LLMError, LimitError])
def test_a_failed_calls_spend_is_counted_and_the_next_model_answers(keys, kind):
    error = kind("ran out of output tokens")
    error.used = Reply.of("", 100_000, 10_000, searches=5)
    priced = api("paid", 9, price=20.0, account="claude", price_input=4.0, price_search=0.01)
    r = limited([priced, api("free", 5, account="g")], Script(paid=error), ai_usage.Ledger())
    assert r.run("p", task="classify") == '{"ok": true}'
    assert r.ledger.spent("claude", 3600) == pytest.approx(0.65) == r.spent
    assert r.failures == {"paid": 1}


def test_an_unreadable_answers_spend_is_counted_once(keys):
    script = Script(paid=Reply.of("no JSON here", 0, 100_000))
    r = limited([api("paid", 9, price=20.0, account="claude")], script, ai_usage.Ledger())
    with pytest.raises(llm.LLMError):
        r.run("p", task="classify")
    assert r.spent == pytest.approx(2.0)


def test_when_every_model_is_resting_the_error_says_why(keys):
    ledger = ai_usage.Ledger()
    ledger.pause("claude", 600, "HTTP 429")
    r = limited([api("opus", 9, account="claude")], Script(), ledger)
    with pytest.raises(llm.LLMError, match=r"right now: opus paused until \d\d:\d\d \(HTTP 429\)"):
        r.run("p", task="classify")


def test_decision_models_count_their_spend_and_rest_on_limits(keys):
    ledger = ai_usage.Ledger()
    jev = BackendSpec(id="jev", adapter="decisions", label="Jev", model="j", account="or",
                      api_key_env="KEY_B", base_url="u", price_input=0.042)  # fmt: skip
    answers = Answers({"backend": {"type": "choice", "choice": "b"}})
    answers.input_tokens = 1_000_000

    calls = []

    def decide(spec, state, questions):
        calls.append(spec.id)
        if len(calls) > 1:
            raise LimitError("HTTP 402: out of credit")
        return answers

    r = Router(TASKS, [api("a", 9, account="x"), api("b", 8, account="y"), jev],
               adapters={"fake": Script()}, deciders=("jev",), decide={"decisions": decide},
               ledger=ledger)  # fmt: skip
    r.run("p", task="classify")
    assert ledger.spent("or", 60) == pytest.approx(0.042)
    r.run("p", task="classify")
    assert ledger.paused("or") and calls == ["jev", "jev"]
    r.run("p", task="classify")
    assert calls == ["jev", "jev"]  # resting: not asked again


def test_an_answer_is_returned_when_its_spend_cant_be_recorded(keys, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(file_lock, "WAIT", 0.05)
    ledger = ai_usage.Ledger(tmp_path / "ai-usage.jsonl")
    script = Script(paid=Reply.of('{"ok": 1}', 0, 100_000))
    r = limited([api("paid", 9, price=20.0, account="claude")], script, ledger)
    with file_lock.locked(ledger.path):  # another process keeps the ledger
        assert r.run("p", task="classify") == '{"ok": 1}'
    assert len(script.calls) == 1  # paid for once
    assert "couldn't record what paid spent" in caplog.text
    assert r.spent == pytest.approx(2.0)  # the run's own total still has it


def test_the_next_model_answers_when_a_limit_cant_be_recorded(keys, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(file_lock, "WAIT", 0.05)
    ledger = ai_usage.Ledger(tmp_path / "ai-usage.jsonl")
    script = Script(a=LimitError("429 slow down"))
    r = limited([api("a", 9, account="x"), api("b", 8, account="y")], script, ledger)
    with file_lock.locked(ledger.path):
        assert r.run("p", task="classify") == '{"ok": true}'
    assert [c[0] for c in script.calls] == ["a", "b"]
    assert "couldn't record a's limit" in caplog.text


def test_a_bad_budget_is_refused(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text("accounts: {a: {limits: [{window: fortnight, usd: 3}]}}\n", encoding="utf-8")
    with pytest.raises(llm.LLMError, match="hour, day, week, month"):
        router.load_config(path)


def test_the_bundled_budgets_load():
    c = router.load_config()
    assert c.limits["claude-api"] == (ai_usage.Limit("month", 20.0),)
    assert "gemini-api" in c.model_scoped


def test_the_ledger_skips_a_damaged_line_and_prunes_old_entries(tmp_path, monkeypatch):
    clock = Clock()
    path = tmp_path / "l.jsonl"
    ledger = ai_usage.Ledger(path, clock)
    ledger.spend("a", "x", 1.0)
    with path.open("a", encoding="utf-8") as f:
        f.write('{"t": 1, "kind": "spe')  # cut short by a crash
    assert ledger.spent("a", 60) == 1.0
    clock.now += ai_usage.KEEP_SECONDS + 10
    monkeypatch.setattr(ai_usage, "PRUNE_BYTES", 10)
    ledger.spend("a", "x", 2.0)
    assert ledger.spent("a", 10**9) == 2.0 and len(path.read_text().splitlines()) == 1


def test_adapters_report_what_a_call_used(monkeypatch):
    monkeypatch.setenv("T_KEY", "k")
    reply = {"choices": [{"message": {"content": "[]"}}],
             "usage": {"prompt_tokens": 10, "completion_tokens": 3}}  # fmt: skip
    fake_urlopen(monkeypatch, reply)
    out = ai_adapters.run_openai(spec("openai", base_url="https://h/v1"), "p", web=False)
    assert (out, out.input_tokens, out.output_tokens) == ("[]", 10, 3)
    reply = {"candidates": [{"content": {"parts": [{"text": "[]"}]}}],
             "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 2,
                               "thoughtsTokenCount": 5}}  # fmt: skip
    fake_urlopen(monkeypatch, reply)
    out = ai_adapters.run_gemini(spec("gemini"), "p", web=False)
    assert (out.input_tokens, out.output_tokens) == (7, 7)


def test_a_429_with_retry_after_says_when_the_limit_resets(monkeypatch):
    monkeypatch.setenv("T_KEY", "k")

    def urlopen(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 429, "slow", {"Retry-After": "42"},
                                     io.BytesIO(b"{}"))  # fmt: skip

    monkeypatch.setattr(ai_adapters.urllib.request, "urlopen", urlopen)
    with pytest.raises(LimitError) as e:
        ai_adapters.run_gemini(spec("gemini"), "p", web=False)
    assert e.value.retry_after == 42


def test_claude_api_usage_adds_up_across_a_paused_turn(claude):
    def used(i, o, s):
        tools = types.SimpleNamespace(web_search_requests=s)
        return types.SimpleNamespace(input_tokens=i, output_tokens=o, server_tool_use=tools)

    first, second = message("pause_turn", text=""), message()
    first.usage, second.usage = used(100, 10, 2), used(200, 20, 1)
    claude.replies = [first, second]
    out = ai_adapters.run_anthropic(spec("anthropic"), "p", web=True)
    assert (out.input_tokens, out.output_tokens, out.searches) == (300, 30, 3)


def _claude_usage(i=100, o=20, s=2):
    tools = types.SimpleNamespace(web_search_requests=s)
    return types.SimpleNamespace(input_tokens=i, output_tokens=o, server_tool_use=tools)


@pytest.mark.parametrize(
    "stop, category, empty, times",
    [
        ("max_tokens", None, False, 1),
        ("pause_turn", None, False, ai_adapters.MAX_CONTINUATIONS),
        ("end_turn", None, True, 1),
        ("refusal", "cyber", False, 1),
        ("refusal", "bio", True, 1),
        ("refusal", "cyber", True, 0),  # declined before any output: not billed
        ("refusal", None, True, 0),
    ],
)
def test_a_failed_claude_call_carries_what_it_used(claude, stop, category, empty, times):
    reply = message(stop, category=category)
    reply.usage = _claude_usage()
    if empty:
        reply.content = []
    claude.replies = [reply] * ai_adapters.MAX_CONTINUATIONS
    with pytest.raises(llm.LLMError) as failed:
        ai_adapters.run_anthropic(spec("anthropic"), "p", web=True)
    used = failed.value.used
    assert (used.input_tokens, used.output_tokens, used.searches) == (
        100 * times, 20 * times, 2 * times)  # fmt: skip


def test_a_claude_stream_that_breaks_carries_what_it_had_used(claude, monkeypatch):
    sdk = sys.modules["anthropic"]
    broke = sdk.APIStatusError("overloaded")
    broke.message, broke.status_code = "overloaded", 529

    class Broken:
        current_message_snapshot = message(stop=None)
        current_message_snapshot.usage = _claude_usage(100, 1, 0)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get_final_message(self):
            raise broke

    monkeypatch.setattr(claude, "stream", lambda self, **request: Broken())
    with pytest.raises(llm.LLMError, match="HTTP 529") as failed:
        ai_adapters.run_anthropic(spec("anthropic"), "p", web=False)
    assert (failed.value.used.input_tokens, failed.value.used.output_tokens) == (100, 1)


@pytest.mark.parametrize(
    "choices",
    [[], [{"message": {"content": ""}}],
     [{"message": {"content": "x"}, "finish_reason": "content_filter"}]],
)  # fmt: skip
def test_a_failed_chat_completion_carries_what_it_cost(monkeypatch, choices):
    monkeypatch.setenv("T_KEY", "k")
    usage = {"prompt_tokens": 1000, "completion_tokens": 100, "cost": 0.5}
    fake_urlopen(monkeypatch, {"choices": choices, "usage": usage})
    b = spec("openai", base_url="https://h/v1", web=True)
    with pytest.raises(llm.LLMError) as failed:
        ai_adapters.run_openai(b, "p", web=True)
    used = failed.value.used
    assert (used.input_tokens, used.output_tokens, used.searches, used.usd) == (1000, 100, 1, 0.5)


@pytest.mark.parametrize(
    "reply, tokens",
    [
        ({"candidates": []}, (4, 5)),
        ({"candidates": [{"content": {"parts": []}}]}, (4, 5)),
        ({"candidates": [{"finishReason": "SAFETY"}]}, (4, 0)),
        ({"promptFeedback": {"blockReason": "OTHER"}}, (0, 0)),
    ],
)
def test_a_failed_gemini_call_carries_what_it_used(monkeypatch, reply, tokens):
    monkeypatch.setenv("T_KEY", "k")
    counts = {"promptTokenCount": 4, "candidatesTokenCount": 2, "thoughtsTokenCount": 3}
    fake_urlopen(monkeypatch, reply | {"usageMetadata": counts})
    with pytest.raises(llm.LLMError) as failed:
        ai_adapters.run_gemini(spec("gemini"), "p", web=True)
    used = failed.value.used
    assert (getattr(used, "input_tokens", 0), getattr(used, "output_tokens", 0)) == tokens


def test_a_decision_model_that_sends_no_answers_still_counts_its_spend(keys, monkeypatch):
    fake_urlopen(monkeypatch, {"usage": {"input_tokens": 1_000_000}})
    jev = replace(JEV, account="or", price_input=0.042)
    r = Router(TASKS, [api("a", 9), api("b", 8), jev], adapters={"fake": Script()},
               deciders=("jev",), decide={"decisions": ai_adapters.run_decision})  # fmt: skip
    assert r.run("p", task="classify") == '{"ok": true}'
    assert r.ledger.spent("or", 60) == pytest.approx(0.042)


def test_models_lists_what_can_run_and_why_not(monkeypatch, capsys):
    from job_pipeline import cli

    monkeypatch.setattr(router.shutil, "which", lambda name: None)
    monkeypatch.setattr(router, "_find_gemini", lambda: None)
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    assert cli.main(["models"]) == 0
    out = capsys.readouterr().out
    assert "+ gemini-api-4-hydrogen" in out and "ready" in out
    assert "- claude-api-opus-5-5" in out and "ANTHROPIC_API_KEY isn't set" in out
    assert "$0.00 of $20 per month" in out
    assert "Decision models: none (set OPENROUTER_API_KEY)" in out


def test_a_signed_out_cli_is_dropped_without_using_up_fallbacks(monkeypatch):
    def signed_out(self, prompt, web=False, task=None):
        raise llm.LLMError("the claude CLI isn't signed in: Please run /login")

    monkeypatch.setattr(llm.Backend, "run", signed_out)
    with pytest.raises(MissingError):
        ai_adapters.run_cli(BackendSpec(id="c", adapter="cli", cli="claude"), "p", web=False)


# ---------------------------------------------------------------- an account's own key


def test_on_an_accounts_own_key_only_the_api_models_it_opens_run(monkeypatch):
    # The server's CLIs are signed in to its owner's plans: a run on an account's own key
    # never uses them, nor any other key the server has.
    monkeypatch.setattr(router.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(router, "_find_gemini", lambda: ("gemini-cli", "/bin/gemini"))
    monkeypatch.setenv("GEMINI_API_KEY", "server's")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "server's")
    r = Router.load(own={"ANTHROPIC_API_KEY": "sk-ant-own"})
    assert r.backends and {b.api_key_env for b in r.backends} == {"ANTHROPIC_API_KEY"}
    assert all(b.adapter == "anthropic" for b in r.backends) and r.deciders == []
    assert all(b.key == "sk-ant-own" for b in r.backends)
    assert "sk-ant-own" not in repr(r.backends[0])
    assert r.ranked("suggest_companies", web=True)


def test_an_account_on_openrouter_alone_gets_every_task_on_its_key(monkeypatch):
    # OpenRouter connects by signing in, so it may be the only AI an account has: its models
    # take every task, web search included, and its decision models pick between them.
    monkeypatch.setattr(router.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "server's")
    r = Router.load(own={"OPENROUTER_API_KEY": "sk-or-own"})
    assert {b.account for b in r.backends} == {"openrouter"}
    assert all(b.key == "sk-or-own" for b in r.backends)
    for task in r.tasks.values():
        assert r.ranked(task.name, web=task.web), f"nothing on OpenRouter for {task.name}"
    assert r.deciders  # the decision models run on the same key


def test_each_connected_provider_opens_only_its_own_models(monkeypatch):
    monkeypatch.setattr(router.shutil, "which", lambda name: f"/bin/{name}")
    own = {"OPENAI_API_KEY": "sk-own", "GEMINI_API_KEY": "AIza-own", "ANTHROPIC_API_KEY": ""}
    r = Router.load(own=own)
    assert {b.account for b in r.backends} == {"openai-api", "gemini-api"}
    assert r.ranked("classify")
    assert not r.ranked("suggest_companies", web=True)  # neither searches the web


@pytest.mark.parametrize(
    "var, account, base_url",
    [("DEEPSEEK_API_KEY", "deepseek-api", "https://api.deepseek.com"),
     ("GROQ_API_KEY", "groq-api", "https://api.groq.com/openai/v1"),
     ("XAI_API_KEY", "xai-api", "https://api.x.ai/v1"),
     ("MISTRAL_API_KEY", "mistral-api", "https://api.mistral.ai/v1")],
)  # fmt: skip
def test_an_openai_compatible_key_alone_runs_its_own_models(monkeypatch, var, account, base_url):
    monkeypatch.setattr(router.shutil, "which", lambda name: f"/bin/{name}")
    for other in llm.API_KEY_VARS:
        monkeypatch.setenv(other, "server's")
    r = Router.load(own={var: "own-key-0123456789"})
    assert r.backends and {b.account for b in r.backends} == {account}
    for b in r.backends:
        assert b.adapter == "openai" and b.base_url == base_url and b.key == "own-key-0123456789"
        assert b.sandboxed and not b.web and b.price_output > 0
    for task in ("classify", "enrich", "mission", "stability", "read_posting", "suggest_titles"):
        assert r.ranked(task, web=r.tasks[task].web), f"nothing on {account} for {task}"
    assert not r.ranked("suggest_companies", web=True)  # none searches the web
    assert r.deciders == []  # the decision models are OpenRouter's


def test_an_openai_compatible_backend_calls_its_host_with_the_accounts_key(monkeypatch):
    sent = {}

    def post(url, body, headers, what):
        sent.update(url=url, body=body, headers=headers)
        return {"choices": [{"message": {"content": '{"ok": true}'}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2}}  # fmt: skip

    monkeypatch.setattr(ai_adapters, "_post", post)
    monkeypatch.setitem(ai_adapters.ADAPTERS, "openai", ai_adapters.run_openai)
    monkeypatch.setenv("GROQ_API_KEY", "server's")
    r = Router.load(own={"GROQ_API_KEY": "gsk_own"})
    assert r.run("p", task="classify") == '{"ok": true}'
    assert sent["url"] == "https://api.groq.com/openai/v1/chat/completions"
    assert sent["headers"] == {"Authorization": "Bearer gsk_own"}
    assert "plugins" not in sent["body"] and r.spent > 0


def test_switching_to_an_openai_compatible_provider_puts_its_models_first(monkeypatch):
    own = {"MISTRAL_API_KEY": "own-m", "ANTHROPIC_API_KEY": "sk-ant-own"}
    assert Router.load(own=own).ranked("classify")[0].account == "claude-api"
    switched = Router.load(own=own, own_provider="mistral").ranked("classify")
    assert switched[0].account == "mistral-api"
    assert {b.account for b in switched} == {"mistral-api", "claude-api"}


def test_a_server_with_direct_keys_prefers_them_to_the_same_model_on_openrouter(monkeypatch):
    for var in ("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(var, "server's")
    r = Router.load()
    assert r.ranked("scan_site", web=True)[0].account == "claude-api"


def test_an_accounts_own_claude_plan_runs_claude_code_on_its_own_login(monkeypatch):
    # The CLI backends are signed in to the server owner's plans: on an account's own AI only
    # the ones it signed in to itself run, each pointed at its own login.
    monkeypatch.setattr(router.shutil, "which", lambda name: f"/bin/{name}")
    login = {"CLAUDE_CONFIG_DIR": "/profiles/pat/claude-login"}
    r = Router.load(own={}, own_logins={"claude": login})
    assert [b.id for b in r.backends] == ["claude-cli"]
    assert r.backends[0].login == login and "claude-login" not in repr(r.backends[0])
    assert r.ranked("suggest_companies", web=True)
    seen = {}
    monkeypatch.setitem(ai_adapters.ADAPTERS, "cli", lambda spec, prompt, web: seen.update(
        login=spec.login) or '{"ok": true}')  # fmt: skip
    r.run("p", task="classify")
    assert seen["login"] == login


def test_a_run_on_its_own_copilot_plan_routes_to_the_copilot_cli(monkeypatch):
    monkeypatch.setattr(router.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setenv(llm.OWN_KEY_VAR, "1")
    monkeypatch.setenv(llm.OWN_LOGINS_VAR, "copilot")
    r = Router.load()
    assert [b.id for b in r.backends] == ["copilot-cli"]


def test_a_run_on_its_own_claude_plan_names_the_plans_folder(monkeypatch):
    monkeypatch.setattr(router.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setenv(llm.OWN_KEY_VAR, "1")
    monkeypatch.setenv(llm.OWN_LOGINS_VAR, "claude")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/profiles/pat/claude-login")
    (b,) = Router.load().backends
    assert b.id == "claude-cli" and b.login == {"CLAUDE_CONFIG_DIR": "/profiles/pat/claude-login"}
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")  # claude would use the server's own sign-in
    assert Router.load().backends == []


def test_the_cli_adapter_runs_the_cli_with_the_backends_login(monkeypatch):
    seen = {}

    class FakeBackend:
        def __init__(self, name, model=None, env=None):
            seen.update(name=name, env=env)

        def run(self, prompt, web=False):
            return "ok"

    monkeypatch.setattr(ai_adapters, "Backend", FakeBackend)
    b = BackendSpec(id="claude-cli", adapter="cli", cli="claude", login={"CLAUDE_CONFIG_DIR": "/x"})
    assert ai_adapters.run_cli(b, "p", web=False) == "ok"
    assert seen == {"name": "claude", "env": {"CLAUDE_CONFIG_DIR": "/x"}}


def test_a_run_flagged_as_on_its_own_key_routes_to_it(monkeypatch):
    monkeypatch.setattr(router.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setenv(llm.OWN_KEY_VAR, "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-own")
    r = Router.load()
    assert r.backends and all(b.adapter == "anthropic" and b.key == "sk-ant-own"
                              for b in r.backends)  # fmt: skip


def test_an_own_key_router_with_an_empty_key_runs_nothing(monkeypatch):
    monkeypatch.setattr(router.shutil, "which", lambda name: f"/bin/{name}")
    r = Router.load(own={"ANTHROPIC_API_KEY": ""})
    assert r.ranked("classify") == []


OWN = {"ANTHROPIC_API_KEY": "sk-ant-own"}
MONTH = ai_usage.Limit("month", 20)  # the model list's cap on claude-api


def test_an_own_key_router_keeps_the_model_lists_cap_until_the_account_sets_one():
    assert Router.load(own=OWN).limits["claude-api"] == (MONTH,)
    assert Router.load(own=OWN, own_cap=None).limits["claude-api"] == (MONTH,)


def test_an_own_key_router_uses_the_accounts_own_cap_instead(tmp_path):
    r = Router.load(own=OWN, own_cap=3, ledger=tmp_path / "ai-usage.jsonl")
    assert r.limits["claude-api"] == (ai_usage.Limit("month", 3),)
    assert r.limits["openrouter"] == Router.load().limits["openrouter"]  # others untouched
    b = r.backends[0]
    assert r.blocked(b) == ""
    r.ledger.spend(b.account, b.id, 3.5)
    assert "$3 month budget" in r.blocked(b)


def test_an_own_key_router_with_no_cap_has_no_limit_on_the_key(tmp_path):
    r = Router.load(own=OWN, own_cap=math.inf, ledger=tmp_path / "ai-usage.jsonl")
    assert r.limits["claude-api"] == ()
    r.ledger.spend(r.backends[0].account, r.backends[0].id, 500)
    assert r.blocked(r.backends[0]) == ""


BOTH = OWN | {"OPENROUTER_API_KEY": "sk-or-own", "OPENAI_API_KEY": "sk-own"}


def test_an_own_key_router_pauses_each_provider_at_its_own_cap(tmp_path):
    caps = {"openrouter": 5, "openai": math.inf}
    r = Router.load(own=BOTH, own_cap=50, own_caps=caps, ledger=tmp_path / "ai-usage.jsonl")
    assert r.limits["claude-api"] == (ai_usage.Limit("month", 50),)  # one for all the rest
    assert r.limits["openrouter"] == (ai_usage.Limit("month", 5),)
    assert r.limits["openai-api"] == ()
    by_account = {b.account: b for b in r.backends}
    for account in ("claude-api", "openrouter", "openai-api"):
        r.ledger.spend(account, "x", 6)
    assert "$5 month budget" in r.blocked(by_account["openrouter"])
    assert r.blocked(by_account["claude-api"]) == r.blocked(by_account["openai-api"]) == ""


def test_a_provider_without_a_cap_of_its_own_keeps_the_model_lists():
    r = Router.load(own=BOTH, own_caps={"openrouter": 5})
    assert r.limits["claude-api"] == (MONTH,)


OWN_GEMINI = {"GEMINI_API_KEY": "AIza-own"}


def use(router_, tokens=(1_000_000, 100_000)):
    """One routed classify call on router_, its Gemini API faked to report these tokens."""
    router_.adapters = {"gemini": lambda spec, prompt, web: Reply.of("{}", *tokens)}
    return router_.run("p", task="classify")


def test_a_call_on_an_accounts_own_gemini_key_counts_toward_its_cap_at_the_paid_price(tmp_path):
    ledger = tmp_path / "ai-usage.jsonl"
    r = Router.load(own=OWN_GEMINI, own_caps={"gemini": 2}, ledger=ledger)
    use(r)
    # gemini-4-hydrogen's paidPrice in ai_models.yaml: $1.50 and $7.50 per million
    assert r.ledger.spent("gemini-api", 3600) == pytest.approx(2.25)
    with pytest.raises(llm.LLMError, match=r"spent \$2\.25 of its \$2 month budget"):
        use(r)


def test_the_servers_own_gemini_key_is_still_recorded_as_free(tmp_path, monkeypatch):
    monkeypatch.setattr(router.shutil, "which", lambda name: None)
    monkeypatch.setattr(router, "_find_gemini", lambda: None)
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-server")
    r = Router.load(ledger=tmp_path / "ai-usage.jsonl")
    use(r)
    assert r.calls == {"gemini-api-4-hydrogen": 1}
    assert r.spent == 0 and r.ledger.spent("gemini-api", 3600) == 0
    # until the owner's model list gives it a price
    r.backends = [router.replace(b, price_input=1.0, price_output=5.0) for b in r.backends]
    use(r)
    assert r.ledger.spent("gemini-api", 3600) == pytest.approx(1.5)


def test_the_paid_price_changes_neither_scores_nor_what_a_decision_model_is_told():
    r = Router.load(own=OWN_GEMINI | BOTH)
    unpaid = Router.load(own=OWN_GEMINI | BOTH)
    unpaid.backends = [router.replace(b, paid_input=0, paid_output=0) for b in r.backends]
    for name, task in r.tasks.items():
        ranked, before = r.ranked(name), unpaid.ranked(name)
        assert [(b.id, b.score(task)) for b in ranked] == [(b.id, b.score(task)) for b in before]
        asked = r.decision_request(task, "p", ranked)
        assert asked == unpaid.decision_request(task, "p", before)


def test_an_own_key_call_without_a_paid_price_is_priced_from_the_table():
    b = api("a", price=10.0, key="KEY_A")
    assert router.replace(b, key="own").cost(Reply.of("{}", 0, 100_000)) == pytest.approx(1.0)


def test_a_run_takes_its_caps_per_provider_from_the_environment(monkeypatch):
    monkeypatch.setenv(llm.OWN_CAPS_VAR, "anthropic=3,openrouter=none,openai=lots,nobody=4,,")
    assert llm.own_caps() == {} and Router.load().limits["claude-api"] == (MONTH,)  # not its own
    monkeypatch.setenv(llm.OWN_KEY_VAR, "1")
    monkeypatch.setenv(llm.OWN_CAP_VAR, "9")
    for var, key in BOTH.items():
        monkeypatch.setenv(var, key)
    assert llm.own_caps() == {"anthropic": 3, "openrouter": math.inf}
    limits = Router.load().limits
    assert limits["claude-api"] == (ai_usage.Limit("month", 3),) and limits["openrouter"] == ()
    assert limits["openai-api"] == (ai_usage.Limit("month", 9),)  # unreadable: the one for all


def test_the_servers_own_router_never_takes_an_accounts_cap():
    assert Router.load(own_caps={"anthropic": 3}).limits["claude-api"] == (MONTH,)
    assert Router.load(own_cap=3).limits["claude-api"] == (MONTH,)


@pytest.mark.parametrize(
    ("value", "limits"),
    [("", (MONTH,)), ("7.5", (ai_usage.Limit("month", 7.5),)), ("none", ()),
     ("NONE", ()), ("0", (MONTH,)), ("-4", (MONTH,)), ("lots", (MONTH,)), ("inf", (MONTH,))],
)  # fmt: skip
def test_a_run_on_its_own_key_takes_its_cap_from_the_environment(monkeypatch, value, limits):
    monkeypatch.setenv(llm.OWN_KEY_VAR, "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-own")
    monkeypatch.setenv(llm.OWN_CAP_VAR, value)
    assert Router.load().limits["claude-api"] == limits


def test_a_cap_in_the_environment_does_nothing_off_an_own_key(monkeypatch):
    monkeypatch.setenv(llm.OWN_CAP_VAR, "none")
    assert Router.load().limits["claude-api"] == (MONTH,)


def test_the_model_lists_cap_on_an_own_key_is_what_the_page_shows_as_the_default():
    assert router.own_default_caps() == {"anthropic": 20, "openrouter": 20}


def test_the_claude_api_adapter_uses_the_backends_own_key(monkeypatch):
    seen = {}

    class Stop(Exception):
        pass

    def client(api_key, timeout, base_url):
        seen.update(key=api_key, url=base_url)
        raise Stop

    sdk = fake_sdk()
    sdk.Anthropic = client
    monkeypatch.setitem(sys.modules, "anthropic", sdk)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "server's")
    spec = BackendSpec(id="c", adapter="anthropic", model="m", api_key_env="ANTHROPIC_API_KEY",
                       key="sk-ant-own")  # fmt: skip
    with pytest.raises(Stop):
        ai_adapters.run_anthropic(spec, "p", False)
    assert seen == {"key": "sk-ant-own", "url": "https://api.anthropic.com"}
