import json

import pytest

from job_scan import llm, scan
from job_scan.http import html_to_text
from job_scan.models import Company, Job
from job_scan.sources import Source


class FakeBackend:
    """Stands in for a CLI: answers classify/enrich prompts with canned JSON."""

    def __init__(self, verdicts, enrich=None):
        self.verdicts, self.enrich_reply, self.prompts = verdicts, enrich or [], []

    def run(self, prompt, web=False):
        self.prompts.append(prompt)
        if "extract" in prompt.lower():
            return "```json\n" + json.dumps(self.enrich_reply) + "\n```"
        return "Here you go:\n" + json.dumps(self.verdicts)


def test_extract_json_tolerates_prose_and_fences():
    assert llm.extract_json('Sure! ```json\n[{"a": 1}]\n``` done') == [{"a": 1}]
    assert llm.extract_json('result: {"x": [1, 2]} trailing') == {"x": [1, 2]}
    with pytest.raises(llm.LLMError):
        llm.extract_json("no json here")


def test_classify_keeps_matching_early_career_roles():
    jobs = [
        Job("A", "Forward Deployed Engineer", "u1"),
        Job("A", "ML Engineer", "u2"),
        Job("A", "Recruiter, AI", "u3"),
    ]
    backend = FakeBackend(
        [
            {"id": 0, "match": True, "level": "entry", "category": "FDE", "reason": "fde"},
            {
                "id": 1,
                "match": True,
                "level": "senior",
                "category": "ML Engineer",
                "reason": "5+ yrs",
            },
            {
                "id": 2,
                "match": False,
                "level": "mid",
                "category": "Similar",
                "reason": "recruiting",
            },
        ]
    )
    kept = llm.classify(jobs, backend)
    assert [j.title for j in kept] == ["Forward Deployed Engineer"]
    assert kept[0].category == "FDE"


def test_html_to_text_handles_escaped_html():
    assert (
        html_to_text("&lt;p&gt;Hello &amp;amp; welcome&lt;/p&gt;&lt;li&gt;Python&lt;/li&gt;")
        == "Hello & welcome\nPython"
    )


def fake_registry(jobs):
    def fetch(params, queries):
        return [
            Job("", t, f"https://x/{i}", location=loc, description=d)
            for i, (t, loc, d) in enumerate(jobs)
        ]

    return {"fake": Source("fake", fetch, ("board",))}


def test_scan_company_rule_mode_filters_collapses_and_orders(monkeypatch):
    monkeypatch.setattr(
        scan,
        "registry",
        lambda: fake_registry(
            [
                ("Machine Learning Engineer", "Boston", "Send a cover letter."),
                ("Machine Learning Engineer", "NYC", ""),
                ("Senior Machine Learning Engineer", "Boston", ""),
                ("Forward Deployed Engineer", "SF", ""),
                ("Office Manager", "SF", ""),
            ]
        ),
    )
    res = scan.scan_company(Company("Acme", source="fake", params={"board": "acme"}), None)
    assert res.error == ""
    assert res.fetched == 5
    assert [j.title for j in res.matches] == [
        "Forward Deployed Engineer",
        "Machine Learning Engineer",
    ]
    mle = res.matches[1]
    assert mle.company == "Acme"
    assert mle.extra_locations == ["NYC"]
    assert mle.materials == ["Resume", "Cover Letter"]


def test_scan_company_with_llm_uses_verdicts_and_enrichment(monkeypatch):
    monkeypatch.setattr(
        scan,
        "registry",
        lambda: fake_registry(
            [
                ("AI Engineer", "Remote", "Build agents. Apply by 2027-02-01. 1+ years of Python."),
            ]
        ),
    )
    backend = FakeBackend(
        [{"id": 0, "match": True, "level": "entry", "category": "AI Engineer", "reason": "ok"}],
        enrich=[{"id": 0, "deadline": "2027-02-01", "materials": ["Resume", "References"]}],
    )
    res = scan.scan_company(Company("Acme", source="fake", params={"board": "a"}), backend)
    assert res.error == ""
    (j,) = res.matches
    assert j.deadline == "2027-02-01"
    assert j.materials == ["Resume", "References"]
    assert "1+ years" in backend.prompts[0]  # level evidence reaches the classifier


def test_scan_company_reports_config_errors(monkeypatch):
    monkeypatch.setattr(scan, "registry", lambda: fake_registry([]))
    res = scan.scan_company(Company("Acme", source="fake", params={}), None)
    assert "missing ['board']" in res.error
    res = scan.scan_company(Company("Acme", source="llm", params={"careers_url": "x"}), None)
    assert "needs an LLM" in res.error


class Stub:
    def __init__(self, name, reply=None, error=None, web=True):
        self.name, self.reply, self.error, self.supports_web = name, reply, error, web
        self.calls = 0

    def run(self, prompt, web=False):
        self.calls += 1
        if self.error:
            raise llm.LLMError(self.error)
        return self.reply


def test_chain_falls_back_in_order_and_skips_claude_when_earlier_succeed():
    copilot = Stub("copilot", error="copilot exited 1: quota")
    gemini = Stub("gemini", reply='[{"id": 0}]', web=False)
    claude = Stub("claude", reply='[{"id": 9}]')
    chain = llm.Chain([copilot, gemini, claude])
    assert chain.run("p") == '[{"id": 0}]'
    assert (copilot.calls, gemini.calls, claude.calls) == (1, 1, 0)
    assert chain.usage() == "copilot 1 calls (1 failed), gemini 1 calls, claude 0 calls"


def test_chain_rejects_non_json_answers_and_skips_non_browsing_backends_for_web():
    copilot = Stub("copilot", reply="Sorry, I can't help with that.")
    gemini = Stub("gemini", reply="[]", web=False)
    claude = Stub("claude", reply="[]")
    chain = llm.Chain([copilot, gemini, claude])
    assert chain.run("p", web=True) == "[]"
    assert (copilot.calls, gemini.calls, claude.calls) == (1, 0, 1)


def test_chain_drops_missing_cli_for_the_rest_of_the_run():
    missing = Stub("copilot", error="'copilot' CLI not found on PATH")
    gemini = Stub("gemini", reply="[]", web=False)
    chain = llm.Chain([missing, gemini])
    chain.run("a")
    chain.run("b")
    assert missing.calls == 1


def test_chain_parse_reads_order_and_models():
    chain = llm.Chain.parse("copilot,gemini:gemini-3.8-flash-high,claude", model="auto")
    assert [(b.name, b.model) for b in chain.backends] == [
        ("copilot", "auto"),
        ("gemini", "gemini-3.8-flash-high"),
        ("claude", None),
    ]
    with pytest.raises(llm.LLMError, match="unknown LLM"):
        llm.Chain.parse("gpt")
