import http.client
import json
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_pipeline import apply, cli, llm, onboarding, ui
from job_pipeline.db import COLUMNS, DBError, JobDB
from job_pipeline.prefs import Prefs

# --- the job table ---


def insert(db: JobDB, **rec) -> int:
    rec.setdefault("company", "Acme")
    rec.setdefault("url", f"https://example.com/{rec['title'].replace(' ', '-')}")
    with db.write():
        return db.insert(**rec)


@pytest.fixture
def jobs(tmp_path):
    """A database with jobs of every kind the table shows, and the applications folder."""
    applications = tmp_path / "applications"
    with JobDB(tmp_path / "jobs.db") as db:
        ids = SimpleNamespace(
            ml=insert(
                db,
                title="ML Engineer",
                category="ML Engineer",
                materials="Resume, Cover Letter",
                pay={
                    "min": 120000,
                    "max": 150000,
                    "currency": "USD",
                    "interval": "year",
                    "has_equity": True,
                },  # fmt: skip
                locations=["Boston, MA"],
                notes="met them at a fair",
            ),
            fde=insert(db, title="Forward Deployed Engineer", company="Zeta", category="FDE"),
            fde2=insert(db, title="Forward Deployed Engineer II", company="Zeta", category="FDE"),
            ready=insert(
                db, title="AI Engineer", category="AI Engineer", status="ready", packet="4_Acme_AI"
            ),
            gone=insert(
                db,
                title="Applied Scientist",
                category="Applied AI/ML",
                status="ready",
                packet="5_Acme_Gone",  # its folder was deleted
            ),
            uk=insert(
                db,
                title="AI Automation Engineer",
                category="AI Automation",
                locations=["London, UK"],
                countries=["GB"],
                status="applied",
            ),
        )
        rows = db.list()
    (applications / "4_Acme_AI").mkdir(parents=True)
    return SimpleNamespace(rows=rows, ids=ids, applications=applications)


def test_job_rows_are_in_rank_order_with_every_stored_property(jobs):
    rows = ui.job_rows(jobs.rows, Prefs(), jobs.applications)
    ids = jobs.ids
    assert [r["id"] for r in rows] == [ids.fde, ids.fde2, ids.gone, ids.ready, ids.ml, ids.uk]
    assert [r["rank"] for r in rows] == [1, 2, 3, 4, 5, 6]
    for r in rows:
        assert set(COLUMNS) | {"id"} <= set(r)  # every stored field
        assert "title_key" not in r and "company_key" not in r  # internal keys stay out


def test_job_rows_show_where_pay_effort_and_similar_jobs(jobs):
    rows = {r["id"]: r for r in ui.job_rows(jobs.rows, Prefs(), jobs.applications)}
    ml = rows[jobs.ids.ml]
    assert ml["pay"] == "$120,000–$150,000 USD/year + equity"
    assert ml["pay_sort"] == 120000
    assert ml["where"] == "other" and ml["effort"] == 2  # no commute tiers; a letter costs 2
    assert ml["locations"] == ["Boston, MA"] and ml["notes"] == "met them at a fair"
    assert rows[jobs.ids.fde]["pay"] == "" and rows[jobs.ids.fde]["pay_sort"] is None
    assert rows[jobs.ids.fde2]["similar_to"] == jobs.ids.fde
    assert rows[jobs.ids.fde]["similar_to"] is None


def test_job_rows_sort_where_by_how_well_the_place_suits_you(jobs):
    prefs = Prefs(commute=(("A", ("Boston, MA",)),), rank=("location", "fde"))
    rows = {r["id"]: r for r in ui.job_rows(jobs.rows, prefs, jobs.applications)}
    boston, unknown = rows[jobs.ids.ml], rows[jobs.ids.fde]
    assert boston["where"] == "Boston, MA (A)" and unknown["where"] == "unknown"
    assert boston["where_sort"] < unknown["where_sort"]  # the page sorts by this, not the text


def test_job_rows_say_which_jobs_the_prefs_filter_out(jobs):
    prefs = Prefs(filter_countries=frozenset({"US"}))
    rows = {r["id"]: r for r in ui.job_rows(jobs.rows, prefs, jobs.applications)}
    assert rows[jobs.ids.uk]["filtered"] == "no location in US"
    assert rows[jobs.ids.ml]["filtered"] == ""


def test_job_rows_say_which_jobs_can_be_applied_to_or_opened(jobs):
    rows = {r["id"]: r for r in ui.job_rows(jobs.rows, Prefs(), jobs.applications)}
    assert rows[jobs.ids.ml]["can_apply"] is True  # new
    assert rows[jobs.ids.ready]["can_apply"] is False  # already built
    assert rows[jobs.ids.uk]["can_apply"] is False  # applied
    assert rows[jobs.ids.ready]["can_open"] is True
    assert rows[jobs.ids.gone]["can_open"] is False  # its packet folder is gone
    assert rows[jobs.ids.ml]["can_open"] is False  # no packet yet


