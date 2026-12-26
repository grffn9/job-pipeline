"""What an apply or revise run's agents spend on an account's own key, under its cap.

The router keeps a run on an account's own key under the monthly cap it set (Router.load
own_cap and own_caps) for every call it routes, but the packet agent is Claude Code, signed in
with that key (or through OpenRouter with the account's OpenRouter key), which bills the provider
directly. On an OpenAI key it is Codex, which reports the tokens it used rather than a price:
they are priced from the model list, cached input at the full rate, so never under what OpenAI
bills by it. So are Gemini CLI's on a Gemini key, at the paid tier's price: the key doesn't say
whether Google bills it. AgentSpend writes what each agent run cost (agent.read_result) into the
run's AI ledger under the model list's account the cap applies to (claude-api, openrouter,
openai-api or gemini-api), so the router's budgets count it too, and says when that account is
over its cap, so a run starts no job then (Router.blocked's check, with when the window frees). It
records amounts, never a prompt or a reply. The browser agent's runs (agent_fill), a form read
included, count the same way, though a read starts over the cap too. A run on a Claude or
Copilot plan has no per-call price, and none.
"""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import agent, codex_agent, gemini_agent, router
from .ai_usage import Ledger, Limit, when
from .llm import LLMError, own_cap, own_caps, own_keys

# What the packet agent signs in with (llm.OWN_AGENT_VAR) -> the model list's account it bills.
ACCOUNTS = {"anthropic": "claude-api", "openrouter": "openrouter", "openai": "openai-api",
            "gemini": "gemini-api"}  # fmt: skip
BACKEND = "claude-code-agent"  # the ledger's backend for the agent's spend
# account -> the ledger's backend and default model of an agent that reports tokens, not a price
TOKEN_AGENTS = {
    "openai-api": ("codex-agent", codex_agent.MODEL),
    "gemini-api": ("gemini-cli-agent", gemini_agent.MODEL),
}
_WINDOW_WORDS = {"hour": "hourly", "day": "daily", "week": "weekly", "month": "monthly"}


def billed_account(environ: Mapping[str, str] | None = None) -> str | None:
    """The model list's account a run's packet agent bills on the account's own key: claude-api
    for its Anthropic key, openrouter for its OpenRouter key, openai-api
    for its OpenAI key, gemini-api for its Gemini key; None off its own key, or on a
    plan (Claude or Copilot), which has no per-call price."""
    env = os.environ if environ is None else environ
    if own_keys(env) is None:
        return None
    signed_in = agent.own_agent(env)
    if signed_in:
        return ACCOUNTS.get(signed_in)
    if agent.on_openrouter(env):
        return ACCOUNTS["openrouter"]
    return ACCOUNTS["anthropic"] if (env.get("ANTHROPIC_API_KEY") or "").strip() else None


def caps_for(account: str, environ: Mapping[str, str] | None = None) -> tuple[Limit, ...]:
    """The caps on account for a run on the account's own key, as Router.load sets them: the
    monthly cap the account set for that provider (llm.own_caps), else for all of them
    (llm.own_cap; none when it chose no cap), else the model list's limits on that account."""
    provider = next((p for p, a in ACCOUNTS.items() if a == account), "")
    cap = own_caps(environ).get(provider, own_cap(environ))
    if cap == math.inf:
        return ()
    if cap is not None:
        return (Limit("month", cap),)
    try:
        return router.load_config().limits.get(account, ())
    except LLMError:  # the router can't load it either, and says so on its first call
        logging.getLogger(__name__).warning("couldn't read the AI model list's limits")
        return ()


@dataclass
class AgentSpend:
    """One run's agent spend on the account's own key: kept in ledger under account, which is
    over its run's caps once it has spent a cap's amount in that cap's rolling window."""

    ledger: Ledger
    account: str
    caps: tuple[Limit, ...] = ()

    @classmethod
    def for_run(
        cls, ledger: Path | Ledger | None, environ: Mapping[str, str] | None = None
    ) -> AgentSpend | None:
        """The spend of a run with this environment (os.environ by default) kept in ledger (its
        file, or the ledger itself), or None when its agent doesn't bill the account's own key
        (billed_account)."""
        account = billed_account(environ)
        if account is None:
            return None
        book = ledger if isinstance(ledger, Ledger) else Ledger(ledger)
        return cls(book, account, caps_for(account, environ))

    def blocked(self) -> str:
        """Why no job may start now: the cap the account is at or over and when its window
        frees up, for the person; "" when it is under every cap."""
        for cap in self.caps:
            spent = self.ledger.spent(self.account, cap.seconds)
            if spent < cap.usd:
                continue
            frees = self.ledger.frees(self.account, cap)
            again = f"; it frees up at {when(frees)}" if frees is not None else ""
            word = _WINDOW_WORDS.get(cap.window, f"per-{cap.window}")
            return (
                f"your AI key has reached its ${cap.usd:g} {word} spending cap "
                f"(${spent:.2f} spent in the last {cap.window}){again}. Apply and revisions "
                "count toward it: raise it in Profile to build now"
            )
        return ""

    def _model(self, spec: agent.AgentSpec) -> str:
        return spec.model or TOKEN_AGENTS[self.account][1]

    def _rates(self, spec: agent.AgentSpec) -> tuple[float, float] | None:
        """USD per million tokens in and out for the model Codex or Gemini CLI runs, from the
        model list: what a paid key is billed, where the listed price is a free tier's."""
        for b in router.load_config().backends:
            if b.account == self.account and b.model == self._model(spec):
                rates = b.own_rates()
                if rates[1] > 0:
                    return rates
        return None

    def check_priced(self, spec: agent.AgentSpec) -> None:
        """LLMError when a run's cost couldn't be told, and so would never count toward a cap:
        Codex or Gemini CLI on a model the model list has no price for."""
        if spec.name in ("codex", "gemini") and self._rates(spec) is None:
            raise LLMError(
                f"the AI model list has no price for {self._model(spec)} on {self.account}, so "
                f"what {spec.name} spends couldn't count toward a spending cap"
            )

    def price(self, spec: agent.AgentSpec, tokens: codex_agent.Tokens) -> float | None:
        """USD for the tokens a Codex or Gemini CLI run used, at the model list's price."""
        rates = self._rates(spec)
        if rates is None:
            return None
        return (tokens.input_tokens * rates[0] + tokens.output_tokens * rates[1]) / 1e6

    def record(self, usd: float | None) -> None:
        """Keep what one agent run cost (USD; None or 0: nothing known, nothing kept). A ledger
        that can't be written loses only this record: the run goes on."""
        if usd is None or not math.isfinite(usd) or usd <= 0:
            return
        try:
            backend = TOKEN_AGENTS.get(self.account, (BACKEND,))[0]
            self.ledger.spend(self.account, backend, usd)
        except OSError as e:
            logging.getLogger(__name__).warning("couldn't record the agent's spend: %s", e)
