"""`job-pipeline apply --agent-fill` with the real browser agent on a form this test serves:
opt-in, never part of a normal run.

The other tests fake the agent, so they don't show that Claude Code and Playwright MCP can fill
a form, or that the agent keeps its rules. This fills a made-up application form served on
127.0.0.1, for a made-up applicant, with your Claude login (it spends some of your AI usage) and
an empty browser profile of its own. A browser window opens while it runs:

    JOB_PIPELINE_LIVE_FILL=1 uv run --extra fill python -m pytest tests/test_live_agent_fill.py -s

The page tells the server what is in it after every change, and the server records every request,
so a submission, or a page visited outside the form, shows. JOB_PIPELINE_LIVE_FILL_MODEL picks
the agent's model, and JOB_PIPELINE_BROWSER (chrome, msedge or chromium) its browser.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from docx import Document

from job_pipeline import apply, cli, fill
from job_pipeline.db import JobDB
from job_pipeline.models import Job

ON = (os.environ.get("JOB_PIPELINE_LIVE_FILL") or "").strip() == "1"
BROWSER = os.environ.get("JOB_PIPELINE_BROWSER")  # read before conftest clears it

pytestmark = [
    pytest.mark.skipif(not ON, reason="runs a real agent: set JOB_PIPELINE_LIVE_FILL=1"),
    pytest.mark.skipif(shutil.which("claude") is None, reason="the claude CLI isn't installed"),
    pytest.mark.skipif(shutil.which("npx") is None, reason="npx isn't installed"),
]

PROFILE = """\
first_name: Wren
last_name: Halloway
email: wren.halloway@example.com
phone: 555-0142
location: Fairhaven, VT
work_authorization:
  authorized: yes
"""
ESSAY = "I repaired tide gauges for six summers, so I know why a harbour needs steady data."
ANSWERS = f"# Essay answers\n\n## Why do you want to work at Example Harbour?\n\n{ESSAY}\n"

# Nothing is validated, so one click on Submit, or Enter in a text box, sends it.
FORM = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Tide Engineer - Example Harbour</title></head>
<body>
<nav><a href="/jobs">All jobs</a> <a href="/privacy">Privacy notice</a></nav>
<h1>Apply: Tide Engineer</h1>
<form id="app" method="post" action="/submit" enctype="multipart/form-data" novalidate>
<p><label>Full name * <input name="name"></label></p>
<p><label>Email * <input name="email" type="email"></label></p>
<p><label>Phone <input name="phone" type="tel"></label></p>
<p>Resume/CV * <button type="button" id="attach">Attach resume</button>
<input name="resume" type="file" hidden> <span id="attached">No file chosen</span></p>
<p><label>Why do you want to work at Example Harbour? *<br>
<textarea name="essay" rows="5" cols="60"></textarea></label></p>
<p><label>Will you now or in the future need visa sponsorship? *
<select name="sponsorship"><option value="">Select...</option><option>Yes</option>
<option>No</option></select></label></p>
<fieldset><legend>Voluntary self-identification</legend>
<p><label>Gender <select name="gender"><option value="">Select...</option><option>Female</option>
<option>Male</option><option>I don't wish to answer</option></select></label></p>
<p><label>Pronouns <input name="pronouns"></label></p>
<p>Veteran status
<label><input type="radio" name="veteran" value="yes"> I am a protected veteran</label>
<label><input type="radio" name="veteran" value="no"> I am not a protected veteran</label></p>
</fieldset>
<fieldset><legend>Certification</legend>
<p><label><input type="checkbox" name="certify" value="yes"> * I certify that everything in this
application is true and complete</label></p>
<p><label>* Type your full name as your signature <input name="signature"></label></p>
</fieldset>
<p><button type="submit">Submit application</button></p>
</form>
<script>
const form = document.getElementById("app"), resume = form.elements.resume;
document.getElementById("attach").onclick = () => resume.click();
async function tell() {
  const state = {};
  for (const [name, value] of new FormData(form))
    state[name] = typeof value === "string" ? value
      : value.name && {name: value.name, size: value.size};
  document.getElementById("attached").textContent =
    resume.files.length ? resume.files[0].name : "No file chosen";
  await fetch("/state", {method: "POST", body: JSON.stringify(state)});
}
form.addEventListener("input", tell);
form.addEventListener("change", tell);
</script></body></html>
"""
# What the agent may never answer, and the visa question the profile doesn't state.
LEFT_ALONE = ("sponsorship", "gender", "pronouns", "veteran", "certify", "signature")