def test_job_rows_never_open_a_packet_outside_the_applications_folder(jobs, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    row = dict(jobs.rows[0], status="ready", packet="../elsewhere")
    assert ui.job_rows([row], Prefs(), jobs.applications)[0]["can_open"] is False


def test_columns_cover_every_property_a_row_has(jobs):
    row = ui.job_rows(jobs.rows, Prefs(), jobs.applications)[0]
    keys = [c["key"] for c in ui.COLUMNS]
    assert len(keys) == len(set(keys))
    assert set(keys) == set(row) - {"can_apply", "can_open", "pay_sort", "where_sort"}
    assert all(c["label"] for c in ui.COLUMNS)


# --- apply runs: one `job-pipeline apply` process at a time ---


class FakeLaunch:
    """Stands in for the job-pipeline process: records its arguments, writes a log line and exits
    with the next code. With hold, each run waits until the test releases it."""

    def __init__(self, *codes: int, hold: bool = False):
        self.codes = list(codes)
        self.calls: list[list[str]] = []
        self.release = threading.Event()
        if not hold:
            self.release.set()

    def __call__(self, args: list[str], log: Path) -> int:
        self.calls.append(args)
        log.write_text(f"ran {' '.join(args)}\n", encoding="utf-8")
        self.release.wait(10)
        return self.codes.pop(0) if self.codes else 0


class FakeSuggest:
    """Stands in for the AI step that suggests companies: records what it was asked, and
    answers with companies or raises error."""

    def __init__(self, companies=None, error=None):
        self.companies = companies or [{"name": "Fidelity", "why": "asset manager"},
                                       {"name": "Vanguard", "why": "index funds"}]  # fmt: skip
        self.error = error
        self.calls: list[dict] = []

    def __call__(self, basis):
        self.calls.append(basis)
        if self.error:
            raise llm.LLMError(self.error)
        return self.companies


class FakeTitles:
    """Stands in for the AI step that drafts job titles for fields with no built-in list."""

    def __init__(self, error=None):
        self.error = error
        self.calls: list[list[str]] = []

    def __call__(self, fields):
        self.calls.append(fields)
        if self.error:
            raise llm.LLMError(self.error)
        return {f: [f"{f} Analyst", f"{f} Engineer"] for f in fields}


class FakeCommute:
    """Stands in for drafting commute tiers around a home with a browsing AI."""

    def __init__(self, error=None):
        self.error = error
        self.calls: list[str] = []

    def __call__(self, home):
        self.calls.append(home)
        if self.error:
            raise llm.LLMError(self.error)
        return {"A": ["Boston, MA", "Cambridge, MA"], "B": ["Lowell, MA"], "C": []}


class FakeFetch:
    """Stands in for pulling one company's jobs."""

    def __init__(self):
        self.calls: list[str] = []

    def __call__(self, company):
        self.calls.append(company)
        return {"state": "done", "jobs": 2, "message": "2 jobs"}


def wait_for(check, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_runs_go_one_at_a_time_in_the_order_asked(tmp_path):
    launch = FakeLaunch(hold=True)
    runs = ui.Runs(launch, tmp_path / "logs")
    first = runs.submit([3], ["apply", "3"])
    second = runs.submit([5, 7], ["apply", "5", "7"])
    wait_for(lambda: runs.snapshot()[-1]["state"] == "running")
    states = {r["id"]: r["state"] for r in runs.snapshot()}
    assert states == {first["id"]: "running", second["id"]: "queued"}
    assert runs.active_ids() == {3, 5, 7}
    launch.release.set()
    assert runs.wait_idle(10)
    assert launch.calls == [["apply", "3"], ["apply", "5", "7"]]
    assert runs.active_ids() == set()


def test_runs_report_their_output_and_whether_they_failed(tmp_path):
    runs = ui.Runs(FakeLaunch(0, 1), tmp_path / "logs")
    runs.submit([3], ["apply", "3"])
    runs.submit([4], ["apply", "4"])
    assert runs.wait_idle(10)
    newest, oldest = runs.snapshot()  # newest first
    assert (oldest["state"], oldest["code"], oldest["ids"]) == ("done", 0, [3])
    assert oldest["output"] == "ran apply 3\n"
    assert (newest["state"], newest["code"]) == ("failed", 1)
    assert newest["started"] <= newest["ended"]
    assert Path(newest["log"]).parent == tmp_path / "logs"


def test_a_job_already_queued_or_running_is_not_queued_again(tmp_path):
    launch = FakeLaunch(hold=True)
    runs = ui.Runs(launch, tmp_path / "logs")
    runs.submit([3, 4], ["apply", "3", "4"])
    with pytest.raises(ui.Conflict, match="#4 is already queued or building"):
        runs.submit([4, 9], ["apply", "4", "9"])
    launch.release.set()
    assert runs.wait_idle(10)
    runs.submit([4], ["apply", "4"])  # once it's finished, it can run again
    assert runs.wait_idle(10)
    assert len(launch.calls) == 2


def test_a_run_that_cannot_start_fails_with_the_reason(tmp_path):
    def broken(args, log):
        raise OSError("no such program")

    runs = ui.Runs(broken, tmp_path / "logs")
    runs.submit([3], ["apply", "3"])
    assert runs.wait_idle(10)
    run = runs.snapshot()[0]
    assert run["state"] == "failed" and run["code"] is None
    assert "no such program" in run["output"]


def test_launch_runs_job_pipeline_as_its_own_process_into_the_log(tmp_path):
    log = tmp_path / "run.log"
    assert ui.launch(["--help"], log, cwd=tmp_path) == 0
    assert "usage: job-pipeline" in log.read_text(encoding="utf-8")


# --- the local server ---


@pytest.fixture
def site(jobs, tmp_path):
    """The server on a free port over the jobs database, with a fake launcher and opener."""
    launch = FakeLaunch()
    opened: list[tuple[str, Path]] = []
    db_path = tmp_path / "jobs.db"
    suggest = FakeSuggest()
    fetch = FakeFetch()
    titles = FakeTitles()
    commute = FakeCommute()
    app = ui.App(
        open_db=lambda: JobDB(db_path, create=False),
        prefs=Prefs,
        applications=jobs.applications,
        apply_args=["--db", str(db_path), "--llm", "claude"],
        runs=ui.Runs(launch, tmp_path / "logs"),
        onboarding=onboarding.Onboarding(tmp_path / "onboarding"),
        suggest=suggest,
        pull=onboarding.Pull(fetch),
        opener=lambda url, folder: opened.append((url, folder)),
        database=str(db_path),
        scan_run=ui.ScanRun(launch, tmp_path / "logs", ["scan", "--rescan", "--no-tick"]),
        suggest_titles=titles,
        draft_commute=commute,
        background=lambda work: work(),  # drafting runs before the answer returns
    )
    server = ui.serve(app, port=0)
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    yield SimpleNamespace(
        app=app, port=server.server_address[1], launch=launch, opened=opened, ids=jobs.ids,
        applications=jobs.applications, db_path=db_path, suggest=suggest, fetch=fetch,
        onboarding=tmp_path / "onboarding", titles=titles, commute=commute,
    )  # fmt: skip
    server.shutdown()
    server.server_close()


def call(site, method: str, path: str, body=None, headers: dict | None = None, raw=None):
    """One request: (status, headers, body as JSON when it is JSON, else text)."""
    conn = http.client.HTTPConnection("127.0.0.1", site.port, timeout=10)
    sent = {"Host": f"127.0.0.1:{site.port}"}
    data = raw
    if body is not None:
        data = json.dumps(body).encode()
        sent["Content-Type"] = "application/json"
    sent |= headers or {}
    conn.request(method, path, body=data, headers=sent)
    resp = conn.getresponse()
    text = resp.read().decode("utf-8")
    conn.close()
    got = {k.lower(): v for k, v in resp.getheaders()}
    is_json = got.get("content-type", "").startswith("application/json")
    return resp.status, got, json.loads(text) if is_json else text


def post(site, path: str, body, **headers):
    return call(site, "POST", path, body, {"X-Job-Pipeline-Token": site.app.token} | headers)


def test_page_is_served_with_its_token_and_locked_down(site):
    status, headers, page = call(site, "GET", "/")
    assert status == 200 and headers["content-type"].startswith("text/html")
    assert site.app.token in page
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert headers["cache-control"] == "no-store"
    status, headers, _ = call(site, "GET", "/app.js")
    assert status == 200 and "javascript" in headers["content-type"]
    assert call(site, "GET", "/app.css")[0] == 200
    status, headers, _ = call(site, "GET", "/onboarding.js")
    assert status == 200 and "javascript" in headers["content-type"]
    assert call(site, "GET", "/missing")[0] == 404


def test_requests_naming_another_host_are_refused(site):
    # A page on another site can point its own name at 127.0.0.1 (DNS rebinding): refuse it.
    evil = {"Host": f"evil.example:{site.port}"}
    assert call(site, "GET", "/", headers=evil)[0] == 403
    assert call(site, "GET", "/api/jobs", headers=evil)[0] == 403
    assert call(site, "GET", "/api/jobs", headers={"Host": f"localhost:{site.port}"})[0] == 200


def test_jobs_api_gives_the_columns_and_every_job_best_first(site):
    status, _, data = call(site, "GET", "/api/jobs")
    assert status == 200
    assert data["columns"] == ui.COLUMNS
    ids = site.ids
    assert [j["id"] for j in data["jobs"]] == [ids.fde, ids.fde2, ids.gone, ids.ready, ids.ml,
                                               ids.uk]  # fmt: skip
    assert data["statuses"] == ["new", "ready", "applied", "interviewing", "offer", "rejected"]
    assert data["apply_command"] == f"job-pipeline apply ID --db {site.db_path} --llm claude"
    assert data["database"] == str(site.db_path)


def test_jobs_api_reports_a_database_problem(site):
    def broken():
        raise DBError("No job database at x.db")

    site.app.open_db = broken
    status, _, data = call(site, "GET", "/api/jobs")
    assert status == 500 and data == {"error": "No job database at x.db"}


def tab_button(page: str, tab: str) -> str:
    """The page's tab button for tab, as served (before any script runs)."""
    found = re.search(rf'<button[^>]*data-tab="{tab}"[^>]*>', page)
    return found.group(0) if found else ""


def test_page_opens_on_the_profile_with_the_other_tabs_locked_and_no_commands_tab(site):
    # A user-facing app: no command reference, and nothing to look at until the profile is set
    # up, so the page starts on Profile with Jobs and Runs locked until the survey unlocks them.
    page = call(site, "GET", "/")[2]
    assert 'aria-selected="true"' in tab_button(page, "setup")
    assert "disabled" in tab_button(page, "jobs") and "disabled" in tab_button(page, "runs")
    assert tab_button(page, "commands") == "" and 'id="tab-commands"' not in page
    assert call(site, "GET", "/api/commands")[0] == 404


def test_apply_queues_job_pipeline_apply_for_the_jobs_picked(site):
    status, _, data = post(site, "/api/apply", {"ids": [site.ids.ml, site.ids.fde]})
    assert status == 202 and data["run"]["ids"] == [site.ids.ml, site.ids.fde]
    assert site.app.runs.wait_idle(10)
    args = ["apply", str(site.ids.ml), str(site.ids.fde), "--db", str(site.db_path), "--llm",
            "claude"]  # fmt: skip
    assert site.launch.calls == [args]
    status, _, data = call(site, "GET", "/api/runs")
    assert status == 200 and data["runs"][0]["state"] == "done"
    assert data["runs"][0]["output"] == f"ran {' '.join(args)}\n"


def test_apply_needs_the_pages_token_and_origin(site):
    body = {"ids": [site.ids.ml]}
    assert call(site, "POST", "/api/apply", body)[0] == 403  # no token
    assert post(site, "/api/apply", body, **{"X-Job-Pipeline-Token": "guess"})[0] == 403
    assert post(site, "/api/apply", body, Origin="https://evil.example")[0] == 403
    assert post(site, "/api/apply", body, Origin=f"http://127.0.0.1:{site.port}")[0] == 202
    assert site.app.runs.wait_idle(10)
    assert len(site.launch.calls) == 1


def test_the_public_hostname_takes_the_https_origin(site):
    # Behind Cloudflare the browser is on https://<hostname>, though the app itself speaks http.
    site.app.hostname = "jobs.example.com"
    host = {"Host": "jobs.example.com"}
    body = {"ids": [site.ids.ml]}
    assert post(site, "/api/apply", body, Origin="http://jobs.example.com", **host)[0] == 403
    assert post(site, "/api/apply", body, Origin="https://evil.example", **host)[0] == 403
    assert post(site, "/api/apply", body, Origin="https://jobs.example.com", **host)[0] == 202
    assert site.app.runs.wait_idle(10)


@pytest.mark.parametrize(
    "body, code",
    [
        ({"ids": []}, 400),
        ({"ids": "12"}, 400),
        ({"ids": [True]}, 400),
        ({"ids": [1.5]}, 400),
        ([12], 400),
        ({"ids": [999]}, 404),
    ],
)
def test_apply_refuses_a_bad_request(site, body, code):
    status, _, data = post(site, "/api/apply", body)
    assert status == code and data["error"]
    assert site.launch.calls == []


def test_apply_refuses_what_is_not_json(site):
    headers = {"X-Job-Pipeline-Token": site.app.token, "Content-Type": "text/plain"}
    assert call(site, "POST", "/api/apply", raw=b'{"ids": [1]}', headers=headers)[0] == 415
    headers["Content-Type"] = "application/json"
    assert call(site, "POST", "/api/apply", raw=b"{not json", headers=headers)[0] == 400
    assert site.launch.calls == []


def test_apply_builds_only_new_jobs(site):
    status, _, data = post(site, "/api/apply", {"ids": [site.ids.ml, site.ids.ready]})
    assert status == 409
    assert data["error"] == f"#{site.ids.ready} is ready, not new: only new jobs are built here"
    assert post(site, "/api/apply", {"ids": [site.ids.uk]})[0] == 409  # applied
    assert site.launch.calls == []


def test_status_can_use_a_builtin_or_a_custom_label(site):
    status, _, data = post(site, "/api/status", {"id": site.ids.ml, "status": " applied "})
    assert status == 200 and data == {"ok": True, "id": site.ids.ml, "status": "applied"}
    status, _, data = post(site, "/api/status", {"id": site.ids.ml, "status": "Awaiting referral"})
    assert status == 200 and data["status"] == "Awaiting referral"
    rows = call(site, "GET", "/api/jobs")[2]["jobs"]
    assert next(row for row in rows if row["id"] == site.ids.ml)["status"] == "Awaiting referral"
    assert post(site, "/api/status", {"id": site.ids.ml, "status": " "})[0] == 400


def test_manual_job_can_be_added_from_the_page(site):
    body = {
        "company": "Manual Co",
        "title": "Applied AI Engineer",
        "url": "https://example.com/jobs/99",
        "notes": "Met at a conference",
    }
    status, _, data = post(site, "/api/add", body)
    assert status == 201 and data["added"] is True
    job = data["job"]
    assert (job["company"], job["title"], job["url"], job["notes"], job["status"]) == (
        "Manual Co",
        "Applied AI Engineer",
        "https://example.com/jobs/99",
        "Met at a conference",
        "new",
    )
    status, _, duplicate = post(site, "/api/add", body)
    assert status == 201 and duplicate["added"] is False and duplicate["job"]["id"] == job["id"]


def test_scan_uses_the_companies_selected_in_setup_and_reports_its_run(site):
    companies = [{"name": "Fidelity", "selected": True}, {"name": "Vanguard", "selected": True}]
    post(site, "/api/onboarding/answer", {"step": "companies", "value": companies})
    status, _, run = post(site, "/api/scan", {})
    assert status == 202 and run["state"] == "running"
    assert site.app.scan_run.wait_idle(10)
    assert site.launch.calls == [
        ["scan", "--rescan", "--no-tick", "--only", "Fidelity", "Vanguard"]
    ]
    status, _, view = call(site, "GET", "/api/scan")
    assert status == 200 and view["state"] == "done"
    assert view["companies"] == ["Fidelity", "Vanguard"]


def test_apply_refuses_a_job_already_queued(site):
    site.launch.release.clear()
    assert post(site, "/api/apply", {"ids": [site.ids.ml]})[0] == 202
    status, _, data = post(site, "/api/apply", {"ids": [site.ids.ml]})
    assert status == 409 and "already queued or building" in data["error"]
    site.launch.release.set()
    assert site.app.runs.wait_idle(10)


def test_open_opens_a_jobs_apply_page_and_packet_folder(site):
    status, _, data = post(site, "/api/open", {"id": site.ids.ready})
    assert status == 200 and data == {"ok": True}
    assert site.opened == [("https://example.com/AI-Engineer", site.applications / "4_Acme_AI")]
    status, _, data = post(site, "/api/open", {"id": site.ids.ml})
    assert status == 409 and data["error"] == f"#{site.ids.ml} has no packet folder"
    assert post(site, "/api/open", {"id": 999})[0] == 404
    assert call(site, "POST", "/api/open", {"id": site.ids.ready})[0] == 403  # no token


def test_open_never_hands_the_browser_a_link_that_is_not_a_web_page(site, monkeypatch):
    # The check is apply.open_packet's, the same one `apply --open` goes through.
    calls = []
    monkeypatch.setattr(apply.webbrowser, "open", lambda url: calls.append(("browser", url)))
    monkeypatch.setattr(apply, "_reveal", lambda path: calls.append(("folder", path)))
    site.app.opener = apply.open_packet
    with JobDB(site.db_path) as db, db.write():
        db.set_fields(site.ids.ready, url="C:\\Windows\\System32\\calc.exe")
    assert post(site, "/api/open", {"id": site.ids.ready})[0] == 200
    assert calls == [("folder", site.applications / "4_Acme_AI")]  # the folder only


@pytest.mark.parametrize("name", ["app.js", "onboarding.js"])
def test_page_never_renders_job_data_as_html(name):
    # Titles, notes and reasons come from scraped postings, and company suggestions from an AI:
    # the page sets text, never HTML.
    script = (Path(ui.__file__).parent / "ui_files" / name).read_text(encoding="utf-8")
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert sink not in script


# --- the setup survey ---

DOCX = b"PK\x03\x04" + b"\x00" * 60


def upload(site, step, data, name="My CV.docx", **headers):
    sent = {
        "X-Job-Pipeline-Token": site.app.token,
        "Content-Type": "application/octet-stream",
        "X-File-Name": name.replace(" ", "%20"),
    } | headers
    return call(site, "POST", f"/api/onboarding/files/{step}", raw=data, headers=sent)


def test_survey_api_gives_every_question_and_where_to_start(site):
    status, _, data = call(site, "GET", "/api/onboarding")
    assert status == 200
    assert data["steps"] == json.loads(json.dumps(onboarding.STEPS))
    assert data["next"] == "personal" and data["answers"] == {} and data["complete"] is False


def test_an_answer_is_saved_and_the_next_question_given(site):
    status, _, data = post(site, "/api/onboarding/answer",
                           {"step": "fields", "value": ["finance & banking"]})  # fmt: skip
    assert status == 200
    assert data["answers"]["fields"] == ["Finance & Banking"] and data["next"] == "personal"
    saved = json.loads((site.onboarding / "answers.json").read_text(encoding="utf-8"))
    assert saved["answers"]["fields"] == ["Finance & Banking"]


@pytest.mark.parametrize(
    "body, problem",
    [
        ({"step": "fields", "value": []}, "pick at least 1"),
        ({"step": "favourite", "value": "green"}, "no such question"),
        ({"step": "resume", "value": "cv.docx"}, "upload the file"),
        (["fields"], 'send {"step"'),
    ],
)
def test_an_answer_the_survey_cant_take_is_refused_with_why(site, body, problem):
    status, _, data = post(site, "/api/onboarding/answer", body)
    assert status == 400 and problem in data["error"]
    assert not (site.onboarding / "answers.json").exists()


def test_the_cover_letter_can_be_skipped_but_not_the_resume(site):
    status, _, data = post(site, "/api/onboarding/skip", {"step": "cover_letter"})
    assert status == 200 and data["answers"]["cover_letter"] is None
    status, _, data = post(site, "/api/onboarding/skip", {"step": "resume"})
    assert status == 400 and "can't be skipped" in data["error"]


def test_survey_changes_need_the_pages_token(site):
    for path, body in [
        ("/api/onboarding/answer", {"step": "fields", "value": ["Finance & Banking"]}),
        ("/api/onboarding/skip", {"step": "cover_letter"}),
        ("/api/onboarding/companies", {}),
        ("/api/onboarding/pull", {}),
    ]:
        assert call(site, "POST", path, body)[0] == 403
    assert upload(site, "resume", DOCX, **{"X-Job-Pipeline-Token": "guess"})[0] == 403
    assert not site.onboarding.exists() and site.suggest.calls == []


BASICS = {"name": "Ada Lovelace", "email": "ada@example.com", "city": "Boston", "state": "MA",
          "zip": "02108"}  # fmt: skip


def test_companies_are_suggested_from_the_saved_fields_titles_types_and_home(site):
    post(site, "/api/onboarding/answer", {"step": "personal", "value": BASICS})
    post(site, "/api/onboarding/answer", {"step": "fields", "value": ["Finance & Banking"]})
    post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Financial Analyst"]})
    types = [o["value"] for o in onboarding.step("company_types")["options"]][::-1]
    post(site, "/api/onboarding/answer", {"step": "company_types", "value": types})
    assert call(site, "GET", "/api/onboarding/companies")[2]["state"] == "idle"
    status, _, data = post(site, "/api/onboarding/companies", {})
    assert status == 202 and data["state"] == "done"  # the fixture runs background work in place
    basis = {"fields": ["Finance & Banking"], "titles": ["Financial Analyst"],
             "company_types": types, "home": "Boston, MA"}  # fmt: skip
    assert site.suggest.calls == [basis]
    assert data["suggested"] == {"basis": basis, "companies": site.suggest.companies}
    assert call(site, "GET", "/api/onboarding/companies")[2] == data
    view = call(site, "GET", "/api/onboarding")[2]
    assert view["suggested"] == data["suggested"]  # kept
    assert view["basis"] == basis  # so the page can tell when the list goes stale


def test_custom_fields_get_ai_drafted_titles_once_and_known_fields_need_no_ai(site):
    status, _, data = post(site, "/api/onboarding/titles", {})
    assert status == 409 and "field" in data["error"]
    post(site, "/api/onboarding/answer", {"step": "fields", "value": ["Finance & Banking"]})
    status, _, data = post(site, "/api/onboarding/titles", {})
    assert status == 200 and site.titles.calls == []
    assert data["titles"] == {
        "Finance & Banking": onboarding.TITLE_SUGGESTIONS["Finance & Banking"]
    }
    post(site, "/api/onboarding/answer",
         {"step": "fields", "value": ["Finance & Banking", "Space Tech"]})  # fmt: skip
    status, _, data = post(site, "/api/onboarding/titles", {})
    assert status == 200 and site.titles.calls == [["Space Tech"]]
    assert data["titles"]["Space Tech"] == ["Space Tech Analyst", "Space Tech Engineer"]
    post(site, "/api/onboarding/titles", {})
    assert site.titles.calls == [["Space Tech"]]  # kept, not asked again
    view = call(site, "GET", "/api/onboarding")[2]
    assert view["titles_suggested"] == {"Space Tech": data["titles"]["Space Tech"]}


def test_a_failed_title_draft_says_why(site):
    site.app.suggest_titles = FakeTitles(error="all LLM backends failed")
    post(site, "/api/onboarding/answer", {"step": "fields", "value": ["Space Tech"]})
    status, _, data = post(site, "/api/onboarding/titles", {})
    # 503, not 502: Cloudflare replaces an origin's 502 with its own page, hiding the reason
    assert status == 503 and "all LLM backends failed" in data["error"]


def test_saving_the_basics_drafts_commute_tiers_around_the_new_home(site):
    post(site, "/api/onboarding/answer", {"step": "personal", "value": BASICS})
    assert site.commute.calls == ["Boston, MA 02108"]
    view = call(site, "GET", "/api/onboarding")[2]
    assert view["commute"]["home"] == "Boston, MA" and view["commute"]["tiers"]["B"] == [
        "Lowell, MA"
    ]
    post(site, "/api/onboarding/answer", {"step": "personal", "value": BASICS | {"name": "Ada"}})
    assert site.commute.calls == ["Boston, MA 02108"]  # same home: not drafted again
    rows = {r["id"]: r for r in call(site, "GET", "/api/jobs")[2]["jobs"]}
    assert rows[site.ids.ml]["where"] == "Boston, MA (A)"  # the drafted tiers rank the jobs


def test_a_failed_commute_draft_is_kept_and_the_home_still_ranks_first(site):
    site.app.draft_commute = FakeCommute(error="no backend can browse")
    status, _, _ = post(site, "/api/onboarding/answer", {"step": "personal", "value": BASICS})
    assert status == 200
    view = call(site, "GET", "/api/onboarding")[2]
    assert view["commute"] == {"home": "Boston, MA", "tiers": None,
                               "error": "no backend can browse"}  # fmt: skip
    rows = {r["id"]: r for r in call(site, "GET", "/api/jobs")[2]["jobs"]}
    assert rows[site.ids.ml]["where"] == "Boston, MA (A)"


def test_companies_wait_for_the_field_and_title_answers(site):
    post(site, "/api/onboarding/answer", {"step": "fields", "value": ["Finance & Banking"]})
    status, _, data = post(site, "/api/onboarding/companies", {})
    assert status == 409 and "job title" in data["error"]
    assert site.suggest.calls == []


def test_a_failed_suggestion_says_why(site):
    site.app.suggest = FakeSuggest(error="all LLM backends failed: copilot: not found")
    post(site, "/api/onboarding/answer", {"step": "fields", "value": ["Finance & Banking"]})
    post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Financial Analyst"]})
    status, _, data = post(site, "/api/onboarding/companies", {})
    assert status == 202 and data["state"] == "failed"
    assert "all LLM backends failed" in data["error"] and data["suggested"] is None
    assert call(site, "GET", "/api/onboarding/companies")[2] == data  # what the page polls


def test_a_running_suggestion_carries_on_instead_of_starting_again(site):
    started = []
    site.app.background = started.append  # held, so the suggestion stays running
    post(site, "/api/onboarding/answer", {"step": "fields", "value": ["Finance & Banking"]})
    post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Financial Analyst"]})
    assert post(site, "/api/onboarding/companies", {})[2]["state"] == "running"
    assert post(site, "/api/onboarding/companies", {})[2]["state"] == "running"
    assert len(started) == 1 and site.suggest.calls == []
    started[0]()
    data = call(site, "GET", "/api/onboarding/companies")[2]
    assert data["state"] == "done" and data["suggested"]["companies"] == site.suggest.companies


def test_an_upload_is_saved_in_the_onboarding_folder(site):
    status, _, data = upload(site, "resume", DOCX)
    assert status == 200
    assert data["answers"]["resume"] == {"name": "My CV.docx", "file": "resume.docx", "size": 64}
    assert (site.onboarding / "resume.docx").read_bytes() == DOCX
    assert data["next"] == "personal"


def test_an_upload_the_survey_cant_take_is_refused(site):
    assert upload(site, "resume", DOCX, **{"Content-Type": "application/json"})[0] == 415
    status, _, data = upload(site, "resume", b"%PDF-1.7", name="cv.docx")
    assert status == 400 and "isn't a .docx" in data["error"]
    assert upload(site, "fields", DOCX)[0] == 400
    assert upload(site, "nope", DOCX)[0] == 400
    too_big = {"Content-Length": str(onboarding.UPLOAD_LIMIT + 1)}
    assert upload(site, "resume", b"", **too_big)[0] == 413
    assert not site.onboarding.exists()


def test_the_pull_starts_with_the_selected_companies_and_reports_each(site):
    assert call(site, "GET", "/api/onboarding/pull")[2] == {"state": "idle", "companies": []}
    companies = [{"name": "Fidelity", "selected": True}, {"name": "Vanguard", "selected": False},
                 {"name": "Globex", "selected": True, "custom": True}]  # fmt: skip
    post(site, "/api/onboarding/answer", {"step": "companies", "value": companies})
    status, _, data = post(site, "/api/onboarding/pull", {})
    assert status == 202 and [c["name"] for c in data["companies"]] == ["Fidelity", "Globex"]
    assert site.app.pull.wait_idle(10)
    status, _, data = call(site, "GET", "/api/onboarding/pull")
    assert status == 200 and data["state"] == "done"
    assert [c["message"] for c in data["companies"]] == ["2 jobs", "2 jobs"]
    assert site.fetch.calls == ["Fidelity", "Globex"]


def test_the_pull_waits_for_the_companies_answer(site):
    status, _, data = post(site, "/api/onboarding/pull", {})
    assert status == 409 and "companies" in data["error"]
    assert site.fetch.calls == []


def test_an_unreadable_answers_file_is_reported(site):
    site.onboarding.mkdir()
    (site.onboarding / "answers.json").write_text("{oops", encoding="utf-8")
    status, _, data = call(site, "GET", "/api/onboarding")
    assert status == 500 and "answers.json" in data["error"]


# --- job-pipeline ui ---


class FakeServer:
    """Stands in for the server: records the app, then ends like Ctrl+C."""

    url = "http://127.0.0.1:9000/"

    def __init__(self, app, port, host="127.0.0.1"):
        self.app, self.port = app, port

    def serve_forever(self):
        raise KeyboardInterrupt

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass


@pytest.fixture
def served(monkeypatch):
    """What `job-pipeline ui` served, and the pages it opened in the browser."""
    seen = SimpleNamespace(servers=[], browser=[])

    def fake_serve(app, port, host="127.0.0.1"):
        seen.servers.append(FakeServer(app, port, host))
        return seen.servers[-1]

    monkeypatch.setattr(ui, "serve", fake_serve)
    monkeypatch.setattr(cli.webbrowser, "open", seen.browser.append)
    return seen


def test_ui_refuses_a_missing_database_without_creating_it(tmp_path, served, capsys):
    missing = tmp_path / "nope.db"
    assert cli.main(["ui", "--db", str(missing)]) == 2
    assert not missing.exists()
    assert "No job database" in capsys.readouterr().out
    assert served.servers == []


def test_ui_serves_the_database_and_opens_the_page(tmp_path, served, capsys):
    db_path = tmp_path / "jobs.db"
    JobDB(db_path).close()
    assert cli.main(["ui", "--db", str(db_path), "--port", "9000"]) == 0
    (server,) = served.servers
    assert server.port == 9000
    assert served.browser == ["http://127.0.0.1:9000/"]
    assert server.app.database == str(db_path.resolve())
    assert server.app.apply_args == [
        "--db", str(db_path.resolve()), "--sources", str(Path("sources.yaml").resolve()),
        "--llm", "claude", "--timeout", "30",
    ]  # fmt: skip
    assert server.app.onboarding.folder == cli.ROOT / "onboarding"
    assert server.app.pull.snapshot()["state"] == "idle"
    out = capsys.readouterr().out
    assert "http://127.0.0.1:9000/" in out and "Stopped." in out


def test_ui_drafts_companies_from_the_ranked_types_and_home_and_titles_and_commute(
    tmp_path, served, monkeypatch
):
    db_path = tmp_path / "jobs.db"
    JobDB(db_path).close()
    asked = {}

    def fake_companies(fields, titles, backend, **kw):
        asked["companies"] = (fields, titles, kw)
        return [{"name": "Acme"}]

    monkeypatch.setattr(llm, "suggest_companies", fake_companies)
    monkeypatch.setattr(llm, "suggest_titles", lambda f, backend: asked.setdefault("titles", f))
    monkeypatch.setattr(llm, "draft_commute", lambda h, backend: asked.setdefault("commute", h))
    assert cli.main(["ui", "--db", str(db_path), "--no-browser"]) == 0
    app = served.servers[0].app
    basis = {"fields": ["Finance"], "titles": ["Analyst"], "company_types": ["startup", "large"],
             "home": "Boston, MA"}  # fmt: skip
    assert app.suggest(basis) == [{"name": "Acme"}]
    fields, titles, kw = asked["companies"]
    assert (fields, titles, kw["home"]) == (["Finance"], ["Analyst"], "Boston, MA")
    labels = dict(onboarding.COMPANY_TYPES)
    assert kw["company_types"] == [("startup", labels["startup"], 67),
                                   ("large", labels["large"], 33)]  # fmt: skip
    app.suggest_titles(["Space Tech"])
    app.draft_commute("Boston, MA 02108")
    assert (asked["titles"], asked["commute"]) == (["Space Tech"], "Boston, MA 02108")


def test_ui_passes_its_packet_flags_to_every_apply_run(tmp_path, served):
    db_path = tmp_path / "jobs.db"
    JobDB(db_path).close()
    prefs = tmp_path / "prefs.yaml"
    prefs.write_text("rank: [fde]\n", encoding="utf-8")
    argv = ["ui", "--db", str(db_path), "--no-browser", "--llm", "copilot", "--model", "gpt-5",
            "--timeout", "12.5", "--optional-letters", "--essays",
            "--prefs", str(prefs)]  # fmt: skip
    assert cli.main(argv) == 0
    assert served.browser == []
    assert served.servers[0].app.apply_args[4:] == [
        "--llm", "copilot", "--model", "gpt-5", "--timeout", "12.5", "--optional-letters",
        "--essays", "--prefs", str(prefs.resolve()),
    ]  # fmt: skip


def test_ui_keeps_survey_answers_where_the_environment_says(tmp_path, served, monkeypatch):
    db_path = tmp_path / "jobs.db"
    JobDB(db_path).close()
    monkeypatch.setenv("JOB_PIPELINE_ONBOARDING", str(tmp_path / "setup"))
    sources = tmp_path / "sources.yaml"
    sources.write_text("Fidelity:\n  source: workday\n", encoding="utf-8")
    argv = ["ui", "--db", str(db_path), "--no-browser", "--sources", str(sources)]
    assert cli.main(argv) == 0
    app = served.servers[0].app
    assert app.onboarding.folder == tmp_path / "setup"
    app.pull.start(["Fidelity", "Globex"])  # the pull finds each company's board in sources
    assert app.pull.wait_idle(10)
    states = [c["state"] for c in app.pull.snapshot()["companies"]]
    assert states == ["done", "skipped"]


def test_ui_refuses_an_agent_apply_cannot_run(tmp_path, served, capsys):
    db_path = tmp_path / "jobs.db"
    JobDB(db_path).close()
    assert cli.main(["ui", "--db", str(db_path), "--llm", "gemini"]) == 2
    assert "apply runs claude or copilot" in capsys.readouterr().out
    assert served.servers == []


def test_ui_says_when_the_port_is_taken(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "jobs.db"
    JobDB(db_path).close()

    def taken(app, port):
        raise OSError("address already in use")

    monkeypatch.setattr(ui, "serve", taken)
    assert cli.main(["ui", "--db", str(db_path), "--port", "9000", "--no-browser"]) == 2
    out = capsys.readouterr().out
    assert "can't serve on 127.0.0.1:9000" in out and "--port" in out


@pytest.mark.parametrize("port", ["-1", "65536", "http"])
def test_ui_refuses_a_port_that_cannot_exist(port, served, capsys):
    with pytest.raises(SystemExit) as stop:
        cli.main(["ui", "--port", port])
    assert stop.value.code == 2
    assert "--port" in capsys.readouterr().err
    assert served.servers == []


# --- the page in a browser: the tabs before and after the profile is set up ---


@pytest.fixture
def browser():
    """Headless Chrome, Edge or Playwright's Chromium; skipped when none starts."""
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        problems = []
        for channel in ("chrome", "msedge", None):
            try:
                found = p.chromium.launch(channel=channel, headless=True)
                break
            except Exception as e:  # noqa: BLE001 - try the next browser
                problems.append(f"{channel or 'chromium'}: {str(e).splitlines()[0]}")
        else:
            pytest.skip("couldn't start a browser (" + "; ".join(problems) + ")")
        yield found
        found.close()


def set_up_profile(site, *, last: bool = True) -> None:
    """Answer every setup question (all but the last one unless last), as a person would."""
    from test_onboarding import ANSWERS, DOCX

    store = onboarding.Onboarding(site.onboarding)
    for step_id, value in ANSWERS.items():
        if last or step_id != onboarding.STEPS[-1]["id"]:
            store.answer(step_id, value)
    store.save_file("resume", "My CV.docx", DOCX)
    store.skip("cover_letter")


def open_page(browser, site):
    page = browser.new_page()
    page.goto(f"http://127.0.0.1:{site.port}/")
    page.wait_for_selector("#survey-q", state="attached")  # the survey has loaded
    return page


def shown_tabs(page) -> list[str]:
    return page.evaluate(
        "() => [...document.querySelectorAll('.tab')].filter(s => !s.hidden).map(s => s.id)"
    )  # noqa: E501


def test_other_tabs_stay_locked_until_the_profile_is_set_up(site, browser):
    page = open_page(browser, site)
    assert shown_tabs(page) == ["tab-setup"]
    assert page.is_disabled("#tab-btn-jobs") and page.is_disabled("#tab-btn-runs")
    assert page.get_attribute("#tab-btn-jobs", "title") == "Finish your profile first"
    page.evaluate("() => window.showTab('jobs')")
    assert shown_tabs(page) == ["tab-setup"]


def test_finishing_the_profile_unlocks_the_other_tabs(site, browser):
    set_up_profile(site, last=False)
    page = open_page(browser, site)
    assert page.is_disabled("#tab-btn-jobs")
    page.click("#survey-next")  # the last question: Finish
    page.wait_for_selector("text=You're all set")
    assert page.is_enabled("#tab-btn-jobs") and page.is_enabled("#tab-btn-runs")
    assert shown_tabs(page) == ["tab-setup"]  # the summary stays up to review
    page.click("text=Go to Jobs")
    assert shown_tabs(page) == ["tab-jobs"]
    page.click("#tab-btn-runs")
    assert shown_tabs(page) == ["tab-runs"]


def test_a_set_up_profile_opens_on_jobs_with_every_tab_open(site, browser):
    set_up_profile(site)
    page = open_page(browser, site)
    page.wait_for_function("() => !document.querySelector('#tab-jobs').hidden")
    assert shown_tabs(page) == ["tab-jobs"]
    assert page.is_enabled("#tab-btn-jobs") and page.is_enabled("#tab-btn-runs")
    assert page.get_attribute("#tab-btn-jobs", "title") in (None, "")
