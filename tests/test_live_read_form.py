"""`job-pipeline read-form` with the real browser agent on a real form: opt-in, never part of a
normal run.

The other tests fake the agent, so they don't show that Claude Code and Playwright MCP return
fields agent_fill.parse_form_response can read. This reads one public application form headless,
with your Claude login (it spends some of your AI usage) and its own empty browser profile, and
fills in and sends nothing. Name a form its board can't serve (Workday, Oracle, SmartRecruiters,
Eightfold or a company's own page), open to anyone without signing in, that asks for a resume and
at least one written answer with help text under it:

    JOB_PIPELINE_LIVE_FORM=https://... uv run python -m pytest tests/test_live_read_form.py -s

JOB_PIPELINE_LIVE_FORM_MODEL picks the agent's model, and JOB_PIPELINE_BROWSER its browser.
"""

from __future__ import annotations

import os
import shutil

import pytest

from job_pipeline import agent_fill, cli, forms
from job_pipeline.db import JobDB
from job_pipeline.models import Job

URL = (os.environ.get("JOB_PIPELINE_LIVE_FORM") or "").strip()

pytestmark = [
    pytest.mark.skipif(not URL, reason="runs a real agent: set JOB_PIPELINE_LIVE_FORM to a form"),
    pytest.mark.skipif(shutil.which("claude") is None, reason="the claude CLI isn't installed"),
    pytest.mark.skipif(shutil.which("npx") is None, reason="npx isn't installed"),
]


def test_read_form_reads_a_real_form(tmp_path, monkeypatch):
    monkeypatch.setenv("JOB_PIPELINE_RUNS", str(tmp_path / "runs"))
    monkeypatch.setenv("JOB_PIPELINE_BROWSER_PROFILE", str(tmp_path / "browser-profile"))
    db, out = tmp_path / "jobs.db", tmp_path / "forms" / "1.json"
    with JobDB(db) as jobs:
        jobs.add([Job("Example", "Engineer", URL, source="llm", job_id="live:1")], "2026-01-01")
    model = os.environ.get("JOB_PIPELINE_LIVE_FORM_MODEL")
    argv = ["read-form", "1", "--headless", "--out", str(out), "--db", str(db)]
    argv += ["--sources", str(tmp_path / "none.yaml"), *(["--model", model] if model else [])]
    code = cli.main(argv)
    logs = {p.name: p.read_text("utf-8") for p in tmp_path.glob("runs/*/*/agent_read/*")}
    assert code == 0, logs

    fields = agent_fill.load_form(out)
    for f in fields:
        print(f)
    assert "Resume" in {forms.document(f) for f in fields}
    essays = [f for f in fields if forms.is_essay(f)]
    assert any(f.description.strip() for f in essays), f"no essay with its help text: {essays}"