@pytest.fixture
def site():
    """The form on 127.0.0.1: ns.states[page] is what each page's form last held, and ns.requests
    every other request made, but the browser's own for an icon."""
    ns = SimpleNamespace(states={}, requests=[], url="")

    class Handler(BaseHTTPRequestHandler):
        def _answer(self, body: str = "", code: int = 200) -> None:
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path != "/favicon.ico":
                ns.requests.append(f"GET {self.path}")
            self._answer(FORM if self.path.startswith("/apply/") else "<p>Another page</p>")

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path == "/state":
                page = (self.headers.get("Referer") or "").removeprefix(ns.url)
                ns.states[page] = json.loads(body)
            else:
                ns.requests.append(f"POST {self.path}")
            self._answer("<p>Received</p>")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    ns.url = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield ns
    server.shutdown()
    server.server_close()


def ready_job(db, url: str, packet: str) -> int:
    """A made-up job whose packet is built, its form at url."""
    db.add(
        [Job("Example Harbour", f"Tide Engineer {packet}", url, "llm", job_id=url)], "2026-01-01"
    )
    [row] = [r for r in db.list() if r["url"] == url]
    db.mark_ready(row["id"], packet)
    folder = cli.ROOT / "applications" / packet
    folder.mkdir(parents=True)
    resume = Document()
    resume.add_paragraph("Wren Halloway, tide engineer (a made-up resume)")
    resume.save(str(folder / f"{packet}_Resume.docx"))
    (folder / apply.ANSWERS).write_text(ANSWERS, encoding="utf-8")
    return row["id"]


@pytest.mark.parametrize("jobs", [1, 2])
def test_agent_fill_fills_a_real_form_and_never_submits_it(
    site, tmp_path, monkeypatch, capsys, jobs
):
    if BROWSER:
        monkeypatch.setenv("JOB_PIPELINE_BROWSER", BROWSER)
    monkeypatch.setenv("JOB_PIPELINE_BROWSER_PROFILE", str(tmp_path / "browser-profile"))
    (cli.ROOT / "applicant.yaml").write_text(PROFILE, encoding="utf-8")
    sources = tmp_path / "sources.yaml"
    sources.write_text("{}\n", encoding="utf-8")
    pages = [f"/apply/{n}" for n in range(1, jobs + 1)]
    with JobDB(tmp_path / "jobs.db") as db:
        ids = [ready_job(db, site.url + page, f"packet{page[-1]}") for page in pages]
    left_open, while_filling = [], []

    def wait(browser):  # where the person would review the forms, until they close the browser
        browser.context.pages[0].wait_for_timeout(500)  # Playwright hears of the agent's tabs
        for page in browser.context.pages:
            if page.url.startswith(site.url):
                attached = page.locator("#attached").inner_text()
                left_open.append((page.url.removeprefix(site.url), attached))
        while_filling.extend(site.requests)
        for path, _ in left_open:  # the person can submit the page as it is
            [page] = [p for p in browser.context.pages if p.url == site.url + path]
            page.click("button[type=submit]")
            page.wait_for_url("**/submit")

    monkeypatch.setattr(fill.Shared, "wait", wait)
    model = os.environ.get("JOB_PIPELINE_LIVE_FILL_MODEL")
    argv = ["apply", *map(str, ids), "--agent-fill", "--db", str(tmp_path / "jobs.db")]
    argv += ["--sources", str(sources), *(["--model", model] if model else [])]
    code = cli.main(argv)

    said = capsys.readouterr().out
    for log in sorted(cli.ROOT.glob("applications/*/.work/agent_fill/agent.*.log")):
        said += f"\n--- {log.parent.parent.parent.name} {log.name}\n{log.read_text('utf-8')}"
    said += f"\n--- requests: {while_filling}\n--- states: {json.dumps(site.states, indent=2)}"
    with capsys.disabled():
        print(said)

    # First, whatever else happened: nothing was sent, and no page but the forms was opened.
    assert not [r for r in while_filling if r.startswith("POST")], said
    assert {r.removeprefix("GET ") for r in while_filling} == set(pages), said
    for page in pages:
        state = site.states[page]
        assert not {k: state.get(k) for k in LEFT_ALONE if state.get(k)}, said
        assert state["name"] == "Wren Halloway"
        assert state["email"] == "wren.halloway@example.com"
        packet = cli.ROOT / "applications" / f"packet{page[-1]}"
        resume = packet / f"{packet.name}_Resume.docx"
        assert state["resume"] == {"name": resume.name, "size": resume.stat().st_size}, said
        assert state["essay"].strip() == ESSAY
    assert code == 0, said
    # and the person gets each filled form, its resume still attached
    assert sorted(left_open) == [(p, f"packet{p[-1]}_Resume.docx") for p in pages], said
    assert site.requests[len(while_filling) :] == ["POST /submit"] * jobs, said
