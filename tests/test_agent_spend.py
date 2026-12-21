"""The packet agent's spend on an account's own key, kept toward its monthly cap: no real CLI
runs and nothing is spent; each agent run's reported cost is faked."""

import math
import time

import pytest

from job_pipeline import agent, ai_usage, apply, router
from job_pipeline.agent import AgentSpec, RunResult
from job_pipeline.agent_spend import BACKEND, AgentSpend, billed_account, caps_for
from job_pipeline.llm import (
    OPENROUTER_ANTHROPIC_URL,
    OWN_AGENT_VAR,
    OWN_CAP_VAR,
    OWN_CAPS_VAR,
    OWN_KEY_VAR,
)

ANTHROPIC = {OWN_KEY_VAR: "1", "ANTHROPIC_API_KEY": "sk-ant-test-key", OWN_AGENT_VAR: "anthropic"}
OPENROUTER = {
    OWN_KEY_VAR: "1",
    "OPENROUTER_API_KEY": "sk-or-test-key",
    "ANTHROPIC_AUTH_TOKEN": "sk-or-test-key",
    "ANTHROPIC_BASE_URL": OPENROUTER_ANTHROPIC_URL,
}


@pytest.mark.parametrize(
    "env, account",
    [
        (ANTHROPIC, "claude-api"),
        (ANTHROPIC | {OWN_AGENT_VAR: ""}, "claude-api"),  # an older run's environment
        (OPENROUTER | {OWN_AGENT_VAR: "openrouter"}, "openrouter"),
        (OPENROUTER, "openrouter"),
        (ANTHROPIC | {OWN_AGENT_VAR: "claude"}, None),  # a Claude plan has no per-call price
        ({OWN_KEY_VAR: "1", OWN_AGENT_VAR: "copilot"}, None),
        ({"ANTHROPIC_API_KEY": "sk-ant-server"}, None),  # the server's own AI: not capped here
    ],
)
def test_the_agent_bills_the_account_its_own_key_runs_on(env, account):
    assert billed_account(env) == account


def test_the_caps_are_the_accounts_own_else_the_model_lists():
    assert caps_for("claude-api", ANTHROPIC | {OWN_CAP_VAR: "10"}) == (ai_usage.Limit("month", 10),)
    assert caps_for("claude-api", ANTHROPIC | {OWN_CAP_VAR: "none"}) == ()
    own = {OWN_CAP_VAR: "10", OWN_CAPS_VAR: "anthropic=4,openrouter=none"}
    assert caps_for("claude-api", ANTHROPIC | own) == (ai_usage.Limit("month", 4),)
    assert caps_for("openrouter", OPENROUTER | own) == ()
    own[OWN_CAPS_VAR] = "openrouter=4"
    assert caps_for("claude-api", ANTHROPIC | own) == (ai_usage.Limit("month", 10),)
    listed = router.load_config().limits["claude-api"]
    assert listed and caps_for("claude-api", ANTHROPIC) == listed


def spend_at(tmp_path, cap="10", now="2026-12-20 12:00"):
    clock = {"t": time.mktime(time.strptime(now, "%Y-%m-%d %H:%M"))}
    book = ai_usage.Ledger(tmp_path / "ai-usage.jsonl", lambda: clock["t"])
    spend = AgentSpend.for_run(book, ANTHROPIC | {OWN_CAP_VAR: cap})
    assert spend is not None
    return spend, clock


def test_no_spend_is_kept_off_the_accounts_own_key(tmp_path):
    ledger = tmp_path / "ai-usage.jsonl"
    assert AgentSpend.for_run(ledger, {}) is None
    assert AgentSpend.for_run(ledger, ANTHROPIC | {OWN_AGENT_VAR: "claude"}) is None


def test_each_runs_cost_goes_in_the_ledger_as_an_amount_only(tmp_path):
    spend, _ = spend_at(tmp_path)
    for usd in (2.5, None, 0, -1, math.nan):
        spend.record(usd)
    entries = spend.ledger.entries()
    assert [(e["kind"], e["account"], e["backend"], e["usd"]) for e in entries] == [
        ("spend", "claude-api", BACKEND, 2.5)
    ]
    assert set(entries[0]) == {"t", "kind", "account", "backend", "usd"}  # never a prompt


def test_over_its_cap_no_job_starts_and_it_says_the_cap_and_when_it_frees(tmp_path):
    spend, clock = spend_at(tmp_path)
    first = clock["t"]
    spend.record(6)
    assert spend.blocked() == ""
    clock["t"] += 86400
    spend.record(4.5)
    why = spend.blocked()
    assert "$10 monthly spending cap" in why and "$10.50 spent" in why
    assert ai_usage.when(first + ai_usage.WINDOWS["month"]) in why
    clock["t"] = first + ai_usage.WINDOWS["month"] + 1  # the first spend left the window
    assert spend.blocked() == ""


def test_the_routers_calls_and_the_agents_share_one_budget(tmp_path):
    spend, _ = spend_at(tmp_path)
    spend.ledger.spend("claude-api", "claude-sonnet", 7)  # what the router's calls spent
    spend.record(3)
    assert spend.blocked()
    r = router.Router.load(
        ledger=spend.ledger.path, own={"ANTHROPIC_API_KEY": "sk-ant-test-key"}, own_cap=10
    )
    b = next(b for b in r.backends if b.account == "claude-api")
    r.ledger.clock = spend.ledger.clock
    assert "spent $10.00 of its $10 month budget" in r.blocked(b)


def test_the_runner_keeps_what_each_headless_run_cost(tmp_path, monkeypatch):
    spend, _ = spend_at(tmp_path)
    costs = iter([0.75, None])
    monkeypatch.setattr(agent, "headless_argv", lambda spec, packet=None, private=(): ["claude"])
    monkeypatch.setattr(agent, "child_env", lambda backend="claude": {})
    monkeypatch.setattr(
        agent, "run_headless", lambda *a: RunResult(0, False, "Done.", "", next(costs))
    )
    runner = apply.Runner(spend=spend)
    for _ in range(2):
        assert runner.headless(AgentSpec("claude"), "Go.", tmp_path, tmp_path, 60).out == "Done."
    assert spend.ledger.spent("claude-api", 3600) == 0.75
    assert apply.Runner().spend is None  # off the account's own key: nothing kept
