import base64
import contextlib
import http.client
import io
import json
import math
import os
import re
import shutil
import socket
import struct
import sys
import threading
import time
import urllib.parse
import zipfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import browsers
import pytest
import yaml

from job_pipeline import (
    accounts,
    ai_usage,
    apply,
    boards,
    cli,
    discovery,
    docx_page,
    edits,
    file_retry,
    link_check,
    llm,
    onboarding,
    pages,
    previews,
    references,
    scan,
    ui,
)
from job_pipeline.column_prefs import ColumnPrefs
from job_pipeline.db import COLUMNS, DBError, JobDB, NoDatabase
from job_pipeline.db import started as db_started
from job_pipeline.forms import Field
from job_pipeline.models import CATEGORIES, Job
from job_pipeline.prefs import Prefs, PrefsError, load_prefs
from job_pipeline.sources import Source

SECRET = "u0ROuRSRJKBDyfD0kfXzb6k3yVxkFyTA3B8D7RKyQ4M="  # a Fernet key, made for these tests
API_KEY = "sk-ant-api03-" + "k" * 40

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
        assert set(COLUMNS) - set(ui._INTERNAL) | {"id"} <= set(r)  # every stored field shown
        assert not set(ui._INTERNAL) & set(r)  # internal keys stay out


def test_job_rows_show_where_pay_effort_and_similar_jobs(jobs):
    rows = {r["id"]: r for r in ui.job_rows(jobs.rows, Prefs(), jobs.applications)}
    ml = rows[jobs.ids.ml]
    assert ml["pay"] == "$120,000–$150,000 USD/year + equity"
    assert ml["pay_sort"] == 120000
    assert ml["where"] == "other" and ml["effort"] == 2  # no commute tiers; a letter costs 2
    assert ml["notes"] == "met them at a fair"
    assert rows[jobs.ids.fde]["pay"] == "" and rows[jobs.ids.fde]["pay_sort"] is None
    assert not {"similar_to", "variants", "reason", "countries", "locations"} & set(ml)


def test_location_sums_up_the_best_place_how_it_is_worked_and_the_others(tmp_path):
    prefs = Prefs(commute=(("A", ("Boston, MA",)),))
    job = Job(
        "Acme", "AI Engineer", "https://a/1", location="Boston, MA",
        extra_locations=["New York, NY", "Austin, TX"], workplace="hybrid",
    )  # fmt: skip
    remote = Job("Beta", "AI Engineer", "https://b/1", location="Remote", workplace="remote")
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([job, remote], "2026-11-14")
        rows = db.list()
    got = {r["company"]: r for r in ui.job_rows(rows, prefs, tmp_path)}
    assert got["Acme"]["where"] == "Boston, MA (A) · Hybrid · +2 more"
    assert got["Acme"]["where_all"] == ("Boston, MA (A) · Hybrid · also New York, NY; Austin, TX")
    assert got["Beta"]["where"] == got["Beta"]["where_all"] == "remote"
    assert ("where", "Location") in [(c["key"], c["label"]) for c in ui.COLUMNS]


def test_job_rows_show_job_security_as_a_word_and_sort_stable_first(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add(
            [
                Job("Acme", "AI Engineer", "https://a/1", stability=1),
                Job("Beta", "AI", "https://b/1", stability=-1),
                Job("Cora", "AI", "https://c/1"),
            ],
            "2026-11-14",
        )
        rows = db.list()
    got = {r["company"]: r for r in ui.job_rows(rows, Prefs(rank=("stability",)), tmp_path)}
    assert (got["Acme"]["stability"], got["Acme"]["stability_sort"]) == ("Stable", -1)
    assert (got["Beta"]["stability"], got["Beta"]["stability_sort"]) == ("Temporary", 1)
    assert (got["Cora"]["stability"], got["Cora"]["stability_sort"]) == ("", None)  # no signal
    assert [got[c]["rank"] for c in ("Acme", "Cora", "Beta")] == [1, 2, 3]
    assert ("stability", "Job security") in [(c["key"], c["label"]) for c in ui.COLUMNS]


def test_job_rows_show_culture_as_text_and_sort_it_by_score(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add(
            [
                Job("Acme", "AI Engineer", "https://a/1", culture=3),
                Job("Beta", "AI", "https://b/1"),
            ],
            "2026-11-14",
        )
        rows = db.list()
    got = {r["company"]: r for r in ui.job_rows(rows, Prefs(rank=("culture",)), tmp_path)}
    assert (got["Acme"]["culture"], got["Acme"]["culture_sort"]) == ("good signs", 3)
    assert (got["Beta"]["culture"], got["Beta"]["culture_sort"]) == ("", None)  # no signal
    assert ("culture", "Culture") in [(c["key"], c["label"]) for c in ui.COLUMNS]


def test_job_rows_show_each_employers_company_size_and_sort_it_by_your_company_types(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        names = ("Acme", "Beta", "Cora", "Dune", "Echo")
        db.add([Job(c, "AI Engineer", f"https://{c}/1") for c in names], "2026-11-14")
        rows = db.list()
    prefs = Prefs(
        company_types=("startup", "growth", "large"),
        employer_types=(("Acme", "large"), ("Beta", "startup"), ("Cora", "growth"),
                        ("Dune", "midsize")),
    )  # fmt: skip
    got = {r["company"]: r for r in ui.job_rows(rows, prefs, tmp_path)}
    assert [got[c]["size"] for c in ("Acme", "Beta", "Cora", "Dune", "Echo")] == [
        "Large", "Startup", "Scale-up", "Mid-size", ""
    ]  # fmt: skip
    assert [got[c]["size_sort"] for c in ("Beta", "Cora", "Acme")] == [1, 2, 3]  # your order
    assert got["Dune"]["size_sort"] == 4  # a kind you left out follows the ones you want
    assert got["Echo"]["size_sort"] is None  # unknown sorts last
    assert ("size", "Company size") in [(c["key"], c["label"]) for c in ui.COLUMNS]


def test_job_rows_sort_company_size_by_its_kind_when_you_name_no_company_types(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        db.add([Job("Acme", "AI Engineer", "https://a/1"), Job("Beta", "AI", "https://b/1")],
               "2026-11-14")  # fmt: skip
        rows = db.list()
    prefs = Prefs(employer_types=(("Acme", "small"),))
    got = {r["company"]: r for r in ui.job_rows(rows, prefs, tmp_path)}
    assert got["Acme"]["size"] == "Small"
    assert got["Acme"]["size_sort"] == 1  # a known kind still sorts before an unknown one
    assert got["Beta"]["size_sort"] is None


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
    sort_only = {"pay_sort", "where_sort", "culture_sort", "stability_sort", "size_sort"}
    # position: the order the rows show in
    not_shown = {"can_apply", "can_open", "started", "position", "offers"}
    # Shown inside other columns: why a hidden row is ruled out, the form's essays (Materials),
    # every place the job lists (Location in full), and which fields were corrected by hand.
    within = {"filtered", "essays", "where_all", "edited"}
    assert set(keys) == set(row) - not_shown - sort_only - within
    assert all(c["label"] for c in ui.COLUMNS)


def test_the_scores_that_need_it_explain_themselves():
    helps = {c["key"]: c.get("help", "") for c in ui.COLUMNS}
    assert {k for k, v in helps.items() if v} == {"culture", "growth", "fit", "balance"}
    assert "mentorship" in helps["growth"] and "on-call" in helps["balance"]


# --- apply runs: one `job-pipeline apply` process at a time ---


class FakeLaunch:
    """Stands in for the job-pipeline process: records its arguments, writes a log line and exits
    with the next code. With hold, each run waits until the test releases it."""

    def __init__(self, *codes: int, hold: bool = False, during=None, summary=None):
        self.codes = list(codes)
        self.calls: list[list[str]] = []  # each run's arguments, without its --progress folder
        self.progress: list[Path] = []  # each apply run's --progress folder
        self.during = during  # called with the run's progress folder while it "runs"
        self.summary = summary  # what a scan run writes to its --summary file (text or JSON)
        self.summaries: list[Path] = []  # each scan run's --summary file
        self.release = threading.Event()
        if not hold:
            self.release.set()

    def __call__(self, args: list[str], log: Path) -> int:
        args = list(args)
        if "--progress" in args:
            at = args.index("--progress")
            self.progress.append(Path(args[at + 1]))
            del args[at : at + 2]
            if self.during:
                self.during(self.progress[-1])
        if "--summary" in args:
            at = args.index("--summary")
            self.summaries.append(Path(args[at + 1]))
            del args[at : at + 2]
            if self.summary is not None:
                text = self.summary if isinstance(self.summary, str) else json.dumps(self.summary)
                self.summaries[-1].write_text(text, encoding="utf-8")
        self.calls.append(args)
        log.write_text(f"ran {' '.join(args)}\n", encoding="utf-8")
        self.release.wait(10)
        return self.codes.pop(0) if self.codes else 0


def server_paths(data, root: Path) -> list[str]:
    """Every string in an API answer that names a file under root, the server's folders. A run's
    "output" is left out: it is the log's own text (FakeLaunch writes its arguments there)."""
    if isinstance(data, dict):
        return [s for k, v in data.items() if k != "output" for s in server_paths(v, root)]
    if isinstance(data, list):
        return [s for v in data for s in server_paths(v, root)]
    return [data] if isinstance(data, str) and str(root) in data else []


def logged_file(caplog) -> str:
    """The file named by the error the server logged last (with its traceback)."""
    errors = [r.exc_info[1] for r in caplog.records if r.exc_info]
    return errors[-1].filename


class FakeSuggest:
    """Stands in for the AI step that suggests companies: records what it was asked, and
    answers with companies or raises error."""

    def __init__(self, companies=None, error=None):
        self.companies = companies or [{"name": "Fidelity", "why": "asset manager"},
                                       {"name": "Vanguard", "why": "index funds"}]  # fmt: skip
        self.error = error
        self.calls: list[dict] = []
        self.backends: list = []

    def __call__(self, basis, backend=None):
        self.calls.append(basis)
        self.backends.append(backend)
        if self.error:
            raise llm.LLMError(self.error)
        return self.companies


class FakeKinds:
    """Stands in for the AI step that says what kind of company a typed-in one is."""

    def __init__(self, kinds=None, error=None):
        self.kinds, self.error = kinds or {}, error
        self.calls: list[str] = []
        self.backends: list = []

    def __call__(self, name, backend=None):
        self.calls.append(name)
        self.backends.append(backend)
        if self.error:
            raise llm.LLMError(self.error)
        return self.kinds.get(name, "startup")


class FakeTitles:
    """Stands in for the AI step that drafts job titles for fields with no built-in list."""

    def __init__(self, error=None):
        self.error = error
        self.calls: list[list[str]] = []
        self.backends: list = []

    def __call__(self, fields, backend=None):
        self.calls.append(fields)
        self.backends.append(backend)
        if self.error:
            raise llm.LLMError(self.error)
        return {f: [f"{f} Analyst", f"{f} Engineer"] for f in fields}


class FakeVariants:
    """Stands in for the AI step that drafts the other ways each survey title is written."""

    def __init__(self, error=None):
        self.error = error
        self.calls: list[list[str]] = []
        self.backends: list = []

    def __call__(self, titles, backend=None):
        self.calls.append(titles)
        self.backends.append(backend)
        if self.error:
            raise llm.LLMError(self.error)
        return {t: [f"Junior {t}"] for t in titles if t != "Auditor"}  # none for Auditor


class FakeCommute:
    """Stands in for drafting commute tiers around a home with a browsing AI."""

    def __init__(self, error=None):
        self.error = error
        self.calls: list[str] = []
        self.backends: list = []

    def __call__(self, home, backend=None):
        self.calls.append(home)
        self.backends.append(backend)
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
    assert (newest["state"], newest["code"]) == ("failed", 1)
    assert newest["started"] <= newest["ended"]
    assert sorted(p.suffix for p in (tmp_path / "logs").iterdir() if p.is_file()) == [".log"] * 2


def test_a_runs_view_has_no_command_line_log_or_output(tmp_path):
    runs = ui.Runs(FakeLaunch(0), tmp_path / "logs")
    queued = runs.submit([3], ["apply", "3", "--db", str(tmp_path / "jobs.db")])
    assert runs.wait_idle(10)
    for view in (queued, runs.snapshot()[0]):
        assert "args" not in view and "log" not in view and "output" not in view
        assert server_paths(view, tmp_path) == []


def test_each_run_reports_what_it_is_doing_from_its_own_progress_folder(tmp_path):
    from job_pipeline import progress

    def builds(folder):
        progress.FileProgress(folder).step(3, "Tailoring your resume")

    launch = FakeLaunch(hold=True, during=builds)
    runs = ui.Runs(launch, tmp_path / "logs")
    runs.submit([3], ["apply", "3"])
    wait_for(lambda: runs.snapshot()[0].get("step"))
    view = runs.snapshot()[0]
    assert (view["state"], view["job"], view["step"]) == ("running", 3, "Tailoring your resume")
    assert view["questions"] == [] and view["what"] == "apply"
    assert launch.progress[0].parent == tmp_path / "logs"  # beside its log, not in the packet
    launch.release.set()
    assert runs.wait_idle(10)


def asking(answers_seen: list, job: int = 3):
    """A launch's run that asks two questions about job and keeps what the page answered."""
    from job_pipeline import progress

    def run(folder):
        files = progress.FileProgress(folder, poll=0.01)
        files.step(job, "Tailoring your resume")
        answers_seen.append(files.ask(job, "resume", ["Did you lead it?", "How many users?"]))

    return run


def test_a_run_waiting_for_answers_shows_its_questions_and_takes_the_answers(tmp_path):
    seen = []
    runs = ui.Runs(FakeLaunch(during=asking(seen)), tmp_path / "logs")
    run = runs.submit([3], ["apply", "3"])
    wait_for(lambda: runs.snapshot()[0]["state"] == "waiting")
    view = runs.snapshot()[0]
    assert view["questions"] == ["Did you lead it?", "How many users?"]
    assert (view["ask"], view["kind"], view["job"]) == (1, "resume", 3)
    assert runs.active_ids() == {3}  # still building, as far as Apply goes
    answered = runs.answer(run["id"], 1, ["Yes", "About 2,000"])
    assert answered["id"] == run["id"]
    assert runs.wait_idle(10)
    assert seen == [["Yes", "About 2,000"]]
    assert runs.snapshot()[0]["state"] == "done"


def test_a_status_read_that_fails_for_a_moment_shows_the_last_one(tmp_path, monkeypatch):
    """Windows refuses a read while the run replaces its status: the run still shows waiting."""
    from job_pipeline import progress

    seen = []
    runs = ui.Runs(FakeLaunch(during=asking(seen)), tmp_path / "logs")
    run = runs.submit([3], ["apply", "3"])
    wait_for(lambda: runs.snapshot()[0]["state"] == "waiting")
    with monkeypatch.context() as m:
        m.setattr(progress, "read", lambda folder: {})
        view = runs.snapshot()[0]
    assert view["state"] == "waiting"
    assert view["questions"] == ["Did you lead it?", "How many users?"]
    runs.answer(run["id"], 1, None)
    assert runs.wait_idle(10)


def test_skipping_the_questions_lets_the_run_go_on_without_them(tmp_path):
    seen = []
    runs = ui.Runs(FakeLaunch(during=asking(seen)), tmp_path / "logs")
    run = runs.submit([3], ["apply", "3"])
    wait_for(lambda: runs.snapshot()[0]["state"] == "waiting")
    runs.answer(run["id"], 1, None)
    assert runs.wait_idle(10) and seen == [None]


def test_answers_only_go_to_the_round_a_run_is_waiting_for(tmp_path):
    seen = []
    runs = ui.Runs(FakeLaunch(during=asking(seen)), tmp_path / "logs")
    run = runs.submit([3], ["apply", "3"])
    with pytest.raises(ui.NotWaiting):
        runs.answer(99, 1, ["Yes"])  # no such run
    wait_for(lambda: runs.snapshot()[0]["state"] == "waiting")
    with pytest.raises(ui.NotWaiting):
        runs.answer(run["id"], 2, ["Yes"])  # not this round
    runs.answer(run["id"], 1, ["Yes", "No"])
    assert runs.wait_idle(10)
    with pytest.raises(ui.NotWaiting):
        runs.answer(run["id"], 1, ["Again"])  # it's done


def test_each_jobs_result_shows_without_server_paths(tmp_path):
    from job_pipeline import progress

    where = tmp_path / "apps" / "3_Acme" / ".work" / "resume"

    def fails(folder):
        progress.FileProgress(folder).finished(
            3, "failed", f"the agent timed out (logs in {where})"
        )

    runs = ui.Runs(FakeLaunch(1, during=fails), tmp_path / "logs")
    runs.submit([3], ["apply", "3"])
    assert runs.wait_idle(10)
    view = runs.snapshot()[0]
    assert view["results"]["3"]["state"] == "failed"
    assert view["results"]["3"]["message"].startswith("the agent timed out")
    assert server_paths(view, tmp_path) == []


def test_a_revision_is_queued_like_a_build_but_is_not_a_packet_for_the_daily_cap(tmp_path):
    usage = ui.Usage(ai_usage.Ledger(tmp_path / "usage.jsonl"), "a@example.com", daily_jobs=1)
    runs = ui.Runs(FakeLaunch(), tmp_path / "logs", usage=usage)
    runs.submit([3], ["apply", "3"])
    assert runs.wait_idle(10)
    revision = runs.submit([3], ["revise", "3", "resume"], what="revise")
    assert revision["what"] == "revise"
    assert runs.wait_idle(10)
    with pytest.raises(ui.OverLimit):
        runs.submit([4], ["apply", "4"])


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


def missing_program(tmp_path):
    def broken(args, log):
        raise FileNotFoundError(2, "No such file or directory", str(tmp_path / "bin" / "jp"))

    return broken


def test_a_run_that_cannot_start_fails_and_logs_the_reason_for_the_server(tmp_path, caplog):
    runs = ui.Runs(missing_program(tmp_path), tmp_path / "logs")
    runs.submit([3], ["apply", "3"])
    assert runs.wait_idle(10)
    run = runs.snapshot()[0]
    assert run["state"] == "failed" and run["code"] is None
    assert run["error"] == "couldn't run job-pipeline"
    assert server_paths(run, tmp_path) == []
    assert logged_file(caplog) == str(tmp_path / "bin" / "jp")


def test_a_scan_that_cannot_start_fails_and_logs_the_reason_for_the_server(tmp_path, caplog):
    scan_run = ui.ScanRun(missing_program(tmp_path), tmp_path / "logs", ["scan"])
    scan_run.start(["Acme"])
    assert scan_run.wait_idle(10)
    view = scan_run.snapshot()
    assert view["state"] == "failed" and view["error"] == "couldn't run scan"
    assert server_paths(view, tmp_path) == []
    assert logged_file(caplog) == str(tmp_path / "bin" / "jp")


def scan_summary(*companies) -> dict:
    """What `scan --summary` writes for these (name, state, message) companies."""
    rows = [{"name": n, "state": st, "jobs": 2 if st == "done" else None, "message": m}
            for n, st, m in companies]  # fmt: skip
    count = lambda state: sum(r["state"] == state for r in rows)  # noqa: E731
    return {"scanned": count("done"), "skipped": count("skipped"), "failed": count("failed"),
            "companies": rows}  # fmt: skip


MIXED = scan_summary(("Fidelity", "done", "2 jobs"), ("Broken", "failed", "board is down"),
                     ("Globex", "skipped", "no job board on file yet"))  # fmt: skip


def test_a_scan_that_saved_some_companies_finishes_with_each_ones_outcome(tmp_path):
    recorded = []
    launch = FakeLaunch(1, summary=MIXED)  # exit 1: Broken failed
    scan = ui.ScanRun(launch, tmp_path / "logs", ["scan"],
                      on_done=lambda name, outcome: recorded.append((name, outcome)))  # fmt: skip
    scan.start(["Fidelity", "Broken", "Globex"])
    assert scan.wait_idle(10)
    view = scan.snapshot()
    assert view["state"] == "done" and view["code"] == 1  # finished, with problems
    assert (view["summary"]["scanned"], view["summary"]["skipped"]) == (1, 1)
    assert view["summary"]["failed"] == 1
    assert [(c["name"], c["state"], c["message"]) for c in view["summary"]["companies"]] == [
        ("Fidelity", "done", "2 jobs"),
        ("Broken", "failed", "board is down"),
        ("Globex", "skipped", "no job board on file yet"),
    ]
    assert [(n, o["state"], o["message"]) for n, o in recorded] == [
        ("Fidelity", "done", "2 jobs"),
        ("Broken", "failed", "board is down"),
        ("Globex", "skipped", "no job board on file yet"),
    ]
    assert launch.summaries[0].parent == tmp_path / "logs"  # next to the run's log
    assert server_paths(view, tmp_path) == []


def test_a_scan_where_every_company_failed_is_a_failed_run_with_the_reasons(tmp_path):
    summary = scan_summary(("Broken", "failed", "board is down"),
                           ("Globex", "skipped", "no job board on file yet"))  # fmt: skip
    scan = ui.ScanRun(FakeLaunch(1, summary=summary), tmp_path / "logs", ["scan"])
    scan.start(["Broken", "Globex"])
    assert scan.wait_idle(10)
    view = scan.snapshot()
    assert view["state"] == "failed" and view["summary"]["failed"] == 1


def test_a_scan_with_no_board_anywhere_finishes_and_says_so(tmp_path):
    summary = scan_summary(("Globex", "skipped", "no job board on file yet"))
    scan = ui.ScanRun(FakeLaunch(0, summary=summary), tmp_path / "logs", ["scan"])
    scan.start(["Globex"])
    assert scan.wait_idle(10)
    view = scan.snapshot()
    assert view["state"] == "done" and view["summary"]["skipped"] == 1


def test_a_scan_without_a_readable_summary_goes_by_its_exit_code(tmp_path):
    for summary, code, state in ((None, 1, "failed"), ("{not json", 1, "failed"),
                                 ('{"companies": "x"}', 0, "done")):  # fmt: skip
        scan = ui.ScanRun(FakeLaunch(code, summary=summary), tmp_path / state, ["scan"])
        scan.start(["Acme"])
        assert scan.wait_idle(10)
        view = scan.snapshot()
        assert view["state"] == state and view["summary"] is None


def test_a_scan_summary_shows_no_server_paths_and_only_known_states(tmp_path):
    summary = scan_summary(("Acme", "failed", f"see {tmp_path / 'acme.log'}"),
                           ("Zeta", "exploded", "?"))  # fmt: skip
    summary["companies"].append("not a company")
    scan = ui.ScanRun(FakeLaunch(1, summary=summary), tmp_path / "logs", ["scan"])
    scan.start(["Acme", "Zeta"])
    assert scan.wait_idle(10)
    view = scan.snapshot()
    assert [(c["name"], c["state"], c["message"]) for c in view["summary"]["companies"]] == [
        ("Acme", "failed", "see acme.log")
    ]
    assert view["summary"]["failed"] == 1 and server_paths(view, tmp_path) == []


def test_a_scan_passes_on_the_jobs_each_company_left_out_for_their_link(tmp_path):
    recorded = []
    gone = {"title": "ML Engineer", "url": "https://x/1", "reason": "link couldn't be checked"}
    summary = scan_summary(("Acme", "done", "2 jobs"), ("Zeta", "done", "1 job"))
    summary["companies"][0]["left_out"] = [gone, {"title": "no reason"}, "junk"]
    scan = ui.ScanRun(FakeLaunch(0, summary=summary), tmp_path / "logs", ["scan"],
                      on_done=lambda name, outcome: recorded.append((name, outcome)))  # fmt: skip
    scan.start(["Acme", "Zeta"])
    assert scan.wait_idle(10)
    companies = scan.snapshot()["summary"]["companies"]
    assert [c["left_out"] for c in companies] == [[gone], []]
    assert [(n, o["left_out"]) for n, o in recorded] == [("Acme", [gone]), ("Zeta", [])]


def test_a_scan_whose_outcomes_cannot_be_recorded_still_finishes(tmp_path):
    def broken(name, outcome):
        raise OSError("disk full")

    scan = ui.ScanRun(FakeLaunch(1, summary=MIXED), tmp_path / "logs", ["scan"], on_done=broken)
    scan.start(["Fidelity"])
    assert scan.wait_idle(10)
    assert scan.snapshot()["state"] == "done"


# --- the server's limits: agent processes at once, the usage log, the daily apply cap ---


def test_a_second_accounts_run_waits_queued_for_a_free_slot(tmp_path):
    launch = FakeLaunch(hold=True)
    slots = ui.Slots(1)
    a = ui.Runs(launch, tmp_path / "a", slots=slots)
    b = ui.Runs(launch, tmp_path / "b", slots=slots)
    a.submit([3], ["apply", "3"])
    # Waited for by its process, not its state: a run shows "running" as it takes the slot,
    # a moment before its process starts, which a busy machine can stretch out.
    wait_for(lambda: launch.calls == [["apply", "3"]])
    assert a.snapshot()[0]["state"] == "running"
    b.submit([3], ["apply", "3"])  # another account's job 3
    wait_for(lambda: queued(slots) == 1)  # b's turn has asked for the slot a holds, and waits
    assert b.snapshot()[0]["state"] == "queued"
    assert launch.calls == [["apply", "3"]]  # only one process at a time across accounts
    launch.release.set()
    assert a.wait_idle(10) and b.wait_idle(10)
    assert len(launch.calls) == 2


def test_the_limit_lets_that_many_runs_go_at_once(tmp_path):
    launch = FakeLaunch(hold=True)
    slots = ui.Slots(2)
    spaces = [ui.Runs(launch, tmp_path / str(n), slots=slots) for n in range(3)]
    for runs in spaces:
        runs.submit([1], ["apply", "1"])
    wait_for(lambda: len(launch.calls) == 2)
    time.sleep(0.1)
    assert sorted(r.snapshot()[0]["state"] for r in spaces) == ["queued", "running", "running"]
    launch.release.set()
    assert all(r.wait_idle(10) for r in spaces)
    assert len(launch.calls) == 3


def test_a_scan_waits_queued_behind_another_accounts_apply_run(tmp_path):
    launch = FakeLaunch(hold=True)
    slots = ui.Slots(1)
    runs = ui.Runs(launch, tmp_path / "a", slots=slots)
    scan = ui.ScanRun(launch, tmp_path / "b", ["scan"], slots=slots)
    runs.submit([3], ["apply", "3"])
    wait_for(lambda: runs.snapshot()[0]["state"] == "running")
    assert scan.start(["Fidelity"])["state"] == "queued"
    assert scan.start(["Vanguard"])["companies"] == ["Fidelity"]  # the queued scan carries on
    launch.release.set()
    assert runs.wait_idle(10) and scan.wait_idle(10)
    assert scan.snapshot()["state"] == "done"
    assert launch.calls == [["apply", "3"], ["scan", "--only", "Fidelity"]]


def test_a_run_waiting_for_answers_frees_its_slot_for_another_accounts_run(tmp_path):
    seen = []
    slots = ui.Slots(1)
    a = ui.Runs(FakeLaunch(during=asking(seen)), tmp_path / "a", slots=slots, poll=0.01)
    building = FakeLaunch(hold=True)
    b = ui.Runs(building, tmp_path / "b", slots=slots, poll=0.01)
    run = a.submit([3], ["apply", "3"])
    wait_for(lambda: a.snapshot()[0]["state"] == "waiting")
    b.submit([3], ["apply", "3"])  # another account's build starts while a waits for answers
    wait_for(lambda: building.calls == [["apply", "3"]])
    assert b.snapshot()[0]["state"] == "running"
    a.answer(run["id"], 1, ["Yes", "About 2,000"])
    wait_for(lambda: a.snapshot()[0]["step"] == "Waiting for a free slot")
    view = a.snapshot()[0]
    assert (view["state"], view["questions"]) == ("running", [])
    time.sleep(0.1)
    assert seen == []  # its agent doesn't run again until b's build gives the slot back
    building.release.set()
    assert a.wait_idle(10) and b.wait_idle(10)
    assert seen == [["Yes", "About 2,000"]]
    assert a.snapshot()[0]["state"] == "done"


def test_an_answered_run_takes_a_slot_behind_runs_already_waiting_for_one(tmp_path):
    order = []
    slots = ui.Slots(1)

    def asks_then_goes_on(folder):
        from job_pipeline import progress

        files = progress.FileProgress(folder, poll=0.01)
        files.ask(3, "resume", ["Did you lead it?"])
        order.append("a goes on")

    a = ui.Runs(FakeLaunch(during=asks_then_goes_on), tmp_path / "a", slots=slots, poll=0.01)
    building = FakeLaunch(hold=True)
    b = ui.Runs(building, tmp_path / "b", slots=slots, poll=0.01)
    c = ui.Runs(FakeLaunch(during=lambda _: order.append("c")), tmp_path / "c", slots=slots)
    run = a.submit([3], ["apply", "3"])
    wait_for(lambda: a.snapshot()[0]["state"] == "waiting")
    b.submit([3], ["apply", "3"])
    wait_for(lambda: building.calls)
    c.submit([3], ["apply", "3"])  # queued for the slot b holds
    time.sleep(0.1)
    a.answer(run["id"], 1, ["Yes"])
    wait_for(lambda: a.snapshot()[0]["step"] == "Waiting for a free slot")
    time.sleep(0.1)
    building.release.set()
    assert a.wait_idle(10) and b.wait_idle(10) and c.wait_idle(10)
    assert order == ["c", "a goes on"]


def slot_file(folder):
    """slot.json as last written. On Windows a read that lands while _Lent's threads replace
    the file is refused for a moment (PermissionError), so that read is tried again."""
    deadline = time.monotonic() + 10.0
    while True:
        try:
            return json.loads((folder / "slot.json").read_text(encoding="utf-8"))
        except PermissionError:
            assert time.monotonic() < deadline, "slot.json stayed locked"
            time.sleep(0.01)


def queued(slots):
    """How many acquires are waiting their turn for one of slots."""
    with slots._lock:
        return len(slots._waiting)


def test_a_lent_slot_beats_until_the_run_ends(tmp_path):
    lent = ui._Lent(None, tmp_path, poll=0.01, beat=0.01)
    seen = slot_file(tmp_path)["beat"]
    wait_for(lambda: slot_file(tmp_path)["beat"] >= seen + 3)
    lent.end()
    stopped = slot_file(tmp_path)["beat"]
    time.sleep(0.1)
    assert slot_file(tmp_path)["beat"] == stopped


def test_a_run_queued_for_a_busy_slot_keeps_beating_and_its_grant_survives_the_beats(tmp_path):
    from job_pipeline import progress

    slots = ui.Slots(1)
    slots.acquire()  # the run's own
    lent = ui._Lent(slots, tmp_path, poll=0.01, beat=0.01)
    try:
        progress._write(tmp_path / progress.STATUS, {"state": "waiting", "ask": 1})
        wait_for(lambda: not lent.held)
        slots.acquire()  # another run takes the slot the waiting run gave back
        progress._write(tmp_path / progress.STATUS, {"state": "slot", "ask": 1})
        wait_for(lambda: queued(slots) == 1)  # queued behind the other run: acquire blocks
        first = slot_file(tmp_path)
        assert first["grant"] == 0
        wait_for(lambda: slot_file(tmp_path)["beat"] >= first["beat"] + 3)
        assert queued(slots) == 1 and slot_file(tmp_path)["grant"] == 0  # beat while queued
        slots.release()  # the other run ended
        wait_for(lambda: slot_file(tmp_path)["grant"] == 1)
        after = slot_file(tmp_path)["beat"]
        wait_for(lambda: slot_file(tmp_path)["beat"] > after)
        assert slot_file(tmp_path)["grant"] == 1
    finally:
        lent.end()


def test_a_run_queued_for_a_slot_waits_while_the_server_beats_and_ends_once_it_stops(tmp_path):
    from job_pipeline import progress

    slots = ui.Slots(1)
    slots.acquire()  # the run's own
    lent = ui._Lent(slots, tmp_path, poll=0.01, beat=0.02)
    # One beat's write may retry for up to file_retry.WAIT while the run has slot.json open
    # (Windows refuses the replace meanwhile), so a beat wait shorter than that would take
    # one slow beat for a stopped server.
    beat_wait = file_retry.WAIT + 2.0
    files = progress.FileProgress(tmp_path, poll=0.05, beat_wait=beat_wait)
    got = {}

    def ask():
        try:
            got["answers"] = files.ask(3, "resume", ["Did you lead it?"])
        except progress.ServerGone:
            got["gone"] = True

    worker = threading.Thread(target=ask)
    worker.start()
    wait_for(lambda: progress.read(tmp_path).get("state") == "waiting")
    wait_for(lambda: not lent.held)
    slots.acquire()  # another run takes the slot, so no grant comes
    progress.answer(tmp_path, 1, ["Yes"])
    wait_for(lambda: progress.read(tmp_path).get("state") == "slot")
    try:
        time.sleep(beat_wait + 0.5)  # past the beat wait, with the server alive
        assert worker.is_alive() and not got
    finally:
        lent.end()  # the server stops
    worker.join(beat_wait + 10)
    assert got == {"gone": True}


def test_a_slot_wait_given_up_lets_the_next_in_line_go():
    slots = ui.Slots(1)
    slots.acquire()
    give_up = threading.Event()
    got = []
    first = threading.Thread(target=lambda: got.append(slots.acquire(give_up)))
    first.start()
    time.sleep(0.05)
    second = threading.Thread(target=lambda: got.append(slots.acquire()))
    second.start()
    give_up.set()  # its process ended while it waited
    first.join(5)
    assert got == [False]
    slots.release()
    second.join(5)
    assert got == [False, True]
    slots.release()


def test_slots_must_allow_at_least_one_run():
    with pytest.raises(ValueError):
        ui.Slots(0)


# --- rescans of one company at a time, from the Companies tab ---


class HeldFetch:
    """Stands in for pulling one company's jobs, each pull waiting until the test releases it;
    answers from results by company (an exception is raised)."""

    def __init__(self, results: dict | None = None, hold: bool = True):
        self.results = results or {}
        self.calls: list[str] = []
        self.release = threading.Event()
        if not hold:
            self.release.set()

    def __call__(self, company):
        self.calls.append(company)
        self.release.wait(10)
        result = self.results.get(company, {"state": "done", "jobs": 2, "message": "2 jobs"})
        if isinstance(result, Exception):
            raise result
        return result


def test_company_rescans_go_one_at_a_time_and_report_each_outcome():
    fetch = HeldFetch({"Zeta": RuntimeError("board is down")})
    done = []
    scans = ui.CompanyScans(fetch, on_done=lambda name, outcome: done.append((name, outcome)))
    assert scans.submit(["Acme", "Zeta"]) == ["Acme", "Zeta"]
    wait_for(lambda: scans.states() == {"acme": "running", "zeta": "queued"})
    fetch.release.set()
    assert scans.wait_idle(10)
    assert scans.states() == {}
    assert fetch.calls == ["Acme", "Zeta"]
    assert [(n, o["state"], o["message"]) for n, o in done] == [
        ("Acme", "done", "2 jobs"), ("Zeta", "failed", "board is down"),
    ]  # fmt: skip


def test_a_company_rescan_reports_the_jobs_it_left_out_for_their_link():
    gone = [{"title": "ML Engineer", "url": "https://x/1", "reason": "link leads nowhere"}]
    fetch = HeldFetch({"Acme": {"state": "done", "jobs": 0, "message": "0 jobs",
                                "left_out": gone}}, hold=False)  # fmt: skip
    done = []
    scans = ui.CompanyScans(fetch, on_done=lambda name, outcome: done.append(outcome))
    scans.submit(["Acme"])
    assert scans.wait_idle(10)
    assert done[0]["left_out"] == gone


def test_a_company_already_waiting_or_scanning_is_not_queued_again():
    fetch = HeldFetch()
    scans = ui.CompanyScans(fetch)
    scans.submit(["Acme"])
    wait_for(lambda: scans.states() == {"acme": "running"})
    assert scans.submit(["acme", "Zeta", "Zeta"]) == ["Zeta"]
    fetch.release.set()
    assert scans.wait_idle(10)
    assert fetch.calls == ["Acme", "Zeta"]


def test_a_company_rescan_waits_for_a_slot_and_is_logged_as_a_scan_run(tmp_path):
    ledger = ai_usage.Ledger(tmp_path / "usage.jsonl")
    launch = FakeLaunch(hold=True)
    slots = ui.Slots(1)
    runs = ui.Runs(launch, tmp_path / "a", slots=slots)
    fetch = HeldFetch(hold=False)
    scans = ui.CompanyScans(fetch, slots=slots, usage=ui.Usage(ledger, "b@example.com"))
    runs.submit([3], ["apply", "3"])
    wait_for(lambda: runs.snapshot()[0]["state"] == "running")
    scans.submit(["Acme"])
    time.sleep(0.1)
    assert fetch.calls == [] and scans.states() == {"acme": "queued"}  # no free slot yet
    launch.release.set()
    assert runs.wait_idle(10) and scans.wait_idle(10)
    assert fetch.calls == ["Acme"]
    lines = [json.loads(x) for x in (tmp_path / "usage.jsonl").read_text("utf-8").splitlines()]
    scan = [(e["what"], e["event"], e.get("companies")) for e in lines if e["account"] != ""]
    assert scan == [("scan", "start", ["Acme"]), ("scan", "end", None)]


def test_a_queued_rescan_no_longer_wanted_is_dropped_and_can_be_queued_again():
    fetch = HeldFetch()
    done = []
    scans = ui.CompanyScans(fetch, on_done=lambda name, outcome: done.append(name))
    scans.submit(["Acme", "Zeta", "Globex"])
    wait_for(lambda: scans.states().get("acme") == "running")
    scans.keep_only(lambda: ["GLOBEX"])  # the running one isn't stopped
    assert scans.states() == {"acme": "running", "globex": "queued"}
    assert scans.submit(["Zeta"]) == ["Zeta"]
    fetch.release.set()
    assert scans.wait_idle(10)
    assert fetch.calls == done == ["Acme", "Globex", "Zeta"]


def test_a_rescan_dropped_while_it_waits_for_a_slot_never_runs():
    fetch = HeldFetch(hold=False)
    slots = ui.Slots(1)
    scans = ui.CompanyScans(fetch, slots=slots)
    with slots.hold():
        scans.submit(["Acme"])
        time.sleep(0.1)  # its worker is waiting for the slot
        scans.keep_only(lambda: [])
        assert scans.wait_idle(0)
    scans.submit(["Zeta"])
    assert scans.wait_idle(10)
    assert fetch.calls == ["Zeta"]


def test_rescans_cut_short_by_a_restart_carry_on(tmp_path):
    saved = tmp_path / "rescans.json"
    stopped = HeldFetch()  # the server stops during Acme: this never answers
    before = ui.CompanyScans(stopped, saved=saved)
    before.submit(["Acme", "Zeta", "Globex", "Initech"])
    wait_for(lambda: before.states().get("acme") == "running")
    before.keep_only(lambda: ["Acme", "Zeta", "Globex"])  # Initech was unticked

    fetch, done = HeldFetch(), []
    scans = ui.CompanyScans(fetch, on_done=lambda name, _: done.append(name), saved=saved)
    assert scans.resume(lambda name: name != "Zeta") == ["Acme", "Globex"]
    assert set(scans.states()) == {"acme", "globex"}
    fetch.release.set()
    assert scans.wait_idle(10)
    assert fetch.calls == done == ["Acme", "Globex"]
    assert not saved.exists()  # over: the next restart has nothing to carry on with
    assert ui.CompanyScans(fetch, saved=saved).resume(lambda name: True) == []


@pytest.mark.parametrize("text", ["", "[]", "{}", '{"companies": null}', '{"companies": [1]}'])
def test_unfinished_rescans_that_cannot_be_read_are_left(tmp_path, text):
    saved = tmp_path / "rescans.json"
    saved.write_text(text, encoding="utf-8")
    scans = ui.CompanyScans(HeldFetch(hold=False), saved=saved)
    assert scans.resume(lambda name: True) == []
    scans.submit(["Acme"])
    assert scans.wait_idle(10) and not saved.exists()


def test_rescans_run_even_when_they_cannot_be_saved(tmp_path):
    fetch = HeldFetch(hold=False)
    scans = ui.CompanyScans(fetch, saved=tmp_path / "gone" / "rescans.json")
    scans.submit(["Acme"])
    assert scans.wait_idle(10) and fetch.calls == ["Acme"]


# --- the Companies tab's list: each company, its jobs and how its scans went ---


def company(name: str, selected: bool = True, **extra) -> dict:
    return {"name": name, "why": "", "selected": selected, "custom": False, "type": "",
            "careers": ""} | extra  # fmt: skip


def job_row(company: str, status: str = "new", scan_date: str = "2026-11-14") -> dict:
    return {"company": company, "status": status, "scan_date": scan_date}


def by_name(rows: list[dict]) -> dict:
    return {r["name"]: r for r in rows}


def test_company_rows_count_each_companys_jobs_and_keep_the_lists_order():
    rows = ui.company_rows(
        [company("Zeta"), company("Acme AI")],
        {},
        [job_row("acme  ai"), job_row("Acme AI", "applied", "2026-11-20"), job_row("Other")],
        {},
    )
    assert [r["name"] for r in rows] == ["Zeta", "Acme AI", "Other"]
    acme = by_name(rows)["Acme AI"]
    assert acme["listed"] is True and by_name(rows)["Other"]["listed"] is False
    assert (acme["jobs"], acme["new_jobs"], acme["last_found"]) == (2, 1, "2026-11-20")
    assert by_name(rows)["Zeta"]["jobs"] == 0 and by_name(rows)["Zeta"]["last_found"] is None


def test_company_rows_say_how_each_company_stands():
    book = {
        "done": {"notes": "", "scan": {"state": "done", "jobs": 3, "message": "3 jobs",
                                        "source": "lever", "at": 1_790_000_000.0}},
        "board": {"notes": "", "scan": {"state": "skipped", "message": "no job board on file yet",
                                         "jobs": None, "source": None, "at": 1.0}},
        "broke": {"notes": "", "scan": {"state": "failed", "message": "board is down",
                                         "jobs": None, "source": None, "at": 1.0}},
        "off": {"notes": "", "scan": {"state": "done", "jobs": 3, "message": "", "at": 1.0}},
        "busy": {"notes": "", "scan": {"state": "done", "jobs": 3, "message": "", "at": 1.0}},
    }  # fmt: skip
    names = ["done", "board", "broke", "off", "busy", "waits", "earlier", "never"]
    rows = by_name(
        ui.company_rows(
            [company(n, selected=n != "off") for n in names],
            book,
            [job_row("earlier")],
            {"busy": "running", "waits": "queued"},
        )
    )
    assert {n: rows[n]["status"] for n in names} == {
        "done": "scanned", "board": "no_board", "broke": "failed", "off": "unchecked",
        "busy": "scanning", "waits": "queued", "earlier": "scanned", "never": "not_scanned",
    }  # fmt: skip
    assert (rows["done"]["message"], rows["done"]["scanned_at"]) == ("3 jobs", 1_790_000_000.0)
    assert rows["done"]["source"] == "lever"
    assert rows["broke"]["message"] == "board is down"
    assert rows["earlier"]["scanned_at"] is None and rows["never"]["message"] == ""


def test_company_rows_carry_the_notes_and_what_the_survey_has():
    rows = ui.company_rows(
        [company("Acme", why="robots", type="startup", careers="https://acme.ai/jobs",
                 custom=True)],
        {"acme": {"notes": "met them", "scan": None}},
        [],
        {},
    )  # fmt: skip
    (acme,) = rows
    assert acme["notes"] == "met them" and acme["why"] == "robots"
    assert (acme["type"], acme["custom"]) == ("startup", True)
    assert acme["careers"] == "https://acme.ai/jobs"


def test_company_rows_list_the_jobs_the_last_scan_left_out_less_ones_since_added():
    gone = [
        {"title": "ML Engineer", "url": "https://x/1", "reason": "link couldn't be checked"},
        {"title": "AI Engineer", "url": "https://x/2", "reason": "link leads nowhere"},
    ]
    book = {"acme": {"notes": "", "scan": {"state": "done", "jobs": 0, "message": "0 jobs",
                                           "at": 1.0, "left_out": [*gone, {"x": 1}]}}}  # fmt: skip
    added = job_row("Acme") | {"url": "https://x/2"}  # added through Add job since
    rows = by_name(ui.company_rows([company("Acme"), company("Zeta")], book,
                                   [added, job_row("Other")], {}))  # fmt: skip
    assert rows["Acme"]["left_out"] == gone[:1]
    assert rows["Zeta"]["left_out"] == [] and rows["Other"]["left_out"] == []


def test_company_rows_list_the_removed_matches_the_last_scan_skipped_less_ones_restored():
    scan = {"state": "done", "jobs": 3, "message": "3 jobs", "at": 1.0, "was_removed": [4, 5, 6]}
    book = {n: {"notes": "", "scan": scan} for n in ("acme", "off")}
    rows = by_name(ui.company_rows(
        [company("Acme"), company("Off", selected=False)], book, [job_row("Other")], {},
        removed=[{"id": 4}, {"id": 6}, {"id": 99}],
    ))  # fmt: skip
    assert rows["Acme"]["was_removed"] == [4, 6]
    assert rows["Off"]["was_removed"] == [] and rows["Other"]["was_removed"] == []


def test_company_rows_list_stored_jobs_companies_that_are_not_on_the_list():
    rows = ui.company_rows(
        [company("Listed")],
        {"zed": {"notes": "cold", "scan": None}},
        [job_row("Zed"), job_row("zed", "applied", "2026-11-20"), job_row("Alpha"), job_row("")],
        {},
    )
    assert [(r["name"], r["listed"]) for r in rows] == [
        ("Listed", True), ("Alpha", False), ("Zed", False),
    ]  # fmt: skip
    zed = by_name(rows)["Zed"]
    assert (zed["status"], zed["selected"]) == ("unlisted", False)
    assert (zed["jobs"], zed["new_jobs"]) == (2, 1)
    assert zed["notes"] == "cold" and zed["last_found"] == "2026-11-20"


def clock_at(text: str):
    """A ledger clock fixed at a local time, "2026-11-26 09:00"."""
    return lambda: time.mktime(time.strptime(text, "%Y-%m-%d %H:%M"))


def test_each_apply_and_scan_run_is_logged_with_its_account_and_exit_code(tmp_path):
    ledger = ai_usage.Ledger(tmp_path / "usage.jsonl")
    launch = FakeLaunch(0, 3)
    runs = ui.Runs(launch, tmp_path / "logs", usage=ui.Usage(ledger, "a@example.com"))
    scan = ui.ScanRun(launch, tmp_path / "logs", ["scan"], usage=ui.Usage(ledger, "b@example.com"))
    runs.submit([3, 4], ["apply", "3", "4"])
    assert runs.wait_idle(10)
    scan.start(["Fidelity"])
    assert scan.wait_idle(10)
    lines = [json.loads(x) for x in (tmp_path / "usage.jsonl").read_text("utf-8").splitlines()]
    assert [(e["kind"], e["what"], e["event"], e["account"]) for e in lines] == [
        ("run", "apply", "start", "a@example.com"),
        ("run", "apply", "end", "a@example.com"),
        ("run", "scan", "start", "b@example.com"),
        ("run", "scan", "end", "b@example.com"),
    ]
    start, end = lines[0], lines[1]
    assert start["jobs"] == [3, 4] and "code" not in start
    assert end["code"] == 0 and end["started"] == start["t"] <= end["t"]
    assert lines[3]["code"] == 3 and lines[2]["companies"] == ["Fidelity"]


def test_a_run_that_cannot_start_is_logged_with_no_exit_code(tmp_path):
    def broken(args, log):
        raise OSError("no such program")

    ledger = ai_usage.Ledger()
    runs = ui.Runs(broken, tmp_path / "logs", usage=ui.Usage(ledger, "a@example.com"))
    runs.submit([3], ["apply", "3"])
    assert runs.wait_idle(10)
    end = ledger.entries()[-1]
    assert end["event"] == "end" and end["code"] is None


def test_the_daily_cap_counts_the_packets_an_account_started_and_queued_today(tmp_path):
    ledger = ai_usage.Ledger(None, clock_at("2026-11-26 09:00"))
    launch = FakeLaunch(hold=True)
    usage = ui.Usage(ledger, "a@example.com", daily_jobs=3)
    runs = ui.Runs(launch, tmp_path / "logs", usage=usage)
    runs.submit([1], ["apply", "1"])
    runs.submit([2], ["apply", "2"])  # queued behind the first: it counts too
    with pytest.raises(ui.OverLimit, match="1 more application packet can be built today"):
        runs.submit([3, 4], ["apply", "3", "4"])
    runs.submit([3], ["apply", "3"])
    with pytest.raises(ui.OverLimit, match="used today's 3 application packets"):
        runs.submit([4], ["apply", "4"])
    launch.release.set()
    assert runs.wait_idle(10)
    assert launch.calls == [["apply", "1"], ["apply", "2"], ["apply", "3"]]


def test_the_daily_cap_is_per_account_and_starts_again_the_next_day(tmp_path):
    now = {"t": clock_at("2026-11-26 23:00")()}
    ledger = ai_usage.Ledger(tmp_path / "usage.jsonl", lambda: now["t"])
    a = ui.Runs(FakeLaunch(), tmp_path / "a", usage=ui.Usage(ledger, "a@example.com", 1))
    b = ui.Runs(FakeLaunch(), tmp_path / "b", usage=ui.Usage(ledger, "b@example.com", 1))
    a.submit([1], ["apply", "1"])
    assert a.wait_idle(10)
    with pytest.raises(ui.OverLimit):
        a.submit([2], ["apply", "2"])
    b.submit([1], ["apply", "1"])  # another account's cap is its own
    assert b.wait_idle(10)
    # A restarted server reads today's runs from the log.
    again = ui.Runs(FakeLaunch(), tmp_path / "a2", usage=ui.Usage(ledger, "a@example.com", 1))
    with pytest.raises(ui.OverLimit):
        again.submit([2], ["apply", "2"])
    now["t"] = clock_at("2026-11-27 00:30")()
    again.submit([2], ["apply", "2"])
    assert again.wait_idle(10)


def test_no_apply_or_revise_run_starts_while_the_own_key_is_over_its_cap(tmp_path):
    over = {"why": "your AI key has reached its $10 monthly spending cap"}
    launch = FakeLaunch()
    runs = ui.Runs(launch, tmp_path, over_cap=lambda: over["why"])
    for what in ("apply", "revise"):
        with pytest.raises(ui.OverLimit, match=r"^Your AI key has reached its \$10 monthly"):
            runs.submit([1], [what, "1"], what=what)
    runs.submit([1], ["read-form", "1"], what="form")  # a form read isn't capped here
    assert runs.wait_idle(10)
    over["why"] = ""
    runs.submit([2], ["apply", "2"])
    assert runs.wait_idle(10)
    assert [c[0] for c in launch.calls] == ["read-form", "apply"]


def test_launch_runs_job_pipeline_as_its_own_process_into_the_log(tmp_path):
    log = tmp_path / "run.log"
    assert ui.launch(["--help"], log, cwd=tmp_path) == 0
    assert "usage: job-pipeline" in log.read_text(encoding="utf-8")


# --- the local server ---


@pytest.fixture
def site(jobs, tmp_path):
    """The server on a free port over the jobs database, with a fake launcher."""
    launch = FakeLaunch()
    db_path = tmp_path / "jobs.db"
    suggest = FakeSuggest()
    fetch = FakeFetch()
    titles = FakeTitles()
    kinds = FakeKinds()
    commute = FakeCommute()
    variants = FakeVariants()
    ws = ui.Workspace(
        open_db=lambda create=False: JobDB(db_path, create=create),
        prefs=Prefs,
        applications=jobs.applications,
        apply_args=["--db", str(db_path), "--llm", "claude"],
        runs=ui.Runs(launch, tmp_path / "logs"),
        onboarding=onboarding.Onboarding(tmp_path / "onboarding"),
        pull=onboarding.Pull(fetch),
        database=str(db_path),
        scan_run=ui.ScanRun(launch, tmp_path / "logs", ["scan", "--rescan", "--no-tick"]),
    )
    rescan = HeldFetch(hold=False)
    ws.company_scans = ui.CompanyScans(rescan, on_done=ws.book.record_scan)
    app = ui.App(
        workspace_for=lambda user: ws,
        suggest=suggest,
        suggest_titles=titles,
        classify_company=kinds,
        draft_commute=commute,
        draft_variants=variants,
        background=lambda work: work(),  # drafting runs before the answer returns
    )
    set_up_profile(SimpleNamespace(onboarding=tmp_path / "onboarding"))  # Jobs and Runs open
    server = ui.serve(app, port=0)
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    yield SimpleNamespace(
        app=app, ws=ws, port=server.server_address[1], launch=launch, ids=jobs.ids,
        applications=jobs.applications, db_path=db_path, suggest=suggest, fetch=fetch,
        onboarding=tmp_path / "onboarding", titles=titles, commute=commute, tmp_path=tmp_path,
        rescan=rescan, variants=variants, kinds=kinds, server=server,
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
    assert data["columns"] == ui.columns_for(("Financial Analyst",))  # the survey's title
    ids = site.ids
    # The survey ranks pay, then place, first: the paid Boston job leads.
    assert [j["id"] for j in data["jobs"]] == [ids.ml, ids.fde, ids.fde2, ids.gone, ids.ready,
                                               ids.uk]  # fmt: skip
    assert data["statuses"] == ["new", "ready", "applied", "interviewing", "offer", "rejected"]
    # The page is user-facing: no command line or server file path to show.
    assert "apply_command" not in data and "database" not in data


def test_jobs_api_ranks_by_company_size_when_the_survey_puts_it_first(site):
    store = onboarding.Onboarding(site.onboarding)
    store.answer("company_types", ["startup", "large"])
    store.answer(
        "companies",
        [{"name": "Acme", "type": "large", "selected": True},
         {"name": "Zeta", "type": "startup", "selected": True}],
    )  # fmt: skip
    order = [o["value"] for o in onboarding.step("priorities")["options"]]
    store.answer("priorities", ["size", *(p for p in order if p != "size")])
    jobs = call(site, "GET", "/api/jobs")[2]["jobs"]
    assert [j["company"] for j in jobs][:2] == ["Zeta", "Zeta"]  # the startup's jobs lead
    assert {j["company"] for j in jobs[2:]} == {"Acme"}


def test_jobs_api_reports_a_database_problem(site):
    def broken(create=False):
        raise DBError("database disk image is malformed")

    site.ws.open_db = broken
    status, _, data = call(site, "GET", "/api/jobs")
    assert status == 500 and data == {"error": "database disk image is malformed"}


@pytest.fixture
def new_site(site):
    """The server for an account that has no job database yet: a new user."""
    missing = site.tmp_path / "new" / "jobs.db"
    site.ws.open_db = lambda create=False: JobDB(missing, create=create)
    site.ws.database = str(missing)
    site.missing = missing
    return site


def test_jobs_api_without_a_database_says_so_and_creates_nothing(new_site):
    status, _, data = call(new_site, "GET", "/api/jobs")
    assert status == 200
    assert data["jobs"] == [] and data["no_database"] is True
    assert data["columns"] == ui.columns_for(("Financial Analyst",))
    assert not new_site.missing.exists() and not new_site.missing.parent.exists()


def test_jobs_api_with_a_database_says_it_has_one(site):
    assert call(site, "GET", "/api/jobs")[2]["no_database"] is False


def test_reading_a_job_without_a_database_is_not_found_and_creates_nothing(new_site):
    assert post(new_site, "/api/apply", {"ids": [1]})[0] == 404
    assert post(new_site, "/api/open", {"id": 1})[0] == 404
    assert download(new_site, 1, "x.docx")[0] == 404
    status, _, data = post(new_site, "/api/update", {"id": 1, "status": "applied"})
    assert status == 404 and "job-pipeline" not in data["error"]
    assert not new_site.missing.exists()


def test_adding_a_job_without_a_database_creates_it(new_site):
    body = {"company": "Manual Co", "title": "Applied AI Engineer"}
    status, _, data = post(new_site, "/api/add", body)
    assert status == 201 and data["added"] is True
    assert new_site.missing.is_file()
    assert [j["title"] for j in call(new_site, "GET", "/api/jobs")[2]["jobs"]] == [
        "Applied AI Engineer"
    ]


def test_adding_the_first_job_to_a_new_account_makes_no_empty_backup(new_site):
    new_site.ws.backups = new_site.tmp_path / "runs"
    body = {"company": "Manual Co", "title": "Applied AI Engineer"}
    assert post(new_site, "/api/add", body)[0] == 201
    assert new_site.missing.is_file()
    assert not new_site.ws.backups.exists()  # nothing was there to keep
    # Once it exists, the next add backs it up first, as an edit would.
    assert post(new_site, "/api/add", {"company": "Other Co", "title": "ML Engineer"})[0] == 201
    (backup,) = (new_site.ws.backups / date.today().isoformat() / "backup").glob("jobs-*.db")
    with JobDB(backup) as db:
        assert [r["title"] for r in db.list()] == ["Applied AI Engineer"]


# --- the Companies tab ---


def list_companies(site, *companies: dict) -> None:
    """The survey's company list, as the person left it (site's jobs are at Acme and Zeta)."""
    onboarding.Onboarding(site.onboarding).answer(
        "companies", list(companies) or [company("Acme"), company("Zeta")]
    )


def saved_companies(site) -> list[dict]:
    return call(site, "GET", "/api/onboarding")[2]["answers"].get("companies") or []


def save_companies(site, value: list[dict], base: list[dict] | None = None):
    """Save the survey's companies answer as the Profile page does, with the list it showed:
    base, or the one saved now."""
    base = saved_companies(site) if base is None else base
    body = {"step": "companies", "value": value, "base": base}
    return post(site, "/api/onboarding/answer", body)


def companies_of(site) -> dict:
    status, _, data = call(site, "GET", "/api/companies")
    assert status == 200, data
    return by_name(data["companies"])


def shown_companies(site) -> list[str]:
    return [j["company"] for j in call(site, "GET", "/api/jobs")[2]["jobs"]]


def test_a_rescan_shows_the_jobs_it_left_out_until_one_is_added_anyway(site):
    list_companies(site)
    gone = [
        {"title": "Robotics Researcher", "url": "https://example.com/jobs/7",
         "reason": "link couldn't be checked"},
        {"title": "AI Engineer", "url": "https://example.com/jobs/8",
         "reason": "posting has closed"},
    ]  # fmt: skip
    site.rescan.results["Acme"] = {"state": "done", "jobs": 0, "message": "0 jobs",
                                   "left_out": gone}  # fmt: skip
    assert post(site, "/api/companies/rescan", {"names": ["Acme"]})[0] == 202
    assert site.ws.company_scans.wait_idle(10)
    assert companies_of(site)["Acme"]["left_out"] == gone
    assert companies_of(site)["Zeta"]["left_out"] == []
    body = {"company": "Acme", "title": "Robotics Researcher", "url": "https://example.com/jobs/7"}
    assert post(site, "/api/add", body)[0] == 201  # Add anyway
    assert companies_of(site)["Acme"]["left_out"] == gone[1:]


def test_a_rescan_offers_the_removed_matches_it_skipped_until_they_are_restored(site):
    list_companies(site)
    ids = [j["id"] for j in call(site, "GET", "/api/jobs")[2]["jobs"] if j["company"] == "Acme"][:2]
    assert post(site, "/api/jobs/remove", {"ids": ids})[0] == 200
    site.rescan.results["Acme"] = {"state": "done", "jobs": 2, "message": "2 jobs",
                                   "was_removed": ids}  # fmt: skip
    assert post(site, "/api/companies/rescan", {"names": ["Acme"]})[0] == 202
    assert site.ws.company_scans.wait_idle(10)
    assert companies_of(site)["Acme"]["was_removed"] == ids
    assert post(site, "/api/jobs/restore", {"ids": ids[:1]})[0] == 200
    assert companies_of(site)["Acme"]["was_removed"] == ids[1:]


def test_the_companies_api_lists_the_surveys_companies_with_their_jobs(site):
    list_companies(site)
    got = companies_of(site)
    assert list(got) == ["Acme", "Zeta"]
    assert (got["Acme"]["jobs"], got["Acme"]["new_jobs"]) == (4, 1)
    assert got["Zeta"]["status"] == "scanned"  # it has jobs from an earlier scan
    assert server_paths(call(site, "GET", "/api/companies")[2], site.tmp_path) == []


def test_unchecking_a_company_takes_its_jobs_off_the_jobs_page_until_checked_again(site):
    list_companies(site)
    status, _, data = post(site, "/api/companies/select", {"name": "zeta", "selected": False})
    assert status == 200 and by_name(data["companies"])["Zeta"]["status"] == "unchecked"
    assert "Zeta" not in shown_companies(site)
    assert call(site, "GET", "/api/jobs")[2]["hidden"] == 2
    assert onboarding.Onboarding(site.onboarding).selected_companies() == ["Acme"]
    with JobDB(site.db_path) as db:
        assert {r["company"] for r in db.list()} == {"Acme", "Zeta"}  # nothing deleted
    post(site, "/api/companies/select", {"name": "Zeta", "selected": True})
    assert "Zeta" in shown_companies(site)
    assert call(site, "GET", "/api/jobs")[2]["hidden"] == 0


def test_the_last_checked_company_cant_be_unchecked(site):
    list_companies(site, company("Acme"), company("Zeta", selected=False))
    status, _, data = post(site, "/api/companies/select", {"name": "Acme", "selected": False})
    assert status == 400 and "select at least 1" in data["error"]
    assert onboarding.Onboarding(site.onboarding).selected_companies() == ["Acme"]


def test_a_company_added_is_checked_listed_and_scanned(site):
    list_companies(site)
    body = {"name": "  Globex  Corp ", "careers": "https://globex.example/careers"}
    status, _, data = post(site, "/api/companies/add", body)
    assert status == 201 and data["added"] is True and data["queued"] == ["Globex Corp"]
    assert site.ws.company_scans.wait_idle(10)
    assert site.rescan.calls == ["Globex Corp"]
    got = companies_of(site)["Globex Corp"]
    assert got["selected"] and got["custom"] and got["careers"] == "https://globex.example/careers"
    assert (got["status"], got["message"]) == ("scanned", "2 jobs")
    assert "Globex Corp" in onboarding.Onboarding(site.onboarding).selected_companies()


def test_adding_a_company_already_listed_ticks_it_again(site):
    list_companies(site, company("Acme"), company("Zeta", selected=False))
    status, _, data = post(site, "/api/companies/add", {"name": "zeta"})
    assert status == 201 and data["added"] is False
    assert onboarding.Onboarding(site.onboarding).selected_companies() == ["Acme", "Zeta"]


MORE = "/api/companies/more"


def find_more(site, count=20):
    """Ask for more companies with the field and job title the search needs answered."""
    post(site, "/api/onboarding/answer", {"step": "fields", "value": ["Finance & Banking"]})
    post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Financial Analyst"]})
    return post(site, MORE, {"count": count})


def test_more_companies_are_found_beyond_every_one_on_the_companies_page(site):
    # Acme was unticked and Zeta is only in the stored jobs: both are on the page already.
    list_companies(site, company("Acme", selected=False), company("Hooli"))
    assert call(site, "GET", MORE)[2] == {"state": "idle", "error": "", "companies": []}
    status, _, data = find_more(site, 15)
    assert status == 202 and data["state"] == "done"
    (basis,) = site.suggest.calls
    assert basis["count"] == 15 and basis["listed"] == ["Acme", "Hooli", "Zeta"]
    assert basis["fields"] == ["Finance & Banking"] and basis["titles"] == ["Financial Analyst"]
    assert site.suggest.backends == [site.ws.own_ai()]
    assert [c["name"] for c in data["companies"]] == ["Fidelity", "Vanguard"]
    assert call(site, "GET", MORE)[2] == data
    # Only shown: the list, the survey's suggestions and its number stay as they were.
    assert [c["name"] for c in saved_companies(site)] == ["Acme", "Hooli"]
    view = call(site, "GET", "/api/onboarding")[2]
    assert view["suggested"] is None and "company_count" not in view["answers"]


def test_finding_more_again_keeps_the_ones_found_and_asks_beyond_them(site):
    list_companies(site)
    find_more(site)
    site.suggest.companies = [{"name": "vanguard"}, {"name": "Schwab"}]
    data = find_more(site)[2]
    assert site.suggest.calls[1]["listed"] == ["Acme", "Zeta", "Fidelity", "Vanguard"]
    assert [c["name"] for c in data["companies"]] == ["Fidelity", "Vanguard", "Schwab"]


def test_the_found_companies_picked_are_added_checked_and_scanned(site):
    list_companies(site)
    site.suggest.companies = [
        {"name": "Fidelity", "why": "asset manager", "type": "large",
         "careers": "https://fidelity.example.com/jobs"},
        {"name": "Vanguard", "why": "index funds"},
    ]  # fmt: skip
    find_more(site)
    status, _, data = post(site, f"{MORE}/add", {"names": ["fidelity"]})
    assert status == 201 and data["added"] == data["queued"] == ["Fidelity"]
    assert [c["name"] for c in data["more"]["companies"]] == ["Vanguard"]
    assert site.ws.company_scans.wait_idle(10)
    assert site.rescan.calls == ["Fidelity"]
    assert saved_companies(site)[-1] == {
        "name": "Fidelity", "why": "asset manager", "selected": True, "custom": False,
        "type": "large", "careers": "https://fidelity.example.com/jobs",
    }  # fmt: skip
    assert site.kinds.calls == []  # its kind came with it


def test_a_found_company_added_another_way_meanwhile_is_left_as_it_is(site):
    list_companies(site)
    find_more(site)
    list_companies(site, company("Acme"), company("Vanguard", selected=False))
    assert [c["name"] for c in call(site, "GET", MORE)[2]["companies"]] == ["Fidelity"]
    status, _, data = post(site, f"{MORE}/add", {"names": ["Vanguard", "Fidelity"]})
    assert status == 201 and data["added"] == ["Fidelity"]
    assert companies_of(site)["Vanguard"]["selected"] is False


def test_a_found_companys_unusable_link_is_dropped_so_it_can_still_be_added(site):
    list_companies(site)
    site.suggest.companies = [
        {"name": "Fidelity", "why": "w" * 300, "careers": "http://10.0.0.5/jobs"},
        {"name": "Acme"}, {"name": "Vanguard", "careers": "https://www.linkedin.com/x"},
    ]  # fmt: skip
    found = find_more(site)[2]["companies"]
    assert [(c["name"], c["careers"]) for c in found] == [("Fidelity", ""), ("Vanguard", "")]
    assert post(site, f"{MORE}/add", {"names": ["Fidelity", "Vanguard"]})[0] == 201


def test_a_running_search_for_more_companies_carries_on_instead_of_starting_again(site):
    list_companies(site)
    find_more(site)
    held = []
    site.app.background = held.append
    assert post(site, MORE, {"count": 5})[2]["state"] == "running"
    assert post(site, MORE, {"count": 5})[2]["state"] == "running"
    assert len(held) == 1
    held[0]()
    assert call(site, "GET", MORE)[2]["state"] == "done"


def test_a_failed_search_for_more_companies_says_why_and_keeps_the_ones_found(site):
    list_companies(site)
    find_more(site)
    site.suggest.error = f"timed out reading {site.tmp_path / 'secret.txt'}"
    data = find_more(site)[2]
    assert data["state"] == "failed" and "timed out" in data["error"]
    assert server_paths(data, site.tmp_path) == []
    assert [c["name"] for c in data["companies"]] == ["Fidelity", "Vanguard"]


@pytest.mark.parametrize("body", [{}, {"count": 0}, {"count": 101}, {"count": "5"}, [5]])
def test_a_search_for_more_companies_needs_a_number_from_1_to_100(site, body):
    list_companies(site)
    status, _, data = post(site, MORE, body)
    assert status == 400 and "1 to 100" in data["error"]
    assert site.suggest.calls == []


def test_a_search_for_more_companies_needs_the_accounts_ai(site):
    list_companies(site)
    site.ws.ai = False
    assert find_more(site)[0] == 403
    assert site.suggest.calls == []


def test_a_search_for_more_companies_asks_for_no_more_than_the_list_has_room_for(site):
    many = [company(f"Co {n}") for n in range(onboarding.COMPANY_LIMIT)]
    list_companies(site, *many[:-3])
    find_more(site, 50)
    assert site.suggest.calls[0]["count"] == 3
    list_companies(site, *many)
    status, _, data = find_more(site, 50)
    assert status == 409 and str(onboarding.COMPANY_LIMIT) in data["error"]


@pytest.mark.parametrize("body", [{}, {"names": []}, {"names": "Fidelity"}, {"names": [1]}, []])
def test_adding_found_companies_needs_their_names(site, body):
    list_companies(site)
    assert post(site, f"{MORE}/add", body)[0] == 400


def test_adding_a_company_that_wasnt_found_is_refused(site):
    list_companies(site)
    status, _, data = post(site, f"{MORE}/add", {"names": ["Globex"]})
    assert status == 404 and "Globex" in data["error"]
    assert list(companies_of(site)) == ["Acme", "Zeta"]


def test_a_company_typed_in_gets_its_kind_from_the_ai_and_it_is_saved(site):
    list_companies(site)
    site.kinds.kinds["Globex Corp"] = "large"
    post(site, "/api/companies/add", {"name": "Globex Corp"})
    assert site.kinds.calls == ["Globex Corp"]
    assert site.kinds.backends == [site.ws.own_ai()]
    assert companies_of(site)["Globex Corp"]["type"] == "large"
    saved = onboarding.Onboarding(site.onboarding).answers()
    assert ("Globex Corp", "large") in onboarding.employer_types(saved)


@pytest.mark.parametrize("failure", ["off", "fails"])
def test_a_company_typed_in_keeps_no_kind_and_saves_when_the_ai_cannot_give_one(site, failure):
    list_companies(site)
    if failure == "off":
        site.ws.ai = False
    else:
        site.kinds.error = "copilot exited 1"
    status, _, data = post(site, "/api/companies/add", {"name": "Globex"})
    assert status == 201 and data["added"] is True
    assert site.kinds.calls == ([] if failure == "off" else ["Globex"])
    got = companies_of(site)["Globex"]
    assert got["type"] == "" and got["selected"] and got["custom"]
    saved = onboarding.Onboarding(site.onboarding).answers()
    assert onboarding.employer_types(saved) == ()


def test_a_company_typed_in_keeps_the_kind_of_an_account_with_its_own_ai_key(site):
    list_companies(site)
    site.ws.ai = False
    site.ws.credential = SimpleNamespace(saved=lambda: True)
    site.ws.own_ai = lambda: "its own"
    post(site, "/api/companies/add", {"name": "Globex"})
    assert site.kinds.backends == ["its own"]
    assert companies_of(site)["Globex"]["type"] == "startup"


def test_a_kind_that_arrives_after_the_answer_reaches_the_prefs_file(site):
    list_companies(site)
    site.ws.prefs_path = site.tmp_path / "prefs.yaml"
    site.kinds.kinds["Globex"] = "large"
    post(site, "/api/companies/add", {"name": "Globex"})
    written = yaml.safe_load(site.ws.prefs_path.read_text(encoding="utf-8"))
    assert written["employer_types"] == {"Globex": "large"}


def test_a_company_removed_before_its_kind_arrives_stays_removed(site):
    list_companies(site)

    def remove_then_answer(name, backend=None):
        post(site, "/api/companies/remove", {"name": name})
        return "large"

    site.app.classify_company = remove_then_answer
    post(site, "/api/companies/add", {"name": "Globex"})
    assert "Globex" not in companies_of(site)


def test_a_company_whose_kind_is_on_its_way_is_not_asked_about_again(site):
    list_companies(site)
    calls = []

    def answer_again_then_classify(name, backend=None):
        calls.append(name)
        typed = company(name, custom=True)
        assert save_companies(site, [typed])[0] == 200
        return "large"

    site.app.classify_company = answer_again_then_classify
    post(site, "/api/companies/add", {"name": "Globex"})
    assert calls == ["Globex"]
    assert companies_of(site)["Globex"]["type"] == "large"


def test_adding_a_company_already_listed_does_not_ask_the_ai_again(site):
    list_companies(site, company("Acme"), company("Zeta", selected=False, custom=True))
    post(site, "/api/companies/add", {"name": "zeta"})
    assert site.kinds.calls == []
    assert companies_of(site)["Zeta"]["type"] == ""


def test_the_surveys_companies_answer_gives_a_kind_to_typed_in_companies_only(site):
    drafted = company("Acme", type="large")
    typed = company("Globex", custom=True)
    already = company("Initech", custom=True, type="small")
    save_companies(site, [drafted, typed, already, company("Zeta")])
    assert site.kinds.calls == ["Globex"]
    got = companies_of(site)
    assert (got["Acme"]["type"], got["Globex"]["type"]) == ("large", "startup")
    assert (got["Initech"]["type"], got["Zeta"]["type"]) == ("small", "")


def test_a_save_from_a_page_opened_before_companies_tab_changes_undoes_none_of_them(site):
    list_companies(site, company("Acme"), company("Globex"), company("Zeta"))
    opened = saved_companies(site)  # by the Profile page, and by a second tab
    post(site, "/api/companies/remove", {"name": "Acme"})
    post(site, "/api/companies/add", {"name": "Initech"})
    post(site, "/api/companies/select", {"name": "Zeta", "selected": False})
    left = {"Globex": True, "Initech": True, "Zeta": False}
    status, _, view = save_companies(site, opened, base=opened)  # saved without a change
    assert status == 200
    assert {c["name"]: c["selected"] for c in view["answers"]["companies"]} == left
    assert companies_of(site)["Initech"]["type"] == "startup"  # the kind the AI gave it stays
    # The second tab's own changes are made, and still undo nothing.
    changed = [c | {"selected": c["name"] != "Globex"} for c in opened]
    changed.append(company("Hooli", custom=True))
    assert save_companies(site, changed, base=opened)[0] == 200
    now = {c["name"]: c["selected"] for c in saved_companies(site)}
    assert now == left | {"Globex": False, "Hooli": True}


def test_a_kind_given_in_the_background_neither_refuses_nor_is_lost_to_an_open_page(site):
    held = []
    site.app.background = held.append
    list_companies(site)
    typed = [*saved_companies(site), company("Globex", custom=True)]
    opened = save_companies(site, typed)[2]["answers"]["companies"]
    (classify,) = held
    classify()
    unticked = [c | {"selected": c["name"] != "Acme"} for c in opened]
    assert save_companies(site, unticked, base=opened)[0] == 200
    got = companies_of(site)
    assert got["Globex"]["type"] == "startup" and got["Acme"]["selected"] is False


def test_a_companies_save_that_names_no_list_it_was_made_from_is_refused(site):
    list_companies(site)
    body = {"step": "companies", "value": [company("Acme")]}
    status, _, data = post(site, "/api/onboarding/answer", body)
    assert status == 409 and "reload the page" in data["error"]
    assert list(companies_of(site)) == ["Acme", "Zeta"]


@pytest.mark.parametrize(
    "body",
    [{}, {"name": ""}, {"name": 12}, {"name": "X", "careers": "https://www.indeed.com/cmp/x"},
     {"name": "X", "careers": "not a link"}],
)  # fmt: skip
def test_adding_a_company_refuses_a_bad_request(site, body):
    list_companies(site)
    assert post(site, "/api/companies/add", body)[0] == 400
    assert list(companies_of(site)) == ["Acme", "Zeta"]


def test_notes_on_a_company_are_saved_and_shown(site):
    list_companies(site)
    status, _, data = post(site, "/api/companies/notes", {"name": "acme", "notes": "met at a fair"})
    assert status == 200 and by_name(data["companies"])["Acme"]["notes"] == "met at a fair"
    assert companies_of(site)["Acme"]["notes"] == "met at a fair"


def test_a_company_not_on_the_list_is_not_found(site):
    list_companies(site)
    for path, body in [
        ("/api/companies/notes", {"name": "Nope", "notes": "x"}),
        ("/api/companies/select", {"name": "Nope", "selected": False}),
        ("/api/companies/remove", {"name": "Nope"}),
        ("/api/companies/rescan", {"names": ["Nope"]}),
    ]:
        assert post(site, path, body)[0] == 404, path


@pytest.mark.parametrize(
    "path, body",
    [("/api/companies/notes", {"name": "Acme"}), ("/api/companies/notes", {"name": "Acme",
                                                                           "notes": 3}),
     ("/api/companies/select", {"name": "Acme", "selected": "no"}),
     ("/api/companies/remove", {"name": ["Acme"]}), ("/api/companies/rescan", {"names": "Acme"}),
     ("/api/companies/rescan", {"names": []})],
)  # fmt: skip
def test_the_company_routes_refuse_a_bad_request(site, path, body):
    list_companies(site)
    assert post(site, path, body)[0] == 400


def forget_note(site):
    """Clear the ML job's note, so it is a job the person hasn't started on."""
    with JobDB(site.db_path) as db:
        db.update(site.ids.ml, notes="")


def test_removing_a_company_keeps_a_job_with_a_note(site):
    list_companies(site)
    status, _, data = post(site, "/api/companies/remove", {"name": "Acme"})
    assert status == 200 and (data["deleted_jobs"], data["kept_jobs"]) == (0, 4)
    assert stored(site, site.ids.ml)["notes"] == "met them at a fair"


def test_removing_a_company_deletes_its_untouched_jobs_and_its_notes(site):
    forget_note(site)
    list_companies(site)
    post(site, "/api/companies/notes", {"name": "Acme", "notes": "x"})
    status, _, data = post(site, "/api/companies/remove", {"name": "acme"})
    assert status == 200 and (data["deleted_jobs"], data["kept_jobs"]) == (1, 3)
    assert [(c["name"], c["listed"]) for c in data["companies"]] == [
        ("Zeta", True),
        ("Acme", False),
    ]
    with JobDB(site.db_path) as db:
        acme = [r for r in db.list() if r["company"] == "Acme"]
    assert len(acme) == 3 and all(r["status"] != "new" for r in acme)
    list_companies(site, company("Zeta"), company("Acme"))  # listed again: no old notes
    assert companies_of(site)["Acme"]["notes"] == ""


def test_a_company_counts_as_untouched_the_jobs_removing_it_deletes(site):
    with JobDB(site.db_path) as db:
        ids = [insert(db, title=f"Role {n}", company="Solo") for n in range(6)]
        db.update(ids[0], pay="$120,000/year")
        db.update(ids[1], network="Sam Rivera")
        db.update(ids[2], notes="ask Sam")
        db.update(ids[3], status="applied")
    solo = companies_of(site)["Solo"]
    assert (solo["jobs"], solo["new_jobs"], solo["untouched_jobs"]) == (6, 5, 2)
    status, _, data = post(site, "/api/companies/remove", {"name": "Solo"})
    assert status == 200 and (data["deleted_jobs"], data["kept_jobs"]) == (2, 4)


def test_the_jobs_view_says_which_jobs_are_started(site):
    with JobDB(site.db_path) as db:
        plain = insert(db, title="Plain Role", company="Solo")
        staged = insert(db, title="Staged Role", company="Solo")
        db.set_stage(staged, "screening")
    rows = {r["id"]: r for r in call(site, "GET", "/api/jobs")[2]["jobs"]}
    assert (rows[plain]["started"], rows[staged]["started"]) == (False, True)
    assert not any(k.startswith("_") for r in rows.values() for k in r)


def test_a_company_only_in_stored_jobs_can_take_notes_be_added_or_be_removed(site):
    forget_note(site)
    with JobDB(site.db_path) as db:
        insert(db, title="Solo Role", company="Solo")
    list_companies(site, company("Zeta"))
    got = companies_of(site)
    assert (got["Acme"]["listed"], got["Acme"]["status"], got["Acme"]["jobs"]) == (
        False, "unlisted", 4,
    )  # fmt: skip
    assert (got["Solo"]["listed"], got["Solo"]["jobs"]) == (False, 1)
    status, _, data = post(site, "/api/companies/notes", {"name": "acme", "notes": "ask Sam"})
    assert status == 200 and by_name(data["companies"])["Acme"]["notes"] == "ask Sam"
    assert post(site, "/api/companies/select", {"name": "Acme", "selected": False})[0] == 404
    assert post(site, "/api/companies/rescan", {"names": ["Acme"]})[0] == 404
    status, _, data = post(site, "/api/companies/add", {"name": "Acme"})
    assert status == 201 and data["added"]
    acme = by_name(data["companies"])["Acme"]
    assert (acme["listed"], acme["selected"], acme["notes"]) == (True, True, "ask Sam")
    list_companies(site, company("Zeta"))  # Acme is unlisted again, and Zeta is the only listed one
    status, _, data = post(site, "/api/companies/remove", {"name": "Acme"})
    assert status == 200 and (data["deleted_jobs"], data["kept_jobs"]) == (1, 3)
    assert by_name(data["companies"])["Acme"]["notes"] == ""
    assert by_name(data["companies"])["Acme"]["listed"] is False
    status, _, data = post(site, "/api/companies/remove", {"name": "Solo"})
    assert status == 200 and (data["deleted_jobs"], data["kept_jobs"]) == (1, 0)
    assert "Solo" not in by_name(data["companies"])
    assert post(site, "/api/companies/notes", {"name": "Nowhere", "notes": "x"})[0] == 404
    assert post(site, "/api/companies/remove", {"name": "Nowhere"})[0] == 404


def test_removing_the_last_checked_company_is_refused_and_keeps_its_jobs(site):
    list_companies(site, company("Acme"), company("Zeta", selected=False))
    status, _, data = post(site, "/api/companies/remove", {"name": "Acme"})
    assert status == 400 and "select at least 1" in data["error"]
    with JobDB(site.db_path) as db:
        assert len([r for r in db.list() if r["company"] == "Acme"]) == 4


def test_removing_a_company_backs_up_the_database_first(site):
    site.ws.backups = site.tmp_path / "backups"
    list_companies(site)
    post(site, "/api/companies/remove", {"name": "Zeta"})
    (copy,) = (site.ws.backups / date.today().isoformat() / "backup").iterdir()
    with JobDB(copy) as db:
        assert "Zeta" in {r["company"] for r in db.list()}


def test_rescanning_a_company_queues_it_and_keeps_how_it_went(site):
    list_companies(site)
    site.rescan.results["Zeta"] = {"state": "skipped", "message": "no job board on file yet"}
    status, _, data = post(site, "/api/companies/rescan", {"names": ["acme", "Zeta"]})
    assert status == 202 and data["queued"] == ["Acme", "Zeta"]  # by their listed names
    assert site.ws.company_scans.wait_idle(10)
    got = companies_of(site)
    assert (got["Acme"]["status"], got["Zeta"]["status"]) == ("scanned", "no_board")
    assert got["Zeta"]["message"] == "no job board on file yet" and got["Acme"]["scanned_at"]


def test_a_company_rescanning_shows_as_scanning(site):
    list_companies(site)
    site.rescan.release.clear()
    post(site, "/api/companies/rescan", {"names": ["Acme", "Zeta"]})
    wait_for(lambda: companies_of(site)["Acme"]["status"] == "scanning")
    assert companies_of(site)["Zeta"]["status"] == "queued"
    site.rescan.release.set()
    assert site.ws.company_scans.wait_idle(10)


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/companies/remove", {"name": "typo inc"}),
        ("/api/companies/select", {"name": "typo inc", "selected": False}),
        ("/api/companies/toggle", {"name": "typo inc"}),
        ("/api/onboarding/answer", {"step": "companies", "value": [company("Acme")],
                                    "base": [company("Acme"), company("Typo Inc")]}),
    ],
)  # fmt: skip
def test_removing_or_unticking_a_company_drops_its_queued_scan(site, path, body):
    list_companies(site, company("Acme"), company("Typo Inc"))
    site.rescan.release.clear()
    post(site, "/api/companies/rescan", {"names": ["Acme", "Typo Inc"]})
    wait_for(lambda: site.ws.company_scans.states().get("acme") == "running")
    status, _, data = post(site, path, body)
    assert status == 200, data
    assert site.ws.company_scans.states() == {"acme": "running"}
    site.rescan.release.set()
    assert site.ws.company_scans.wait_idle(10)
    assert site.rescan.calls == ["Acme"]
    assert site.ws.book.entry("Typo Inc")["scan"] is None


def test_a_company_removed_while_it_is_scanned_gets_no_outcome(site):
    list_companies(site, company("Acme"), company("Typo Inc"))
    site.rescan.release.clear()
    post(site, "/api/companies/rescan", {"names": ["Typo Inc"]})
    wait_for(lambda: site.ws.company_scans.states() == {"typo inc": "running"})
    assert post(site, "/api/companies/remove", {"name": "Typo Inc"})[0] == 200
    site.rescan.release.set()
    assert site.ws.company_scans.wait_idle(10)
    assert "typo inc" not in site.ws.book.entries()
    assert "Typo Inc" not in companies_of(site)


def test_an_unchecked_company_isnt_rescanned(site):
    list_companies(site, company("Acme"), company("Zeta", selected=False))
    status, _, data = post(site, "/api/companies/rescan", {"names": ["Zeta"]})
    assert status == 409 and "Check Zeta" in data["error"]
    assert site.rescan.calls == []


BOARD = "/api/companies/board"
ACME_BOARD = "https://boards.greenhouse.io/acme"


def test_a_job_board_link_added_to_a_listed_company_is_kept_and_scanned(site):
    list_companies(site)
    post(site, "/api/companies/notes", {"name": "Acme", "notes": "met at the fair"})
    status, _, data = post(site, BOARD, {"name": "acme", "url": f"  {ACME_BOARD} "})
    assert status == 200 and data["queued"] == ["Acme"]
    assert data["company"]["source"] == {"source": "greenhouse", "board": "acme"}
    assert site.ws.effective_sources()["Acme"] == {"source": "greenhouse", "board": "acme"}
    assert site.ws.company_scans.wait_idle(10)
    assert site.rescan.calls == ["Acme"]
    got = companies_of(site)
    assert list(got) == ["Acme", "Zeta"]  # the same entry, not a second one
    assert (got["Acme"]["careers"], got["Acme"]["notes"]) == (ACME_BOARD, "met at the fair")
    assert got["Acme"]["jobs"] == 4  # its saved jobs stay


def test_a_careers_page_link_is_kept_for_the_ai_to_read(site):
    list_companies(site)
    url = "https://acme.example/careers"
    status, _, data = post(site, BOARD, {"name": "Acme", "url": url})
    assert status == 200
    assert data["company"]["source"] == {"source": "llm", "careers_url": url}


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"name": "Nope", "url": ACME_BOARD}, 404),
        ({"name": "Acme"}, 400),
        ({"name": "Acme", "url": "  "}, 400),
        ({"name": "Acme", "url": 7}, 400),
        ({"url": ACME_BOARD}, 400),
        ({"name": "Acme", "url": "https://www.linkedin.com/company/acme/jobs"}, 400),
        ({"name": "Acme", "url": "http://127.0.0.1/careers"}, 400),
        ({"name": "Acme", "url": "not a link"}, 400),
    ],
)
def test_a_job_board_link_that_cant_be_used_changes_nothing(site, body, status):
    list_companies(site)
    before = companies_of(site)
    got, _, data = post(site, BOARD, body)
    assert got == status and data["error"]
    assert companies_of(site) == before
    assert site.rescan.calls == []


def test_a_job_board_link_for_an_unchecked_company_is_kept_without_a_scan(site):
    list_companies(site, company("Acme"), company("Zeta", selected=False))
    status, _, data = post(site, BOARD, {"name": "Zeta", "url": "https://jobs.lever.co/zeta"})
    assert status == 200 and data["queued"] == []
    assert not data["company"]["selected"]
    assert data["company"]["source"] == {"source": "lever", "site": "zeta"}


def test_a_job_board_link_waits_for_a_scan_already_running(site):
    # That scan read the old board, and a company being scanned isn't queued again.
    list_companies(site)
    site.rescan.release.clear()
    post(site, "/api/companies/rescan", {"names": ["Acme"]})
    wait_for(lambda: site.ws.company_scans.states() == {"acme": "running"})
    status, _, data = post(site, BOARD, {"name": "Acme", "url": ACME_BOARD})
    assert status == 409 and "being scanned" in data["error"]
    assert "Acme" not in site.ws.book.sources_map()
    site.rescan.release.set()
    assert site.ws.company_scans.wait_idle(10)


def test_rescanning_needs_a_server_that_can(site):
    list_companies(site)
    site.ws.company_scans = None
    assert post(site, "/api/companies/rescan", {"names": ["Acme"]})[0] == 503
    status, _, data = post(site, "/api/companies/add", {"name": "Globex"})
    assert status == 201 and data["queued"] == []  # listed, scanned with the others later
    assert call(site, "GET", "/api/companies")[2]["can_rescan"] is False


def test_the_companies_tab_shows_the_setup_pull_and_the_scan_as_they_run(site):
    list_companies(site)
    site.launch.release.clear()
    site.ws.scan_run.start(["Zeta"])
    pull_fetch = HeldFetch()
    site.ws.pull = onboarding.Pull(pull_fetch)
    site.ws.pull.start(["Acme"])
    wait_for(lambda: pull_fetch.calls == ["Acme"])
    got = companies_of(site)
    assert (got["Acme"]["status"], got["Zeta"]["status"]) == ("scanning", "scanning")
    pull_fetch.release.set()
    site.launch.release.set()
    assert site.ws.pull.wait_idle(10) and site.ws.scan_run.wait_idle(10)


def test_the_company_routes_need_the_pages_token(site):
    list_companies(site)
    status, _, _ = call(site, "POST", "/api/companies/remove", {"name": "Acme"})
    assert status == 403
    assert "Acme" in companies_of(site)


def test_the_companies_tab_button_starts_hidden_like_jobs(site):
    page = call(site, "GET", "/")[2]
    assert "hidden" in tab_button(page, "companies") and 'id="tab-companies"' in page


# --- jobs and runs stay closed until the profile is set up ---

# Every route that reads or changes the account's jobs or runs, with a request it would take.
JOB_ROUTES = [
    ("GET", "/api/jobs", None),
    ("GET", "/api/runs", None),
    ("POST", "/api/apply", {"ids": [1]}),
    ("POST", "/api/open", {"id": 1}),
    ("POST", "/api/update", {"id": 1, "status": "applied"}),
    ("POST", "/api/order", {"ids": [1]}),
    ("POST", "/api/jobs/remove", {"id": 1}),
    ("POST", "/api/jobs/restore", {"ids": [1]}),
    ("POST", "/api/jobs/toggle", {"id": 1}),
    ("GET", "/api/jobs/removed", None),
    ("GET", "/api/jobs/links", None),
    ("POST", "/api/jobs/links", {}),
    ("POST", "/api/jobs/unmark", {"id": 1, "fields": ["pay"]}),
    ("POST", "/api/columns", {"order": ["company"], "hidden": []}),
    ("GET", "/api/discover", None),
    ("POST", "/api/discover", {}),
    ("POST", "/api/add", {"company": "Manual Co", "title": "Applied AI Engineer"}),
    ("GET", "/api/packet/4/x.docx", None),
    ("POST", "/api/runs/answer", {"run": 1, "ask": 1, "answers": []}),
    ("GET", "/api/review/4", None),
    ("GET", "/api/review/4/packet.zip", None),
    ("GET", "/api/review/4/packet-with-pdfs.zip", None),
    ("GET", "/api/review/4/pdf/resume", None),
    ("GET", "/api/review/4/resume.pdf", None),
    ("GET", "/api/review/4/image/resume/image1.png", None),
    ("POST", "/api/review/revise", {"id": 4, "piece": "resume", "request": "Shorter"}),
    ("POST", "/api/review/undo", {"id": 4, "piece": "resume"}),
    ("GET", "/api/companies", None),
    ("POST", "/api/companies/add", {"name": "Globex"}),
    ("POST", "/api/companies/select", {"name": "Fidelity", "selected": False}),
    ("POST", "/api/companies/toggle", {"name": "Fidelity"}),
    ("POST", "/api/companies/notes", {"name": "Fidelity", "notes": "x"}),
    ("POST", "/api/companies/remove", {"name": "Fidelity"}),
    ("POST", "/api/companies/rescan", {"names": ["Fidelity"]}),
    ("POST", "/api/companies/board", {"name": "Fidelity", "url": "https://jobs.lever.co/fidelity"}),
    ("POST", "/api/companies/refresh", {}),
    ("POST", "/api/companies/widths", {"widths": {"notes": 300}}),
]


@pytest.fixture
def unfinished(site):
    """The server for an account that hasn't answered the setup survey yet (site's is answered),
    with jobs already saved."""
    shutil.rmtree(site.onboarding)
    return site


def request(site, method: str, path: str, body):
    return post(site, path, body) if method == "POST" else call(site, method, path)


@pytest.mark.parametrize("method, path, body", JOB_ROUTES)
def test_job_and_run_routes_wait_for_the_profile_to_be_set_up(unfinished, method, path, body):
    status, _, data = request(unfinished, method, path, body)
    assert status == 409 and data == {"error": ui.SET_UP_FIRST}
    assert unfinished.launch.calls == [] and unfinished.ws.runs.snapshot() == []


def test_a_job_route_refused_during_setup_changes_nothing(unfinished):
    post(unfinished, "/api/add", {"company": "Manual Co", "title": "Applied AI Engineer"})
    post(unfinished, "/api/update", {"id": unfinished.ids.ml, "status": "applied"})
    with JobDB(unfinished.db_path) as db:
        rows = db.list()
    assert "Applied AI Engineer" not in [r["title"] for r in rows]
    assert next(r for r in rows if r["id"] == unfinished.ids.ml)["status"] == "new"


def answer_minimal_survey(site, *, leave_out: str = "") -> None:
    """Walk the survey through the server as an API client would: every step answered with the
    least it takes, uploads skipped, and the all-optional fields steps (Links, Relocation, Work
    authorization) sent with nothing the step knows, so they stay unanswered. The optional
    references aren't sent, nor is leave_out."""
    status, _, view = call(site, "GET", "/api/onboarding")
    assert status == 200
    for spec in view["steps"]:
        sid, kind = spec["id"], spec["kind"]
        if sid == leave_out or kind == "references":
            continue
        options = [o["value"] if isinstance(o, dict) else o for o in spec.get("options") or []]
        if kind == "file":
            post(site, "/api/onboarding/skip", {"step": sid})
            continue
        value = {
            "personal": {"name": "Sam Worker", "email": "sam@example.com", "city": "Denver",
                         "state": "CO"},
            "experiences": [{"title": "Lead Technician", "description": "HVAC & controls"}],
        }.get(sid)  # fmt: skip
        if value is None:
            value = {
                "companies": [{"name": "Acme", "selected": True}],
                "multi": options[:1] or ["General"],
                "single": (options or ["Any"])[0],
                "rank": options or ["Pay"],
                "fields": {"summary": "Ready"},  # not one of the step's fields: refused
                "text": "No extra notes",
            }[kind]
        post(site, "/api/onboarding/answer", {"step": sid, "value": value})


def test_a_survey_sent_without_its_optional_steps_opens_company_and_job_management(unfinished):
    site = unfinished
    answer_minimal_survey(site)
    view = call(site, "GET", "/api/onboarding")[2]
    assert view["complete"] is False and view["set_up"] is True  # links etc. never answered

    status, _, added = post(
        site,
        "/api/companies/add",
        {"name": "Beacon Builders", "url": "https://beaconbuilders.example.com/careers"},
    )
    assert status == 201 and added["added"] is True, added
    assert site.ws.company_scans.wait_idle(10)

    status, _, off = post(site, "/api/companies/toggle", {"name": "Beacon Builders"})
    assert status == 200 and off["company"]["selected"] is False
    status, _, on = post(site, "/api/companies/toggle", {"name": "Beacon Builders"})
    assert status == 200 and on["company"]["selected"] is True

    site.rescan.calls.clear()
    status, _, queued = post(site, "/api/companies/refresh", {"name": "Beacon Builders"})
    assert status == 202 and queued["queued"] == ["Beacon Builders"]
    assert site.ws.company_scans.wait_idle(10)

    status, _, removed = post(site, "/api/companies/remove", {"name": "Beacon Builders"})
    assert status == 200, removed
    assert "Beacon Builders" not in companies_of(site)

    status, _, job = post(site, "/api/add", {"company": "Acme", "title": "Maintenance Tech"})
    assert status == 201 and job["added"] is True
    assert call(site, "GET", "/api/jobs")[0] == 200

    for agg_url in (
        "https://www.linkedin.com/jobs/view/1234567890",
        "https://www.indeed.com/viewjob?jk=abcdef123456",
    ):
        body = {"company": "Acme", "title": "Maintenance Technician", "url": agg_url}
        assert post(site, "/api/add", body)[0] in (400, 422)


@pytest.mark.parametrize("leave_out", ["personal", "experience", "companies", "resume"])
def test_a_survey_missing_a_step_that_asks_for_something_still_waits(unfinished, leave_out):
    answer_minimal_survey(unfinished, leave_out=leave_out)
    assert call(unfinished, "GET", "/api/onboarding")[2]["set_up"] is False
    for path, body in (
        ("/api/companies/add", {"name": "Beacon Builders"}),
        ("/api/companies/toggle", {"name": "Acme"}),
        ("/api/companies/remove", {"name": "Acme"}),
        ("/api/companies/refresh", {}),
        ("/api/add", {"company": "Acme", "title": "Maintenance Tech"}),
    ):
        status, _, data = post(unfinished, path, body)
        assert status == 409 and data == {"error": ui.SET_UP_FIRST}, path


def test_job_routes_still_need_the_pages_token_during_setup(unfinished):
    status, _, _ = call(unfinished, "POST", "/api/apply", {"ids": [1]})  # no token
    assert status == 403


def test_the_survey_and_its_scan_keep_working_during_setup(unfinished):
    assert call(unfinished, "GET", "/api/auth/me")[0] == 200
    assert call(unfinished, "GET", "/api/onboarding")[0] == 200
    assert call(unfinished, "GET", "/api/onboarding/pull")[0] == 200
    assert call(unfinished, "GET", "/api/ai-key")[0] == 200
    assert call(unfinished, "GET", "/api/scan")[0] == 200
    status, _, view = post(unfinished, "/api/onboarding/answer",
                           {"step": "fields", "value": ["Space Tech"]})  # fmt: skip
    assert status == 200 and view["answers"]["fields"] == ["Space Tech"]


def test_job_and_run_routes_open_once_the_profile_is_set_up(unfinished):
    set_up_profile(unfinished)
    assert call(unfinished, "GET", "/api/jobs")[0] == 200
    assert call(unfinished, "GET", "/api/runs")[0] == 200
    status, _, _ = post(unfinished, "/api/add", {"company": "Manual Co", "title": "AI Engineer"})
    assert status == 201


def tab_button(page: str, tab: str) -> str:
    """The page's tab button for tab, as served (before any script runs)."""
    found = re.search(rf'<button[^>]*data-tab="{tab}"[^>]*>', page)
    return found.group(0) if found else ""


def test_page_opens_on_the_profile_with_the_other_tabs_hidden_and_no_commands_tab(site):
    # A user-facing app: no command reference, and nothing to look at until the profile is set
    # up, so the page starts on Profile (in the account menu) with Jobs and Data hidden until
    # the survey shows them. There is no Runs tab: each job's row shows how its build is going.
    page = call(site, "GET", "/")[2]
    assert 'aria-current="page"' in tab_button(page, "setup")
    assert 'role="menuitem"' in tab_button(page, "setup")
    assert "hidden" in tab_button(page, "jobs") and tab_button(page, "runs") == ""
    assert "hidden" in tab_button(page, "data")
    assert tab_button(page, "commands") == "" and 'id="tab-commands"' not in page
    assert call(site, "GET", "/api/commands")[0] == 404


def test_apply_queues_job_pipeline_apply_for_the_jobs_picked(site):
    status, _, data = post(site, "/api/apply", {"ids": [site.ids.ml, site.ids.fde]})
    assert status == 202 and data["run"]["ids"] == [site.ids.ml, site.ids.fde]
    assert site.ws.runs.wait_idle(10)
    args = ["apply", str(site.ids.ml), str(site.ids.fde), "--db", str(site.db_path), "--llm",
            "claude"]  # fmt: skip
    assert site.launch.calls == [args]
    assert len(site.launch.progress) == 1  # it reports to a folder of its own
    status, _, data = call(site, "GET", "/api/runs")
    assert status == 200 and data["runs"][0]["state"] == "done"


def test_the_apply_and_runs_answers_name_no_server_file(site):
    status, _, queued = post(site, "/api/apply", {"ids": [site.ids.ml]})
    assert status == 202 and site.ws.runs.wait_idle(10)
    status, _, data = call(site, "GET", "/api/runs")
    assert status == 200 and data["runs"]
    for run in (queued["run"], *data["runs"]):
        assert "args" not in run and "log" not in run
    assert server_paths(queued, site.tmp_path) == server_paths(data, site.tmp_path) == []


def test_apply_needs_the_pages_token_and_origin(site):
    body = {"ids": [site.ids.ml]}
    assert call(site, "POST", "/api/apply", body)[0] == 403  # no token
    assert post(site, "/api/apply", body, **{"X-Job-Pipeline-Token": "guess"})[0] == 403
    assert post(site, "/api/apply", body, Origin="https://evil.example")[0] == 403
    assert post(site, "/api/apply", body, Origin=f"http://127.0.0.1:{site.port}")[0] == 202
    assert site.ws.runs.wait_idle(10)
    assert len(site.launch.calls) == 1


def test_the_public_hostname_takes_the_https_origin(site):
    # Behind Cloudflare the browser is on https://<hostname>, though the app itself speaks http.
    site.app.hostname = "jobs.example.com"
    host = {"Host": "jobs.example.com"}
    body = {"ids": [site.ids.ml]}
    assert post(site, "/api/apply", body, Origin="http://jobs.example.com", **host)[0] == 403
    assert post(site, "/api/apply", body, Origin="https://evil.example", **host)[0] == 403
    assert post(site, "/api/apply", body, Origin="https://jobs.example.com", **host)[0] == 202
    assert site.ws.runs.wait_idle(10)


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


def test_rebuild_builds_a_ready_jobs_packet_again(site):
    status, _, data = post(site, "/api/apply", {"ids": [site.ids.ready], "rebuild": True})
    assert status == 202 and data["run"]["ids"] == [site.ids.ready]
    assert site.ws.runs.wait_idle(10)
    assert site.launch.calls == [
        ["apply", str(site.ids.ready), "--rebuild", "--db", str(site.db_path), "--llm", "claude"]
    ]


def test_rebuild_takes_only_ready_jobs(site):
    status, _, data = post(site, "/api/apply", {"ids": [site.ids.ml], "rebuild": True})
    assert status == 409
    assert data["error"] == f"#{site.ids.ml} is new, not ready: only ready packets are rebuilt here"
    assert post(site, "/api/apply", {"ids": [site.ids.uk], "rebuild": True})[0] == 409  # applied
    assert site.launch.calls == []


def test_essays_only_redrafts_a_ready_packets_essays(site):
    status, _, data = post(site, "/api/apply", {"ids": [site.ids.ready], "essays_only": True})
    assert status == 202 and data["run"]["ids"] == [site.ids.ready]
    assert site.ws.runs.wait_idle(10)
    tail = ["--db", str(site.db_path), "--llm", "claude"]
    assert site.launch.calls == [["apply", str(site.ids.ready), "--essays-only", *tail]]


def test_essays_only_takes_only_ready_jobs_and_no_rebuild(site):
    status, _, data = post(site, "/api/apply", {"ids": [site.ids.ml], "essays_only": True})
    assert status == 409
    assert data["error"] == (
        f"#{site.ids.ml} is new, not ready: only a ready packet's essays are redrafted here"
    )
    assert post(site, "/api/apply", {"ids": [site.ids.uk], "essays_only": True})[0] == 409
    both = {"ids": [site.ids.ready], "essays_only": True, "rebuild": True}
    status, _, data = post(site, "/api/apply", both)
    assert status == 400 and "send one" in data["error"]
    assert site.launch.calls == []


def test_apply_takes_the_optional_letter_and_essay_switches_for_that_run(site):
    body = {"ids": [site.ids.ml], "optional_letters": True, "essays": True}
    assert post(site, "/api/apply", body)[0] == 202
    assert site.ws.runs.wait_idle(10)
    tail = ["--db", str(site.db_path), "--llm", "claude", "--optional-letters", "--essays"]
    assert site.launch.calls == [["apply", str(site.ids.ml), *tail]]


def test_a_switch_left_off_turns_off_the_servers_own_default(site):
    site.ws.apply_args = [*site.ws.apply_args, "--optional-letters", "--essays"]
    body = {"ids": [site.ids.ml], "optional_letters": False, "essays": True}
    assert post(site, "/api/apply", body)[0] == 202
    assert site.ws.runs.wait_idle(10)
    tail = ["--db", str(site.db_path), "--llm", "claude", "--essays"]
    assert site.launch.calls == [["apply", str(site.ids.ml), *tail]]
    # Without the switches a run gets the server's defaults, and the jobs say what they are.
    assert call(site, "GET", "/api/jobs")[2]["apply_options"] == {
        "optional_letters": True, "essays": True,
    }  # fmt: skip
    assert post(site, "/api/apply", {"ids": [site.ids.fde]})[0] == 202
    assert site.ws.runs.wait_idle(10)
    assert site.launch.calls[-1][-2:] == ["--optional-letters", "--essays"]


def test_the_jobs_say_which_apply_switches_are_on_by_default(site):
    assert call(site, "GET", "/api/jobs")[2]["apply_options"] == {
        "optional_letters": False, "essays": False,
    }  # fmt: skip


@pytest.mark.parametrize(
    "extra",
    [
        {"force": True},  # --force stays terminal-only
        {"args": ["--force"]},
        {"essays_only": True},  # with rebuild, which writes the resume and letter again
        {"essays_only": "yes", "rebuild": False},
        {"rebuild": "yes"},
        {"essays": 1},
        {"optional_letters": None},
    ],
)
def test_apply_refuses_any_option_but_its_known_switches(site, extra):
    status, _, data = post(site, "/api/apply", {"ids": [site.ids.ready], "rebuild": True} | extra)
    assert status == 400 and data["error"]
    assert site.launch.calls == []


def test_apply_refuses_a_removed_job(site):
    assert post(site, "/api/jobs/remove", {"id": site.ids.ml})[0] == 200
    status, _, data = post(site, "/api/apply", {"ids": [site.ids.fde, site.ids.ml]})
    assert status == 409
    assert data["error"] == f"#{site.ids.ml} was removed: restore it first"
    assert site.launch.calls == []


def stored(site, job_id: int) -> dict:
    with JobDB(site.db_path) as db:
        return db.get(job_id)


def test_status_can_use_a_builtin_or_a_custom_label(site):
    status, _, data = post(site, "/api/update", {"id": site.ids.fde, "status": " offer "})
    assert status == 200 and data["id"] == site.ids.fde and data["job"]["status"] == "offer"
    status, _, data = post(site, "/api/update", {"id": site.ids.ml, "status": "Awaiting referral"})
    assert status == 200 and data["job"]["status"] == "Awaiting referral"
    rows = call(site, "GET", "/api/jobs")[2]["jobs"]
    assert next(row for row in rows if row["id"] == site.ids.ml)["status"] == "Awaiting referral"
    assert post(site, "/api/update", {"id": site.ids.ml, "status": " "})[0] == 400


def test_marking_a_job_applied_records_today_as_submitted(site):
    status, _, data = post(site, "/api/update", {"id": site.ids.ready, "status": "applied"})
    today = date.today().isoformat()
    assert status == 200
    tracked = {k: data["job"][k] for k in ("status", "submitted", "network", "interview", "notes")}
    assert tracked == {
        "status": "applied", "submitted": today, "network": None, "interview": None,
        "notes": None,
    }  # fmt: skip
    assert data["job"]["can_apply"] is False
    assert stored(site, site.ids.ready)["submitted"] == today
    # A date already recorded is kept; one given wins.
    post(site, "/api/update", {"id": site.ids.ready, "status": "interviewing"})
    post(site, "/api/update", {"id": site.ids.ready, "status": "applied"})
    assert stored(site, site.ids.ready)["submitted"] == today
    post(site, "/api/update", {"id": site.ids.fde, "status": "applied", "submitted": "11/02/2026"})
    assert stored(site, site.ids.fde)["submitted"] == "2026-11-02"


def test_dates_network_and_notes_are_edited_in_place(site):
    body = {"id": site.ids.ml, "submitted": "11/20/2026", "interview": "2026-12-01",
            "network": "Yes - Jane", "notes": "referral"}  # fmt: skip
    status, _, data = post(site, "/api/update", body)
    assert status == 200
    assert data["job"]["submitted"] == "2026-11-20" and data["job"]["interview"] == "2026-12-01"
    row = stored(site, site.ids.ml)
    assert (row["submitted"], row["interview"], row["network"], row["notes"]) == (
        "2026-11-20",
        "2026-12-01",
        "Yes - Jane",
        "referral",
    )
    assert row["status"] == "new"  # only the fields sent change
    post(site, "/api/update", {"id": site.ids.ml, "interview": ""})  # '' clears a date
    assert stored(site, site.ids.ml)["interview"] is None


def test_a_bad_date_shows_the_error_and_saves_nothing(site):
    body = {"id": site.ids.ml, "notes": "changed", "interview": "next week"}
    status, _, data = post(site, "/api/update", body)
    assert status == 400 and "Not a date for interview" in data["error"]
    assert stored(site, site.ids.ml)["notes"] == "met them at a fair"


def test_a_link_corrected_to_a_job_board_shows_the_error_and_saves_nothing(site):
    before = stored(site, site.ids.ml)
    body = {"id": site.ids.ml, "url": "https://www.linkedin.com/jobs/view/123"}
    status, _, data = post(site, "/api/update", body)
    assert status == 400 and "aggregator URL is not allowed" in data["error"]
    assert stored(site, site.ids.ml) == before


@pytest.mark.parametrize(
    "body",
    [
        {"job_id": "123"},  # the board's own id for it
        {"source": "lever"},  # which board apply reads it from
        {"effort": "1"},  # worked out from its materials
        {"title": " "},  # a job needs a title
        {"materials": "Resume", "pay": "competitive"},  # one bad value saves nothing
        {"packet": "../elsewhere"},  # only apply sets it
        {"notes": 5},
        {"status": None},
        {},  # nothing to change
    ],
)
def test_only_the_editable_fields_can_be_changed(site, body):
    before = stored(site, site.ids.ml)
    status, _, data = post(site, "/api/update", {"id": site.ids.ml} | body)
    assert status == 400 and data["error"]
    assert stored(site, site.ids.ml) == before


def test_columns_say_how_each_correctable_field_is_edited():
    spec = {c["key"]: c.get("edit") for c in ui.COLUMNS}
    assert spec["title"] == {"kind": "text"}
    assert spec["deadline"]["kind"] == "date"
    assert spec["materials"] == {"kind": "multi", "options": list(edits.MATERIALS)}
    assert spec["culture"]["kind"] == "choice"
    for key in ("rank", "id", "effort", "where", "size", "job_id", "source",
                "scan_date", "status", "packet", "form_read"):  # fmt: skip
        assert spec[key] is None, key  # status has its own picker


def test_category_choices_are_the_survey_titles_then_the_ai_categories():
    plain = {c["key"]: c for c in ui.columns_for(())}
    assert ui.columns_for(()) is ui.COLUMNS  # no survey titles: unchanged
    assert plain["category"]["edit"]["options"] == ["", *CATEGORIES]
    cols = ui.columns_for(("Financial Analyst", "Accountant"))
    by_key = {c["key"]: c for c in cols}
    assert by_key["category"]["edit"]["options"] == ["", "Financial Analyst", "Accountant",
                                                     *CATEGORIES]  # fmt: skip
    assert [c["key"] for c in cols] == [c["key"] for c in ui.COLUMNS]
    assert {k: c for k, c in by_key.items() if k != "category"} == {
        k: c for k, c in plain.items() if k != "category"
    }


def test_the_jobs_category_choices_follow_the_accounts_survey_titles(site):
    def options():
        cols = call(site, "GET", "/api/jobs")[2]["columns"]
        return next(c for c in cols if c["key"] == "category")["edit"]["options"]

    assert options() == ["", "Financial Analyst", *CATEGORIES]
    post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Accountant", "Auditor"]})
    assert options() == ["", "Accountant", "Auditor", *CATEGORIES]


def test_a_job_moved_to_a_survey_title_ranks_with_that_title(site):
    post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Accountant", "Auditor"]})
    status, _, data = post(site, "/api/update", {"id": site.ids.ready, "category": "auditor"})
    assert status == 200
    job = data["job"]
    assert job["category"] == "Auditor"  # as the survey spells it
    assert job["edited"] == ["category"]
    assert stored(site, site.ids.ready)["category"] == "Auditor"
    # An AI category is still a choice, and a name on neither list is not.
    assert post(site, "/api/update", {"id": site.ids.ready, "category": "FDE"})[0] == 200
    status, _, data = post(site, "/api/update", {"id": site.ids.ready, "category": "Chef"})
    assert status == 400 and "Auditor" in data["error"]


def test_correcting_a_job_answers_with_what_it_now_ranks_and_costs(site):
    ml = site.ids.ml
    before = next(r for r in call(site, "GET", "/api/jobs")[2]["jobs"] if r["id"] == ml)
    assert before["effort"] == 2  # its cover letter
    body = {"id": ml, "title": "Senior ML Engineer", "materials": ["Resume", "Writing Sample",
            "Transcript"], "pay": "", "locations": "Austin, TX"}  # fmt: skip
    status, _, data = post(site, "/api/update", body)
    assert status == 200 and data["id"] == ml
    job = data["job"]
    assert job["title"] == "Senior ML Engineer"
    assert job["materials"] == "Resume, Writing Sample, Transcript"
    assert job["effort"] == 3  # worked out again from the new materials
    assert job["pay"] == ""
    assert job["edited"] == ["title", "materials", "pay", "locations"]
    assert "title_key" not in job
    # The whole table, ranked again, so every row's rank follows the change.
    assert {r["id"] for r in data["jobs"]} == set(vars(site.ids).values())
    assert next(r for r in data["jobs"] if r["id"] == ml) == job
    row = stored(site, ml)
    assert row["pay"] is None and row["edited"] == ["title", "materials", "pay", "locations"]
    assert row["locations"] == ["Austin, TX"]


def test_a_correction_that_cant_be_read_says_why(site):
    status, _, data = post(site, "/api/update", {"id": site.ids.ml, "mission": "9"})
    assert status == 400 and "from 0 to 5" in data["error"]
    status, _, data = post(site, "/api/update", {"id": site.ids.ml, "notes": ["x"]})
    assert status == 400 and data["error"]


@pytest.mark.parametrize("body", [[], "x", {"notes": "x"}, {"id": "1", "notes": "x"},
                                  {"id": True, "notes": "x"}])  # fmt: skip
def test_an_edit_must_name_one_job(site, body):
    assert post(site, "/api/update", body)[0] == 400


def test_editing_a_job_that_is_not_there_is_not_found(site):
    assert post(site, "/api/update", {"id": 999, "notes": "x"})[0] == 404


def test_edits_need_the_pages_token_and_origin(site):
    body = {"id": site.ids.ml, "notes": "x"}
    assert call(site, "POST", "/api/update", body)[0] == 403
    assert post(site, "/api/update", body, Origin="https://evil.example")[0] == 403
    assert stored(site, site.ids.ml)["notes"] == "met them at a fair"


def test_the_days_first_edit_backs_up_the_database(site):
    site.ws.backups = site.tmp_path / "runs"
    folder = site.ws.backups / date.today().isoformat() / "backup"
    post(site, "/api/update", {"id": site.ids.ml, "submitted": "someday"})  # refused: no write
    assert not folder.exists()
    assert post(site, "/api/update", {"id": site.ids.ml, "status": "applied"})[0] == 200
    post(site, "/api/update", {"id": site.ids.ml, "notes": "second edit"})
    (backup,) = folder.glob("jobs-*.db")
    with JobDB(backup) as db:
        assert db.get(site.ids.ml)["status"] == "new"  # the database as it was before


def test_an_edit_keeps_an_unticked_companys_jobs_out_of_the_table(site):
    ids = site.ids
    list_companies(site, company("Acme"), company("Zeta", selected=False))
    status, _, data = post(site, "/api/update", {"id": ids.ml, "notes": "x"})
    assert status == 200 and data["job"]["notes"] == "x"
    assert {j["id"] for j in data["jobs"]} == {ids.gone, ids.ready, ids.ml, ids.uk}


def test_editing_a_hidden_job_still_returns_it(site):
    list_companies(site, company("Acme"), company("Zeta", selected=False))
    status, _, data = post(site, "/api/update", {"id": site.ids.fde, "notes": "x"})
    assert status == 200 and data["job"]["id"] == site.ids.fde
    assert data["job"]["notes"] == "x"
    assert site.ids.fde not in {j["id"] for j in data["jobs"]}


def test_unmarking_a_corrected_field_removes_it_from_edited_and_backs_up_db(site):
    site.ws.backups = site.tmp_path / "runs"
    folder = site.ws.backups / date.today().isoformat() / "backup"
    ml = site.ids.ml
    assert post(site, "/api/update", {"id": ml, "pay": "", "benefits": "3"})[0] == 200
    status, _, data = post(site, "/api/jobs/unmark", {"id": ml, "fields": ["pay"]})
    assert status == 200 and data["id"] == ml
    assert data["job"]["edited"] == ["benefits"]
    assert next(r for r in data["jobs"] if r["id"] == ml) == data["job"]
    assert stored(site, ml)["edited"] == ["benefits"]
    assert stored(site, ml)["pay"] is None  # current value stays until the next scan supplies it
    assert list(folder.glob("jobs-*.db"))


@pytest.mark.parametrize(
    "body",
    [
        [],
        "x",
        {"fields": ["pay"]},
        {"id": "1", "fields": ["pay"]},
        {"id": True, "fields": ["pay"]},
        {"id": 1},
        {"id": 1, "fields": "pay"},
        {"id": 1, "fields": []},
        {"id": 1, "fields": [""]},
        {"id": 1, "fields": [123]},
        {"id": 1, "fields": ["notes"]},
        {"id": 1, "fields": ["scan_date"]},
    ],
)
def test_unmark_refuses_bad_requests(site, body):
    status, _, data = post(site, "/api/jobs/unmark", body)
    assert status == 400 and data["error"]


def test_unmark_missing_job_and_auth_checks(site):
    assert post(site, "/api/jobs/unmark", {"id": 999, "fields": ["pay"]})[0] == 404
    body = {"id": site.ids.ml, "fields": ["pay"]}
    assert call(site, "POST", "/api/jobs/unmark", body)[0] == 403
    assert post(site, "/api/jobs/unmark", body, Origin="https://evil.example")[0] == 403


# --- the order the person drags the rows into (/api/order) ---


def shown_positions(site) -> dict[int, int]:
    return {j["id"]: j["position"] for j in call(site, "GET", "/api/jobs")[2]["jobs"]}


def test_jobs_have_no_position_until_the_rows_are_dragged(site):
    assert set(shown_positions(site).values()) == {0}


def test_the_order_the_rows_are_dragged_into_is_saved(site):
    ids = site.ids
    ranked = ranked_ids(site)
    status, _, data = post(site, "/api/order", {"ids": [ids.uk, ids.ml, ids.fde]})
    assert status == 200 and data == {"ok": True}
    shown = shown_positions(site)
    assert (shown[ids.uk], shown[ids.ml], shown[ids.fde]) == (1, 2, 3)
    assert shown[ids.ready] == 0  # not listed: back in rank order
    assert ranked_ids(site) == ranked  # the view stays in rank order: the page orders the rows


def test_an_empty_order_goes_back_to_rank_order(site):
    post(site, "/api/order", {"ids": [site.ids.uk, site.ids.ml]})
    assert post(site, "/api/order", {"ids": []})[0] == 200
    assert set(shown_positions(site).values()) == {0}


def test_an_order_saved_while_a_company_is_unticked_keeps_its_jobs_places(site):
    ids = site.ids
    list_companies(site)
    order = [ids.uk, ids.fde, ids.ml, ids.fde2, ids.ready, ids.gone]
    assert post(site, "/api/order", {"ids": order})[0] == 200
    list_companies(site, company("Acme"), company("Zeta", selected=False))
    acme = [ids.gone, ids.ready, ids.ml, ids.uk]  # every job the page shows, reordered
    assert post(site, "/api/order", {"ids": acme})[0] == 200
    list_companies(site)  # Zeta ticked again: its jobs are back where they were
    shown = shown_positions(site)
    assert sorted(shown, key=shown.get) == [ids.gone, ids.fde, ids.ready, ids.fde2, ids.ml, ids.uk]


def test_back_to_rank_order_forgets_the_hidden_jobs_places_too(site):
    list_companies(site)
    post(site, "/api/order", {"ids": [site.ids.fde, site.ids.ml]})
    list_companies(site, company("Acme"), company("Zeta", selected=False))
    assert post(site, "/api/order", {"ids": []})[0] == 200
    list_companies(site)
    assert set(shown_positions(site).values()) == {0}


@pytest.mark.parametrize(
    "body",
    [
        [],
        {},
        {"ids": "1,2"},
        {"ids": [1, "2"]},
        {"ids": [1, True]},
        {"ids": [0]},
        {"ids": [1, 1]},
    ],
)
def test_an_order_must_list_each_job_once_by_id(site, body):
    status, _, data = post(site, "/api/order", body)
    assert status == 400 and data["error"]
    assert set(shown_positions(site).values()) == {0}


def test_an_order_naming_a_job_that_is_not_there_saves_nothing(site):
    status, _, data = post(site, "/api/order", {"ids": [site.ids.ml, 999]})
    assert status == 404 and "999" in data["error"]
    assert set(shown_positions(site).values()) == {0}


def test_saving_an_order_needs_the_pages_token_and_origin(site):
    body = {"ids": [site.ids.ml]}
    assert call(site, "POST", "/api/order", body)[0] == 403
    assert post(site, "/api/order", body, Origin="https://evil.example")[0] == 403
    assert set(shown_positions(site).values()) == {0}


def test_the_days_first_order_backs_up_the_database(site):
    site.ws.backups = site.tmp_path / "runs"
    folder = site.ws.backups / date.today().isoformat() / "backup"
    assert post(site, "/api/order", {"ids": [site.ids.uk]})[0] == 200
    (backup,) = folder.glob("jobs-*.db")
    with JobDB(backup) as db:
        assert db.get(site.ids.uk)["position"] == 0  # the database as it was before


def jobs_layout(site) -> dict:
    return call(site, "GET", "/api/jobs")[2]["layout"]


def test_a_new_account_has_no_saved_column_layout(site):
    assert jobs_layout(site) == {"order": [], "hidden": []}


def test_saving_a_column_layout_is_returned_by_jobs(site):
    body = {"order": ["company", "title"], "hidden": ["url"]}
    status, _, data = post(site, "/api/columns", body)
    assert status == 200 and data == {"layout": body}
    assert jobs_layout(site) == body


def test_saved_widths_and_heights_are_returned_by_jobs(site):
    body = {"order": [], "hidden": [], "widths": {"actions": 170}, "heights": {"3": 90}}
    status, _, data = post(site, "/api/columns", body)
    assert status == 200 and data == {"layout": body}
    assert jobs_layout(site) == body


def test_the_jobs_sort_is_saved_with_the_layout_until_it_is_cleared(site):
    body = {"order": [], "hidden": [], "sort": {"key": "company", "dir": -1}}
    status, _, data = post(site, "/api/columns", body)
    assert status == 200 and data == {"layout": body}
    assert jobs_layout(site) == body
    post(site, "/api/columns", {"order": [], "hidden": []})
    assert jobs_layout(site) == {"order": [], "hidden": []}


def test_an_empty_column_layout_resets_it(site):
    post(site, "/api/columns", {"order": ["company"], "hidden": ["url"]})
    assert post(site, "/api/columns", {"order": [], "hidden": []})[0] == 200
    assert jobs_layout(site) == {"order": [], "hidden": []}


@pytest.mark.parametrize("text", ["{not json", "[1, 2]"])
def test_an_unreadable_saved_layout_still_shows_the_jobs(site, text):
    (site.onboarding / "columns.json").write_text(text, encoding="utf-8")
    assert jobs_layout(site) == {"order": [], "hidden": []}


@pytest.mark.parametrize(
    "body",
    [
        [],
        {},
        {"order": "company"},
        {"order": [], "hidden": "url"},
        {"order": [1], "hidden": []},
        {"order": [], "hidden": [None]},
        {"order": [], "hidden": [], "widths": ["pay"]},
        {"order": [], "hidden": [], "heights": {"3": "tall"}},
        {"order": [], "hidden": [], "sort": "company"},
        {"order": [], "hidden": [], "sort": {"key": 1, "dir": 1}},
        {"order": [], "hidden": [], "sort": {"key": "company", "dir": 2}},
        {"order": [], "hidden": [], "sort": {"key": "company", "dir": True}},
    ],
)
def test_a_column_layout_must_be_lists_of_column_keys(site, body):
    status, _, data = post(site, "/api/columns", body)
    assert status == 400 and data["error"]
    assert jobs_layout(site) == {"order": [], "hidden": []}


def companies_widths(site) -> dict:
    return call(site, "GET", "/api/companies")[2]["widths"]


def test_the_companies_widths_are_saved_apart_from_the_jobs_layout(site):
    jobs = {"order": ["company"], "hidden": [], "widths": {"company": 170}}
    post(site, "/api/columns", jobs)
    assert companies_widths(site) == {}
    status, _, data = post(site, "/api/companies/widths", {"widths": {"company": 240}})
    assert status == 200 and data == {"widths": {"company": 240}}
    assert companies_widths(site) == {"company": 240}
    assert jobs_layout(site) == jobs


@pytest.mark.parametrize("body", [[], {}, {"widths": ["notes"]}, {"widths": {"notes": "wide"}}])
def test_the_companies_widths_must_be_pixels(site, body):
    status, _, data = post(site, "/api/companies/widths", body)
    assert status == 400 and data["error"]
    assert companies_widths(site) == {}


def test_saving_a_column_layout_needs_the_pages_token_and_origin(site):
    body = {"order": ["company"], "hidden": []}
    assert call(site, "POST", "/api/columns", body)[0] == 403
    assert post(site, "/api/columns", body, Origin="https://evil.example")[0] == 403
    assert jobs_layout(site) == {"order": [], "hidden": []}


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


def test_the_days_first_added_job_backs_up_the_database(site):
    site.ws.backups = site.tmp_path / "runs"
    folder = site.ws.backups / date.today().isoformat() / "backup"
    first = {"company": "Manual Co", "title": "Applied AI Engineer", "notes": "met them"}
    assert post(site, "/api/add", first)[0] == 201
    assert post(site, "/api/add", {"company": "Other Co", "title": "ML Engineer"})[0] == 201
    (backup,) = folder.glob("jobs-*.db")  # one backup for the day
    with JobDB(backup) as db:  # the database as it was before the first add
        assert {r["company"] for r in db.list()} == {"Acme", "Zeta"}


def test_a_refused_add_writes_nothing_and_makes_no_backup(site):
    site.ws.backups = site.tmp_path / "runs"
    before = len(call(site, "GET", "/api/jobs")[2]["jobs"])
    for body in ({"company": "Manual Co"}, {"title": "Applied AI Engineer"}):
        assert post(site, "/api/add", body)[0] == 400
    assert len(call(site, "GET", "/api/jobs")[2]["jobs"]) == before
    assert not site.ws.backups.exists()


class FakeRater:
    """Plays llm.rate_mission for the page's Add job: scores each job, or raises error."""

    def __init__(self, score=4, error=None):
        self.score, self.error, self.calls = score, error, []

    def __call__(self, jobs, causes, own_ai):
        self.calls.append(([(j.company, j.title) for j in jobs], causes, own_ai))
        if self.error:
            raise llm.LLMError(self.error)
        for j in jobs:
            j.mission, j.mission_causes = self.score, llm.causes_key(causes)


MANUAL = {"company": "Manual Co", "title": "Applied AI Engineer"}


def added_row(site, body=MANUAL) -> dict:
    status, _, data = post(site, "/api/add", body)
    assert status == 201 and data["added"] is True
    with JobDB(site.db_path) as db:
        return db.get(data["job"]["id"])


def name_causes(site, causes: str) -> None:
    """The survey's causes answer, which the page's prefs take as mission."""
    onboarding.Onboarding(site.onboarding).answer("causes", causes)


def test_a_job_added_from_the_page_is_rated_against_the_causes(site):
    site.app.rate_mission = rate = FakeRater(score=4)
    name_causes(site, "Clean energy")
    row = added_row(site)
    assert rate.calls == [([("Manual Co", "Applied AI Engineer")], "Clean energy", None)]
    assert row["mission"] == 4 and "mission" not in row["edited"]  # a scan's score, not yours
    assert row["mission_causes"] == llm.causes_key("Clean energy")  # so a rescan keeps it


@pytest.mark.parametrize("causes, ai", [("", True), ("Clean energy", False)])
def test_a_job_added_from_the_page_without_causes_or_ai_has_no_mission_signal(site, causes, ai):
    site.app.rate_mission = rate = FakeRater()
    name_causes(site, causes)
    site.ws.ai = ai
    assert added_row(site)["mission"] == 0 and rate.calls == []


def test_a_job_added_from_the_page_is_saved_when_rating_fails(site):
    site.app.rate_mission = FakeRater(error="all LLM backends failed")
    name_causes(site, "Clean energy")
    row = added_row(site)
    assert (row["company"], row["mission"]) == ("Manual Co", 0)


def test_a_job_already_saved_is_not_rated_again_from_the_page(site):
    site.app.rate_mission = rate = FakeRater()
    name_causes(site, "Clean energy")
    added_row(site)
    assert post(site, "/api/add", MANUAL)[2]["added"] is False and len(rate.calls) == 1


def save_causes(site, causes: str) -> None:
    body = {"step": "causes", "value": causes}
    assert post(site, "/api/onboarding/answer", body)[0] == 200


def missions(site) -> dict[tuple[str, str], tuple[int, str]]:
    with JobDB(site.db_path) as db:
        return {
            (r["company"], r["title"]): (
                r["mission"],
                r["mission_causes"].removesuffix("-no-posting"),
            )
            for r in db.list()
        }


def test_saving_the_causes_rates_the_stored_jobs_again(site):
    site.ws.backups = site.tmp_path / "runs"
    site.app.rate_mission = rate = FakeRater(score=4)
    with JobDB(site.db_path) as db:
        open_jobs = {(r["company"], r["title"]) for r in db.list() if not db_started(r)}
    assert open_jobs
    save_causes(site, "Clean energy")
    assert {j for jobs, *_ in rate.calls for j in jobs} == open_jobs
    assert {causes for _, causes, _ in rate.calls} == {"Clean energy"}
    now = missions(site)
    assert {j for j, got in now.items() if got == (4, llm.causes_key("Clean energy"))} == open_jobs
    assert list(site.ws.backups.rglob("backup/*"))
    calls = len(rate.calls)
    save_causes(site, "clean  energy")  # the same causes: nothing to rate
    assert len(rate.calls) == calls


def test_saving_the_causes_uses_the_accounts_own_ai(site):
    site.app.rate_mission = rate = FakeRater()
    site.ws.own_ai = lambda: "own"
    save_causes(site, "Clean energy")
    assert rate.calls and {own for *_, own in rate.calls} == {"own"}


def test_saving_the_causes_without_ai_rates_nothing(site):
    site.app.rate_mission = rate = FakeRater()
    site.ws.ai = False
    save_causes(site, "Clean energy")
    assert rate.calls == []


def test_a_failed_rerating_keeps_the_old_scores_and_the_next_save_tries_again(site):
    before = missions(site)
    site.app.rate_mission = FakeRater(error="all LLM backends failed")
    save_causes(site, "Clean energy")
    assert missions(site) == before
    site.app.rate_mission = rate = FakeRater()
    save_causes(site, "Clean energy")
    assert rate.calls


MISSIONS = "/api/onboarding/missions"


@pytest.mark.parametrize("error, ended", [(None, "done"), ("all LLM backends failed", "failed")])
def test_the_page_is_told_when_a_rerating_runs_and_how_it_ended(site, error, ended):
    held = []
    site.app.background = held.append
    site.app.rate_mission = FakeRater(error=error)
    assert call(site, "GET", MISSIONS)[2] == {"mission_rating": {"state": "idle", "rated": 0}}
    body = {"step": "causes", "value": "Clean energy"}
    running = {"state": "running", "rated": 0}
    assert post(site, "/api/onboarding/answer", body)[2]["mission_rating"] == running
    assert call(site, "GET", MISSIONS)[2] == {"mission_rating": running}
    assert call(site, "GET", "/api/onboarding")[2]["mission_rating"] == running
    held.pop()()
    rated = sum(score == 4 for score, _ in missions(site).values())
    assert bool(rated) is (error is None)
    now = {"state": ended, "rated": rated}
    assert call(site, "GET", MISSIONS)[2] == {"mission_rating": now}


def test_a_rerating_the_ai_gave_no_scores_for_says_none_were_rated(site):
    site.app.rate_mission = lambda jobs, causes, own_ai: None  # llm.rate_mission's failed calls
    save_causes(site, "Clean energy")
    ended = {"state": "done", "rated": 0}
    assert call(site, "GET", MISSIONS)[2] == {"mission_rating": ended}


def test_causes_saved_during_a_rerating_are_rated_against_by_the_same_run(site):
    held = []
    site.app.background = held.append
    site.app.rate_mission = rate = FakeRater()
    real = rate.__call__

    def slow(jobs, causes, own_ai):
        if causes == "Clean energy":  # the person changes them again while the AI works
            save_causes(site, "Public health")
        real(jobs, causes, own_ai)

    site.app.rate_mission = slow
    save_causes(site, "Clean energy")
    (work,) = held
    work()
    assert len(held) == 1  # no second run beside it
    assert rate.calls[-1][1] == "Public health"
    keys = {key for score, key in missions(site).values() if score == rate.score}
    assert keys == {llm.causes_key("Public health")}
    save_causes(site, "Education")
    assert len(held) == 2  # that run ended, so the next save starts one


def test_scan_uses_the_companies_selected_in_setup_and_reports_its_run(site):
    companies = [{"name": "Fidelity", "selected": True}, {"name": "Vanguard", "selected": True}]
    save_companies(site, companies)
    status, _, run = post(site, "/api/scan", {})
    assert status == 202 and run["state"] in ("queued", "running")  # queued until it starts
    assert site.ws.scan_run.wait_idle(10)
    assert site.launch.calls == [
        ["scan", "--rescan", "--no-tick", "--only", "Fidelity", "Vanguard"]
    ]
    status, _, view = call(site, "GET", "/api/scan")
    assert status == 200 and view["state"] == "done"
    assert view["companies"] == ["Fidelity", "Vanguard"]
    assert "args" not in view and "log" not in view
    assert server_paths(run, site.tmp_path) == server_paths(view, site.tmp_path) == []


def test_scan_refuses_companies_not_kept_in_setup_and_queues_nothing(site):
    companies = [{"name": "Fidelity", "selected": True}, {"name": "Vanguard", "selected": False}]
    save_companies(site, companies)
    status, _, body = post(site, "/api/scan", {"companies": ["Fidelity", "Vanguard", "Nope"]})
    assert status == 409 and "Vanguard, Nope" in body["error"] and "Fidelity" not in body["error"]
    assert site.launch.calls == [] and call(site, "GET", "/api/scan")[2]["state"] == "idle"


def test_scan_accepts_a_subset_of_the_setup_picks_case_insensitively(site):
    companies = [{"name": "Fidelity", "selected": True}, {"name": "Vanguard", "selected": True}]
    save_companies(site, companies)
    status, _, run = post(site, "/api/scan", {"companies": ["vanguard"]})
    assert status == 202 and run["companies"] == ["Vanguard"]
    assert site.ws.scan_run.wait_idle(10)


def test_the_survey_answer_names_no_server_folder(site):
    status, _, view = call(site, "GET", "/api/onboarding")
    assert status == 200 and "folder" not in view
    _, _, saved = post(site, "/api/onboarding/answer", {"step": "personal", "value": BASICS})
    assert "folder" not in saved
    assert server_paths(view, site.tmp_path) == server_paths(saved, site.tmp_path) == []


def test_a_file_error_answers_a_plain_message_and_logs_the_path(site, caplog):
    def unreadable():
        raise PermissionError(13, "Permission denied", str(site.tmp_path / "prefs.yaml"))

    site.ws.prefs = unreadable
    status, _, body = call(site, "GET", "/api/jobs")
    assert status == 500 and body["error"] == ui.FILE_TROUBLE
    assert repr(str(site.tmp_path / "prefs.yaml")) in caplog.text


@pytest.fixture
def handled(site, monkeypatch):
    """What the server did with the requests of clients that may be gone: the status of each
    answer it began, and wait(), which returns once it is done with the next request."""
    done, answers = threading.Semaphore(0), []
    shutdown_request, send_response = site.server.shutdown_request, ui.Handler.send_response

    def closed(request):  # the last thing socketserver does, after printing any traceback
        shutdown_request(request)
        done.release()

    def answer(self, code, message=None):
        answers.append(int(code))
        send_response(self, code, message)

    monkeypatch.setattr(site.server, "shutdown_request", closed)
    monkeypatch.setattr(ui.Handler, "send_response", answer)

    def wait():
        assert done.acquire(timeout=10)

    return SimpleNamespace(answers=answers, wait=wait)


def reset(conn: socket.socket) -> None:
    """Close conn as a browser that drops a request can: with a reset."""
    # two shorts on Windows, two ints elsewhere
    linger = struct.pack("hh" if sys.platform == "win32" else "ii", 1, 0)
    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
    conn.close()


@pytest.mark.parametrize(
    "error", [BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError]
)
@pytest.mark.parametrize("path, status", [("/app.css", 200), ("/missing", 404)])
def test_a_client_gone_before_its_answer_logs_nothing_and_gets_no_second_one(
    site, handled, monkeypatch, caplog, capsys, error, path, status
):
    class Dropped(socket.socket):
        def sendall(self, *args):  # each system has its own error for this
            raise error("the client is gone")

    accept = site.server.get_request

    def dropped():
        conn, address = accept()
        return Dropped(fileno=conn.detach()), address

    monkeypatch.setattr(site.server, "get_request", dropped)
    with pytest.raises((http.client.HTTPException, OSError)):
        call(site, "GET", path)
    handled.wait()
    assert handled.answers == [status]
    assert not caplog.records and capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "sent",
    [
        "GET /app",  # still sending its request line
        "POST /api/list HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-Job-Pipeline-Token: {token}\r\n"
        "Content-Type: application/json\r\nContent-Length: 100\r\n\r\n{{",  # and its body
    ],
)
def test_a_client_that_resets_while_sending_logs_nothing_and_gets_no_answer(
    site, handled, caplog, capsys, sent
):
    conn = socket.create_connection(("127.0.0.1", site.port), timeout=10)
    conn.sendall(sent.format(port=site.port, token=site.app.token).encode())
    time.sleep(0.2)  # the server is reading by now; if it isn't, the reset meets it there
    reset(conn)
    handled.wait()
    assert handled.answers == []
    assert not caplog.records and capsys.readouterr().err == ""


def saved_files(site) -> dict[str, bytes]:
    root = site.tmp_path
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


CV = b"Ada Lovelace\nBuilt agents at Acme."


@pytest.mark.parametrize(
    "path, kind, body",
    [
        ("/api/onboarding/files/resume", "application/octet-stream", CV),
        ("/api/onboarding/files/cover_letter", "application/octet-stream", CV),
        ("/api/onboarding/attachments", "application/octet-stream", CV),
        ("/api/review/upload", "application/octet-stream", CV),
        (
            "/api/review/upload",
            "application/json",
            json.dumps({"name": "cv.txt", "data": base64.b64encode(CV).decode()}).encode(),
        ),
        # what every other action sends: whole as JSON, but shorter than it said it would be
        (
            "/api/onboarding/answer",
            "application/json",
            json.dumps({"step": "fields", "value": ["Space Tech"]}).encode(),
        ),
    ],
    ids=[
        "resume",
        "cover letter",
        "attachment",
        "packet upload",
        "packet upload as JSON",
        "answer",
    ],
)
def test_a_body_cut_off_partway_changes_nothing_and_logs_nothing(
    site, handled, caplog, capsys, path, kind, body
):
    # An earlier file, to be replaced by the one that is cut off.
    earlier = b"The resume saved before."
    assert upload(site, "resume", earlier, name="cv.txt")[0] == 200
    handled.wait()
    before = saved_files(site)
    assert before["onboarding/resume.txt"] == earlier
    handled.answers.clear()
    head = (
        f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{site.port}\r\n"
        f"X-Job-Pipeline-Token: {site.app.token}\r\nContent-Type: {kind}\r\n"
        f"X-File-Name: cv.txt\r\nContent-Length: {len(body) + 1}\r\n\r\n"
    )
    with socket.create_connection(("127.0.0.1", site.port), timeout=10) as conn:
        conn.sendall(head.encode() + body)
        conn.shutdown(socket.SHUT_WR)  # ends in order, one byte short: no reset to notice
        handled.wait()
    assert saved_files(site) == before
    assert handled.answers == []
    assert not caplog.records and capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "error", [BrokenPipeError, ConnectionResetError, ConnectionAbortedError, ConnectionRefusedError]
)
def test_a_connection_the_server_itself_loses_is_logged_and_answered(site, caplog, error):
    lost = error("the board hung up")

    def unreachable():
        raise lost

    site.ws.prefs = unreachable
    status, _, body = call(site, "GET", "/api/jobs")
    assert status == 500 and body["error"] == ui.FILE_TROUBLE
    assert caplog.text.count(f"{error.__name__}: the board hung up") == 1


@pytest.mark.parametrize("body", [1, None, "job_id", ["job_id"]])
def test_a_revision_whose_body_is_not_an_object_is_refused(site, body):
    raw = json.dumps(body).encode()
    headers = {"X-Job-Pipeline-Token": site.app.token, "Content-Type": "application/json"}
    status, _, answer = call(site, "POST", "/api/review/revise", raw=raw, headers=headers)
    assert status == 400 and answer["error"].startswith("send {")


@pytest.mark.parametrize("path", ["/api/review/{}", "/api/packet/{}/resume.docx"])
@pytest.mark.parametrize("job_id", ["100000000000000000000", "9" * 5000, "\u00b2"])
def test_a_job_id_no_job_can_have_is_not_found(site, path, job_id):
    # Sent as raw bytes: http.client refuses a path that isn't ASCII.
    request = f"GET {path.format(job_id)} HTTP/1.0\r\nHost: 127.0.0.1:{site.port}\r\n\r\n"
    status, body = raw_request(site, request.encode("latin-1"))
    assert status == 404 and json.loads(body) == {"error": "no such job"}


def test_a_posted_job_id_no_job_can_have_is_refused(site):
    assert post(site, "/api/jobs/remove", {"id": 2**63})[0] == 400


def raw_request(site, data: bytes) -> tuple[int, bytes]:
    """Send data as it is and read until the server hangs up: (status, the answer's body)."""
    with socket.create_connection(("127.0.0.1", site.port), timeout=10) as conn:
        conn.sendall(data)
        got = b"".join(iter(lambda: conn.recv(65536), b""))
    head, _, body = got.partition(b"\r\n\r\n")
    assert head, "the server hung up without an answer"
    return int(head.split()[1]), body


@pytest.mark.parametrize("error", [OSError, DBError, PrefsError, onboarding.OnboardingError])
def test_a_file_or_database_error_is_logged_without_the_query_or_a_key(site, caplog, error):
    key = "sk-ant-api03-" + "a1B2" * 10

    def broken():
        try:
            raise ValueError(f"the cause quotes {key}")
        except ValueError as cause:
            raise error("can't read it") from cause

    site.ws.prefs = broken
    status, _, body = call(site, "GET", "/api/jobs?code=one-time")
    said = ui.FILE_TROUBLE if error is OSError else "can't read it"
    assert status == 500 and body == {"error": said}
    assert "GET /api/jobs failed" in caplog.text and "Traceback" in caplog.text
    assert "ValueError: the cause quotes [key]" in caplog.text
    assert f"{error.__name__}: can't read it" in caplog.text
    assert key not in caplog.text and "one-time" not in caplog.text


def test_an_unexpected_error_is_logged_and_answered_without_its_text(site, caplog, capsys):
    key = "sk-ant-api03-" + "a1B2" * 10
    path = str(site.tmp_path / "secret.txt")

    def broken():
        raise RuntimeError(f"lost {path} with {key}")

    site.ws.prefs = broken
    status, _, body = call(site, "GET", "/api/jobs?code=one-time")
    assert status == 500 and body == {"error": ui.SERVER_TROUBLE}
    assert "GET /api/jobs failed" in caplog.text and "Traceback" in caplog.text
    assert f"RuntimeError: lost {path} with [key]" in caplog.text
    assert key not in caplog.text and "one-time" not in caplog.text
    assert capsys.readouterr().err == ""  # socketserver printed no traceback of its own
    assert call(site, "GET", "/app.css")[0] == 200  # and the server carries on


@pytest.mark.parametrize("error", [RuntimeError("late"), PermissionError(13, "late")])
def test_an_error_after_the_answer_started_adds_no_second_one(
    site, handled, monkeypatch, caplog, error
):
    def half(self):
        self._start(ui.HTTPStatus.OK, "text/plain", 10, "")
        self.wfile.write(b"half")
        raise error

    monkeypatch.setattr(ui.Handler, "_jobs", half)
    request = f"GET /api/jobs HTTP/1.0\r\nHost: 127.0.0.1:{site.port}\r\n\r\n"
    assert raw_request(site, request.encode()) == (200, b"half")
    handled.wait()
    assert handled.answers == [200]
    assert "late" in caplog.text


def test_an_error_while_the_headers_are_written_is_still_answered_once(site, monkeypatch):
    def unsendable(self):  # a header http.server can't encode, after the 200 status line
        self._start(ui.HTTPStatus.OK, "text/plain", 0, "caf\u0113.zip")

    monkeypatch.setattr(ui.Handler, "_jobs", unsendable)
    status, headers, body = call(site, "GET", "/api/jobs")
    assert status == 500 and body == {"error": ui.SERVER_TROUBLE}
    assert "content-disposition" not in headers


def test_a_broken_job_database_answers_without_its_path_and_logs_it(site, caplog):
    site.db_path.write_bytes(b"not a database " * 100)
    status, _, body = call(site, "GET", "/api/jobs")
    assert status == 500 and "jobs.db" in body["error"]
    assert server_paths(body, site.tmp_path) == []
    assert str(site.db_path) in caplog.text


def test_unreadable_prefs_answer_without_their_path_and_log_it(site, caplog):
    path = site.tmp_path / "prefs.yaml"
    path.mkdir()  # a folder where the prefs file goes: it can't be read
    site.ws.prefs = lambda: load_prefs(path)
    status, _, body = call(site, "GET", "/api/jobs")
    assert status == 500 and body["error"].startswith("Can't read prefs.yaml")
    assert server_paths(body, site.tmp_path) == []
    assert str(path) in caplog.text


def test_a_bad_prefs_value_keeps_its_wording(site):
    path = site.tmp_path / "prefs.yaml"
    path.write_text("rank: [nope]\n", encoding="utf-8")
    site.ws.prefs = lambda: load_prefs(path)
    status, _, body = call(site, "GET", "/api/jobs")
    assert status == 500 and "unknown key 'nope'" in body["error"]
    assert server_paths(body, site.tmp_path) == []


def test_unreadable_survey_answers_answer_without_their_path_and_log_it(site, caplog):
    site.onboarding.mkdir(parents=True, exist_ok=True)
    (site.onboarding / "answers.json").write_text("{not json", encoding="utf-8")
    status, _, body = call(site, "GET", "/api/onboarding")
    assert status == 500 and body["error"].startswith("answers.json can't be read")
    assert server_paths(body, site.tmp_path) == []
    assert "answers.json" in caplog.text


def test_failed_ai_drafts_show_no_server_path_and_log_it(site, caplog):
    claude = site.tmp_path / "bin" / "claude"
    error = f"all LLM backends failed: claude: can't run {claude}: not found"
    site.app.suggest_titles = FakeTitles(error=error)
    site.app.suggest = FakeSuggest(error=error)
    site.app.draft_commute = FakeCommute(error=error)
    post(site, "/api/onboarding/answer", {"step": "fields", "value": ["Space Tech"]})
    status, _, titles = post(site, "/api/onboarding/titles", {})
    assert status == 503 and "couldn't suggest job titles" in titles["error"]
    post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Rocket Engineer"]})
    _, _, companies = post(site, "/api/onboarding/companies", {})
    assert companies["state"] == "failed" and "couldn't suggest companies" in companies["error"]
    post(site, "/api/onboarding/answer", {"step": "personal", "value": BASICS})
    commute = call(site, "GET", "/api/onboarding/commute")[2]
    view = call(site, "GET", "/api/onboarding")[2]
    assert commute["state"] == "failed" and "all LLM backends failed" in commute["error"]
    for shown in (titles, companies, commute, view):
        assert server_paths(shown, site.tmp_path) == []
    assert caplog.text.count(str(claude)) >= 3  # each one, in full


def test_a_commute_error_saved_with_a_path_is_shown_without_it(site):
    site.app.draft_commute = FakeCommute(error="no backend can browse")
    post(site, "/api/onboarding/answer", {"step": "personal", "value": BASICS})
    answers = site.onboarding / "answers.json"
    saved = json.loads(answers.read_text(encoding="utf-8"))
    saved["commute"]["error"] = f"can't run {site.tmp_path / 'bin' / 'claude'}"  # an older draft
    answers.write_text(json.dumps(saved), encoding="utf-8")
    commute = call(site, "GET", "/api/onboarding/commute")[2]
    view = call(site, "GET", "/api/onboarding")[2]
    assert commute["error"] == view["commute"]["error"] == "can't run claude"
    assert server_paths(commute, site.tmp_path) == server_paths(view, site.tmp_path) == []


def test_apply_refuses_a_job_already_queued(site):
    site.launch.release.clear()
    assert post(site, "/api/apply", {"ids": [site.ids.ml]})[0] == 202
    status, _, data = post(site, "/api/apply", {"ids": [site.ids.ml]})
    assert status == 409 and "already queued or building" in data["error"]
    site.launch.release.set()
    assert site.ws.runs.wait_idle(10)


def test_open_hands_the_browser_the_apply_link_and_the_packets_files(site):
    folder = site.applications / "4_Acme_AI"
    (folder / "4_Acme_AI_Resume.docx").write_bytes(b"PK resume")
    (folder / "notes.md").write_text("review", encoding="utf-8")
    (folder / ".lock").write_text("", encoding="utf-8")  # the builder's own files stay out
    (folder / ".work").mkdir()
    (folder / "resume").mkdir()
    status, _, data = post(site, "/api/open", {"id": site.ids.ready})
    assert status == 200
    assert data == {"ok": True, "url": "https://example.com/AI-Engineer", "skipped": "",
                    "files": ["4_Acme_AI_Resume.docx", "notes.md"]}  # fmt: skip
    status, _, data = post(site, "/api/open", {"id": site.ids.ml})
    assert status == 409 and data["error"] == f"#{site.ids.ml} has no packet folder"
    assert post(site, "/api/open", {"id": 999})[0] == 404
    assert call(site, "POST", "/api/open", {"id": site.ids.ready})[0] == 403  # no token


NOT_WEB_LINKS = ["C:\\Windows\\System32\\calc.exe", "file:///etc/passwd", "http:///x",
                 "https://[bad", "javascript:alert(1)"]  # fmt: skip


@pytest.mark.parametrize("link", NOT_WEB_LINKS)
def test_open_never_hands_the_browser_a_link_that_is_not_a_web_page(site, link):
    # The page opens only "url"; "skipped" is the stored link it left out, for the page to say so.
    with JobDB(site.db_path) as db, db.write():
        db.set_fields(site.ids.ready, url=f" {link} ")
    status, _, data = post(site, "/api/open", {"id": site.ids.ready})
    assert status == 200 and (data["url"], data["skipped"]) == ("", link)


def test_open_skips_nothing_for_a_job_with_no_link(site):
    with JobDB(site.db_path) as db, db.write():
        db.set_fields(site.ids.ready, url="")
    status, _, data = post(site, "/api/open", {"id": site.ids.ready})
    assert status == 200 and (data["url"], data["skipped"]) == ("", "")


def test_open_starts_nothing_on_the_server(site, monkeypatch):
    # The person is in their own browser, maybe on another computer: nothing opens here.
    calls = []
    monkeypatch.setattr(apply.webbrowser, "open", lambda url: calls.append(url))
    monkeypatch.setattr(apply, "_reveal", lambda path: calls.append(path))
    assert post(site, "/api/open", {"id": site.ids.ready})[0] == 200
    assert calls == []


def download(site, job_id, name, **headers):
    return call(site, "GET", f"/api/packet/{job_id}/{name}", headers=headers)


def test_a_packets_file_downloads_as_an_attachment(site):
    folder = site.applications / "4_Acme_AI"
    (folder / "4_Acme_AI Resume.docx").write_bytes(b"PK resume")
    conn = http.client.HTTPConnection("127.0.0.1", site.port, timeout=10)
    conn.request("GET", f"/api/packet/{site.ids.ready}/4_Acme_AI%20Resume.docx",
                 headers={"Host": f"127.0.0.1:{site.port}"})  # fmt: skip
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    assert resp.status == 200 and body == b"PK resume"
    assert resp.getheader("Content-Disposition") == (
        "attachment; filename*=UTF-8''4_Acme_AI%20Resume.docx"
    )
    assert resp.getheader("X-Content-Type-Options") == "nosniff"


@pytest.mark.parametrize(
    "name", [".lock", "..%2Fjobs.db", "%2E%2E", "resume", "missing.docx", "a%2Fb", "a%5Cb", ""]
)
def test_only_a_file_listed_in_the_packet_downloads(site, name):
    folder = site.applications / "4_Acme_AI"
    (folder / ".lock").write_text("", encoding="utf-8")
    (folder / "resume").mkdir()
    assert download(site, site.ids.ready, name)[0] == 404


def link_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks can't be made here")


def test_a_link_in_a_packet_folder_is_neither_listed_nor_downloaded(site, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("someone else's", encoding="utf-8")
    folder = site.applications / "4_Acme_AI"
    (folder / "notes.md").write_text("review", encoding="utf-8")
    link_or_skip(folder / "secret.txt", secret)  # say, left there by an agent run
    status, _, data = post(site, "/api/open", {"id": site.ids.ready})
    assert status == 200 and data["files"] == ["notes.md"]
    assert download(site, site.ids.ready, "secret.txt")[0] == 404
    assert export(site)[2].keys() >= {"packets/4_Acme_AI/notes.md"}
    assert "packets/4_Acme_AI/secret.txt" not in export(site)[2]


def test_review_checks_are_not_read_through_a_link(tmp_path, make_link):
    notes = "# x\n\n## Review before you submit\n- check this\n"
    (tmp_path / "outside.md").write_text(notes, encoding="utf-8")
    folder = tmp_path / "packet"
    folder.mkdir()
    (folder / "notes.md").write_text(notes, encoding="utf-8")
    assert ui.review_checks(folder) == ["check this"]
    (folder / "notes.md").unlink()
    make_link(folder / "notes.md", tmp_path / "outside.md")
    assert ui.review_checks(folder) == []


def test_a_job_without_a_packet_has_nothing_to_download(site):
    assert download(site, site.ids.ml, "x.docx")[0] == 409
    assert download(site, 999, "x.docx")[0] == 404
    assert download(site, "abc", "x.docx")[0] == 404


# --- answering a run's questions, and reviewing a built packet ---


def test_the_page_answers_a_runs_questions(site):
    seen = []
    site.launch.during = asking(seen)
    status, _, data = post(site, "/api/apply", {"ids": [site.ids.ml]})
    run_id = data["run"]["id"]
    wait_for(lambda: call(site, "GET", "/api/runs")[2]["runs"][0]["state"] == "waiting")
    body = {"run": run_id, "ask": 1, "answers": ["Yes", "About 2,000"]}
    status, _, data = post(site, "/api/runs/answer", body)
    assert status == 200 and data["run"]["id"] == run_id
    assert site.ws.runs.wait_idle(10) and seen == [["Yes", "About 2,000"]]
    status, _, data = post(site, "/api/runs/answer", body)
    assert status == 409 and "isn't waiting" in data["error"]


@pytest.mark.parametrize(
    "body",
    [
        {"run": 1, "ask": 1},
        {"run": "1", "ask": 1, "answers": []},
        {"run": 1, "ask": 1, "answers": [3]},
        {"run": 1, "ask": 1, "answers": ["a"] * 50},
    ],
)
def test_answers_must_be_a_list_of_text_for_a_run_and_round(site, body):
    assert post(site, "/api/runs/answer", body)[0] == 400


def test_skipping_a_runs_questions(site):
    seen = []
    site.launch.during = asking(seen)
    run_id = post(site, "/api/apply", {"ids": [site.ids.ml]})[2]["run"]["id"]
    wait_for(lambda: call(site, "GET", "/api/runs")[2]["runs"][0]["state"] == "waiting")
    assert post(site, "/api/runs/answer", {"run": run_id, "ask": 1, "skip": True})[0] == 200
    assert site.ws.runs.wait_idle(10) and seen == [None]


def packet(site, letter=True, answers=True):
    """The ready job's packet: a resume, a cover letter, essay answers and notes."""
    from test_apply_build import write_docx

    folder = site.applications / "4_Acme_AI"
    write_docx(folder / "4_Acme_AI_Resume.docx", ["Jane Doe", "Built agents at Acme."])
    if letter:
        write_docx(folder / "4_Acme_AI_Cover_Letter.docx", ["Dear Acme,", "I want to [why]."])
    if answers:
        (folder / "answers.md").write_text("## 1. Why Acme?\n\n```text\nAgents.\n```\n",
                                           encoding="utf-8")  # fmt: skip
    (folder / "notes.md").write_text(
        "# AI Engineer at Acme\n\n## Review before you submit\n\n"
        "- 4_Acme_AI_Cover_Letter.docx has blanks to fill: [why]\n- check the dates\n\n"
        "## Questions the application asks\n\nNone.\n",
        encoding="utf-8",
    )
    (folder / "job_description.md").write_text("# AI Engineer", encoding="utf-8")
    return folder


def test_the_review_shows_each_piece_of_the_packet_to_read(site):
    packet(site)
    status, _, data = call(site, "GET", f"/api/review/{site.ids.ready}")
    assert status == 200
    assert (data["id"], data["title"], data["company"]) == (site.ids.ready, "AI Engineer", "Acme")
    assert (data["url"], data["skipped"]) == ("https://example.com/AI-Engineer", "")
    assert data["checks"] == [
        "4_Acme_AI_Cover_Letter.docx has blanks to fill: [why]",
        "check the dates",
    ]
    assert [{k: v for k, v in p.items() if k != "page"} for p in data["pieces"]] == [
        {"piece": "resume", "label": "Resume", "file": "4_Acme_AI_Resume.docx",
         "text": "Jane Doe\nBuilt agents at Acme.", "undo": False, "remove": False, "pdf": "",
         "version": ""},
        {"piece": "letter", "label": "Cover letter", "file": "4_Acme_AI_Cover_Letter.docx",
         "text": "Dear Acme,\nI want to [why].", "undo": False, "remove": False, "pdf": "",
         "version": ""},
        {"piece": "answers", "label": "Essay answers", "file": "answers.md",
         "text": "## 1. Why Acme?\n\n```text\nAgents.\n```\n", "undo": False, "remove": False,
         "pdf": "", "version": ""},
    ]  # fmt: skip
    assert data["pdf"] is False  # this server has no exporter: the text is the preview
    assert "notes.md" in data["files"] and "job_description.md" in data["files"]
    assert server_paths(data, site.tmp_path) == []


@pytest.mark.parametrize(
    ("link", "url", "skipped"),
    [("", "", ""), *[(link, "", link) for link in NOT_WEB_LINKS]],
)
def test_the_review_says_which_stored_link_it_left_out(site, link, url, skipped):
    packet(site)
    with JobDB(site.db_path) as db, db.write():
        db.set_fields(site.ids.ready, url=link)
    data = call(site, "GET", f"/api/review/{site.ids.ready}")[2]
    assert (data["url"], data["skipped"]) == (url, skipped)


def test_the_review_sends_each_documents_page_layout_to_draw(site):
    folder = packet(site)
    (folder / "4_Acme_AI_Cover_Letter.docx").write_text("not a zip", encoding="utf-8")
    _, _, data = call(site, "GET", f"/api/review/{site.ids.ready}")
    resume, letter, answers = data["pieces"]
    page = resume["page"]
    assert page["page"]["width"] == 612 and page["tab"] == 36
    texts = [r["text"] for b in page["blocks"] for r in b["runs"]]
    assert texts == ["Jane Doe", "Built agents at Acme."]
    assert letter["page"] is None  # unreadable: the page shows its text instead
    assert answers["page"] is None  # not a Word document


@pytest.mark.parametrize("damage", ["nested", "huge"])
def test_a_damaged_document_says_so_and_the_other_pieces_still_open(site, damage):
    from test_apply import make_docx

    folder = packet(site)
    deep = "<w:sdt><w:sdtContent>" * 700 + "<w:p/>" + "</w:sdtContent></w:sdt>" * 700
    body = deep if damage == "nested" else "<w:p/>" + " " * apply.MAX_DOCX_XML
    make_docx(folder / "4_Acme_AI_Resume.docx", body)
    status, _, data = call(site, "GET", f"/api/review/{site.ids.ready}")
    assert status == 200
    resume, letter, answers = data["pieces"]
    assert (resume["text"], resume["page"]) == (ui.UNREADABLE, None)
    assert letter["text"] == "Dear Acme,\nI want to [why]." and letter["page"]
    assert "Agents." in answers["text"]


def test_the_review_finds_documents_named_after_the_applicant(site):
    from test_apply_build import write_docx

    folder = packet(site, letter=False, answers=False)
    (folder / "4_Acme_AI_Resume.docx").unlink()
    write_docx(folder / "Jane_Doe_Resume.docx", ["Jane Doe"])
    write_docx(folder / "Jane_Doe_Cover_Letter.docx", ["Dear Acme,"])
    data = call(site, "GET", f"/api/review/{site.ids.ready}")[2]
    assert [(p["piece"], p["file"]) for p in data["pieces"]] == [
        ("resume", "Jane_Doe_Resume.docx"),
        ("letter", "Jane_Doe_Cover_Letter.docx"),
    ]


def test_opening_the_review_names_an_old_packets_documents_after_the_applicant(site):
    folder = packet(site, answers=False)
    site.ws.person = lambda: "Jane Doe"
    data = call(site, "GET", f"/api/review/{site.ids.ready}")[2]
    assert [(p["piece"], p["file"]) for p in data["pieces"]] == [
        ("resume", "Jane_Doe_Resume.docx"),
        ("letter", "Jane_Doe_Cover_Letter.docx"),
    ]
    assert data["checks"][0] == "Jane_Doe_Cover_Letter.docx has blanks to fill: [why]"
    assert not (folder / "4_Acme_AI_Resume.docx").exists()


def test_a_review_whose_documents_cant_be_renamed_says_why_and_shows_them_as_they_are(site):
    folder = packet(site, answers=False)
    (folder / "~$Acme_AI_Resume.docx").write_text("Word lock", encoding="utf-8")
    site.ws.person = lambda: "Jane Doe"
    data = call(site, "GET", f"/api/review/{site.ids.ready}")[2]
    assert [p["file"] for p in data["pieces"]] == [
        "4_Acme_AI_Resume.docx",
        "4_Acme_AI_Cover_Letter.docx",
    ]
    assert "named after the job" in data["checks"][0]
    assert "4_Acme_AI_Resume.docx" in data["checks"][0] and "open in Word" in data["checks"][0]
    assert server_paths(data, site.tmp_path) == []


def test_a_review_with_no_applicant_name_keeps_the_documents_names(site):
    packet(site, answers=False)
    data = call(site, "GET", f"/api/review/{site.ids.ready}")[2]
    assert data["pieces"][0]["file"] == "4_Acme_AI_Resume.docx"
    assert len(data["checks"]) == 2


def test_the_review_shows_only_the_pieces_a_packet_has(site):
    packet(site, letter=False, answers=False)
    data = call(site, "GET", f"/api/review/{site.ids.ready}")[2]
    assert [p["piece"] for p in data["pieces"]] == ["resume"]


def test_a_job_without_a_packet_has_nothing_to_review(site):
    assert call(site, "GET", f"/api/review/{site.ids.ml}")[0] == 409
    assert call(site, "GET", "/api/review/999")[0] == 404
    assert call(site, "GET", "/api/review/abc")[0] == 404


def test_the_reviewed_pieces_download_together_as_one_zip(site):
    import io
    import zipfile

    packet(site)
    approve(site)
    conn = http.client.HTTPConnection("127.0.0.1", site.port, timeout=10)
    conn.request("GET", f"/api/review/{site.ids.ready}/packet.zip",
                 headers={"Host": f"127.0.0.1:{site.port}"})  # fmt: skip
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    assert resp.status == 200 and resp.getheader("Content-Type") == "application/zip"
    assert resp.getheader("Content-Disposition") == 'attachment; filename="4_Acme_AI.zip"'
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        assert sorted(z.namelist()) == [
            "4_Acme_AI_Cover_Letter.docx", "4_Acme_AI_Resume.docx", "answers.md"
        ]  # fmt: skip


# --- the review's PDFs: each .docx rendered outside the agent, cached per version ---


def raw_get(site, path: str):
    """GET path: (status, headers, the body's bytes)."""
    conn = http.client.HTTPConnection("127.0.0.1", site.port, timeout=10)
    conn.request("GET", path, headers={"Host": f"127.0.0.1:{site.port}"})
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body


def with_pdfs(site, exporters=None) -> list:
    """Give site's account previews rendered by a fake exporter; the list records each render."""
    from test_pages import write_pdf

    renders = []

    def export(src, out):
        renders.append(src.read_bytes())
        return write_pdf(out / "rendered.pdf", 1)

    site.ws.previews = previews.Previews(
        site.tmp_path / "previews", {"Fake": export} if exporters is None else exporters
    )
    return renders


def test_the_review_names_each_documents_pdf_where_the_server_can_make_one(site):
    packet(site)
    with_pdfs(site)
    data = call(site, "GET", f"/api/review/{site.ids.ready}")[2]
    assert data["pdf"] is True
    assert [p["pdf"] for p in data["pieces"]] == [
        "4_Acme_AI_Resume.pdf",
        "4_Acme_AI_Cover_Letter.pdf",
        "",  # the essay answers are text, not a document
    ]


def test_a_document_renders_to_pdf_once_per_version(site):
    folder = packet(site)
    renders = with_pdfs(site)
    status, _, data = call(site, "GET", f"/api/review/{site.ids.ready}/pdf/resume")
    assert status == 200 and data["pdf"] == "4_Acme_AI_Resume.pdf"
    assert call(site, "GET", f"/api/review/{site.ids.ready}/pdf/resume")[0] == 200
    status, headers, body = raw_get(site, f"/api/review/{site.ids.ready}/resume.pdf")
    assert status == 200 and body.startswith(b"%PDF")
    assert len(renders) == 1  # reopening and downloading reuse the first render
    assert sorted(p.name for p in folder.iterdir() if p.suffix == ".pdf") == []
    from test_apply_build import write_docx

    write_docx(folder / "4_Acme_AI_Resume.docx", ["Jane Doe", "Shorter now."])  # a revision
    assert call(site, "GET", f"/api/review/{site.ids.ready}/pdf/resume")[0] == 200
    assert len(renders) == 2


def test_the_review_gives_each_document_the_version_of_its_file(site):
    from test_apply_build import write_docx

    folder = packet(site)
    with_pdfs(site)
    review = f"/api/review/{site.ids.ready}"

    def versions():
        data = call(site, "GET", review)[2]
        assert server_paths(data, site.tmp_path) == []
        return [p["version"] for p in data["pieces"]]

    resume, letter, answers = versions()
    assert re.fullmatch("[0-9a-f]{64}", resume) and resume != letter
    assert answers == ""  # no PDF to keep in place
    assert call(site, "GET", f"{review}/pdf/resume")[2]["version"] == resume
    before = (folder / "4_Acme_AI_Resume.docx").read_bytes()
    write_docx(folder / "4_Acme_AI_Resume.docx", ["Jane Doe", "Shorter now."])
    changed = versions()
    assert changed[0] != resume and changed[1] == letter
    assert call(site, "GET", f"{review}/pdf/resume")[2]["version"] == changed[0]
    (folder / "4_Acme_AI_Resume.docx").write_bytes(before)  # an undo
    assert versions() == [resume, letter, ""]


def test_a_pdf_asked_for_by_version_is_never_another_version(site):
    from test_apply_build import write_docx
    from test_pages import write_pdf

    folder = packet(site)
    count = []

    def export(src, out):
        count.append(src)
        return write_pdf(out / "rendered.pdf", len(count))

    with_pdfs(site, {"Fake": export})
    review = f"/api/review/{site.ids.ready}"
    version = call(site, "GET", f"{review}/pdf/resume")[2]["version"]
    first = raw_get(site, f"{review}/resume.pdf")[2]
    write_docx(folder / "4_Acme_AI_Resume.docx", ["Jane Doe", "Shorter now."])
    assert raw_get(site, f"{review}/resume.pdf?version={version}")[2] == first
    assert raw_get(site, f"{review}/resume.pdf")[2] != first  # the document as it is now
    for unknown in ("0" * 64, "../jobs", "..%2Fjobs"):
        assert raw_get(site, f"{review}/resume.pdf?version={unknown}")[0] == 404


def test_a_documents_pdf_shows_inline_on_the_review_and_downloads_by_name(site):
    packet(site)
    with_pdfs(site)
    status, headers, _ = raw_get(site, f"/api/review/{site.ids.ready}/letter.pdf")
    assert status == 200 and headers["content-type"] == "application/pdf"
    assert headers["content-disposition"] == 'inline; filename="4_Acme_AI_Cover_Letter.pdf"'
    csp = headers["content-security-policy"]
    assert "frame-ancestors 'self'" in csp and "frame-ancestors 'none'" not in csp
    assert headers["x-content-type-options"] == "nosniff"
    # every other answer still refuses to be framed
    assert "frame-ancestors 'none'" in call(site, "GET", "/")[1]["content-security-policy"]


@pytest.mark.parametrize("rest", ["pdf/answers", "answers.pdf", "pdf/letter", "letter.pdf",
                                  "pdf/nope", "nope.pdf", "pdf/", "resume.docx"])  # fmt: skip
def test_only_a_packets_documents_have_a_pdf(site, rest):
    packet(site, letter=False)
    with_pdfs(site)
    assert call(site, "GET", f"/api/review/{site.ids.ready}/{rest}")[0] == 404


PNG = b"\x89PNG\r\n\x1a\n" + b"pixels"


def add_parts(path: Path, **parts: bytes) -> None:
    """Add word/media/ files (name -> bytes, "__" for a dot) to a .docx."""
    import zipfile

    with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr("word/media/" + name.replace("__", "."), data)


def test_the_review_serves_a_documents_images_as_images_only(site):
    folder = packet(site)
    add_parts(folder / "4_Acme_AI_Resume.docx", image1__png=PNG)
    status, headers, body = raw_get(site, f"/api/review/{site.ids.ready}/image/resume/image1.png")
    assert status == 200 and body == PNG
    assert headers["content-type"] == "image/png"
    assert headers["x-content-type-options"] == "nosniff"
    assert "script-src 'self'" in headers["content-security-policy"]
    # only of the document asked for
    assert raw_get(site, f"/api/review/{site.ids.ready}/image/letter/image1.png")[0] == 404


@pytest.mark.parametrize(
    "rest",
    [
        "resume/nope.png",
        "resume/",
        "resume",
        "",
        "resume/..%2Fdocument.xml",
        "resume/%2E%2E/document.xml",
        "resume/..%5C..%5Cnotes.md",
        "resume/%2Fetc%2Fpasswd",
        "resume/folder/image1.png",
        "resume/image1.png%00",
        "answers/image1.png",
        "notes/image1.png",
        "..%2Fresume/image1.png",
        "resume/drawing.svg",
        "resume/script.png",
        "resume/bomb.png",
    ],
)
def test_the_image_route_reaches_nothing_but_a_documents_images(site, rest):
    folder = packet(site)
    add_parts(
        folder / "4_Acme_AI_Resume.docx",
        image1__png=PNG,
        drawing__svg=b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
        script__png=b"<!doctype html><script>alert(1)</script>",
        bomb__png=PNG + bytes(docx_page.MAX_IMAGE),
    )
    status, _, data = call(site, "GET", f"/api/review/{site.ids.ready}/image/{rest}")
    assert status == 404 and data["error"]
    assert server_paths(data, site.tmp_path) == []


def test_an_image_of_a_job_without_a_packet_is_refused(site):
    assert call(site, "GET", f"/api/review/{site.ids.ml}/image/resume/image1.png")[0] == 409
    assert call(site, "GET", "/api/review/999/image/resume/image1.png")[0] == 404


def test_a_server_without_an_exporter_says_pdfs_are_not_available(site):
    packet(site)
    for exporters in (None, {}):
        if exporters is None:
            site.ws.previews = None
        else:
            with_pdfs(site, exporters)
        status, _, data = call(site, "GET", f"/api/review/{site.ids.ready}/pdf/resume")
        assert status == 503 and data == {"error": ui.NO_PDF}
        assert raw_get(site, f"/api/review/{site.ids.ready}/resume.pdf")[0] == 503
        assert raw_get(site, f"/api/review/{site.ids.ready}/packet-with-pdfs.zip")[0] == 503


def test_a_pdf_that_fails_to_render_says_why_without_server_paths(site):
    packet(site)

    def broken(src, out):
        raise pages.ExportError(f"LibreOffice exited with code 1: can't load {src}")

    with_pdfs(site, {"Broken": broken})
    status, _, data = call(site, "GET", f"/api/review/{site.ids.ready}/pdf/resume")
    assert status == 503 and data["error"].startswith(ui.PDF_FAILED)
    assert "exited with code 1" in data["error"]
    assert server_paths(data, site.tmp_path) == [] and "job-pipeline-p" not in data["error"]


def test_a_finished_build_renders_its_packets_pdfs_in_the_background(site):
    packet(site)
    renders = with_pdfs(site)
    site.ws.runs.submit([site.ids.ready], ["apply", str(site.ids.ready)])
    wait_for(lambda: len(renders) == 2)  # the resume and the cover letter, not the answers
    assert site.ws.runs.wait_idle(10)
    assert call(site, "GET", f"/api/review/{site.ids.ready}/pdf/resume")[0] == 200
    assert call(site, "GET", f"/api/review/{site.ids.ready}/pdf/letter")[0] == 200
    assert len(renders) == 2  # the review's first open finds both ready


def test_a_finished_revision_renders_the_changed_documents_pdf(site):
    from test_apply_build import write_docx

    folder = packet(site)
    renders = with_pdfs(site)
    site.ws.runs.submit([site.ids.ready], ["apply", str(site.ids.ready)])
    wait_for(lambda: len(renders) == 2)
    assert site.ws.runs.wait_idle(10)
    write_docx(folder / "4_Acme_AI_Resume.docx", ["Jane Doe", "Shorter now."])
    site.ws.runs.submit([site.ids.ready], ["revise", str(site.ids.ready)], what="revise")
    wait_for(lambda: len(renders) == 3)  # only the changed resume renders again


def test_a_failed_run_renders_nothing(site):
    packet(site)
    renders = with_pdfs(site)
    site.launch.codes[:] = [1]
    site.ws.runs.submit([site.ids.ready], ["apply", str(site.ids.ready)])
    assert site.ws.runs.wait_idle(10)
    time.sleep(0.2)
    assert renders == []


def test_a_pre_render_that_fails_only_leaves_the_review_to_render_on_open(site):
    packet(site)
    tried = []

    def broken(src, out):
        tried.append(src)
        raise pages.ExportError("Word crashed")

    with_pdfs(site, {"Broken": broken})
    site.ws.runs.submit([site.ids.ready], ["apply", str(site.ids.ready)])
    wait_for(lambda: len(tried) == 2)  # each document tried, the first failure not stopping it
    assert site.ws.runs.wait_idle(10)
    assert site.ws.runs.snapshot()[0]["state"] == "done"
    status, _, data = call(site, "GET", f"/api/review/{site.ids.ready}/pdf/resume")
    assert status == 503 and data["error"].startswith(ui.PDF_FAILED)  # as before
    assert len(tried) == 3  # nothing was cached: opening renders it again


def test_a_job_whose_packet_folder_is_gone_pre_renders_nothing(site):
    renders = with_pdfs(site)
    site.ws.runs.submit([site.ids.gone], ["apply", str(site.ids.gone)])
    assert site.ws.runs.wait_idle(10)
    time.sleep(0.2)
    assert renders == []
    assert site.ws.runs.snapshot()[0]["state"] == "done"


def test_a_server_without_an_exporter_pre_renders_nothing(site):
    packet(site)
    renders = with_pdfs(site, {})
    site.ws.runs.submit([site.ids.ready], ["apply", str(site.ids.ready)])
    assert site.ws.runs.wait_idle(10)
    time.sleep(0.2)
    assert renders == []


def test_pre_rendering_neither_holds_a_slot_nor_delays_the_run(tmp_path):
    slots = ui.Slots(1)
    runs = ui.Runs(FakeLaunch(), tmp_path / "logs", slots=slots)
    started, release = threading.Event(), threading.Event()

    def slow(ids):
        started.set()
        release.wait(10)

    runs.after_build = slow
    runs.submit([3], ["apply", "3"])
    assert started.wait(10)
    assert runs.wait_idle(5)  # the run is done while its pre-render is still going
    assert runs.snapshot()[0]["state"] == "done"
    assert slots.acquire(threading.Event()) is True  # and its slot is free
    slots.release()
    release.set()


def test_a_pre_render_that_raises_leaves_the_run_done(tmp_path, caplog):
    runs = ui.Runs(FakeLaunch(), tmp_path / "logs")
    ran = threading.Event()

    def boom(ids):
        ran.set()
        raise RuntimeError("exporter gone")

    runs.after_build = boom
    runs.submit([3], ["apply", "3"])
    assert ran.wait(10) and runs.wait_idle(10)
    assert runs.snapshot()[0]["state"] == "done"
    wait_for(lambda: any("pre-render" in r.getMessage() for r in caplog.records))


def test_the_pieces_download_for_submission_with_their_pdfs(site):
    import io
    import zipfile

    packet(site)
    with_pdfs(site)
    approve(site)
    status, headers, body = raw_get(site, f"/api/review/{site.ids.ready}/packet-with-pdfs.zip")
    assert status == 200 and headers["content-type"] == "application/zip"
    assert headers["content-disposition"] == 'attachment; filename="4_Acme_AI.zip"'
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        assert sorted(z.namelist()) == [
            "4_Acme_AI_Cover_Letter.docx", "4_Acme_AI_Cover_Letter.pdf",
            "4_Acme_AI_Resume.docx", "4_Acme_AI_Resume.pdf", "answers.md",
        ]  # fmt: skip
        assert z.read("4_Acme_AI_Resume.pdf").startswith(b"%PDF")


def test_the_references_document_is_approved_and_downloaded_like_the_others(site):
    import io
    import zipfile

    folder = packet(site)
    text = references.render("AI", [{"name": "Lee Park", "email": "lee@example.edu"}], [(1, "")])
    (folder / "references.md").write_text(text, encoding="utf-8")
    name = "4_Acme_AI_References"
    references.write_document(folder / f"{name}.docx", text)
    with_pdfs(site)
    path = f"/api/review/{site.ids.ready}"
    assert raw_get(site, f"{path}/packet-with-pdfs.zip")[0] == 403
    assert raw_get(site, f"{path}/references_doc.pdf")[0] == 200
    approve(site)
    status, _, body = raw_get(site, f"{path}/packet-with-pdfs.zip")
    assert status == 200
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        assert {f"{name}.docx", f"{name}.pdf", "references.md"} <= set(z.namelist())


def test_the_review_asks_the_ai_to_revise_one_piece(site):
    packet(site)
    body = {"id": site.ids.ready, "piece": "letter", "request": "  Warmer opening  "}
    status, _, data = post(site, "/api/review/revise", body)
    assert status == 202 and data["run"]["what"] == "revise"
    assert data["run"]["ids"] == [site.ids.ready]
    assert site.ws.runs.wait_idle(10)
    assert site.launch.calls[-1] == [
        "revise",
        str(site.ids.ready),
        "letter",
        "--request=Warmer opening",
        "--db",
        str(site.db_path),
        "--llm",
        "claude",
    ]  # fmt: skip  (--request=: a request starting with "-" is still the request)


def test_a_revision_or_added_piece_over_the_cap_is_refused_with_why(site):
    packet(site, letter=False)
    site.ws.runs.over_cap = lambda: "your AI key has reached its $10 monthly spending cap"
    body = {"id": site.ids.ready, "piece": "resume", "request": "Shorter"}
    status, _, data = post(site, "/api/review/revise", body)
    assert status == 429 and "$10 monthly spending cap" in data["error"]
    body = {"id": site.ids.ready, "piece": "letter", "details": ""}
    assert post(site, "/api/review/add", body)[0] == 429
    status, _, data = post(site, "/api/apply", {"ids": [site.ids.ml]})
    assert status == 429 and "$10 monthly spending cap" in data["error"]
    assert site.launch.calls == []


@pytest.mark.parametrize(
    "body, code",
    [
        ({"id": 4, "piece": "photo", "request": "x"}, 400),
        ({"id": 4, "piece": "resume", "request": "   "}, 400),
        ({"id": 4, "piece": "resume", "request": "x" * 3000}, 400),
        ({"id": 4, "piece": "resume"}, 400),
        ({"piece": "resume", "request": "x"}, 400),
    ],
)
def test_a_revision_needs_a_piece_and_a_request(site, body, code):
    packet(site)
    body = {**body, "id": site.ids.ready} if "id" in body else body
    assert post(site, "/api/review/revise", body)[0] == code
    assert site.launch.calls == []


def test_only_a_piece_the_packet_has_can_be_revised(site):
    packet(site, letter=False)
    status, _, data = post(site, "/api/review/revise",
                           {"id": site.ids.ready, "piece": "letter", "request": "x"})  # fmt: skip
    assert status == 409 and "no cover letter" in data["error"]
    status, _, _ = post(site, "/api/review/revise",
                        {"id": site.ids.ml, "piece": "resume", "request": "x"})  # fmt: skip
    assert status == 409
    assert call(site, "POST", "/api/review/revise",
                {"id": site.ids.ready, "piece": "resume", "request": "x"})[0] == 403  # fmt: skip


@pytest.mark.parametrize("status", ["applied", "interviewing", "offer", "rejected"])
def test_an_applied_jobs_documents_are_not_revised_but_a_change_is_undone(site, status):
    folder = revised(site)
    with site.ws.open_db() as db, db.write():
        db.set_fields(site.ids.ready, status=status)
    before = {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}
    body = {"id": site.ids.ready, "piece": "resume", "request": "Shorter"}
    code, _, data = post(site, "/api/review/revise", body)
    why = f"#{site.ids.ready} is marked {status}, so its documents stay as they are"
    assert (code, data["error"]) == (409, why)
    assert site.launch.calls == []
    assert {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()} == before
    assert call(site, "GET", f"/api/review/{site.ids.ready}")[2]["kept"] == why
    assert post(site, "/api/review/undo", {"id": site.ids.ready, "piece": "resume"})[0] == 200
    assert apply.docx_text(folder / "4_Acme_AI_Resume.docx") == "Jane Doe\nBefore."


def set_ai_rule(site, job_id, rule):
    with site.ws.open_db() as db:
        db.set_ai_rule(job_id, rule)


def test_the_review_offers_to_add_what_the_packet_lacks(site):
    packet(site, letter=False, answers=False)
    data = call(site, "GET", f"/api/review/{site.ids.ready}")[2]
    assert data["addable"] == [
        {"piece": "letter", "label": "Cover letter"},
        {"piece": "answers", "label": "Essay answers"},
        {"piece": "references", "label": "References"},
    ]
    packet(site)
    assert call(site, "GET", f"/api/review/{site.ids.ready}")[2]["addable"] == [
        {"piece": "answers", "label": "More essay questions", "more": True},
        {"piece": "references", "label": "References"},
    ]


BOTH = {"optional_letters": True, "essays": True}


@pytest.mark.parametrize(
    ("row", "asks", "options"),
    [
        # a form nobody has read may ask for anything
        ({"materials": "Resume"}, (True, True), BOTH),
        ({"materials": "Resume", "form_read": True}, (False, False), {}),
        ({"materials": "Resume", "form_read": True, "essays": 2}, (False, True), {"essays"}),
        (
            {"materials": "Resume, Cover Letter (optional)", "form_read": True},
            (True, False),
            {"optional_letters"},
        ),
        # a required letter is always written: there is nothing to choose
        ({"materials": "Resume, Cover Letter", "form_read": True}, (True, False), {}),
        (
            {"materials": "Resume, Cover Letter (optional)", "form_read": True, "essays": 1},
            (True, True),
            BOTH,
        ),
        # what the person typed in counts as known, field by field
        ({"materials": "Resume", "edited": ["materials"]}, (False, True), {"essays"}),
        ({"materials": "Resume", "edited": ["essays"]}, (True, False), {"optional_letters"}),
        # but not for the unread form at another apply link
        (
            {"materials": "Resume", "edited": ["materials", "essays"], "apply_url": "https://a.co"},
            (True, True),
            BOTH,
        ),
    ],
)
def test_only_what_the_form_may_ask_for_is_offered(row, asks, options):
    assert ui.form_asks(row) == dict(zip(("letter", "answers"), asks, strict=True))
    assert ui.apply_offers(row) == {k: k in options for k in BOTH}


def set_form(site, job_id, materials, essays):
    with site.ws.open_db() as db:
        db.set_form(job_id, materials, essays)


def test_the_jobs_list_says_which_apply_options_each_job_has(site):
    set_form(site, site.ids.ml, ["Resume"], 0)
    jobs = {j["id"]: j for j in call(site, "GET", "/api/jobs")[2]["jobs"]}
    assert jobs[site.ids.ml]["offers"] == {"optional_letters": False, "essays": False}


@pytest.mark.parametrize(
    ("materials", "essays", "offered"),
    [
        (["Resume"], 0, ["references"]),
        (["Resume"], 1, ["answers", "references"]),
        (["Resume", "Cover Letter"], 0, ["letter", "references"]),
        (["Resume", "Cover Letter (optional)"], 2, ["letter", "answers", "references"]),
    ],
)
def test_the_review_offers_only_the_pieces_the_form_asks_for(site, materials, essays, offered):
    packet(site, letter=False, answers=False)
    set_form(site, site.ids.ready, materials, essays)
    data = call(site, "GET", f"/api/review/{site.ids.ready}")[2]
    assert [p["piece"] for p in data["addable"]] == offered
    assert data["asks"] == {"letter": "letter" in offered, "answers": "answers" in offered}


def test_a_packet_with_essay_answers_can_still_take_more_questions(site):
    packet(site, letter=False)
    set_form(site, site.ids.ready, ["Resume"], 0)
    data = call(site, "GET", f"/api/review/{site.ids.ready}")[2]
    assert [p["piece"] for p in data["addable"]] == ["answers", "references"]


def test_checking_the_form_again_offers_what_that_read_found(site):
    packet(site, letter=False, answers=False)
    set_form(site, site.ids.ready, ["Resume"], 0)
    site.ws.read_form = FakeForm(FORM)  # it asks for more than the scan saw
    data = post(site, "/api/review/form", {"id": site.ids.ready})[2]
    assert [p["piece"] for p in data["addable"]] == ["letter", "answers", "references"]
    assert data["asks"] == {"letter": True, "answers": True}
    set_form(site, site.ids.ready, ["Resume", "Cover Letter"], 2)
    site.ws.read_form = FakeForm(FORM[:1])  # and here for less
    data = post(site, "/api/review/form", {"id": site.ids.ready})[2]
    assert [p["piece"] for p in data["addable"]] == ["references"]
    assert data["asks"] == {"letter": False, "answers": False}


def test_the_review_shows_a_rule_on_using_ai_and_still_offers_essays(site):
    folder = packet(site, letter=False, answers=False)
    rule = "Do not use AI to write your answers."
    set_ai_rule(site, site.ids.ready, rule)
    data = call(site, "GET", f"/api/review/{site.ids.ready}")[2]
    assert [p["piece"] for p in data["addable"]] == ["letter", "answers", "references"]
    note = apply.rule_note(rule)
    assert data["checks"].count(note) == 1
    (folder / "notes.md").write_text(
        f"## Review before you submit\n\n- {note}\n", encoding="utf-8"
    )  # a build's own notes already show it: not twice
    assert call(site, "GET", f"/api/review/{site.ids.ready}")[2]["checks"] == [note]
    body = {"id": site.ids.ready, "piece": "answers", "details": "Why Acme?"}
    assert post(site, "/api/review/add", body)[0] == 202


def test_the_review_asks_the_ai_to_add_a_piece_the_form_asks_for(site):
    packet(site, letter=False)
    body = {"id": site.ids.ready, "piece": "letter", "details": "  To Dana Lee  "}
    status, _, data = post(site, "/api/review/add", body)
    assert status == 202 and data["run"]["what"] == "revise"
    assert data["run"]["ids"] == [site.ids.ready]
    assert site.ws.runs.wait_idle(10)
    assert site.launch.calls[-1] == [
        "revise", str(site.ids.ready), "letter", "--add", "--request=To Dana Lee",
        "--db", str(site.db_path), "--llm", "claude",
    ]  # fmt: skip


def test_a_letter_can_be_added_without_saying_what_the_form_asks(site):
    packet(site, letter=False)
    status, _, _ = post(site, "/api/review/add", {"id": site.ids.ready, "piece": "letter"})
    assert status == 202 and site.ws.runs.wait_idle(10)
    assert site.launch.calls[-1][:4] == ["revise", str(site.ids.ready), "letter", "--add"]
    assert not [a for a in site.launch.calls[-1] if a.startswith("--request")]


@pytest.mark.parametrize(
    "body",
    [
        {"id": 4, "piece": "photo"},
        {"id": 4, "piece": "answers", "details": "  \n "},
        {"id": 4, "piece": "answers"},
        {"id": 4, "piece": "letter", "details": "x" * 3000},
        {"id": 4, "piece": "letter", "details": 7},
        {"piece": "letter"},
    ],
)
def test_adding_a_piece_needs_the_piece_and_for_essays_the_questions(site, body):
    packet(site, letter=False, answers=False)
    body = {**body, "id": site.ids.ready} if "id" in body else body
    assert post(site, "/api/review/add", body)[0] == 400
    assert site.launch.calls == []


def test_only_a_piece_the_packet_lacks_can_be_added(site):
    packet(site)
    status, _, data = post(site, "/api/review/add", {"id": site.ids.ready, "piece": "letter"})
    assert status == 409 and "already has a cover letter" in data["error"]
    assert post(site, "/api/review/add", {"id": site.ids.ml, "piece": "letter"})[0] == 409
    assert (
        call(site, "POST", "/api/review/add", {"id": site.ids.ready, "piece": "letter"})[0] == 403
    )
    assert site.launch.calls == []


def test_more_essay_questions_are_asked_of_the_ai_for_a_packet_with_answers(site):
    packet(site)
    body = {"id": site.ids.ready, "piece": "answers", "details": "Why now?"}
    status, _, data = post(site, "/api/review/add", body)
    assert status == 202 and site.ws.runs.wait_idle(10)
    assert site.launch.calls[-1][:5] == [
        "revise", str(site.ids.ready), "answers", "--add", "--request=Why now?"
    ]  # fmt: skip


def test_more_essay_questions_wait_while_a_run_works_on_the_packet(site, monkeypatch):
    packet(site)
    monkeypatch.setattr(site.ws.runs, "active_ids", lambda: {site.ids.ready})
    body = {"id": site.ids.ready, "piece": "answers", "details": "Why now?"}
    status, _, data = post(site, "/api/review/add", body)
    assert status == 409 and "working on" in data["error"]
    assert site.launch.calls == []


def added(site, piece="letter"):
    """The ready job's packet, with piece added from the review (notes.md's Revisions says)."""
    folder = packet(site)
    notes = folder / "notes.md"
    label = apply.REVISABLE[piece]
    notes.write_text(
        notes.read_text(encoding="utf-8") + f"\n## Revisions\n\n- 2026-11-21 added the {label}\n",
        encoding="utf-8",
    )
    return folder


def test_the_review_offers_to_remove_only_a_piece_added_from_it(site):
    added(site)
    data = call(site, "GET", f"/api/review/{site.ids.ready}")[2]
    assert [(p["piece"], p["remove"]) for p in data["pieces"]] == [
        ("resume", False), ("letter", True), ("answers", False)
    ]  # fmt: skip


def test_remove_deletes_the_added_piece_and_notes_it(site):
    folder = added(site)
    status, _, data = post(site, "/api/review/remove", {"id": site.ids.ready, "piece": "letter"})
    assert (status, data) == (200, {"removed": "letter", "flags": []})
    assert not (folder / "4_Acme_AI_Cover_Letter.docx").exists()
    assert "removed the cover letter" in (folder / "notes.md").read_text(encoding="utf-8")
    review = call(site, "GET", f"/api/review/{site.ids.ready}")[2]
    assert [p["piece"] for p in review["pieces"]] == ["resume", "answers"]
    assert [p["piece"] for p in review["addable"]] == ["letter", "answers", "references"]
    assert site.launch.calls == []  # on the spot: no run, no AI


def test_remove_refuses_a_piece_the_build_wrote(site):
    folder = added(site)
    status, _, data = post(site, "/api/review/remove", {"id": site.ids.ready, "piece": "resume"})
    assert status == 409 and "only remove a piece you added" in data["error"]
    assert server_paths(data, site.tmp_path) == []
    assert (folder / "4_Acme_AI_Resume.docx").is_file()
    assert post(site, "/api/review/remove", {"id": site.ids.ml, "piece": "letter"})[0] == 409


@pytest.mark.parametrize("body", [{"id": 4, "piece": "photo"}, {"id": 4}, {"piece": "letter"}])
def test_remove_needs_a_job_and_a_piece(site, body):
    added(site)
    body = {**body, "id": site.ids.ready} if "id" in body else body
    assert post(site, "/api/review/remove", body)[0] == 400


def test_remove_waits_while_a_run_works_on_the_packet(site, monkeypatch):
    folder = added(site)
    monkeypatch.setattr(site.ws.runs, "active_ids", lambda: {site.ids.ready})
    status, _, data = post(site, "/api/review/remove", {"id": site.ids.ready, "piece": "letter"})
    assert status == 409 and "working on" in data["error"]
    assert (folder / "4_Acme_AI_Cover_Letter.docx").is_file()
    body = {"id": site.ids.ready, "piece": "letter"}
    assert call(site, "POST", "/api/review/remove", body)[0] == 403  # no page token


# --- Check the form again: a fresh read of the form suggests what the packet lacks ---

FORM = [
    Field("Resume/CV", "file", True, "resume"),
    Field("Cover letter", "file", False, "cover_letter", "Address it to the hiring team."),
    Field("Why do you want to work at Acme?", "long", True, "q1", "In 200 words or\n\nfewer."),
    Field("Describe a  system you built.", "long", True, "q2"),
    Field("LinkedIn", "url", False, "q3"),
]
HAS_RESUME = [{"piece": "resume"}]


def test_form_check_suggests_the_letter_and_essays_a_packet_lacks():
    got = ui.form_check(FORM, HAS_RESUME)
    assert got["read"] is True
    assert got["materials"] == ["Resume", "Cover Letter (optional)"]
    assert got["missing"] == [
        {"piece": "letter", "label": "Cover letter",
         "why": "The form asks for a cover letter (optional)",
         "details": "Address it to the hiring team."},
        {"piece": "answers", "label": "Essay answers", "why": "The form asks 2 essay questions",
         "details": "Why do you want to work at Acme?\nHelp text: In 200 words or fewer.\n\n"
                    "Describe a system you built."},
    ]  # fmt: skip
    assert got["rule"] == "" and got["message"].startswith("The form asks for")


def test_the_essay_questions_it_fills_in_read_back_as_the_forms_questions():
    details = ui.form_check(FORM, HAS_RESUME)["missing"][1]["details"]
    assert [(f.label, f.description) for f in apply.essay_fields(details)] == [
        ("Why do you want to work at Acme?", "In 200 words or fewer."),
        ("Describe a system you built.", ""),
    ]
    one = ui.form_check(FORM[2:3], HAS_RESUME)["missing"][0]["details"]
    assert [(f.label, f.description) for f in apply.essay_fields(one)] == [
        ("Why do you want to work at Acme?", "In 200 words or fewer."),
    ]  # one question with help text and no blank line is still one question


def test_form_check_suggests_nothing_the_packet_already_has():
    pieces = [{"piece": "resume"}, {"piece": "letter"}, {"piece": "answers"}]
    got = ui.form_check(FORM, pieces)
    assert got["read"] is True and got["missing"] == []
    assert got["message"] == "The form doesn't ask for anything this packet lacks."
    assert ui.form_check([Field("Resume", "file", True)], HAS_RESUME)["missing"] == []


def test_form_check_shows_a_rule_on_using_ai_and_still_suggests_essays():
    on_form = [*FORM, Field("AI policy", "choice", True, "q9",
                            "Do not use AI tools to write your application.")]  # fmt: skip
    got = ui.form_check(on_form, HAS_RESUME)
    assert [m["piece"] for m in got["missing"]] == ["letter", "answers"]
    assert got["rule"] and got["message"].endswith(apply.rule_note(got["rule"]))


def test_a_form_that_cant_be_read_says_so():
    got = ui.form_check(None, HAS_RESUME)
    assert (got["read"], got["missing"], got["materials"]) == (False, [], [])
    assert got["message"] == ui.FORM_UNREAD


ANSWERED_Q1 = (
    "# Essay answers: AI Engineer at Acme\n\n"
    "## 1. Why do you want to work at  Acme\n\nHelp text: In 200 words or fewer.\n\n"
    "```text\nAgents.\n## 2. Describe a system you built.\n```\n\nLength: 1 of 200 words\n"
)


def with_answers(text):
    return [*HAS_RESUME, {"piece": "letter"}, {"piece": "answers", "text": text}]


def test_answered_questions_reads_answers_md_headings_not_its_drafts():
    assert apply.answered_questions(ANSWERED_Q1) == ["Why do you want to work at Acme"]
    assert apply.answered_questions("## 1. A?\n\n## 12. B?\n## Notes\n") == ["A?", "B?"]
    assert apply.answered_questions("") == []


def test_form_check_offers_more_questions_with_only_the_unanswered_ones():
    got = ui.form_check(FORM, with_answers(ANSWERED_Q1))
    assert got["missing"] == [
        {"piece": "answers", "label": ui.MORE_QUESTIONS, "more": True,
         "why": "The form asks 1 essay question your essay answers don't answer yet",
         "details": "Describe a system you built."},
    ]  # fmt: skip
    assert got["message"].startswith("The form asks for what's picked below")


def test_form_check_says_when_the_essay_answers_answer_every_question():
    both = ANSWERED_Q1 + "\n## 2. Describe a system you built.\n\n```text\nA queue.\n```\n"
    got = ui.form_check(FORM, with_answers(both))
    assert got["missing"] == []
    assert "Your essay answers already answer all 2 of its essay questions." in got["message"]
    assert ui.form_check(FORM[1:3], with_answers(ANSWERED_Q1))["message"].endswith(
        "Your essay answers already answer its essay question."
    )


def test_form_check_leaves_essays_alone_when_answers_md_cant_be_read():
    got = ui.form_check(FORM, with_answers(ui.UNREADABLE))
    assert got["missing"] == []


def long_essays(n, size):
    return [Field(f"Question {i}?", "long", True, f"q{i}", "x" * size) for i in range(1, n + 1)]


def test_filled_in_essays_stay_within_the_adds_limit_and_name_the_rest():
    got = ui.form_check(long_essays(5, 600), HAS_RESUME)
    (essays,) = got["missing"]
    assert len(essays["details"]) <= ui.MAX_REQUEST
    assert [f.label for f in apply.essay_fields(essays["details"])] == [
        "Question 1?", "Question 2?", "Question 3?",
    ]  # fmt: skip
    assert essays["why"] == "The form asks 5 essay questions"
    assert (
        "That's more than one add takes: add these 3 first, then check the form again for "
        'the other 2 ("Question 4?", "Question 5?").'
    ) in got["message"]


def test_one_essay_too_long_for_an_add_is_cut_to_fit():
    got = ui.form_check(long_essays(2, 3000), HAS_RESUME)
    details = got["missing"][0]["details"]
    assert len(details) <= ui.MAX_REQUEST and details.endswith("…")
    assert [f.label for f in apply.essay_fields(details)] == ["Question 1?"]
    assert '"Question 2?"' in got["message"]


def test_a_long_cover_letter_help_text_is_cut_to_the_limit():
    form = [Field("Cover letter", "file", True, "cover_letter", "Tell us why. " * 400)]
    (letter,) = ui.form_check(form, HAS_RESUME)["missing"]
    assert len(letter["details"]) <= ui.MAX_REQUEST
    assert letter["details"].startswith("Tell us why. Tell us why.")
    assert letter["details"].endswith("…")


class FakeForm:
    """Stands in for the board read of a job's application form."""

    def __init__(self, reply=None):
        self.reply, self.calls = reply, []

    def __call__(self, row):
        self.calls.append(row["id"])
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def test_check_the_form_again_suggests_what_the_packet_lacks(site):
    packet(site, letter=False, answers=False)
    site.ws.read_form = form = FakeForm(FORM)
    status, _, data = post(site, "/api/review/form", {"id": site.ids.ready})
    assert status == 200 and form.calls == [site.ids.ready]
    assert data["read"] is True
    assert [m["piece"] for m in data["missing"]] == ["letter", "answers"]
    assert [p["piece"] for p in data["addable"]] == ["letter", "answers", "references"]
    assert site.launch.calls == []  # a read of the form: no run, no agent


def test_a_rule_the_form_shows_is_recorded_and_its_essays_still_offered(site):
    packet(site, letter=False, answers=False)
    rule = Field("AI policy", "choice", True, "q9", "Do not use AI tools to write your answers.")
    site.ws.read_form = FakeForm([*FORM, rule])
    data = post(site, "/api/review/form", {"id": site.ids.ready})[2]
    assert [p["piece"] for p in data["addable"]] == ["letter", "answers", "references"]
    with site.ws.open_db() as db:
        assert "Do not use AI" in db.get(site.ids.ready)["ai_rule"]
    body = {"id": site.ids.ready, "piece": "answers", "details": "Why Acme?"}
    assert post(site, "/api/review/add", body)[0] == 202


def test_the_form_check_backs_up_the_database_before_it_saves_a_rule(site):
    packet(site, letter=False, answers=False)
    site.ws.backups = site.tmp_path / "runs"
    folder = site.ws.backups / date.today().isoformat() / "backup"
    site.ws.read_form = FakeForm(FORM)  # no rule: nothing to save
    assert post(site, "/api/review/form", {"id": site.ids.ready})[0] == 200
    assert not folder.exists()
    rule = Field("AI policy", "choice", True, "q9", "Do not use AI tools to write your answers.")
    site.ws.read_form = FakeForm([*FORM, rule])
    assert post(site, "/api/review/form", {"id": site.ids.ready})[0] == 200
    (backup,) = folder.glob("jobs-*.db")
    with JobDB(backup) as db:
        assert not db.get(site.ids.ready)["ai_rule"]  # the database as it was before
    assert "Do not use AI" in stored(site, site.ids.ready)["ai_rule"]


def test_a_form_check_on_a_job_with_a_rule_writes_nothing(site):
    packet(site, letter=False, answers=False)
    with site.ws.open_db() as db:
        db.set_ai_rule(site.ids.ready, "Do not use AI.")
    site.ws.backups = site.tmp_path / "runs"
    rule = Field("AI policy", "choice", True, "q9", "Do not use AI tools to write your answers.")
    site.ws.read_form = FakeForm([*FORM, rule])
    assert post(site, "/api/review/form", {"id": site.ids.ready})[0] == 200
    assert stored(site, site.ids.ready)["ai_rule"] == "Do not use AI."
    assert not (site.ws.backups / date.today().isoformat() / "backup").exists()


@pytest.mark.parametrize("reply", [None, RuntimeError("board changed")])
def test_a_form_the_server_cant_read_says_so_and_the_add_still_works(site, reply):
    packet(site, letter=False)
    site.ws.read_form = FakeForm(reply)
    status, _, data = post(site, "/api/review/form", {"id": site.ids.ready})
    assert status == 200 and data["read"] is False and data["message"] == ui.FORM_UNREAD
    assert [p["piece"] for p in data["addable"]] == [
        "letter",
        "answers",
        "references",
    ]  # more questions
    assert post(site, "/api/review/add", {"id": site.ids.ready, "piece": "letter"})[0] == 202


def test_check_the_form_again_offers_only_the_questions_answers_md_lacks(site):
    packet(site, letter=False)  # answers.md answers "Why Acme?"
    form = [Field("Why Acme?", "long", True, "q1"), Field("Why you?", "long", True, "q2")]
    site.ws.read_form = FakeForm(form)
    data = post(site, "/api/review/form", {"id": site.ids.ready})[2]
    (more,) = data["missing"]
    assert (more["piece"], more["more"], more["details"]) == ("answers", True, "Why you?")
    body = {"id": site.ids.ready, "piece": "answers", "details": more["details"]}
    assert post(site, "/api/review/add", body)[0] == 202


def test_a_server_that_reads_no_forms_says_so(site):
    packet(site, letter=False)
    data = post(site, "/api/review/form", {"id": site.ids.ready})[2]
    assert data["read"] is False and data["message"] == ui.NO_FORM_READER


def test_checking_the_form_needs_a_job_with_a_packet(site):
    packet(site)
    site.ws.read_form = form = FakeForm(FORM)
    assert post(site, "/api/review/form", {})[0] == 400
    assert post(site, "/api/review/form", {"id": site.ids.ml})[0] == 409
    assert call(site, "POST", "/api/review/form", {"id": site.ids.ready})[0] == 403
    assert form.calls == []


# --- reading a form its board can't serve with the browser agent, as a run ---


def browser_forms(site):
    """The site's server can read forms with the browser agent: its reads kept in forms/."""
    site.ws.browser_forms = ui.BrowserForms(site.tmp_path / "forms", ["--db", "jobs.db"])
    return site.ws.browser_forms


def test_a_form_the_board_cant_read_is_offered_to_the_browser_agent(site):
    packet(site, letter=False, answers=False)
    site.ws.read_form = FakeForm(None)
    data = post(site, "/api/review/form", {"id": site.ids.ready})[2]
    assert data["read"] is False and data["browser"] is False  # this server can't
    assert data["message"] == ui.FORM_UNREAD
    browser_forms(site)
    data = post(site, "/api/review/form", {"id": site.ids.ready})[2]
    assert data["read"] is False and data["browser"] is True
    assert data["message"] == ui.FORM_UNREAD_BROWSER
    site.ws.read_form = FakeForm(FORM)  # a form the board reads needs no browser
    data = post(site, "/api/review/form", {"id": site.ids.ready})[2]
    assert (data["read"], data["browser"], data["source"]) == (True, False, "board")


def test_an_account_without_ai_is_never_offered_the_browser_read(site):
    packet(site, letter=False)
    site.ws.read_form, site.ws.ai = FakeForm(None), False
    browser_forms(site)
    data = post(site, "/api/review/form", {"id": site.ids.ready})[2]
    assert data["browser"] is False and data["message"] == ui.FORM_UNREAD
    assert post(site, "/api/review/form/browser", {"id": site.ids.ready})[0] == 403
    assert site.launch.calls == []


def test_reading_the_form_in_a_browser_queues_a_run(site):
    packet(site, letter=False, answers=False)
    forms_kept = browser_forms(site)
    status, _, data = post(site, "/api/review/form/browser", {"id": site.ids.ready})
    assert status == 202 and data["run"]["what"] == "form"
    assert site.ws.runs.wait_idle(10)
    out = str(forms_kept.path(site.ids.ready))
    assert site.launch.calls == [
        ["read-form", str(site.ids.ready), "--out", out, "--headless", "--db", "jobs.db"]
    ]


def test_once_the_browser_read_is_done_the_check_marks_what_the_form_asks(site):
    from job_pipeline import agent_fill

    packet(site, letter=False, answers=False)
    site.ws.read_form = FakeForm(None)
    kept = browser_forms(site).path(site.ids.ready)
    rule = Field("AI policy", "choice", True, "q9", "Do not use AI tools to write your answers.")
    agent_fill.save_form(kept, [*FORM, rule], url="https://apply.example/4")
    data = post(site, "/api/review/form", {"id": site.ids.ready})[2]
    assert (data["read"], data["source"]) == (True, "browser")
    assert [m["piece"] for m in data["missing"]] == ["letter", "answers"]
    assert data["missing"][0]["details"] == "Address it to the hiring team."
    assert data["browser"] is True  # it may be read again
    with site.ws.open_db() as db:
        assert "Do not use AI" in db.get(site.ids.ready)["ai_rule"]


def test_a_server_without_the_browser_agent_refuses_the_browser_read(site):
    packet(site)
    assert post(site, "/api/review/form/browser", {"id": site.ids.ready})[0] == 409
    browser_forms(site)
    assert post(site, "/api/review/form/browser", {})[0] == 400
    assert post(site, "/api/review/form/browser", {"id": site.ids.ml})[0] == 409  # no packet
    assert call(site, "POST", "/api/review/form/browser", {"id": site.ids.ready})[0] == 403
    assert site.launch.calls == []


def test_a_browser_read_waits_while_a_run_works_on_the_packet(site):
    packet(site)
    browser_forms(site)
    site.ws.runs = ui.Runs(launch := FakeLaunch(hold=True), site.tmp_path / "logs")
    assert post(site, "/api/review/form/browser", {"id": site.ids.ready})[0] == 202
    assert post(site, "/api/review/form/browser", {"id": site.ids.ready})[0] == 409
    launch.release.set()
    assert site.ws.runs.wait_idle(10)


def test_browser_reads_are_logged_and_never_count_toward_the_daily_cap(tmp_path):
    ledger = ai_usage.Ledger(tmp_path / "usage.jsonl")
    runs = ui.Runs(FakeLaunch(), tmp_path / "logs", usage=ui.Usage(ledger, "a@example.com", 1))
    built = []
    runs.after_build = built.append
    runs.submit([3], ["read-form", "3"], what="form")
    runs.submit([4], ["read-form", "4"], what="form")  # past a cap of 1: not a packet
    assert runs.wait_idle(10)
    assert [(e["what"], e["event"]) for e in ledger.entries()] == [
        ("form", "start"), ("form", "end"), ("form", "start"), ("form", "end")
    ]  # fmt: skip
    runs.submit([5], ["apply", "5"])  # the day's one packet is still there
    assert runs.wait_idle(10)
    time.sleep(0.2)
    assert built == [[5]]  # only a build's documents are pre-rendered


def test_a_broken_browser_read_is_no_read(tmp_path):
    kept = ui.BrowserForms(tmp_path / "forms", [])
    assert kept.fields(4) is None
    kept.path(4).parent.mkdir(parents=True)
    kept.path(4).write_text("{", encoding="utf-8")
    assert kept.fields(4) is None


def revised(site, piece="resume"):
    """The ready job's packet after one revision of piece: the version it replaced is kept."""
    from test_apply_build import write_docx

    folder = packet(site)
    kept = folder / apply.REVISIONS
    kept.mkdir()
    write_docx(kept / f"1-{apply.piece_file(folder, piece)}", ["Jane Doe", "Before."])
    return folder


def test_the_review_offers_to_undo_a_piece_with_an_earlier_version(site):
    revised(site)
    data = call(site, "GET", f"/api/review/{site.ids.ready}")[2]
    assert [(p["piece"], p["undo"]) for p in data["pieces"]] == [
        ("resume", True), ("letter", False), ("answers", False)
    ]  # fmt: skip
    assert not [f for f in data["files"] if "revisions" in f or f.startswith("1-")]


def test_the_review_zip_and_downloads_leave_earlier_versions_out(site):
    import io
    import zipfile
    from urllib.parse import quote

    revised(site)
    approve(site)
    conn = http.client.HTTPConnection("127.0.0.1", site.port, timeout=10)
    conn.request("GET", f"/api/review/{site.ids.ready}/packet.zip",
                 headers={"Host": f"127.0.0.1:{site.port}"})  # fmt: skip
    body = conn.getresponse().read()
    conn.close()
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        assert not [n for n in z.namelist() if "revisions" in n]
    name = quote("old-revisions/1-4_Acme_AI_Resume.docx", safe="")
    assert call(site, "GET", f"/api/packet/{site.ids.ready}/{name}")[0] == 404


def test_undo_puts_the_earlier_version_back(site):
    folder = revised(site)
    status, _, data = post(site, "/api/review/undo", {"id": site.ids.ready, "piece": "resume"})
    assert (status, data) == (200, {"undone": "resume", "flags": []})
    assert apply.docx_text(folder / "4_Acme_AI_Resume.docx") == "Jane Doe\nBefore."
    assert "resume: undid the last change" in (folder / "notes.md").read_text(encoding="utf-8")
    review = call(site, "GET", f"/api/review/{site.ids.ready}")[2]
    assert review["pieces"][0]["undo"] is False
    assert site.launch.calls == []  # put back on the spot: no run, no AI


def test_undo_needs_an_earlier_version(site):
    packet(site)
    status, _, data = post(site, "/api/review/undo", {"id": site.ids.ready, "piece": "resume"})
    assert status == 409 and "no earlier resume" in data["error"]
    assert server_paths(data, site.tmp_path) == []
    assert post(site, "/api/review/undo", {"id": site.ids.ml, "piece": "resume"})[0] == 409


@pytest.mark.parametrize("body", [{"id": 4, "piece": "photo"}, {"id": 4}, {"piece": "resume"}])
def test_undo_needs_a_job_and_a_piece(site, body):
    revised(site)
    body = {**body, "id": site.ids.ready} if "id" in body else body
    assert post(site, "/api/review/undo", body)[0] == 400


def test_undo_waits_while_a_run_works_on_the_packet(site, monkeypatch):
    folder = revised(site)
    monkeypatch.setattr(site.ws.runs, "active_ids", lambda: {site.ids.ready})
    status, _, data = post(site, "/api/review/undo", {"id": site.ids.ready, "piece": "resume"})
    assert status == 409 and "working on" in data["error"]
    assert apply.docx_text(folder / "4_Acme_AI_Resume.docx") == "Jane Doe\nBuilt agents at Acme."
    body = {"id": site.ids.ready, "piece": "resume"}
    assert call(site, "POST", "/api/review/undo", body)[0] == 403  # no page token


# --- the account's own data, to take away ---


def export(site, email: str | None = None):
    """GET /api/export: (status, headers, the zip's files by name)."""
    import io
    import zipfile

    sent = {"Host": f"127.0.0.1:{site.port}"}
    if email:
        sent[ui.cloudflare_access.HEADER] = email
    conn = http.client.HTTPConnection("127.0.0.1", site.port, timeout=10)
    conn.request("GET", "/api/export", headers=sent)
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    headers = {k.lower(): v for k, v in resp.getheaders()}
    if resp.status != 200:
        return resp.status, headers, {}
    with zipfile.ZipFile(io.BytesIO(body)) as zf:
        return resp.status, headers, {n: zf.read(n) for n in zf.namelist()}


def sheet_titles(data: bytes) -> list[str]:
    import io

    from openpyxl import load_workbook

    ws = load_workbook(io.BytesIO(data)).active
    heads = [c.value for c in ws[1]]
    col = heads.index("Position")
    return [row[col] for row in ws.iter_rows(min_row=2, values_only=True)]


def test_the_accounts_data_downloads_as_one_zip(site):
    from test_onboarding import DOCX

    store = onboarding.Onboarding(site.onboarding)
    store.answer("fields", ["Machine Learning"])
    store.save_file("resume", "My CV.docx", DOCX)
    folder = site.applications / "4_Acme_AI"
    (folder / "4_Acme_AI Resume.docx").write_bytes(b"PK resume")
    (folder / ".lock").write_text("", encoding="utf-8")  # the builder's, not the person's
    status, headers, files = export(site)
    assert status == 200 and headers["content-type"] == "application/zip"
    assert headers["content-disposition"].startswith("attachment; filename=")
    assert headers["content-disposition"].endswith('.zip"')
    assert sorted(files) == [
        "jobs.xlsx",
        "packets/4_Acme_AI/4_Acme_AI Resume.docx",
        "survey/answers.json",
        "survey/resume-2.docx",  # it replaced the resume.docx the survey was answered with
    ]
    assert files["survey/resume-2.docx"] == DOCX
    assert "Machine Learning" in files["survey/answers.json"].decode("utf-8")
    assert files["packets/4_Acme_AI/4_Acme_AI Resume.docx"] == b"PK resume"
    assert "ML Engineer" in sheet_titles(files["jobs.xlsx"])


def test_the_download_reads_each_sheet_again_when_windows_refuses_the_first_open(
    tmp_path, monkeypatch
):
    # On Windows the sheet export just replaced can't be opened for a moment.
    import io
    import zipfile

    real, refused = zipfile.ZipFile.write, []

    def busy_once(self, filename, arcname=None, *args, **kwargs):
        if arcname not in refused and str(arcname).endswith(".xlsx"):
            refused.append(arcname)
            raise PermissionError(13, "Permission denied", str(filename))
        return real(self, filename, arcname, *args, **kwargs)

    monkeypatch.setattr(file_retry, "POLL", 0)
    monkeypatch.setattr(zipfile.ZipFile, "write", busy_once)
    out, removed = io.BytesIO(), [{"id": 2, "title": "Data Analyst"}]
    (tmp_path / "survey").mkdir()
    (tmp_path / "applications").mkdir()
    rows = [{"id": 1, "title": "ML Engineer"}]
    ui.account_archive(rows, Prefs(), tmp_path / "survey", tmp_path / "applications", out, removed)
    assert refused == ["jobs.xlsx", "removed-jobs.xlsx"]
    with zipfile.ZipFile(io.BytesIO(out.getvalue())) as zf:
        assert zf.namelist() == ["jobs.xlsx", "removed-jobs.xlsx"]  # each written once
        assert sheet_titles(zf.read("jobs.xlsx")) == ["ML Engineer"]


def test_the_download_keeps_removed_jobs_in_a_sheet_of_their_own(site):
    assert "removed-jobs.xlsx" not in export(site)[2]  # none removed yet
    assert post(site, "/api/jobs/remove", {"id": site.ids.uk})[0] == 200  # one applied to
    with JobDB(site.db_path) as db:
        title = db.get(site.ids.uk)["title"]
    files = export(site)[2]
    assert sheet_titles(files["removed-jobs.xlsx"]) == [title]
    assert title not in sheet_titles(files["jobs.xlsx"])


def test_the_download_keeps_all_of_a_text_too_long_for_a_cell(site):
    import io

    from openpyxl import load_workbook

    notes = {
        job: f"{job} " + "long " * 8_000 + "the very end" for job in (site.ids.ready, site.ids.uk)
    }
    with JobDB(site.db_path) as db:
        for job, text in notes.items():
            db.update(job, notes=text)
    assert post(site, "/api/jobs/remove", {"id": site.ids.uk})[0] == 200
    files = export(site)[2]
    for name, job in (("jobs.xlsx", site.ids.ready), ("removed-jobs.xlsx", site.ids.uk)):
        sheet = load_workbook(io.BytesIO(files[name]))["Full text"]
        rows = list(sheet.iter_rows(min_row=2, values_only=True))
        assert {(row[0], row[3]) for row in rows} == {(job, "Notes")}
        assert "".join(row[5] for row in rows) == notes[job]


def test_an_account_whose_jobs_are_all_removed_still_has_data_to_download(site):
    with JobDB(site.db_path) as db:
        for row in db.list():
            db.remove(row["id"], "2026-11-20")
    shutil.rmtree(site.onboarding, ignore_errors=True)
    status, _, files = export(site)
    assert status == 200 and sheet_titles(files["jobs.xlsx"]) == []
    assert sheet_titles(files["removed-jobs.xlsx"])


def test_the_download_lists_jobs_in_the_order_you_dragged_them(site, tmp_path):
    by_rank = sheet_titles(export(site)[2]["jobs.xlsx"])
    with JobDB(tmp_path / "jobs.db") as db:
        titles = {r["id"]: r["title"] for r in db.list()}
        # Place two jobs; the remaining four stay unplaced and keep rank order ahead of them.
        db.set_order([site.ids.uk, site.ids.fde])
    placed_titles = [titles[site.ids.uk], titles[site.ids.fde]]
    expected = [t for t in by_rank if t not in placed_titles] + placed_titles
    assert sheet_titles(export(site)[2]["jobs.xlsx"]) == expected


def test_the_data_export_takes_only_a_packets_current_files(site):
    revised(site)
    _, _, files = export(site)
    packets = sorted(n for n in files if n.startswith("packets/"))
    assert "packets/4_Acme_AI/4_Acme_AI_Resume.docx" in packets
    assert not [n for n in packets if "revisions" in n]


def zip_dates(site) -> dict[str, tuple]:
    """Each packet and survey file in the account's zip, with the date it is packed with."""
    out = io.BytesIO()
    ui.account_archive([], Prefs(), site.onboarding, site.applications, out)
    with zipfile.ZipFile(out) as zf:
        assert zf.testzip() is None
        return {i.filename: i.date_time for i in zf.infolist()}


@pytest.mark.parametrize("where", ["packet", "survey"])
@pytest.mark.parametrize(
    "stamp, year",
    [(-86_400 * 365, 1980), (86_400 * 365, 1980), (4_500_000_000, 2107)],
    ids=["1969", "1971", "2112"],
)
def test_the_download_packs_a_file_whose_date_a_zip_cannot_hold(site, where, stamp, year):
    folder, prefix = {
        "packet": (site.applications / "4_Acme_AI", "packets/4_Acme_AI"),
        "survey": (site.onboarding, "survey"),
    }[where]
    (folder / "resume.docx").write_bytes(b"PK resume")
    os.utime(folder / "resume.docx", (stamp, stamp))
    status, _, files = export(site)
    assert status == 200 and files[f"{prefix}/resume.docx"] == b"PK resume"
    assert zip_dates(site)[f"{prefix}/resume.docx"][0] == year


def test_the_download_packs_a_file_whose_date_the_system_cannot_read(site, monkeypatch):
    # As on Windows, whose localtime refuses any time before 1970.
    real = time.localtime

    def localtime(seconds=None):
        if seconds is not None and seconds < 0:
            raise OSError(22, "Invalid argument")
        return real(seconds)

    path = site.applications / "4_Acme_AI" / "resume.docx"
    path.write_bytes(b"PK resume")
    os.utime(path, (-86_400, -86_400))
    monkeypatch.setattr(time, "localtime", localtime)
    status, _, files = export(site)
    assert status == 200 and files["packets/4_Acme_AI/resume.docx"] == b"PK resume"
    assert zip_dates(site)["packets/4_Acme_AI/resume.docx"] == (1980, 1, 1, 0, 0, 0)


def test_the_download_packs_a_file_whose_name_is_not_valid_unicode(site):
    folder = site.applications / "4_Acme_AI"
    try:
        (folder / "caf\udce9.docx").write_bytes(b"PK resume")
    except OSError:
        pytest.skip("this file system takes only valid Unicode names")
    (folder / "café.docx").write_bytes(b"PK letter")
    status, _, files = export(site)
    assert status == 200
    assert files["packets/4_Acme_AI/caf%DCE9.docx"] == b"PK resume"
    assert files["packets/4_Acme_AI/café.docx"] == b"PK letter"  # a valid one stays as it is


def test_the_download_leaves_out_a_junction_to_another_folder(site, make_link, monkeypatch):
    outside, link = site.tmp_path / "outside", site.applications / "9_Linked"
    outside.mkdir()
    (outside / "notes.md").write_text("Someone else's notes.", encoding="utf-8")
    if sys.platform == "win32":  # a junction needs no privilege, and is_symlink misses it
        import _winapi

        _winapi.CreateJunction(str(outside), str(link))
    else:  # a link that says what a junction does
        make_link(link, outside)
        monkeypatch.setattr(Path, "is_symlink", lambda self: False)
        monkeypatch.setattr(Path, "is_junction", lambda self: os.path.islink(self))
    (site.applications / "4_Acme_AI" / "notes.md").write_text("Mine.", encoding="utf-8")
    status, _, files = export(site)
    assert status == 200 and files["packets/4_Acme_AI/notes.md"] == b"Mine."
    assert not [n for n in files if "9_Linked" in n]


def test_the_download_never_holds_ai_keys_or_lock_files(tmp_path):
    paths = accounts.own_paths(tmp_path, {"email": "ada@example.com"})
    packet = paths.applications / "1_Acme_AI"
    packet.mkdir(parents=True)
    paths.onboarding.mkdir()
    for name in ("ai-keys.enc", "ai-keys.unreadable.enc", "ai-keys.unreadable-2.enc"):
        (paths.folder / name).write_bytes(b"encrypted")
    for folder in (paths.folder, paths.applications, paths.onboarding, packet):
        for name in (".lock", ".answers.json.lock", ".companies.json.lock"):
            (folder / name).write_bytes(b"")
    (paths.onboarding / "answers.json").write_text("{}", encoding="utf-8")
    (packet / "notes.md").write_text("Notes", encoding="utf-8")
    out = io.BytesIO()
    ui.account_archive([], Prefs(), paths.onboarding, paths.applications, out)
    with zipfile.ZipFile(out) as zf:
        assert zf.namelist() == ["jobs.xlsx", "survey/answers.json", "packets/1_Acme_AI/notes.md"]


def test_a_new_account_has_nothing_to_download_and_gets_no_database(new_site):
    shutil.rmtree(new_site.onboarding)  # nothing answered yet
    assert export(new_site)[0] == 404
    assert call(new_site, "GET", "/api/jobs")[0] == 409  # nor any jobs until it is set up
    assert not new_site.missing.exists()


def test_a_saved_answer_is_data_to_download_even_before_there_are_jobs(new_site):
    onboarding.Onboarding(new_site.onboarding).answer("fields", ["Machine Learning"])
    status, _, files = export(new_site)
    assert status == 200 and sheet_titles(files["jobs.xlsx"]) == []
    assert "survey/answers.json" in files
    assert call(new_site, "GET", "/api/jobs")[2]["has_data"] is True
    assert not new_site.missing.exists()


def test_an_account_with_jobs_has_data_to_download(site):
    assert call(site, "GET", "/api/jobs")[2]["has_data"] is True


@pytest.fixture
def temp_files(tmp_path, monkeypatch):
    """Each temporary file the server makes for an answer, in a folder of their own. Its name
    is a path on Windows, where the file is named; on macOS and Linux it never has one."""
    import tempfile

    folder = tmp_path / "server-tmp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    made = []
    real = tempfile.TemporaryFile

    def tracked(*args, **kwargs):
        file = real(*args, **kwargs)
        made.append(file)
        return file

    monkeypatch.setattr(tempfile, "TemporaryFile", tracked)
    return made


def left_after_cleanup(made: list, timeout: float = 30.0) -> list[Path]:
    """Which of the server's temporary files are still there once it has had up to timeout
    seconds to close and remove them. Its thread closes an answer's file only after the reply
    has gone, which the client can see first, and on a busy Windows machine a virus scan can
    hold a closed file a while, so one check right away can be early. Waits first for every
    file to be closed, which is all a file with no name shows (macOS and Linux)."""
    wait_for(lambda: all(f.closed for f in made), timeout=timeout)
    named = [Path(f.name) for f in made if isinstance(f.name, str)]
    deadline = time.monotonic() + timeout
    while any(p.exists() for p in named) and time.monotonic() < deadline:
        time.sleep(0.01)
    return [p for p in named if p.exists()]


def test_the_export_streams_from_a_temporary_file_it_then_removes(site, temp_files, monkeypatch):
    import shutil

    streamed = []
    real = shutil.copyfileobj

    def copy(src, dst, *args):
        if isinstance(dst, ui._ClientFile):  # the reply, not a zip or sheet being built
            streamed.append(src.tell())  # sent from the start of a file, not held as bytes
        return real(src, dst, *args)

    monkeypatch.setattr(shutil, "copyfileobj", copy)
    (site.applications / "4_Acme_AI" / "notes.md").write_text("review", encoding="utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", site.port, timeout=30)
    conn.request("GET", "/api/export", headers={"Host": f"127.0.0.1:{site.port}"})
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    assert resp.status == 200 and streamed == [0]
    assert int(resp.getheader("Content-Length")) == len(body) > 0
    assert len(temp_files) == 1  # the zip was built in one
    assert left_after_cleanup(temp_files) == []


def test_the_exports_temporary_file_goes_when_the_client_disconnects(site, temp_files, monkeypatch):
    import shutil

    calls = []
    real = shutil.copyfileobj

    def hang_up(src, dst, *args):
        if not isinstance(dst, ui._ClientFile):  # a zip or sheet being built
            return real(src, dst, *args)
        calls.append(src)
        raise ConnectionResetError("the browser went away")

    monkeypatch.setattr(shutil, "copyfileobj", hang_up)
    conn = http.client.HTTPConnection("127.0.0.1", site.port, timeout=30)
    conn.request("GET", "/api/export", headers={"Host": f"127.0.0.1:{site.port}"})
    resp = conn.getresponse()
    assert resp.status == 200  # the headers went before the body failed
    conn.close()
    # Waited for, up to 30 s like the file's removal below: the server's thread closes the
    # file only once its failed copy unwinds, which can lag on a busy machine. A file that is
    # never closed still times out.
    wait_for(lambda: calls and calls[0].closed, timeout=30)
    assert len(temp_files) == 1
    assert left_after_cleanup(temp_files) == []
    assert call(site, "GET", "/api/jobs")[0] == 200  # and the server carries on


def test_the_page_offers_the_download_hidden_until_there_is_data(site):
    page = call(site, "GET", "/")[2]
    link = re.search(r'<a[^>]*href="/api/export"[^>]*>', page)
    assert link and "hidden" in link.group(0)  # app.js shows it once there is data


def test_the_account_menu_links_to_the_bug_report_form_in_a_new_tab(site):
    page = call(site, "GET", "/")[2]
    link = re.search(r'<a[^>]*id="menu-report-bug"[^>]*>([^<]*)</a>', page)
    assert link and link.group(1) == "Report a bug"
    assert 'target="_blank"' in link.group(0) and 'rel="noopener"' in link.group(0)
    assert 'role="menuitem"' in link.group(0)
    # The address comes from app.js, so the page itself names nothing outside this server.
    assert "href=" not in link.group(0)
    script = call(site, "GET", "/app.js")[2]
    assert (
        'const REPORT_BUG_URL = "https://apps.griffinmunhall.com/report?app=job-pipeline";'
        in script
    )
    assert re.search(r'\$\("#menu-report-bug"\)', script)


# --- accounts: each signed-in person's own jobs, survey, runs and packets ---


class FakeAccess:
    """Stands in for Cloudflare Access: the assertion header is the signed-in email."""

    config = SimpleNamespace(bypass=False)

    def verify(self, token):
        if not token:
            raise ui.cloudflare_access.AccessError("no token")
        return {"email": token}


@pytest.fixture
def accounts_site(tmp_path):
    """The server with two accounts, each with its own database, survey and runs."""
    launch = FakeLaunch()
    spaces = {}
    for email, ai in (("a@example.com", True), ("b@example.com", False)):
        root = tmp_path / email.split("@")[0]
        db_path = root / "jobs.db"
        with JobDB(db_path) as db:
            insert(db, title=f"Job for {email}")
        spaces[email] = ui.Workspace(
            open_db=lambda create=False, p=db_path: JobDB(p, create=create),
            prefs=Prefs,
            applications=root / "applications",
            apply_args=["--db", str(db_path)],
            runs=ui.Runs(launch, root / "logs"),
            onboarding=onboarding.Onboarding(root / "onboarding"),
            pull=onboarding.Pull(FakeFetch()),
            database=str(db_path),
            scan_run=ui.ScanRun(launch, root / "logs", ["scan", "--db", str(db_path)]),
            ai=ai,
            credential=(cred := accounts.Credential(root, SECRET)),
            own_ai=lambda cred=cred, email=email: f"{email}'s own" if cred.saved() else None,
            own_cap_defaults={"anthropic": 20, "openrouter": 20},
        )
        set_up_profile(SimpleNamespace(onboarding=root / "onboarding"))  # Jobs and Runs open
    titles, commute, suggest = FakeTitles(), FakeCommute(), FakeSuggest()
    app = ui.App(
        workspace_for=lambda user: spaces[user["email"]],
        suggest=suggest,
        suggest_titles=titles,
        draft_commute=commute,
        access=FakeAccess(),
        background=lambda work: work(),
    )
    server = ui.serve(app, port=0)
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    yield SimpleNamespace(
        app=app, port=server.server_address[1], spaces=spaces, launch=launch, titles=titles,
        commute=commute, suggest=suggest,
    )  # fmt: skip
    server.shutdown()
    server.server_close()


def as_user(site, email, method, path, body=None, **headers):
    sent = {ui.cloudflare_access.HEADER: email} | headers
    if method == "POST":
        sent["X-Job-Pipeline-Token"] = site.app.token
    return call(site, method, path, body, sent)


def test_each_account_sees_only_its_own_jobs(accounts_site):
    a = as_user(accounts_site, "a@example.com", "GET", "/api/jobs")[2]
    b = as_user(accounts_site, "b@example.com", "GET", "/api/jobs")[2]
    assert [j["title"] for j in a["jobs"]] == ["Job for a@example.com"]
    assert [j["title"] for j in b["jobs"]] == ["Job for b@example.com"]


def test_each_account_downloads_only_its_own_data(accounts_site):
    for email in ("a@example.com", "b@example.com"):
        status, _, files = export(accounts_site, email)
        assert status == 200 and sheet_titles(files["jobs.xlsx"]) == [f"Job for {email}"]
    assert export(accounts_site)[0] == 403  # nobody signed in


def test_an_accounts_changes_stay_in_its_own_database(accounts_site):
    body = {"company": "Acme", "title": "Added by B"}
    assert as_user(accounts_site, "b@example.com", "POST", "/api/add", body)[0] == 201
    a = as_user(accounts_site, "a@example.com", "GET", "/api/jobs")[2]
    assert "Added by B" not in [j["title"] for j in a["jobs"]]


def test_each_account_has_its_own_survey(accounts_site):
    value = ["Space Tech"]
    as_user(accounts_site, "a@example.com", "POST", "/api/onboarding/answer",
            {"step": "fields", "value": value})  # fmt: skip
    a = as_user(accounts_site, "a@example.com", "GET", "/api/onboarding")[2]
    b = as_user(accounts_site, "b@example.com", "GET", "/api/onboarding")[2]
    assert a["answers"]["fields"] == value and b["answers"]["fields"] == ["Finance & Banking"]


def test_each_account_sees_only_its_own_runs(accounts_site):
    a_job = as_user(accounts_site, "a@example.com", "GET", "/api/jobs")[2]["jobs"][0]["id"]
    status, _, _ = as_user(accounts_site, "a@example.com", "POST", "/api/apply", {"ids": [a_job]})
    assert status == 202
    assert accounts_site.spaces["a@example.com"].runs.wait_idle(10)
    a_runs = as_user(accounts_site, "a@example.com", "GET", "/api/runs")[2]["runs"]
    b_runs = as_user(accounts_site, "b@example.com", "GET", "/api/runs")[2]["runs"]
    assert len(a_runs) == 1 and b_runs == []


def test_each_account_scans_into_its_own_database(accounts_site):
    companies = {"companies": ["Fidelity"]}
    assert as_user(accounts_site, "b@example.com", "POST", "/api/scan", companies)[0] == 202
    space = accounts_site.spaces["b@example.com"]
    assert space.scan_run.wait_idle(10)
    assert accounts_site.launch.calls == [["scan", "--db", space.database, "--only", "Fidelity"]]
    a_scan = as_user(accounts_site, "a@example.com", "GET", "/api/scan")[2]
    assert a_scan["state"] == "idle"


def test_the_page_says_whether_the_account_may_use_ai(accounts_site):
    a = as_user(accounts_site, "a@example.com", "GET", "/api/auth/me")[2]
    b = as_user(accounts_site, "b@example.com", "GET", "/api/auth/me")[2]
    assert a["ai"] is True and b["ai"] is False
    assert as_user(accounts_site, "b@example.com", "GET", "/api/jobs")[2]["ai"] is False


def test_an_account_without_ai_cannot_start_an_apply_run(accounts_site):
    b_job = as_user(accounts_site, "b@example.com", "GET", "/api/jobs")[2]["jobs"][0]["id"]
    status, _, data = as_user(accounts_site, "b@example.com", "POST", "/api/apply",
                              {"ids": [b_job]})  # fmt: skip
    # Building a packet answers with the set-up prompt every web AI action shares.
    assert status == 409 and data["code"] == "ai_setup_required"
    assert "connect your own" in data["error"]
    status, _, data = as_user(accounts_site, "b@example.com", "POST", "/api/review/revise",
                              {"id": b_job, "piece": "resume", "request": "x"})  # fmt: skip
    assert status == 409 and data["code"] == "ai_setup_required"
    assert "connect your own" in data["error"]
    assert accounts_site.launch.calls == []


def test_an_account_without_ai_gets_no_ai_drafts(accounts_site):
    b = "b@example.com"
    as_user(accounts_site, b, "POST", "/api/onboarding/answer",
            {"step": "fields", "value": ["Space Tech"]})  # fmt: skip
    as_user(accounts_site, b, "POST", "/api/onboarding/answer",
            {"step": "titles", "value": ["Engineer"]})  # fmt: skip
    status, _, data = as_user(accounts_site, b, "POST", "/api/onboarding/companies", {})
    assert status == 403 and "connect your own" in data["error"]
    status, _, data = as_user(accounts_site, b, "POST", "/api/onboarding/titles", {})
    assert status == 200 and data["titles_suggested"] == {}
    as_user(accounts_site, b, "POST", "/api/onboarding/answer",
            {"step": "personal", "value": BASICS})  # fmt: skip
    assert (accounts_site.suggest.calls, accounts_site.titles.calls,
            accounts_site.commute.calls) == ([], [], [])  # fmt: skip
    status, _, data = as_user(accounts_site, b, "GET", "/api/onboarding/commute")
    assert status == 200 and data["state"] == "unavailable" and "connect your own" in data["error"]
    status, _, data = as_user(accounts_site, b, "POST", "/api/onboarding/commute", {})
    assert status == 403 and accounts_site.commute.calls == []


def test_apply_past_the_daily_cap_is_refused_with_why(accounts_site):
    space = accounts_site.spaces["a@example.com"]
    usage = ui.Usage(ai_usage.Ledger(), "a@example.com", daily_jobs=1)
    space.runs = ui.Runs(accounts_site.launch, space.applications.parent / "logs", usage=usage)
    a_job = as_user(accounts_site, "a@example.com", "GET", "/api/jobs")[2]["jobs"][0]["id"]
    first = as_user(accounts_site, "a@example.com", "POST", "/api/apply", {"ids": [a_job]})
    assert first[0] == 202
    assert space.runs.wait_idle(10)  # the fake build leaves the job new, so it can be asked again
    status, _, data = as_user(accounts_site, "a@example.com", "POST", "/api/apply",
                              {"ids": [a_job]})  # fmt: skip
    assert status == 429
    assert "today's 1 application packet" in data["error"] and "tomorrow" in data["error"]
    assert len(accounts_site.launch.calls) == 1


# --- an account's own AI key ---


def test_an_account_saves_its_own_ai_key_and_the_page_never_gets_it_back(accounts_site):
    b = "b@example.com"
    no_cap_set = {"monthly_usd": None, "own": False, "default": 20}
    view = as_user(accounts_site, b, "GET", "/api/ai-key")[2]
    assert {k: view[k] for k in ("available", "saved", "error", "ai", "agent")} == {
        "available": True, "saved": False, "error": "", "ai": False, "agent": False}  # fmt: skip
    assert caps_shown(view)["anthropic"] == no_cap_set
    status, _, data = as_user(accounts_site, b, "POST", "/api/ai-key", {"key": API_KEY})
    assert status == 200 and {k: data[k] for k in ("saved", "error", "checked", "agent")} == {
        "saved": True, "error": "", "checked": True, "agent": True}  # fmt: skip
    for path in ("/api/ai-key", "/api/auth/me", "/api/jobs", "/api/onboarding"):
        assert API_KEY not in json.dumps(as_user(accounts_site, b, "GET", path)[2])
    stored = accounts_site.spaces[b].credential.path
    assert stored.is_file() and API_KEY.encode() not in stored.read_bytes()
    assert as_user(accounts_site, b, "GET", "/api/auth/me")[2]["ai"] is True  # counts as allowed
    assert as_user(accounts_site, b, "GET", "/api/jobs")[2]["ai"] is True
    a = as_user(accounts_site, "a@example.com", "GET", "/api/ai-key")[2]
    assert a["saved"] is False  # another account's key is its own
    # each view says whose it is, so a page never keeps one account's typed key for another
    assert (view["account"], data["account"], a["account"]) == (b, b, "a@example.com")


def test_removing_an_accounts_ai_key_deletes_it_and_its_ai(accounts_site):
    b = "b@example.com"
    as_user(accounts_site, b, "POST", "/api/ai-key", {"key": API_KEY})
    status, _, data = as_user(accounts_site, b, "POST", "/api/ai-key/remove", {})
    assert status == 200 and data["saved"] is False
    assert not accounts_site.spaces[b].credential.path.exists()
    assert as_user(accounts_site, b, "GET", "/api/auth/me")[2]["ai"] is False


def test_a_key_that_isnt_an_anthropic_api_key_is_refused(accounts_site):
    b = "b@example.com"
    for body in ({"key": "hunter2"}, {"key": 5}, {}, ["sk-ant"]):
        status, _, data = as_user(accounts_site, b, "POST", "/api/ai-key", body)
        assert status == 400 and data["error"]
    assert not accounts_site.spaces[b].credential.saved()


def test_a_key_anthropic_refuses_is_not_saved(accounts_site, monkeypatch):
    def refused(request, timeout=None):
        raise accounts.HTTPError(request.full_url, 401, "invalid x-api-key", {}, None)

    monkeypatch.setattr(accounts, "urlopen", refused)
    b = "b@example.com"
    status, _, data = as_user(accounts_site, b, "POST", "/api/ai-key", {"key": API_KEY})
    assert status == 400 and "Anthropic refused" in data["error"]
    assert API_KEY not in data["error"]
    assert not accounts_site.spaces[b].credential.saved()


def test_a_key_that_cant_be_checked_is_saved_and_the_page_is_told(accounts_site, monkeypatch):
    def offline(request, timeout=None):
        raise TimeoutError

    monkeypatch.setattr(accounts, "urlopen", offline)
    b = "b@example.com"
    status, _, data = as_user(accounts_site, b, "POST", "/api/ai-key", {"key": API_KEY})
    assert status == 200 and data["saved"] is True and data["checked"] is False
    assert accounts_site.spaces[b].credential.key() == API_KEY


def caps_shown(view: dict) -> dict:
    return {p["id"]: p["cap"] for p in view["providers"]}


def test_an_account_sets_a_monthly_cap_on_one_provider(accounts_site):
    a, b = "a@example.com", "b@example.com"
    default = {"monthly_usd": None, "own": False, "default": 20}
    shown = caps_shown(as_user(accounts_site, b, "GET", "/api/ai-key")[2])
    assert shown["anthropic"] == shown["openrouter"] == default
    assert shown["openai"] == default | {"default": None}  # the model list doesn't cap it
    assert shown["claude"] is None and shown["copilot"] is None  # plans: no per-call price
    body = {"monthly_usd": 7.5, "provider": "openrouter"}
    status, _, data = as_user(accounts_site, b, "POST", "/api/ai-key/cap", body)
    assert status == 200
    assert caps_shown(data)["openrouter"] == {"monthly_usd": 7.5, "own": True, "default": 20}
    assert caps_shown(data)["anthropic"] == default
    body = {"monthly_usd": None, "provider": "anthropic"}
    data = as_user(accounts_site, b, "POST", "/api/ai-key/cap", body)[2]
    assert caps_shown(data)["anthropic"] == default | {"own": True}  # no cap
    assert accounts_site.spaces[b].credential.caps() == {"anthropic": math.inf, "openrouter": 7.5}
    assert accounts_site.spaces[a].credential.caps() == {}  # its own
    assert caps_shown(as_user(accounts_site, a, "GET", "/api/ai-key")[2])["openrouter"] == default


@pytest.mark.parametrize("provider", ["claude", "nobody", 5, ""])
def test_a_cap_on_a_provider_that_takes_none_is_refused(accounts_site, provider):
    body = {"monthly_usd": 5, "provider": provider}
    status, _, data = as_user(accounts_site, "b@example.com", "POST", "/api/ai-key/cap", body)
    assert status == 400 and data["error"]
    assert not accounts_site.spaces["b@example.com"].credential.cap_path.exists()


def test_an_account_sets_a_monthly_cap_on_every_provider(accounts_site):
    b = "b@example.com"
    cred = accounts_site.spaces[b].credential
    status, _, data = as_user(accounts_site, b, "POST", "/api/ai-key/cap", {"monthly_usd": 7.5})
    capped = {"monthly_usd": 7.5, "own": True, "default": 20}
    assert status == 200 and caps_shown(data)["anthropic"] == capped
    assert caps_shown(data)["openrouter"] == capped
    assert cred.cap() == 7.5 and cred.cap_path.parent == cred.path.parent
    status, _, data = as_user(accounts_site, b, "POST", "/api/ai-key/cap", {"monthly_usd": None})
    uncapped = {"monthly_usd": None, "own": True, "default": 20}
    assert status == 200 and caps_shown(data)["anthropic"] == uncapped
    assert cred.cap() == math.inf  # no cap
    shown = caps_shown(as_user(accounts_site, b, "GET", "/api/ai-key")[2])
    assert shown["anthropic"]["own"] is True
    assert accounts_site.spaces["a@example.com"].credential.cap() is None  # its own


@pytest.mark.parametrize(
    "body", [{"monthly_usd": 0}, {"monthly_usd": -3}, {"monthly_usd": "5"}, {"monthly_usd": True},
             {}, [5], {"monthly_usd": 10**9}],
)  # fmt: skip
def test_a_cap_that_isnt_an_amount_is_refused(accounts_site, body):
    b = "b@example.com"
    status, _, data = as_user(accounts_site, b, "POST", "/api/ai-key/cap", body)
    assert status == 400 and data["error"]
    assert accounts_site.spaces[b].credential.cap() is None


def test_without_the_servers_secret_no_cap_can_be_set(site):
    status, _, data = post(site, "/api/ai-key/cap", {"monthly_usd": 5})
    assert status == 409 and "can't keep" in data["error"]


def test_only_the_page_may_save_an_ai_key(accounts_site):
    sent = {ui.cloudflare_access.HEADER: "b@example.com"}
    status, _, _ = call(accounts_site, "POST", "/api/ai-key", {"key": API_KEY}, sent)
    assert status == 403 and not accounts_site.spaces["b@example.com"].credential.saved()


def test_without_the_servers_secret_no_account_can_keep_a_key(site):
    assert call(site, "GET", "/api/ai-key")[2] == {"available": False, "saved": False,
                                                   "error": ""}  # fmt: skip
    status, _, data = post(site, "/api/ai-key", {"key": API_KEY})
    assert status == 409 and "can't keep" in data["error"]


def test_with_its_own_key_an_account_may_apply_and_gets_its_own_drafts(accounts_site):
    b = "b@example.com"
    as_user(accounts_site, b, "POST", "/api/ai-key", {"key": API_KEY})
    b_job = as_user(accounts_site, b, "GET", "/api/jobs")[2]["jobs"][0]["id"]
    status, _, _ = as_user(accounts_site, b, "POST", "/api/apply", {"ids": [b_job]})
    assert status == 202
    as_user(accounts_site, b, "POST", "/api/onboarding/answer",
            {"step": "fields", "value": ["Space Tech"]})  # fmt: skip
    as_user(accounts_site, b, "POST", "/api/onboarding/answer",
            {"step": "titles", "value": ["Engineer"]})  # fmt: skip
    assert as_user(accounts_site, b, "POST", "/api/onboarding/titles", {})[0] == 200
    assert as_user(accounts_site, b, "POST", "/api/onboarding/companies", {})[0] == 202
    as_user(accounts_site, b, "POST", "/api/onboarding/answer",
            {"step": "personal", "value": BASICS})  # fmt: skip
    own = f"{b}'s own"
    assert accounts_site.titles.backends == [own]
    assert accounts_site.suggest.backends == [own]
    assert accounts_site.commute.backends == [own]


# --- connecting an account's own AI: several providers, OpenRouter by signing in ---

OPENAI_KEY = "sk-proj-" + "o" * 40
GEMINI_KEY = "AIza" + "g" * 35
OPENROUTER_KEY = "sk-or-v1-" + "r" * 64


def providers(site, email):
    view = as_user(site, email, "GET", "/api/ai-key")[2]
    return {p["id"]: p for p in view["providers"]}


def test_the_ai_view_lists_every_provider_how_it_connects_and_which_are_connected(
    accounts_site,
):
    b = "b@example.com"
    shown = providers(accounts_site, b)
    assert list(shown) == ["claude", "anthropic", "openrouter", "copilot", "openai", "gemini",
                           "deepseek", "groq", "xai", "mistral"]  # fmt: skip
    assert not any(p["connected"] for p in shown.values())
    assert shown["openrouter"]["methods"] == ["oauth", "key"]
    assert shown["openai"]["methods"] == ["key"]
    assert shown["openai"]["key_url"].startswith("https://platform.openai.com/")
    assert shown["anthropic"]["packets"] and shown["openrouter"]["packets"]
    assert not shown["openai"]["packets"] and not shown["openai"]["web"]
    for pid in ("deepseek", "groq", "xai", "mistral"):
        assert shown[pid]["methods"] == ["key"] and shown[pid]["key_url"].startswith("https://")
        assert not shown[pid]["packets"] and not shown[pid]["web"] and shown[pid]["note"]
    body = {"key": OPENAI_KEY, "provider": "openai"}
    status, _, data = as_user(accounts_site, b, "POST", "/api/ai-key", body)
    assert status == 200 and data["saved"] is True and data["checked"] is True
    assert {p["id"]: p["connected"] for p in data["providers"]}["openai"] is True
    assert data["ai"] is True and data["agent"] is False
    assert OPENAI_KEY not in json.dumps(as_user(accounts_site, b, "GET", "/api/ai-key")[2])


def test_the_ai_view_says_that_keys_a_changed_secret_cant_read_are_kept(accounts_site):
    b = "b@example.com"
    as_user(accounts_site, b, "POST", "/api/ai-key", {"key": API_KEY})
    ws = accounts_site.spaces[b]
    folder = ws.credential.path.parent
    ws.credential = accounts.Credential(folder, "bmV3LXNlY3JldC1tYWRlLWZvci10aGVzZS10ZXN0cyE=")
    assert "kept, not deleted" in as_user(accounts_site, b, "GET", "/api/ai-key")[2]["error"]
    status, _, data = as_user(accounts_site, b, "POST", "/api/ai-key/remove",
                              {"provider": "anthropic"})  # fmt: skip
    assert status == 400 and "kept, not deleted" in data["error"]
    body = {"key": OPENAI_KEY, "provider": "openai"}
    status, _, data = as_user(accounts_site, b, "POST", "/api/ai-key", body)
    assert status == 200 and "kept, not deleted" in data["error"]
    assert [p["id"] for p in data["providers"] if p["connected"]] == ["openai"]
    assert as_user(accounts_site, b, "GET", "/api/ai-key")[2]["error"] == ""  # said once
    assert (folder / "ai-keys.unreadable.enc").is_file()


def test_an_account_on_openai_alone_drafts_but_cannot_build_packets(accounts_site):
    b = "b@example.com"
    as_user(accounts_site, b, "POST", "/api/ai-key", {"key": OPENAI_KEY, "provider": "openai"})
    me = as_user(accounts_site, b, "GET", "/api/auth/me")[2]
    assert me["ai"] is True and me["agent"] is False
    jobs = as_user(accounts_site, b, "GET", "/api/jobs")[2]
    assert jobs["ai"] is True and jobs["agent"] is False
    status, _, data = as_user(
        accounts_site, b, "POST", "/api/apply", {"ids": [jobs["jobs"][0]["id"]]}
    )
    assert status == 403 and "Claude, Anthropic, OpenRouter or GitHub Copilot" in data["error"]
    assert accounts_site.launch.calls == []
    as_user(accounts_site, b, "POST", "/api/onboarding/answer",
            {"step": "fields", "value": ["Space Tech"]})  # fmt: skip
    assert as_user(accounts_site, b, "POST", "/api/onboarding/titles", {})[0] == 200
    assert accounts_site.titles.backends == [f"{b}'s own"]


def test_where_codex_runs_an_account_on_openai_alone_builds_packets(accounts_site, codex_here):
    b = "b@example.com"
    as_user(accounts_site, b, "POST", "/api/ai-key", {"key": OPENAI_KEY, "provider": "openai"})
    assert providers(accounts_site, b)["openai"]["packets"] is True
    me = as_user(accounts_site, b, "GET", "/api/auth/me")[2]
    assert me["agent"] is True and me["builders"].endswith("GitHub Copilot or OpenAI")
    jobs = as_user(accounts_site, b, "GET", "/api/jobs")[2]
    body = {"ids": [jobs["jobs"][0]["id"]]}
    assert as_user(accounts_site, b, "POST", "/api/apply", body)[0] == 202
    # the browser agent is Claude Code, which its key can't sign in
    assert not accounts_site.spaces[b].may_read_in_browser()


def test_where_gemini_cli_runs_an_account_on_gemini_alone_builds_packets(
    accounts_site, gemini_here
):
    b = "b@example.com"
    as_user(accounts_site, b, "POST", "/api/ai-key", {"key": GEMINI_KEY, "provider": "gemini"})
    assert providers(accounts_site, b)["gemini"]["packets"] is True
    me = as_user(accounts_site, b, "GET", "/api/auth/me")[2]
    assert me["agent"] is True and me["builders"].endswith("GitHub Copilot or Google Gemini")
    jobs = as_user(accounts_site, b, "GET", "/api/jobs")[2]
    body = {"ids": [jobs["jobs"][0]["id"]]}
    assert as_user(accounts_site, b, "POST", "/api/apply", body)[0] == 202
    assert not accounts_site.spaces[b].may_read_in_browser()


def test_a_server_that_cant_run_gemini_cli_says_so_on_the_gemini_card(accounts_site):
    card = providers(accounts_site, "b@example.com")["gemini"]
    assert not card["packets"] and "can't build packets with it: it isn't installed" in card["note"]


def test_a_server_that_cant_run_codex_says_so_on_the_openai_card(accounts_site):
    card = providers(accounts_site, "b@example.com")["openai"]
    assert not card["packets"] and "can't build packets with it: it isn't installed" in card["note"]


def test_the_servers_ai_account_still_builds_packets_without_its_own_keys(accounts_site):
    a = "a@example.com"
    me = as_user(accounts_site, a, "GET", "/api/auth/me")[2]
    assert me["ai"] is True and me["agent"] is True


def test_disconnecting_one_provider_keeps_the_others(accounts_site):
    b = "b@example.com"
    as_user(accounts_site, b, "POST", "/api/ai-key", {"key": API_KEY})
    as_user(accounts_site, b, "POST", "/api/ai-key", {"key": OPENAI_KEY, "provider": "openai"})
    status, _, data = as_user(accounts_site, b, "POST", "/api/ai-key/remove",
                              {"provider": "anthropic"})  # fmt: skip
    assert status == 200 and data["saved"] is True and data["agent"] is False
    assert accounts_site.spaces[b].credential.providers() == ["openai"]


@pytest.mark.parametrize(
    "body", [{"key": API_KEY, "provider": "copilot"}, {"key": API_KEY, "provider": 3},
             {"key": API_KEY, "provider": "openai"}],
)  # fmt: skip
def test_a_key_for_an_unknown_or_the_wrong_provider_is_refused(accounts_site, body):
    b = "b@example.com"
    status, _, data = as_user(accounts_site, b, "POST", "/api/ai-key", body)
    assert status == 400 and data["error"] and API_KEY not in data["error"]
    assert not accounts_site.spaces[b].credential.saved()


class OpenRouterSignIn:
    """OpenRouter's side of a sign-in: exchanges any code for OPENROUTER_KEY."""

    def __init__(self):
        self.codes = []

    def __call__(self, request, timeout=None):
        if request.get_method() == "POST":
            self.codes.append(json.loads(request.data)["code"])
            return io.BytesIO(json.dumps({"key": OPENROUTER_KEY}).encode())
        return io.BytesIO(b"{}")  # the key's check


def test_an_account_connects_openrouter_by_signing_in(accounts_site, monkeypatch):
    monkeypatch.setattr(accounts, "urlopen", sign_in := OpenRouterSignIn())
    b = "b@example.com"
    status, _, data = as_user(accounts_site, b, "POST", "/api/ai-key/oauth",
                              {"provider": "openrouter"})  # fmt: skip
    assert status == 200 and data["url"].startswith("https://openrouter.ai/auth?")
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(data["url"]).query))
    # back to this page, through the same sign-in check as every other request
    assert query["callback_url"] == f"http://localhost:{accounts_site.port}/?ai_connect=openrouter"
    body = {"code": "the-code", "state": query["state"]}
    status, _, data = as_user(accounts_site, b, "POST", "/api/ai-key/oauth/finish", body)
    assert status == 200 and sign_in.codes == ["the-code"]
    assert {p["id"]: p["connected"] for p in data["providers"]}["openrouter"] is True
    assert data["agent"] is True and OPENROUTER_KEY not in json.dumps(data)
    again = as_user(accounts_site, b, "POST", "/api/ai-key/oauth/finish", body)
    assert again[0] == 400 and "connect again" in again[2]["error"]


def test_a_sign_in_only_starts_for_a_provider_that_has_one(accounts_site):
    for body in ({"provider": "openai"}, {"provider": "nope"}, {}):
        status, _, data = as_user(accounts_site, "b@example.com", "POST", "/api/ai-key/oauth", body)
        assert status == 400 and data["error"]


def test_only_the_page_may_finish_a_sign_in(accounts_site):
    sent = {ui.cloudflare_access.HEADER: "b@example.com"}
    status, _, _ = call(accounts_site, "POST", "/api/ai-key/oauth/finish",
                        {"code": "c", "state": "s"}, sent)  # fmt: skip
    assert status == 403


# --- connecting a Claude plan (Claude Code's own sign-in) and a Copilot plan (GitHub) ---


class FakeClaudeLogin:
    """claude_login.ClaudeLogin's face: a terminal that signs in when typed "good-code"."""

    def __init__(self, folder, unavailable=""):
        self.folder, self.reason = folder / "claude-login", unavailable
        self.state, self.typed, self.on = "idle", [], False

    def unavailable(self):
        return self.reason

    def connected(self):
        return self.on

    def environ(self):
        return {"CLAUDE_CONFIG_DIR": str(self.folder)}

    def start(self):
        self.state = "running"
        return self.snapshot()

    def send(self, text):
        if self.state != "running":
            raise RuntimeError("no Claude sign-in is open: start one")
        self.typed.append(text)
        self.on = text == "good-code"
        self.state = "signed-in" if self.on else "failed"
        return self.snapshot()

    def snapshot(self):
        lines = [
            "Browser didn't open? Use the url below to sign in:",
            "https://claude.ai/oauth/authorize?code=true",
            "Paste code here if prompted >",
        ]
        return {"state": self.state, "lines": lines, "error": "", "connected": self.on}

    def cancel(self):
        self.state = "idle"

    def sign_out(self):
        self.on = False


@pytest.fixture
def plans_site(accounts_site, monkeypatch):
    """accounts_site with b's Credential able to sign in to Claude and to GitHub."""
    b = accounts_site.spaces["b@example.com"]
    folder = b.credential.path.parent
    b.credential = accounts.Credential(folder, SECRET, claude=FakeClaudeLogin(folder),
                                       github=accounts.GitHubApp("Iv1.app"))  # fmt: skip
    return accounts_site


def test_the_ai_view_offers_claude_and_copilot_sign_ins(plans_site):
    shown = providers(plans_site, "b@example.com")
    assert list(shown)[:2] == ["claude", "anthropic"] and "copilot" in shown
    assert shown["claude"]["methods"] == ["terminal"]  # never a pasted token
    assert shown["copilot"]["methods"] == ["device", "key"]
    assert shown["claude"]["packets"] and shown["copilot"]["packets"]


def test_without_a_github_app_or_claude_code_only_what_works_is_offered(accounts_site):
    b = accounts_site.spaces["b@example.com"]
    folder = b.credential.path.parent
    b.credential = accounts.Credential(
        folder, SECRET, claude=FakeClaudeLogin(folder, "Claude Code isn't installed on this server")
    )
    shown = providers(accounts_site, "b@example.com")
    assert shown["copilot"]["methods"] == ["key"]
    assert shown["claude"]["methods"] == []
    assert shown["claude"]["unavailable"] == "Claude Code isn't installed on this server"


def test_an_account_signs_in_to_its_claude_plan_in_the_page_terminal(plans_site):
    b = "b@example.com"
    status, _, data = as_user(plans_site, b, "POST", "/api/ai-key/claude", {})
    assert status == 200 and data["state"] == "running"
    assert "https://claude.ai/oauth/authorize?code=true" in data["lines"]
    assert as_user(plans_site, b, "GET", "/api/ai-key/claude")[2]["state"] == "running"
    status, _, data = as_user(plans_site, b, "POST", "/api/ai-key/claude/type",
                              {"text": "good-code"})  # fmt: skip
    assert status == 200 and data["state"] == "signed-in"
    view = as_user(plans_site, b, "GET", "/api/ai-key")[2]
    assert {p["id"]: p["connected"] for p in view["providers"]}["claude"] is True
    assert view["agent"] is True and view["ai"] is True
    status, _, data = as_user(plans_site, b, "POST", "/api/ai-key/remove", {"provider": "claude"})
    assert status == 200 and not plans_site.spaces[b].credential.claude.on


@pytest.mark.parametrize("body", [{"text": "a\nb"}, {"text": "x" * 3000}, {}, {"text": 5}])
def test_only_one_line_of_text_is_typed_into_the_claude_terminal(plans_site, body):
    b = "b@example.com"
    as_user(plans_site, b, "POST", "/api/ai-key/claude", {})
    status, _, data = as_user(plans_site, b, "POST", "/api/ai-key/claude/type", body)
    assert status == 400 and data["error"]
    assert plans_site.spaces[b].credential.claude.typed == []


def test_typing_with_no_claude_sign_in_open_is_refused(plans_site):
    status, _, data = as_user(plans_site, "b@example.com", "POST", "/api/ai-key/claude/type",
                              {"text": "x"})  # fmt: skip
    assert status == 409 and "start one" in data["error"]


def test_an_account_signs_in_to_copilot_with_a_github_device_code(plans_site, monkeypatch):
    token = "gho_" + "c" * 36

    def github(request, timeout=None):
        if request.full_url == accounts.GITHUB_DEVICE_URL:
            return io.BytesIO(json.dumps({"device_code": "d", "user_code": "WXYZ-0000",
                                          "verification_uri": "https://github.com/login/device",
                                          "interval": 5, "expires_in": 900}).encode())  # fmt: skip
        if request.full_url == accounts.GITHUB_TOKEN_URL:
            return io.BytesIO(json.dumps({"access_token": token}).encode())
        return io.BytesIO(b"{}")  # the token's check

    monkeypatch.setattr(accounts, "urlopen", github)
    b = "b@example.com"
    status, _, data = as_user(plans_site, b, "POST", "/api/ai-key/device", {"provider": "copilot"})
    device = "https://github.com/login/device"
    assert status == 200
    assert data == {"user_code": "WXYZ-0000", "interval": 5, "verification_uri": device}
    status, _, data = as_user(plans_site, b, "POST", "/api/ai-key/device/poll", {})
    assert status == 200 and data["state"] == "connected" and token not in json.dumps(data)
    assert {p["id"]: p["connected"] for p in data["providers"]}["copilot"] is True
    assert data["agent"] is True


def test_a_copilot_poll_says_whether_it_is_worth_asking_again(plans_site, monkeypatch):
    """The page asks again after a 503; any other refusal ends the sign-in."""
    errors = [accounts.GitHubUnreachable("couldn't reach GitHub: try again"),
              accounts.CredentialError("GitHub didn't sign you in: sign in again")]  # fmt: skip

    def poll(self):
        raise errors.pop(0)

    monkeypatch.setattr(accounts.Credential, "poll_device", poll)
    answers = [
        as_user(plans_site, "b@example.com", "POST", "/api/ai-key/device/poll", {})
        for _ in range(2)
    ]
    assert [status for status, _, _ in answers] == [503, 400]


def test_an_account_on_the_servers_ai_drafts_with_the_servers_backend(accounts_site):
    a = "a@example.com"
    as_user(accounts_site, a, "POST", "/api/onboarding/answer",
            {"step": "fields", "value": ["Space Tech"]})  # fmt: skip
    as_user(accounts_site, a, "POST", "/api/onboarding/titles", {})
    assert accounts_site.titles.backends == [None]  # None: the server's


def test_a_request_with_no_signed_in_account_is_refused(accounts_site):
    status, _, _ = call(accounts_site, "GET", "/api/jobs")
    assert status == 403


def test_an_account_cannot_download_another_accounts_packet(accounts_site):
    a = accounts_site.spaces["a@example.com"]
    with a.open_db() as db, db.write():
        job_id = db.list()[0]["id"]
        db.set_fields(job_id, packet="1_Acme")
    (a.applications / "1_Acme").mkdir(parents=True)
    (a.applications / "1_Acme" / "x.docx").write_bytes(b"secret")
    assert as_user(accounts_site, "a@example.com", "GET", f"/api/packet/{job_id}/x.docx")[0] == 200
    # B's database has its own job with this id, and no packet: nothing of A's is served.
    assert as_user(accounts_site, "b@example.com", "GET", f"/api/packet/{job_id}/x.docx")[0] == 409


def test_an_account_downloads_only_its_own_drafted_cover_letter(accounts_site):
    for email, data in (("a@example.com", b"PK A's"), ("b@example.com", None)):
        as_user(accounts_site, email, "POST", "/api/onboarding/skip", {"step": "cover_letter"})
        if data:
            folder = accounts_site.spaces[email].onboarding.folder
            (folder / "cover_letter.docx").write_bytes(data)
    a = as_user(accounts_site, "a@example.com", "GET", "/api/onboarding/letter-draft")
    assert a[0] == 200
    assert as_user(accounts_site, "b@example.com", "GET", "/api/onboarding/letter-draft")[0] == 404
    as_user(accounts_site, "b@example.com", "POST", "/api/onboarding/letter-draft/remove", {})
    assert (accounts_site.spaces["a@example.com"].onboarding.folder / "cover_letter.docx").exists()


def test_an_account_edits_only_its_own_title_variants(accounts_site):
    a, b = "a@example.com", "b@example.com"
    for email, title in ((a, "Accountant"), (b, "Accountant")):
        accounts_site.spaces[email].onboarding.answer("titles", [title])
    path, body = "/api/onboarding/variants", {"title": "Accountant", "variant": "Bookkeeper"}
    assert as_user(accounts_site, a, "POST", f"{path}/add", body)[0] == 200
    assert as_user(accounts_site, b, "GET", path)[2]["title_variants"] == {}
    assert as_user(accounts_site, b, "POST", f"{path}/remove", body)[0] == 200
    assert as_user(accounts_site, a, "GET", path)[2]["title_variants"] == {
        "Accountant": ["Bookkeeper"]}  # fmt: skip


def test_an_account_downloads_only_its_own_upload(accounts_site):
    a, b = "a@example.com", "b@example.com"
    path = "/api/onboarding/files/resume"
    accounts_site.spaces[b].onboarding.skip("resume")
    accounts_site.spaces[a].onboarding.save_file("resume", "A.md", b"A's resume")
    assert as_user(accounts_site, b, "GET", path)[0] == 404
    accounts_site.spaces[b].onboarding.save_file("resume", "B.md", b"B's resume")
    assert as_user(accounts_site, a, "GET", path)[2] == "A's resume"
    assert as_user(accounts_site, b, "GET", path)[2] == "B's resume"
    for sneaky in ("../a/resume", "..%2Fa%2Fresume", "resume.md", "answers.json", ""):
        got = as_user(accounts_site, b, "GET", f"/api/onboarding/files/{sneaky}")
        assert got[0] == 404 and "A's resume" not in str(got[2])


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


def test_survey_api_gives_every_question_and_where_to_start(unfinished):
    status, _, data = call(unfinished, "GET", "/api/onboarding")
    assert status == 200
    assert data["steps"] == json.loads(json.dumps(onboarding.STEPS))
    assert data["next"] == "personal" and data["answers"] == {} and data["complete"] is False


def test_an_answer_is_saved_and_the_next_question_given(unfinished):
    status, _, data = post(unfinished, "/api/onboarding/answer",
                           {"step": "fields", "value": ["finance & banking"]})  # fmt: skip
    assert status == 200
    assert data["answers"]["fields"] == ["Finance & Banking"] and data["next"] == "personal"
    saved = json.loads((unfinished.onboarding / "answers.json").read_text(encoding="utf-8"))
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
def test_an_answer_the_survey_cant_take_is_refused_with_why(unfinished, body, problem):
    status, _, data = post(unfinished, "/api/onboarding/answer", body)
    assert status == 400 and problem in data["error"]
    assert not (unfinished.onboarding / "answers.json").exists()


def test_the_style_uploads_can_be_skipped_but_not_a_needed_question(site):
    status, _, data = post(site, "/api/onboarding/skip", {"step": "cover_letter"})
    assert status == 200 and data["answers"]["cover_letter"] is None
    status, _, data = post(site, "/api/onboarding/skip", {"step": "resume"})
    assert status == 200 and data["answers"]["resume"] is None
    status, _, data = post(site, "/api/onboarding/skip", {"step": "fields"})
    assert status == 400 and "can't be skipped" in data["error"]


def test_the_drafted_cover_letter_downloads_from_the_survey(site):
    assert call(site, "GET", "/api/onboarding/letter-draft")[0] == 404  # nothing drafted
    post(site, "/api/onboarding/skip", {"step": "cover_letter"})
    (site.onboarding / "cover_letter.docx").write_bytes(DOCX)  # an earlier build's draft
    conn = http.client.HTTPConnection("127.0.0.1", site.port, timeout=10)
    conn.request("GET", "/api/onboarding/letter-draft", headers={"Host": f"127.0.0.1:{site.port}"})
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    assert resp.status == 200 and body == DOCX
    assert resp.getheader("Content-Disposition") == (
        "attachment; filename*=UTF-8''cover_letter.docx"
    )
    assert resp.getheader("Content-Type").startswith(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )


def test_an_uploaded_style_downloads_under_the_name_it_was_uploaded_as(site):
    path = "/api/onboarding/files/cover_letter"
    assert call(site, "GET", path)[0] == 404  # nothing uploaded
    assert upload(site, "cover_letter", DOCX, name="My letter.docx")[0] == 200
    conn = http.client.HTTPConnection("127.0.0.1", site.port, timeout=10)
    conn.request("GET", path, headers={"Host": f"127.0.0.1:{site.port}"})
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    assert resp.status == 200 and body == DOCX
    assert resp.getheader("Content-Disposition") == (
        "attachment; filename*=UTF-8''My%20letter.docx"
    )
    post(site, "/api/onboarding/skip", {"step": "cover_letter"})
    assert call(site, "GET", path)[0] == 404
    assert call(site, "GET", "/api/onboarding/files/fields")[0] == 404  # takes no file


def test_an_uploaded_cover_letter_is_not_the_drafted_one_to_download(site):
    assert upload(site, "cover_letter", DOCX, name="Mine.docx")[0] == 200
    assert call(site, "GET", "/api/onboarding/letter-draft")[0] == 404


def test_the_drafted_cover_letter_can_be_dropped_for_the_standard_style(site):
    post(site, "/api/onboarding/skip", {"step": "cover_letter"})
    (site.onboarding / "cover_letter.docx").write_bytes(DOCX)
    assert call(site, "POST", "/api/onboarding/letter-draft/remove", {})[0] == 403  # no token
    assert (site.onboarding / "cover_letter.docx").exists()
    status, _, data = post(site, "/api/onboarding/skip", {"step": "cover_letter"})
    assert status == 200 and data["letter_drafted"] is True  # skipping again keeps it
    status, _, data = post(site, "/api/onboarding/letter-draft/remove", {})
    assert status == 200 and data["letter_drafted"] is False
    assert data["answers"]["cover_letter"] is None
    assert not (site.onboarding / "cover_letter.docx").exists()


def test_survey_changes_need_the_pages_token(unfinished):
    for path, body in [
        ("/api/onboarding/answer", {"step": "fields", "value": ["Finance & Banking"]}),
        ("/api/onboarding/skip", {"step": "cover_letter"}),
        ("/api/onboarding/companies", {}),
        ("/api/onboarding/company-count", {"count": 20}),
        ("/api/onboarding/pull", {}),
    ]:
        assert call(unfinished, "POST", path, body)[0] == 403
    assert upload(unfinished, "resume", DOCX, **{"X-Job-Pipeline-Token": "guess"})[0] == 403
    assert not unfinished.onboarding.exists() and unfinished.suggest.calls == []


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
             "company_types": types, "home": "Boston, MA", "count": 100}  # fmt: skip
    assert site.suggest.calls == [basis]
    assert data["suggested"] == {"basis": basis, "companies": site.suggest.companies}
    assert call(site, "GET", "/api/onboarding/companies")[2] == data
    view = call(site, "GET", "/api/onboarding")[2]
    assert view["suggested"] == data["suggested"]  # kept
    assert view["basis"] == basis  # so the page can tell when the list goes stale


def test_the_ai_is_asked_for_the_number_of_companies_chosen(site):
    post(site, "/api/onboarding/answer", {"step": "fields", "value": ["Finance & Banking"]})
    post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Financial Analyst"]})
    status, _, data = post(site, "/api/onboarding/companies", {"count": 20})
    assert status == 202 and data["state"] == "done"
    assert [basis["count"] for basis in site.suggest.calls] == [20]
    assert data["suggested"]["basis"]["count"] == 20
    view = call(site, "GET", "/api/onboarding")[2]
    assert view["answers"]["company_count"] == 20 and view["basis"]["count"] == 20
    post(site, "/api/onboarding/companies", {})  # Suggest again without a number: the saved one
    assert [basis["count"] for basis in site.suggest.calls] == [20, 20]


def test_choosing_the_number_of_companies_saves_it_and_stales_the_list(site):
    post(site, "/api/onboarding/answer", {"step": "fields", "value": ["Finance & Banking"]})
    post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Financial Analyst"]})
    post(site, "/api/onboarding/companies", {})
    status, _, view = post(site, "/api/onboarding/company-count", {"count": 35})
    assert status == 200 and view["answers"]["company_count"] == 35
    assert view["suggested"]["basis"]["count"] == 100 and view["basis"]["count"] == 35
    assert len(site.suggest.calls) == 1  # saving the number asks the AI nothing


@pytest.mark.parametrize("body", [{"count": 0}, {"count": 101}, {"count": "20"}, {}, [20]])
def test_a_number_of_companies_outside_1_to_100_is_refused(site, body):
    post(site, "/api/onboarding/answer", {"step": "fields", "value": ["Finance & Banking"]})
    post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Financial Analyst"]})
    status, _, data = post(site, "/api/onboarding/company-count", body)
    assert status == 400 and "1 to 100" in data["error"]
    if isinstance(body, dict) and body:
        status, _, data = post(site, "/api/onboarding/companies", body)
        assert status == 400 and "1 to 100" in data["error"]
    assert site.suggest.calls == []
    assert "company_count" not in call(site, "GET", "/api/onboarding")[2]["answers"]


def test_custom_fields_get_ai_drafted_titles_once_and_known_fields_need_no_ai(unfinished):
    status, _, data = post(unfinished, "/api/onboarding/titles", {})
    assert status == 409 and "field" in data["error"]
    post(unfinished, "/api/onboarding/answer", {"step": "fields", "value": ["Finance & Banking"]})
    status, _, data = post(unfinished, "/api/onboarding/titles", {})
    assert status == 200 and unfinished.titles.calls == []
    assert data["titles"] == {
        "Finance & Banking": onboarding.TITLE_SUGGESTIONS["Finance & Banking"]
    }
    post(unfinished, "/api/onboarding/answer",
         {"step": "fields", "value": ["Finance & Banking", "Space Tech"]})  # fmt: skip
    status, _, data = post(unfinished, "/api/onboarding/titles", {})
    assert status == 200 and unfinished.titles.calls == [["Space Tech"]]
    assert data["titles"]["Space Tech"] == ["Space Tech Analyst", "Space Tech Engineer"]
    post(unfinished, "/api/onboarding/titles", {})
    assert unfinished.titles.calls == [["Space Tech"]]  # kept, not asked again
    view = call(unfinished, "GET", "/api/onboarding")[2]
    assert view["titles_suggested"] == {"Space Tech": data["titles"]["Space Tech"]}


def test_answering_job_titles_drafts_their_variants_once_each(site):
    store = onboarding.Onboarding(site.onboarding)
    post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Accountant", "Auditor"]})
    assert site.variants.calls == [["Accountant", "Auditor"]]
    assert store.title_variants() == {"Accountant": ["Junior Accountant"], "Auditor": []}
    post(site, "/api/onboarding/answer",
         {"step": "titles", "value": ["Accountant", "Auditor", "Tax Analyst"]})  # fmt: skip
    assert site.variants.calls[1:] == [["Tax Analyst"]]  # only the new title is drafted
    post(site, "/api/onboarding/answer", {"step": "experience", "value": "entry"})
    assert len(site.variants.calls) == 2  # other answers draft nothing
    target = onboarding.target_for_answers(store.answers(), store.title_variants())
    assert target.title_match("Junior Tax Analyst") == "Tax Analyst"


def test_a_failed_variant_draft_leaves_the_titles_matching_as_before(site):
    site.app.draft_variants = FakeVariants(error="all LLM backends failed")
    status, _, _ = post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Auditor"]})
    assert status == 200  # the answer is saved all the same
    store = onboarding.Onboarding(site.onboarding)
    assert store.title_variants() == {} and store.answers()["titles"] == ["Auditor"]
    site.app.draft_variants = FakeVariants()
    post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Auditor"]})
    assert site.app.draft_variants.calls == [["Auditor"]]  # tried again on the next save


def save_titles(site, *titles) -> None:
    body = {"step": "titles", "value": list(titles)}
    assert post(site, "/api/onboarding/answer", body)[0] == 200


@pytest.mark.parametrize("error", [None, "all LLM backends failed"])
def test_a_title_added_while_variants_are_drafted_is_drafted_next(site, error):
    calls = []

    def draft(titles, backend=None):
        calls.append(titles)
        if len(calls) == 1:  # saved again before the first draft ends
            save_titles(site, "Accountant", "Tax Analyst")
            if error:
                raise llm.LLMError(error)
        return {t: [f"Junior {t}"] for t in titles}

    site.app.draft_variants = draft
    save_titles(site, "Accountant")
    assert calls == [["Accountant"], ["Tax Analyst"]]  # a title that failed waits for a save
    store = onboarding.Onboarding(site.onboarding)
    drafted = {"Tax Analyst": ["Junior Tax Analyst"]}
    assert store.title_variants() == drafted | (
        {} if error else {"Accountant": ["Junior Accountant"]}
    )
    assert call(site, "GET", VARIANTS)[2]["variants_drafting"] is False


@pytest.mark.parametrize("error", [None, "over quota"])
def test_a_title_added_while_another_is_drafted_again_is_drafted_next(site, error):
    calls = []

    def draft(titles, backend=None):
        calls.append(titles)
        if len(calls) == 1:
            save_titles(site, "Accountant", "Tax Analyst")
            if error:
                raise llm.LLMError(error)
        return {t: [f"Junior {t}"] for t in titles}

    site.app.draft_variants = FakeVariants(error="over quota")
    save_titles(site, "Accountant")  # its own draft fails, so it has no list yet
    site.app.draft_variants = draft
    status = post(site, f"{VARIANTS}/draft", {"title": "Accountant"})[0]
    assert status == (503 if error else 200)
    assert calls == [["Accountant"], ["Tax Analyst"]]


VARIANTS = "/api/onboarding/variants"


def test_a_title_variant_is_added_and_removed_from_the_profile(unfinished):
    # Before the profile is complete too: titles are edited in place, so these never wait for it.
    post(unfinished, "/api/onboarding/answer", {"step": "titles", "value": ["Accountant"]})
    body = {"title": "Accountant", "variant": "Bookkeeper"}
    status, _, data = post(unfinished, f"{VARIANTS}/add", body)
    both = {"Accountant": ["Junior Accountant", "Bookkeeper"]}
    assert status == 200 and data == {"title_variants": both, "variants_drafting": False}
    body["variant"] = "Junior Accountant"
    after = {"Accountant": ["Bookkeeper"]}
    assert post(unfinished, f"{VARIANTS}/remove", body)[2]["title_variants"] == after
    assert call(unfinished, "GET", VARIANTS)[2]["title_variants"] == after
    assert call(unfinished, "GET", "/api/onboarding")[2]["title_variants"] == after
    refused = {"title": "Accountant", "variant": "Senior Accountant"}
    status, _, data = post(unfinished, f"{VARIANTS}/add", refused)
    assert status == 400 and "no level" in data["error"]
    assert post(unfinished, f"{VARIANTS}/add", ["Accountant"])[0] == 400
    for action in ("add", "remove", "draft"):
        assert call(unfinished, "POST", f"{VARIANTS}/{action}", refused)[0] == 403  # no token
    assert call(unfinished, "GET", VARIANTS)[2]["title_variants"] == after


def test_drafting_a_title_again_replaces_only_that_titles_list(site):
    post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Accountant", "Actuary"]})
    for title in ("Accountant", "Actuary"):
        post(site, f"{VARIANTS}/add", {"title": title, "variant": "Bookkeeper"})
    site.variants.calls.clear()
    status, _, data = post(site, f"{VARIANTS}/draft", {"title": "accountant"})
    assert status == 200 and site.variants.calls == [["Accountant"]]
    assert data["title_variants"] == {
        "Accountant": ["Junior Accountant"], "Actuary": ["Junior Actuary", "Bookkeeper"],
    }  # fmt: skip
    assert post(site, f"{VARIANTS}/draft", {"title": "Plumber"})[0] == 400  # not theirs
    assert len(site.variants.calls) == 1


def test_a_failed_redraft_says_why_and_keeps_the_list(site):
    post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Accountant"]})
    drafted, site.app.draft_variants = site.app.draft_variants, FakeVariants(error="over quota")
    status, _, data = post(site, f"{VARIANTS}/draft", {"title": "Accountant"})
    assert status == 503 and "over quota" in data["error"]
    kept = {"Accountant": ["Junior Accountant"]}
    assert call(site, "GET", VARIANTS)[2] == {"title_variants": kept, "variants_drafting": False}
    site.app.draft_variants = drafted
    assert post(site, f"{VARIANTS}/draft", {"title": "Accountant"})[0] == 200  # not left "drafting"


def test_drafting_a_title_again_waits_for_a_draft_already_running(site):
    waiting = []
    site.app.background = waiting.append
    status, _, data = post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Actuary"]})
    assert status == 200 and data["variants_drafting"] is True
    assert call(site, "GET", "/api/onboarding")[2]["variants_drafting"] is True
    assert post(site, f"{VARIANTS}/draft", {"title": "Actuary"})[0] == 409
    post(site, f"{VARIANTS}/add", {"title": "Actuary", "variant": "Risk Analyst"})
    for work in waiting:
        work()
    data = call(site, "GET", VARIANTS)[2]
    assert data == {"title_variants": {"Actuary": ["Risk Analyst"]}, "variants_drafting": False}


def test_an_account_without_ai_edits_its_variants_but_cant_draft_them(site):
    site.ws.ai = False
    post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Accountant"]})
    status, _, data = post(site, f"{VARIANTS}/draft", {"title": "Accountant"})
    assert status == 403 and data["error"] and site.variants.calls == []
    body = {"title": "Accountant", "variant": "Bookkeeper"}
    assert post(site, f"{VARIANTS}/add", body)[2]["title_variants"] == {
        "Accountant": ["Bookkeeper"]
    }


def test_an_account_without_ai_gets_no_variants_drafted(site):
    site.ws.ai = False
    post(site, "/api/onboarding/answer", {"step": "titles", "value": ["Accountant"]})
    assert site.variants.calls == []
    assert onboarding.Onboarding(site.onboarding).title_variants() == {}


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


def test_the_commute_status_follows_the_draft_for_the_current_home(unfinished):
    held = []
    unfinished.app.background = held.append  # the draft waits until the test runs it
    assert call(unfinished, "GET", "/api/onboarding/commute")[2] == {
        "state": "none", "home": "", "sizes": {}, "error": ""}  # fmt: skip
    post(unfinished, "/api/onboarding/answer", {"step": "personal", "value": BASICS})
    status, _, data = call(unfinished, "GET", "/api/onboarding/commute")
    assert status == 200 and (data["state"], data["home"]) == ("drafting", "Boston, MA")
    held.pop()()
    ready = call(unfinished, "GET", "/api/onboarding/commute")[2]
    assert ready == {"state": "ready", "home": "Boston, MA", "sizes": {"A": 2, "B": 1, "C": 0},
                     "error": ""}  # fmt: skip


def test_try_again_redrafts_a_failed_commute_without_changing_any_answer(site):
    site.app.draft_commute = FakeCommute(error="no backend can browse")
    post(site, "/api/onboarding/answer", {"step": "personal", "value": BASICS})
    failed = call(site, "GET", "/api/onboarding/commute")[2]
    assert (failed["state"], failed["error"]) == ("failed", "no backend can browse")
    answers = json.loads((site.onboarding / "answers.json").read_text(encoding="utf-8"))["answers"]
    site.app.draft_commute = site.commute
    status, _, data = post(site, "/api/onboarding/commute", {})
    assert status == 202 and data["state"] == "ready" and data["sizes"]["A"] == 2
    assert site.commute.calls == ["Boston, MA 02108"]
    saved = json.loads((site.onboarding / "answers.json").read_text(encoding="utf-8"))
    assert saved["answers"] == answers
    assert saved["commute"]["tiers"]["B"] == ["Lowell, MA"] and saved["commute"]["error"] == ""


def test_try_again_redrafts_tiers_already_drafted(site):
    post(site, "/api/onboarding/answer", {"step": "personal", "value": BASICS})
    assert post(site, "/api/onboarding/commute", {})[0] == 202
    assert site.commute.calls == ["Boston, MA 02108", "Boston, MA 02108"]


def test_a_failed_redraft_keeps_the_tiers_and_says_why(site):
    with JobDB(site.db_path) as db:
        db.add(
            [Job("Loom", "ML Engineer", "", location="Lowell, MA", category="AI/ML")], "2026-11-30"
        )
    post(site, "/api/onboarding/answer", {"step": "personal", "value": BASICS})
    ready = call(site, "GET", "/api/onboarding/commute")[2]
    site.app.draft_commute = FakeCommute(error="no backend can browse")
    assert post(site, "/api/onboarding/commute", {})[0] == 202
    failed = call(site, "GET", "/api/onboarding/commute")[2]
    assert failed == ready | {"error": "no backend can browse"}
    rows = {r["company"]: r for r in call(site, "GET", "/api/jobs")[2]["jobs"]}
    assert rows["Loom"]["where"] == "Lowell, MA (B)"  # still ranked by them
    post(site, "/api/onboarding/answer", {"step": "personal", "value": DENVER})
    moved = call(site, "GET", "/api/onboarding/commute")[2]
    assert (moved["state"], moved["home"], moved["sizes"]) == ("failed", "Denver, CO", {})


def test_a_redraft_under_way_shows_the_tiers_used_until_it_ends(site):
    post(site, "/api/onboarding/answer", {"step": "personal", "value": BASICS})
    held = []
    site.app.background = held.append
    drafting = post(site, "/api/onboarding/commute", {})[2]
    assert drafting["state"] == "drafting" and drafting["sizes"] == {"A": 2, "B": 1, "C": 0}
    post(site, "/api/onboarding/answer", {"step": "personal", "value": DENVER})
    moved = call(site, "GET", "/api/onboarding/commute")[2]
    assert moved["state"] == "drafting" and moved["sizes"] == {}  # none for the new home yet


def test_a_commute_draft_already_running_is_not_started_again(site):
    held = []
    site.app.background = held.append
    post(site, "/api/onboarding/answer", {"step": "personal", "value": BASICS})
    status, _, data = post(site, "/api/onboarding/commute", {})
    assert status == 202 and data["state"] == "drafting" and len(held) == 1


DENVER = BASICS | {"city": "Denver", "state": "CO", "zip": "80202"}


@pytest.mark.parametrize("error", [None, "no backend can browse"])
def test_a_commute_draft_for_a_home_since_corrected_is_discarded(site, error):
    held = []
    site.app.background = held.append
    post(site, "/api/onboarding/answer", {"step": "personal", "value": BASICS})
    post(site, "/api/onboarding/answer", {"step": "personal", "value": DENVER})
    boston, denver = held
    denver()
    ready = call(site, "GET", "/api/onboarding/commute")[2]
    assert (ready["state"], ready["home"]) == ("ready", "Denver, CO")
    site.app.draft_commute.error = error
    boston()
    assert call(site, "GET", "/api/onboarding/commute")[2] == ready
    site.app.draft_commute.error = None
    post(site, "/api/onboarding/answer", {"step": "personal", "value": BASICS})
    assert len(held) == 3  # the discarded home is drafted again once it is the answer


def test_redrafting_the_commute_needs_a_home_and_the_pages_token(unfinished):
    status, _, data = post(unfinished, "/api/onboarding/commute", {})
    assert status == 409 and "basics" in data["error"]
    post(unfinished, "/api/onboarding/answer", {"step": "personal", "value": BASICS})
    assert call(unfinished, "POST", "/api/onboarding/commute", {})[0] == 403
    assert unfinished.commute.calls == ["Boston, MA 02108"]


def test_companies_wait_for_the_field_and_title_answers(unfinished):
    post(unfinished, "/api/onboarding/answer", {"step": "fields", "value": ["Finance & Banking"]})
    status, _, data = post(unfinished, "/api/onboarding/companies", {})
    assert status == 409 and "job title" in data["error"]
    assert unfinished.suggest.calls == []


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
    started.clear()  # the titles' variant draft
    assert post(site, "/api/onboarding/companies", {})[2]["state"] == "running"
    assert post(site, "/api/onboarding/companies", {})[2]["state"] == "running"
    assert len(started) == 1 and site.suggest.calls == []
    started[0]()
    data = call(site, "GET", "/api/onboarding/companies")[2]
    assert data["state"] == "done" and data["suggested"]["companies"] == site.suggest.companies


def test_an_upload_is_saved_in_the_onboarding_folder(unfinished):
    status, _, data = upload(unfinished, "resume", DOCX)
    assert status == 200
    assert data["answers"]["resume"] == {"name": "My CV.docx", "file": "resume.docx", "size": 64}
    assert (unfinished.onboarding / "resume.docx").read_bytes() == DOCX
    assert data["next"] == "personal"


def test_an_upload_the_survey_cant_take_is_refused(unfinished):
    assert upload(unfinished, "resume", DOCX, **{"Content-Type": "application/json"})[0] == 415
    status, _, data = upload(unfinished, "resume", b"%PDF-1.7", name="cv.docx")
    assert status == 400 and "isn't a .docx" in data["error"]
    assert upload(unfinished, "fields", DOCX)[0] == 400
    assert upload(unfinished, "nope", DOCX)[0] == 400
    too_big = {"Content-Length": str(onboarding.UPLOAD_LIMIT + 1)}
    assert upload(unfinished, "resume", b"", **too_big)[0] == 413
    assert not unfinished.onboarding.exists()


def attach(site, data, name="Grasp poster.pdf", **headers):
    sent = {
        "X-Job-Pipeline-Token": site.app.token,
        "Content-Type": "application/octet-stream",
        "X-File-Name": name.replace(" ", "%20"),
    } | headers
    return call(site, "POST", "/api/onboarding/attachments", raw=data, headers=sent)


PDF = b"%PDF-1.7\n" + b"\x00" * 60


def test_a_file_is_attached_to_an_experience_then_saved_with_it(unfinished):
    status, _, attached = attach(unfinished, PDF)
    assert status == 200 and attached["name"] == "Grasp poster.pdf" and attached["size"] == 69
    assert (unfinished.onboarding / attached["file"]).read_bytes() == PDF
    experience = {"title": "ML intern", "description": "Built a grasp classifier.",
                  "links": ["https://github.com/ada/grasp"], "files": [attached]}  # fmt: skip
    status, _, view = post(unfinished, "/api/onboarding/answer",
                           {"step": "experiences", "value": [experience]})  # fmt: skip
    assert status == 200 and view["answers"]["experiences"] == [experience]


def test_an_attachment_needs_the_page_token_and_a_file_it_can_take(unfinished):
    assert attach(unfinished, PDF, **{"X-Job-Pipeline-Token": "wrong"})[0] == 403
    assert attach(unfinished, PDF, **{"Content-Type": "application/json"})[0] == 415
    status, _, data = attach(unfinished, PDF, name="tool.exe")
    assert status == 400 and "can't be attached" in data["error"]
    assert not unfinished.onboarding.exists()


def test_a_refused_upload_still_gets_its_answer_when_the_body_is_large(unfinished):
    # Closing a connection with request bytes still unread resets it, and the client can
    # lose the answer: a body bigger than the socket buffers shows it at once.
    big = DOCX + b"\x00" * 2_000_000
    for _ in range(5):
        assert upload(unfinished, "resume", big, **{"Content-Type": "application/json"})[0] == 415
        assert upload(unfinished, "nope", big)[0] == 400
        assert upload(unfinished, "fields", big)[0] == 400
        status, _, data = post(unfinished, "/api/onboarding/answer",
                               {"step": "extra", "value": "x" * 2_000_000})  # fmt: skip
        assert status == 413 and "too big" in data["error"]
    assert not unfinished.onboarding.exists()


def test_the_pull_starts_with_the_selected_companies_and_reports_each(site):
    assert call(site, "GET", "/api/onboarding/pull")[2] == {"state": "idle", "companies": []}
    companies = [{"name": "Fidelity", "selected": True}, {"name": "Vanguard", "selected": False},
                 {"name": "Globex", "selected": True, "custom": True}]  # fmt: skip
    save_companies(site, companies)
    status, _, data = post(site, "/api/onboarding/pull", {})
    assert status == 202 and [c["name"] for c in data["companies"]] == ["Fidelity", "Globex"]
    assert site.ws.pull.wait_idle(10)
    status, _, data = call(site, "GET", "/api/onboarding/pull")
    assert status == 200 and data["state"] == "done"
    assert [c["message"] for c in data["companies"]] == ["2 jobs", "2 jobs"]
    assert site.fetch.calls == ["Fidelity", "Globex"]


def test_the_pull_scans_an_added_company_and_starts_over_for_new_titles(site):
    def pull_for(*names):
        save_companies(site, [{"name": n, "selected": True} for n in names])
        status, _, data = post(site, "/api/onboarding/pull", {})
        assert status == 202 and set(data) == {"state", "started", "ended", "companies"}
        assert site.ws.pull.wait_idle(10)

    pull_for("Fidelity")
    pull_for("Fidelity", "Globex")
    assert site.fetch.calls == ["Fidelity", "Globex"]
    answer = {"step": "titles", "value": ["Data Analyst"]}
    assert post(site, "/api/onboarding/answer", answer)[0] == 200
    pull_for("Fidelity", "Globex")
    assert site.fetch.calls == ["Fidelity", "Globex"] * 2


def test_the_pull_waits_for_the_companies_answer(unfinished):
    status, _, data = post(unfinished, "/api/onboarding/pull", {})
    assert status == 409 and "companies" in data["error"]
    assert unfinished.fetch.calls == []


def test_an_unreadable_answers_file_is_reported(unfinished):
    unfinished.onboarding.mkdir()
    (unfinished.onboarding / "answers.json").write_text("{oops", encoding="utf-8")
    status, _, data = call(unfinished, "GET", "/api/onboarding")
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
    """What `job-pipeline ui` served, and the pages it opened in the browser. It signs in with
    Cloudflare Access's development bypass (the conftest's DEV_AUTH_EMAIL), so requests to it
    need no session; test_ui_sign_in.py tests the page's own sign-in."""
    monkeypatch.setenv("AUTH_PROVIDER", "cloudflare")
    seen = SimpleNamespace(servers=[], browser=[])

    def fake_serve(app, port, host="127.0.0.1"):
        seen.servers.append(FakeServer(app, port, host))
        return seen.servers[-1]

    monkeypatch.setattr(ui, "serve", fake_serve)
    monkeypatch.setattr(cli.webbrowser, "open", seen.browser.append)
    return seen


ME = {"email": "test@example.com"}  # conftest's DEV_AUTH_EMAIL: the local developer
FRIEND = {"email": "friend@example.com"}


def folder_of(user) -> Path:
    return cli.ROOT / "profiles" / accounts.key(user)


def test_ui_serves_each_account_and_opens_the_page(served, capsys, monkeypatch):
    # The local developer uses the server's AI only because the owner opted in.
    monkeypatch.setenv(llm.HOST_AI_VAR, "1")
    assert cli.main(["ui", "--port", "9000"]) == 0
    (server,) = served.servers
    assert server.port == 9000
    assert served.browser == ["http://127.0.0.1:9000/"]
    ws = server.app.workspace_for(ME)
    folder = folder_of(ME)
    assert ws.database == str(folder / "jobs.db")
    assert ws.apply_args == [
        "--db", str(folder / "jobs.db"), "--sources", str(Path("sources.yaml").resolve()),
        "--llm", "claude", "--timeout", "30", "--prefs", str(folder / "prefs.yaml"),
    ]  # fmt: skip
    assert ws.onboarding.folder == folder / "onboarding"
    assert ws.applications == folder / "applications"
    assert ws.pull.snapshot()["state"] == "idle"
    assert ws.ai is True  # locally, the developer may use the AI
    out = capsys.readouterr().out
    assert "http://127.0.0.1:9000/" in out and "Stopped." in out
    assert "AI: test@example.com" in out


def test_ui_names_each_accounts_documents_after_its_own_applicant(served):
    assert cli.main(["ui", "--no-browser"]) == 0
    app = served.servers[0].app
    me, friend = app.workspace_for(ME), app.workspace_for(FRIEND)
    (folder_of(ME) / "applicant.yaml").write_text(
        "first_name: Jane\nlast_name: Doe\nemail: jane@example.com\n", encoding="utf-8"
    )
    assert me.person() == "Jane Doe"
    assert friend.person() == ""  # never another account's name


def test_ui_gives_each_account_its_company_notes_and_rescans(served):
    assert cli.main(["ui", "--no-browser"]) == 0
    app = served.servers[0].app
    me, friend = app.workspace_for(ME), app.workspace_for(FRIEND)
    assert me.book.folder == folder_of(ME) / "onboarding"  # kept with its survey, so exported
    assert friend.book.folder == folder_of(FRIEND) / "onboarding"
    assert me.columns.folder == folder_of(ME) / "onboarding"  # the column layout, per account
    assert friend.columns.folder == folder_of(FRIEND) / "onboarding"
    assert me.company_scans is not None and me.company_scans is not friend.company_scans
    assert me.company_scans.slots is me.runs.slots  # rescans share the server's run slots
    assert me.company_scans.usage.account == me.runs.usage.account


def test_ui_caches_each_accounts_review_pdfs_in_its_own_runs_folder(served):
    assert cli.main(["ui", "--no-browser"]) == 0
    app = served.servers[0].app
    me, friend = app.workspace_for(ME), app.workspace_for(FRIEND)
    assert me.previews.folder == folder_of(ME) / "runs" / "previews"  # never in a packet
    assert friend.previews.folder == folder_of(FRIEND) / "runs" / "previews"
    assert me.previews.exporters is None  # the installed exporters, read at each render


def test_ui_reads_forms_in_a_browser_only_where_the_server_can(served, monkeypatch, capsys):
    off = "JOB_PIPELINE_BROWSER_AGENT isn't on"
    monkeypatch.setattr(cli.agent_fill, "unavailable", lambda: off)
    assert cli.main(["ui", "--no-browser"]) == 0
    assert served.servers[0].app.workspace_for(ME).browser_forms is None
    assert f"Browser form reads: off ({off}" in capsys.readouterr().out
    monkeypatch.setattr(cli.agent_fill, "unavailable", lambda: None)
    assert cli.main(["ui", "--no-browser", "--llm", "copilot", "--model", "gpt-5"]) == 0
    me = served.servers[1].app.workspace_for(ME).browser_forms
    assert me.folder == folder_of(ME) / "runs" / "forms"  # never in a packet
    assert me.args == ["--db", str(folder_of(ME) / "jobs.db"),
                       "--sources", str(Path("sources.yaml").resolve())]  # fmt: skip
    assert "Browser form reads: on" in capsys.readouterr().out
    assert cli.main(["ui", "--no-browser", "--llm", "claude:sonnet"]) == 0
    assert served.servers[2].app.workspace_for(ME).browser_forms.args[-2:] == ["--model", "sonnet"]


def test_each_accounts_browser_reads_run_on_its_own_browser_profile(served, monkeypatch):
    launched = []

    def fake_launch(args, log, cwd=None, environ=None):
        launched.append((args, environ))
        return 0

    monkeypatch.setattr(ui, "launch", fake_launch)
    monkeypatch.setattr(cli.agent_fill, "unavailable", lambda: None)
    assert cli.main(["ui", "--no-browser"]) == 0
    app = served.servers[0].app
    for who in (ME, FRIEND):
        runs = app.workspace_for(who).runs
        runs.submit([1], ["read-form", "1", "--headless"], what="form")
        assert runs.wait_idle(10)
    profiles = [env["JOB_PIPELINE_BROWSER_PROFILE"] for args, env in launched]
    assert [args[0] for args, _ in launched] == ["read-form", "read-form"]
    assert profiles == [str(folder_of(ME) / "browser-profile"),
                        str(folder_of(FRIEND) / "browser-profile")]  # fmt: skip


def test_ui_reads_each_jobs_form_from_its_board_in_sources_yaml(served, monkeypatch):
    seen = []

    def fake_read_form(row, entry):
        seen.append((row["company"], entry))
        return [Field("Resume", "file", True, "resume")]

    monkeypatch.setattr(cli.posting, "read_form", fake_read_form)
    assert cli.main(["ui", "--no-browser"]) == 0
    ws = served.servers[0].app.workspace_for(ME)
    entry = cli.load_sources(Path("sources.yaml"))["Anthropic"]
    assert ws.read_form({"company": "anthropic"}) == [Field("Resume", "file", True, "resume")]
    assert ws.read_form({"company": "Nobody Inc"}) is not None
    assert seen == [("anthropic", entry), ("Nobody Inc", None)]


def test_ui_reads_sources_yaml_again_when_windows_refuses_the_first_open(served, monkeypatch):
    # On Windows, opening sources.yaml while the pull's Finder replaces it is refused for a
    # moment (PermissionError): the ui's reader waits for the save and tries again.
    assert cli.main(["ui", "--no-browser"]) == 0
    ws = served.servers[0].app.workspace_for(ME)
    own = ws.onboarding.folder / "sources.yaml"  # boards its own rescans found
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_text("Zeta Labs:\n  source: greenhouse\n  board: zetalabs\n", encoding="utf-8")
    real, refused = boards.load_sources, []

    def busy_once(path):
        if path not in refused:
            refused.append(path)
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    monkeypatch.setattr(file_retry, "POLL", 0)
    monkeypatch.setattr(boards, "load_sources", busy_once)
    on_file = ws.sources()
    assert on_file["Anthropic"] == cli.load_sources(Path("sources.yaml"))["Anthropic"]
    assert on_file["Zeta Labs"] == {"source": "greenhouse", "board": "zetalabs"}
    assert refused == [Path("sources.yaml").resolve(), own]  # each read refused once


def test_ui_scans_checked_companies_on_the_accounts_own_boards(served, monkeypatch):
    # Scan checked companies runs a `scan` process: it must know the boards a Rescan does.
    scanned = []

    def fake_scan(company, *args, **kw):
        scanned.append((company.name, company.source, company.params))
        return cli.Result(company, fetched=1, matches=[])

    def launch(args, log, *, environ, **kw):  # the process, run here with its own settings
        with cli._environ(environ):
            return cli.main(args)

    monkeypatch.setattr(cli, "scan_company", fake_scan)
    monkeypatch.setattr(ui, "launch", launch)
    assert cli.main(["ui", "--no-browser"]) == 0
    app = served.servers[0].app
    me, friend = app.workspace_for(ME), app.workspace_for(FRIEND)
    for ws in (me, friend):
        ws.onboarding.answer("companies", [{"name": "Zeta Labs", "selected": True}])
    me.book.own_sources.write_text(
        "Zeta Labs:\n  source: greenhouse\n  board: zetalabs\n", encoding="utf-8"
    )
    for ws in (me, friend):
        ws.scan_run.start(["Zeta Labs"])
        assert ws.scan_run.wait_idle(10)
    assert scanned == [("Zeta Labs", "greenhouse", {"board": "zetalabs"})]  # ME's, once
    assert me.book.entries()["zeta labs"]["scan"]["state"] == "done"
    assert friend.book.entries()["zeta labs"]["scan"]["state"] == "skipped"


def test_ui_never_shows_an_account_the_servers_own_database(tmp_path, served, monkeypatch):
    server_db = tmp_path / "jobs.db"
    with JobDB(server_db) as db:
        insert(db, title="A job in the server's database")
    monkeypatch.setenv("JOB_PIPELINE_DB", str(server_db))
    assert cli.main(["ui", "--no-browser"]) == 0
    app = served.servers[0].app
    for user in (ME, FRIEND):
        ws = app.workspace_for(user)
        assert ws.database == str(folder_of(user) / "jobs.db")
        assert ws.backups == folder_of(user) / "runs"  # its table edits back up in its runs
        assert not (folder_of(user) / "jobs.db").exists()  # made only when a job is written
        with ws.open_db(create=True) as db:  # then empty
            assert db.list() == []
    assert (folder_of(FRIEND) / "prefs.yaml").is_file()
    assert app.workspace_for({"email": "Friend@Example.com"}) is app.workspace_for(FRIEND)
    assert app.workspace_for(ME) is not app.workspace_for(FRIEND)


def test_ui_shares_one_run_limit_and_usage_log_across_accounts(served, monkeypatch, capsys):
    monkeypatch.setenv("JOB_PIPELINE_MAX_RUNS", "2")
    monkeypatch.setenv("JOB_PIPELINE_DAILY_APPLY_LIMIT", "5")
    monkeypatch.setattr(ui, "launch", lambda args, log, **kw: 0)
    assert cli.main(["ui", "--no-browser"]) == 0
    app = served.servers[0].app
    me, friend = app.workspace_for(ME), app.workspace_for(FRIEND)
    assert me.runs.slots is friend.runs.slots is me.scan_run.slots
    assert me.runs.slots.limit == 2
    assert me.runs.usage.account == "test@example.com"
    assert friend.runs.usage.account == "friend@example.com"
    assert me.runs.usage.daily_jobs == 5 and me.runs.usage.ledger is friend.runs.usage.ledger
    assert me.runs.usage.ledger.path == cli._ai_ledger()
    friend.scan_run.start(["Fidelity"])
    assert friend.scan_run.wait_idle(10)
    (start, end) = [e for e in me.runs.usage.ledger.entries() if e["kind"] == "run"]
    assert (start["account"], end["what"], end["code"]) == ("friend@example.com", "scan", 0)
    assert "at most 2 at once" in capsys.readouterr().out


def test_ui_runs_one_agent_process_at_a_time_and_no_daily_cap_by_default(served):
    assert cli.main(["ui", "--no-browser"]) == 0
    ws = served.servers[0].app.workspace_for(ME)
    assert ws.runs.slots.limit == 1 and ws.runs.usage.daily_jobs is None


@pytest.mark.parametrize("var", ["JOB_PIPELINE_MAX_RUNS", "JOB_PIPELINE_DAILY_APPLY_LIMIT"])
@pytest.mark.parametrize("value", ["0", "-1", "two"])
def test_ui_refuses_a_bad_run_limit(served, monkeypatch, capsys, var, value):
    monkeypatch.setenv(var, value)
    assert cli.main(["ui", "--no-browser"]) == 2
    assert var in capsys.readouterr().out and served.servers == []


@pytest.mark.parametrize("value", ["\u00b2", "\u0663", "1\u00b2"])  # superscript 2, Arabic-Indic 3
def test_ui_refuses_a_run_limit_in_non_ascii_digits_like_a_word(served, monkeypatch, capsys, value):
    monkeypatch.setenv("JOB_PIPELINE_MAX_RUNS", "two")
    assert cli.main(["ui", "--no-browser"]) == 2
    word = capsys.readouterr().out
    monkeypatch.setenv("JOB_PIPELINE_MAX_RUNS", value)
    assert cli.main(["ui", "--no-browser"]) == 2
    out = capsys.readouterr().out
    assert "JOB_PIPELINE_MAX_RUNS" in out and "invalid literal" not in out
    assert out == word.replace(repr("two"), repr(value))
    assert served.servers == []


def test_ui_gives_an_account_its_own_daily_cap(served, monkeypatch, capsys):
    monkeypatch.setenv("JOB_PIPELINE_DAILY_APPLY_LIMIT", "10,Friend@Example.com=3")
    assert cli.main(["ui", "--no-browser"]) == 0
    app = served.servers[0].app
    assert app.workspace_for(FRIEND).runs.usage.daily_jobs == 3
    assert app.workspace_for(ME).runs.usage.daily_jobs == 10
    assert "1 account with its own cap" in capsys.readouterr().out


@pytest.mark.parametrize("value", ["10,5", "10,friend@example.com=lots", "friend@example.com"])
def test_ui_refuses_a_bad_per_account_cap(served, monkeypatch, capsys, value):
    monkeypatch.setenv("JOB_PIPELINE_DAILY_APPLY_LIMIT", value)
    assert cli.main(["ui", "--no-browser"]) == 2
    out = capsys.readouterr().out
    assert "JOB_PIPELINE_DAILY_APPLY_LIMIT" in out and served.servers == []


def test_ui_starts_for_a_new_account_without_creating_its_database(served):
    # A new user's first stop is the Profile tab: viewing the page writes no job database.
    assert cli.main(["ui", "--no-browser"]) == 0
    ws = served.servers[0].app.workspace_for(FRIEND)
    with pytest.raises(NoDatabase):
        ws.open_db()
    assert not (folder_of(FRIEND) / "jobs.db").exists()


def test_ui_takes_no_db_flag_so_a_mistyped_one_is_refused(served, capsys):
    # Every account's database lives in its own folder; a --db would be silently ignored.
    with pytest.raises(SystemExit) as stopped:
        cli.main(["ui", "--no-browser", "--db", "jobz.db"])
    assert stopped.value.code == 2
    assert "--db" in capsys.readouterr().err and served.servers == []


def test_ui_runs_each_accounts_commands_on_its_own_files(served, monkeypatch):
    launched = []

    def fake_launch(args, log, cwd=None, environ=None):
        launched.append((args, environ))
        return 0

    monkeypatch.setattr(ui, "launch", fake_launch)
    assert cli.main(["ui", "--no-browser"]) == 0
    ws = served.servers[0].app.workspace_for(FRIEND)
    ws.scan_run.start(["Fidelity"])
    assert ws.scan_run.wait_idle(10)
    (args, environ) = launched[0]
    folder = folder_of(FRIEND)
    assert args[:3] == ["scan", "--db", str(folder / "jobs.db")]
    assert args[args.index("--llm") + 1] == "none"  # no AI for an account not allowed it
    assert args[args.index("--prefs") + 1] == str(folder / "prefs.yaml")
    assert environ["JOB_PIPELINE_APPLICANT"] == str(folder / "applicant.yaml")
    assert environ["JOB_PIPELINE_BROWSER_PROFILE"] == str(folder / "browser-profile")
    assert environ["JOB_PIPELINE_APPLICATIONS"] == str(folder / "applications")
    assert environ["JOB_PIPELINE_RUNS"] == str(folder / "runs")
    assert environ["JOB_PIPELINE_PREFS"] == str(folder / "prefs.yaml")
    # and the server's own files, which those no longer name, stay out of its agent's shell
    server = apply.private_roots(cli.ROOT)
    assert environ[apply.PRIVATE_VAR] == os.pathsep.join(map(str, server))
    roots = apply.private_roots(cli.ROOT, environ)
    assert {cli.ROOT / "jobs.db", cli.ROOT / "runs", folder / "jobs.db"} <= set(roots)
    # a finished survey fills this account's own prefs and applicant profile, no other
    assert (ws.prefs_path, ws.applicant_path) == (folder / "prefs.yaml", folder / "applicant.yaml")


def own_key_server(served, monkeypatch, *argv):
    """`job-pipeline ui` with a server secret and its launches recorded."""
    launched = []
    monkeypatch.setenv(accounts.SECRET_VAR, SECRET)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "the server's sign-in")

    def fake_launch(args, log, cwd=None, environ=None):
        launched.append((args, environ))
        return 0

    monkeypatch.setattr(ui, "launch", fake_launch)
    assert cli.main(["ui", "--no-browser", *argv]) == 0
    return served.servers[0].app, launched


def test_an_accounts_runs_on_its_own_key_get_it_and_none_of_the_servers(served, monkeypatch):
    monkeypatch.setenv("AI_ALLOWED_EMAILS", "test@example.com")
    app, launched = own_key_server(served, monkeypatch, "--llm", "copilot")
    friend = app.workspace_for(FRIEND)
    friend.credential.save(API_KEY)
    assert friend.may_use_ai()
    friend.scan_run.start(["Fidelity"])
    assert friend.scan_run.wait_idle(10)
    args, environ = launched[-1]
    assert args[args.index("--llm") + 1] == "auto"  # its own key classifies its scans
    assert environ["ANTHROPIC_API_KEY"] == API_KEY and environ[llm.OWN_KEY_VAR] == "1"
    assert environ["CLAUDE_CODE_OAUTH_TOKEN"] == "" and environ[accounts.SECRET_VAR] == ""
    assert environ["JOB_PIPELINE_AI_LEDGER"] == str(folder_of(FRIEND) / "runs" / "ai-usage.jsonl")
    friend.runs.submit([1], ["apply", "1", *friend.apply_args])
    assert friend.runs.wait_idle(10)
    args, environ = launched[-1]
    assert args[args.index("--llm") + 1] == "claude"  # copilot would sign in as the server
    assert environ["ANTHROPIC_API_KEY"] == API_KEY
    me = app.workspace_for(ME)  # on the server's AI: nobody else's key
    me.scan_run.start(["Fidelity"])
    assert me.scan_run.wait_idle(10)
    args, environ = launched[-1]
    assert API_KEY not in json.dumps(environ) and llm.OWN_KEY_VAR not in environ
    assert args[args.index("--llm") + 1] == "auto"


def test_an_accounts_revisions_on_its_own_key_run_claude_too(served, monkeypatch):
    app, launched = own_key_server(served, monkeypatch, "--llm", "copilot", "--essays")
    friend = app.workspace_for(FRIEND)
    folder = folder_of(FRIEND)
    assert friend.revise_args == [
        "--db",
        str(folder / "jobs.db"),
        "--sources",
        str(Path("sources.yaml").resolve()),
        "--llm",
        "copilot",
        "--timeout",
        "30",
        "--prefs",
        str(folder / "prefs.yaml"),
    ]  # fmt: skip  (a build's --essays and --optional-letters don't apply to a revision)
    friend.credential.save(API_KEY)
    friend.runs.submit([1], ["revise", "1", "resume", "--request", "x", *friend.revise_args])
    assert friend.runs.wait_idle(10)
    args, environ = launched[-1]
    assert args[args.index("--llm") + 1] == "claude" and environ["ANTHROPIC_API_KEY"] == API_KEY


def test_an_account_without_a_key_or_the_servers_ai_scans_without_ai(served, monkeypatch):
    app, launched = own_key_server(served, monkeypatch)
    friend = app.workspace_for(FRIEND)
    friend.credential.save(API_KEY)
    friend.credential.remove()
    friend.scan_run.start(["Fidelity"])
    assert friend.scan_run.wait_idle(10)
    args, environ = launched[-1]
    assert args[args.index("--llm") + 1] == "none" and llm.OWN_KEY_VAR not in environ


def test_an_accounts_drafts_on_its_own_key_use_only_its_key(served, monkeypatch):
    app, _ = own_key_server(served, monkeypatch)
    friend = app.workspace_for(FRIEND)
    with pytest.raises(llm.AISetupRequired):  # it wasn't lent the server's
        friend.own_ai()
    friend.credential.save(API_KEY)
    backend = friend.own_ai()
    assert backend.backends and all(b.key == API_KEY for b in backend.backends)
    assert backend.ledger.path == folder_of(FRIEND) / "runs" / "ai-usage.jsonl"


def test_an_account_on_openrouter_alone_builds_packets_and_drafts_through_it(served, monkeypatch):
    app, launched = own_key_server(served, monkeypatch, "--llm", "copilot")
    friend = app.workspace_for(FRIEND)
    friend.credential.save(OPENROUTER_KEY, "openrouter")
    assert friend.may_run_agent()
    backend = friend.own_ai()
    assert {b.account for b in backend.backends} == {"openrouter"}
    assert all(b.key == OPENROUTER_KEY for b in backend.backends)
    friend.runs.submit([1], ["apply", "1", *friend.apply_args])
    assert friend.runs.wait_idle(10)
    args, environ = launched[-1]
    assert args[args.index("--llm") + 1] == "claude"
    assert environ["OPENROUTER_API_KEY"] == OPENROUTER_KEY == environ["ANTHROPIC_AUTH_TOKEN"]
    assert environ["ANTHROPIC_BASE_URL"] == llm.OPENROUTER_ANTHROPIC_URL
    assert environ["ANTHROPIC_API_KEY"] == "" and environ["CLAUDE_CODE_OAUTH_TOKEN"] == ""


def test_an_account_on_openai_alone_scans_and_drafts_on_it(served, monkeypatch):
    app, launched = own_key_server(served, monkeypatch)
    friend = app.workspace_for(FRIEND)
    friend.credential.save(OPENAI_KEY, "openai")
    assert friend.may_use_ai() and not friend.may_run_agent()
    assert {b.account for b in friend.own_ai().backends} == {"openai-api"}
    friend.scan_run.start(["Fidelity"])
    assert friend.scan_run.wait_idle(10)
    args, environ = launched[-1]
    assert args[args.index("--llm") + 1] == "auto" and environ["OPENAI_API_KEY"] == OPENAI_KEY


def test_an_accounts_runs_and_drafts_on_its_own_key_keep_its_own_cap(served, monkeypatch):
    app, launched = own_key_server(served, monkeypatch)
    friend = app.workspace_for(FRIEND)
    friend.credential.save(API_KEY)
    # the model list's, shown until it sets its own
    assert friend.own_cap_defaults == {"anthropic": 20, "openrouter": 20}
    assert friend.own_ai().limits["claude-api"] == (ai_usage.Limit("month", 20),)
    friend.credential.set_cap(4)
    assert friend.own_ai().limits["claude-api"] == (ai_usage.Limit("month", 4),)
    friend.scan_run.start(["Fidelity"])
    assert friend.scan_run.wait_idle(10)
    assert launched[-1][1][llm.OWN_CAP_VAR] == "4"
    friend.credential.set_cap(None)
    assert friend.own_ai().limits["claude-api"] == ()
    friend.runs.submit([1], ["apply", "1", *friend.apply_args])
    assert friend.runs.wait_idle(10)
    assert launched[-1][1][llm.OWN_CAP_VAR] == "none"
    friend.credential.set_cap(6, "anthropic")
    assert friend.own_ai().limits["claude-api"] == (ai_usage.Limit("month", 6),)
    friend.scan_run.start(["Fidelity"])
    assert friend.scan_run.wait_idle(10)
    assert launched[-1][1][llm.OWN_CAPS_VAR] == "anthropic=6"


def test_ui_refuses_to_start_with_a_bad_secret(served, monkeypatch, capsys):
    monkeypatch.setenv(accounts.SECRET_VAR, "not a key")
    assert cli.main(["ui", "--no-browser"]) == 2
    assert accounts.SECRET_VAR in capsys.readouterr().out and served.servers == []


def test_ui_says_whether_accounts_may_keep_their_own_keys(served, monkeypatch, capsys):
    assert cli.main(["ui", "--no-browser"]) == 0
    assert f"set {accounts.SECRET_VAR}" in capsys.readouterr().out
    monkeypatch.setenv(accounts.SECRET_VAR, SECRET)
    assert cli.main(["ui", "--no-browser"]) == 0
    assert "may connect their own AI" in capsys.readouterr().out


def test_ui_logs_each_accounts_runs_in_its_own_folder(served, monkeypatch):
    logs = []
    monkeypatch.setattr(ui, "launch", lambda args, log, **kw: logs.append(log) or 0)
    assert cli.main(["ui", "--no-browser"]) == 0
    ws = served.servers[0].app.workspace_for(FRIEND)
    ws.scan_run.start(["Fidelity"])
    assert ws.scan_run.wait_idle(10)
    assert folder_of(FRIEND) / "runs" in logs[0].parents


def test_ui_lets_listed_accounts_use_the_servers_ai(served, monkeypatch):
    monkeypatch.setenv("AI_ALLOWED_EMAILS", "friend@example.com")
    assert cli.main(["ui", "--no-browser"]) == 0
    app = served.servers[0].app
    assert app.workspace_for(FRIEND).ai is True
    assert app.workspace_for(ME).ai is False  # the list says exactly who


def test_ui_lets_everyone_use_the_servers_ai_with_a_star(served, monkeypatch, capsys):
    monkeypatch.setenv("AI_ALLOWED_EMAILS", "*")
    assert cli.main(["ui", "--no-browser"]) == 0
    app = served.servers[0].app
    assert app.workspace_for(FRIEND).ai is True and app.workspace_for(ME).ai is True
    assert "AI: every signed-in account" in capsys.readouterr().out


def test_an_accounts_apply_run_builds_from_its_own_resume_or_setup_uploads(served, monkeypatch):
    launched = []
    monkeypatch.setattr(ui, "launch", lambda args, log, **kw: launched.append(kw) or 0)
    assert cli.main(["ui", "--no-browser"]) == 0
    ws = served.servers[0].app.workspace_for(ME)
    ws.runs.submit([1], ["apply", "1", *ws.apply_args])
    assert ws.runs.wait_idle(10)
    paths = accounts.own_paths(onboarding.profiles_folder(cli.ROOT), ME)
    env = launched[0]["environ"]
    assert env["JOB_PIPELINE_RESUME_DIR"] == str(paths.resume)  # never the server's resume/
    assert env["JOB_PIPELINE_ONBOARDING"] == str(paths.onboarding)


def test_ui_drafts_companies_from_the_ranked_types_and_home_and_titles_and_commute(
    served, monkeypatch
):
    asked = {}

    def fake_companies(fields, titles, backend, **kw):
        asked["companies"] = (fields, titles, kw)
        return [{"name": "Acme"}]

    monkeypatch.setattr(llm, "suggest_companies", fake_companies)
    monkeypatch.setattr(llm, "suggest_titles", lambda f, backend: asked.setdefault("titles", f))
    monkeypatch.setattr(llm, "draft_commute", lambda h, backend: asked.setdefault("commute", h))
    assert cli.main(["ui", "--no-browser"]) == 0
    app = served.servers[0].app
    basis = {"fields": ["Finance"], "titles": ["Analyst"], "company_types": ["startup", "large"],
             "home": "Boston, MA"}  # fmt: skip
    assert app.suggest(basis) == [{"name": "Acme"}]
    fields, titles, kw = asked["companies"]
    assert (fields, titles, kw["home"]) == (["Finance"], ["Analyst"], "Boston, MA")
    assert kw["limit"] == onboarding.SUGGEST_TOTAL
    labels = dict(onboarding.COMPANY_TYPES)
    assert kw["company_types"] == [("startup", labels["startup"], 67),
                                   ("large", labels["large"], 33)]  # fmt: skip
    app.suggest(basis | {"count": 20, "listed": ["Globex"]})
    _, _, kw = asked["companies"]
    assert list(kw["listed"]) == ["Globex"]
    assert kw["limit"] == 20  # only as many as the person chose, split the same way
    assert kw["company_types"] == [("startup", labels["startup"], 13),
                                   ("large", labels["large"], 7)]  # fmt: skip
    app.suggest_titles(["Space Tech"])
    app.draft_commute("Boston, MA 02108")
    assert (asked["titles"], asked["commute"]) == (["Space Tech"], "Boston, MA 02108")


def test_ui_passes_its_packet_flags_to_every_apply_run(served):
    argv = ["ui", "--no-browser", "--llm", "copilot", "--model", "gpt-5", "--timeout", "12.5",
            "--optional-letters", "--essays"]  # fmt: skip
    assert cli.main(argv) == 0
    assert served.browser == []
    assert served.servers[0].app.workspace_for(ME).apply_args[4:] == [
        "--llm", "copilot", "--model", "gpt-5", "--timeout", "12.5", "--optional-letters",
        "--essays", "--prefs", str(folder_of(ME) / "prefs.yaml"),
    ]  # fmt: skip


FINANCE_POSTINGS = [
    ("Financial Analyst", "Boston, MA"),
    ("Senior Financial Analyst", "Boston, MA"),
    ("Machine Learning Engineer", "Boston, MA"),
    ("Budget Analyst", "Remote"),
]


@pytest.fixture
def finance_board(tmp_path, monkeypatch):
    """A sources file whose boards (a fake "fake" source) list FINANCE_POSTINGS, except
    Broken's, which is down."""

    def fetch(params, queries):
        if params["board"] == "broken":
            raise RuntimeError("board is down")
        return [Job("", t, f"https://{params['board']}.example/{i}", location=loc)
                for i, (t, loc) in enumerate(FINANCE_POSTINGS)]  # fmt: skip

    monkeypatch.setattr(scan, "registry", lambda: {"fake": Source("fake", fetch, ("board",))})
    sources = tmp_path / "sources.yaml"
    sources.write_text("Fidelity:\n  source: fake\n  board: fmr\n"
                       "Broken:\n  source: fake\n  board: broken\n", encoding="utf-8")  # fmt: skip
    return sources


def survey_of(user, **answers):
    store = onboarding.Onboarding(folder_of(user) / "onboarding")
    for step_id, value in answers.items():
        store.answer(step_id, value)


def test_ui_pull_scans_the_surveys_companies_for_its_titles_and_saves_them(finance_board, served):
    assert cli.main(["ui", "--no-browser", "--sources", str(finance_board)]) == 0
    app = served.servers[0].app
    survey_of(FRIEND, titles=["Financial Analyst", "Budget Analyst"], experience="entry")
    pull = app.workspace_for(FRIEND).pull  # no AI for this account: the title rules alone
    assert pull is not app.workspace_for(ME).pull
    pull.start(["Fidelity", "Broken", "Globex"])
    assert pull.wait_idle(10)
    fidelity, broken, globex = pull.snapshot()["companies"]
    assert (fidelity["state"], fidelity["jobs"], fidelity["message"]) == ("done", 2, "2 jobs")
    assert (broken["state"], broken["message"]) == ("failed", "RuntimeError: board is down")
    assert (globex["state"], globex["message"]) == ("skipped", "no job board on file yet")
    with JobDB(folder_of(FRIEND) / "jobs.db") as db:
        saved = {(r["company"], r["title"], r["category"]) for r in db.list()}
    assert saved == {("Fidelity", "Financial Analyst", "Financial Analyst"),
                     ("Fidelity", "Budget Analyst", "Budget Analyst")}  # fmt: skip


@pytest.mark.parametrize("runner", ["company_scans", "pull"])
def test_a_scan_of_a_company_removed_meanwhile_saves_no_jobs(
    finance_board, served, monkeypatch, runner
):
    assert cli.main(["ui", "--no-browser", "--sources", str(finance_board)]) == 0
    survey_of(FRIEND, titles=["Financial Analyst"], experience="entry",
              companies=[company("Fidelity"), company("Globex")])  # fmt: skip
    ws = served.servers[0].app.workspace_for(FRIEND)
    scanning, release = threading.Event(), threading.Event()
    real = cli.scan_company

    def held(*args, **kwargs):
        result = real(*args, **kwargs)
        assert result.matches  # there is something to save
        scanning.set()
        release.wait(10)
        return result

    monkeypatch.setattr(cli, "scan_company", held)
    scans = getattr(ws, runner)
    scans.submit(["Fidelity"]) if runner == "company_scans" else scans.start(["Fidelity"])
    assert scanning.wait(10)
    ws.book.remove("Fidelity")
    release.set()
    assert scans.wait_idle(10)
    assert not (folder_of(FRIEND) / "jobs.db").exists()
    assert ws.book.entries() == {}


def test_the_setup_pull_skips_a_queued_company_removed_or_unticked(
    finance_board, served, monkeypatch
):
    assert cli.main(["ui", "--no-browser", "--sources", str(finance_board)]) == 0
    names = ["Fidelity", "Broken", "Globex"]
    survey_of(FRIEND, titles=["Financial Analyst"], experience="entry",
              companies=[company(n) for n in names])  # fmt: skip
    ws = served.servers[0].app.workspace_for(FRIEND)
    scanning, release, scanned = threading.Event(), threading.Event(), []
    real = cli.scan_company

    def held(board, *args, **kwargs):
        scanned.append(board.name)
        scanning.set()
        release.wait(10)
        return real(board, *args, **kwargs)

    monkeypatch.setattr(cli, "scan_company", held)
    ws.pull.start(names)
    assert scanning.wait(10)
    ws.book.remove("Broken")
    ws.book.toggle("Globex", False)
    release.set()
    assert ws.pull.wait_idle(10)
    assert scanned == ["Fidelity"]
    messages = [c["message"] for c in ws.pull.snapshot()["companies"]]
    assert messages == ["1 job", "no longer checked", "no longer checked"]


def test_the_ui_resumes_a_pull_the_last_server_left_unfinished(finance_board, served):
    survey_of(FRIEND, titles=["Financial Analyst"], experience="entry")
    waiting = {"state": "queued", "jobs": None, "source": None, "message": ""}
    left = {"key": ["Broken", "Fidelity"], "state": "running", "started": 1.0, "ended": None,
            "companies": [{"name": "Broken"} | waiting | {"state": "done", "jobs": 4},
                          {"name": "Fidelity"} | waiting | {"state": "running"}]}  # fmt: skip
    saved = folder_of(FRIEND) / onboarding.PULL_FILE
    saved.write_text(json.dumps(left), encoding="utf-8")
    assert cli.main(["ui", "--no-browser", "--sources", str(finance_board)]) == 0
    pull = served.servers[0].app.workspace_for(FRIEND).pull
    assert pull.wait_idle(10)
    assert [c["jobs"] for c in pull.snapshot()["companies"]] == [4, 1]
    assert not saved.exists()


def test_the_ui_resumes_the_rescans_the_last_server_left_unfinished(finance_board, served):
    survey_of(FRIEND, titles=["Financial Analyst"], experience="entry")
    saved = folder_of(FRIEND) / ui.RESCANS_FILE
    saved.write_text(json.dumps({"companies": ["Fidelity"]}), encoding="utf-8")
    assert cli.main(["ui", "--no-browser", "--sources", str(finance_board)]) == 0
    ws = served.servers[0].app.workspace_for(FRIEND)
    assert ws.company_scans.wait_idle(10)
    assert ws.book.entry("Fidelity")["scan"]["jobs"] == 1
    assert not saved.exists()


def test_ui_pull_also_matches_the_drafted_variants_of_the_survey_titles(finance_board, served):
    assert cli.main(["ui", "--no-browser", "--sources", str(finance_board)]) == 0
    app = served.servers[0].app
    survey_of(FRIEND, titles=["Budget Specialist"], experience="entry")  # no posting's words
    store = onboarding.Onboarding(folder_of(FRIEND) / "onboarding")
    store.save_title_variants({"Budget Specialist": ["Budget Analyst"]})
    pull = app.workspace_for(FRIEND).pull
    pull.start(["Fidelity"])
    assert pull.wait_idle(10)
    with JobDB(folder_of(FRIEND) / "jobs.db") as db:
        saved = {(r["title"], r["category"]) for r in db.list()}
    assert saved == {("Budget Analyst", "Budget Specialist")}  # named by the survey title


def test_the_ui_drafts_title_variants_with_the_router_or_the_accounts_own_ai(served, monkeypatch):
    seen = []
    monkeypatch.setattr(llm, "title_variants", lambda titles, backend: seen.append(
        (titles, backend)) or {})  # fmt: skip
    assert cli.main(["ui", "--no-browser"]) == 0
    draft = served.servers[0].app.draft_variants
    draft(["Accountant"], "own key")
    draft(["Auditor"])
    assert seen[0] == (["Accountant"], "own key")
    assert seen[1][0] == ["Auditor"] and seen[1][1] is not None  # the server's router


REAL_SERVE = ui.serve  # served swaps ui.serve for a fake; this test serves the page for real


def in_process(args, log, cwd=None, environ=None):
    """ui.launch run in this process, so the fake job board stands: its output to log."""
    with (
        log.open("w", encoding="utf-8") as out,
        contextlib.redirect_stdout(out),
        cli._environ(environ or {}),
    ):
        return cli.main(args)


def test_ui_scan_scans_the_surveys_companies_for_its_titles_and_saves_them(
    finance_board, served, monkeypatch
):
    launched = []
    monkeypatch.setattr(ui, "launch", lambda args, log, **kw: launched.append(args)
                        or in_process(args, log, **kw))  # fmt: skip
    monkeypatch.setattr(cli.router, "backend_for", lambda *a, **kw: None)  # the title rules
    assert cli.main(["ui", "--no-browser", "--sources", str(finance_board)]) == 0
    app = served.servers[0].app
    picks = [{"name": n, "selected": n != "Vanguard"}
             for n in ("Fidelity", "Broken", "Globex", "Vanguard")]  # fmt: skip
    survey_of(ME, titles=["Financial Analyst", "Budget Analyst"], experience="entry",
              companies=picks)  # fmt: skip
    server = REAL_SERVE(app, port=0)
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    site = SimpleNamespace(app=app, port=server.server_address[1])
    try:
        status, _, run = post(site, "/api/scan", {})  # the page's Scan button
        assert status == 202 and run["companies"] == ["Fidelity", "Broken", "Globex"]
        assert app.workspace_for(ME).scan_run.wait_idle(30)
        view = call(site, "GET", "/api/scan")[2]
    finally:
        server.shutdown()
        server.server_close()
    (args,) = launched
    assert "--survey-companies" in args and "--companies" not in args  # not the server's list
    assert "No sources.yaml entry (skipped): Globex" in view["output"]
    assert "✗ Broken: RuntimeError: board is down" in view["output"]  # the rest still scanned
    assert view["state"] == "done" and view["code"] == 1  # finished, with Broken's problem
    assert [(c["name"], c["state"], c["message"]) for c in view["summary"]["companies"]] == [
        ("Fidelity", "done", "2 jobs"),
        ("Broken", "failed", "RuntimeError: board is down"),
        ("Globex", "skipped", "no job board on file yet"),
    ]
    book = app.workspace_for(ME).book  # what the Companies tab shows for each one
    kept = {n: book.entry(n)["scan"] for n in ("Fidelity", "Broken", "Globex", "Vanguard")}
    assert {n: s and (s["state"], s["source"], s["message"]) for n, s in kept.items()} == {
        "Fidelity": ("done", "fake", "2 jobs"),
        "Broken": ("failed", "fake", "RuntimeError: board is down"),
        "Globex": ("skipped", None, "no job board on file yet"),
        "Vanguard": None,  # unticked: not scanned
    }
    with JobDB(folder_of(ME) / "jobs.db") as db:
        saved = {(r["company"], r["title"]) for r in db.list()}
    assert saved == {("Fidelity", "Financial Analyst"), ("Fidelity", "Budget Analyst")}


def test_ui_scan_before_any_companies_are_picked_says_so(served, monkeypatch):
    launched = []
    monkeypatch.setattr(ui, "launch", lambda args, log, **kw: launched.append(args) or 0)
    assert cli.main(["ui", "--no-browser"]) == 0
    server = REAL_SERVE(served.servers[0].app, port=0)
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    site = SimpleNamespace(app=served.servers[0].app, port=server.server_address[1])
    try:
        status, _, body = post(site, "/api/scan", {})
    finally:
        server.shutdown()
        server.server_close()
    assert status == 409 and "pick the companies to scan in Setup first" in body["error"]
    assert launched == []


def test_ui_pull_classifies_with_the_surveys_level(finance_board, served, monkeypatch):
    # The local developer uses the server's AI only because the owner opted in.
    monkeypatch.setenv(llm.HOST_AI_VAR, "1")
    prompts = []

    class Classifier:
        def run(self, prompt, web=False, task=None):
            prompts.append(prompt)
            if task != "classify":
                return "[]"
            return json.dumps([{"id": 0, "match": True, "level": "mid",
                                "category": "Budget Analyst", "reason": "ok"}])  # fmt: skip

    monkeypatch.setattr(cli.router, "backend_for", lambda *a, **kw: Classifier())
    assert cli.main(["ui", "--no-browser", "--sources", str(finance_board)]) == 0
    survey_of(ME, titles=["Budget Analyst"], experience="mid")
    pull = served.servers[0].app.workspace_for(ME).pull  # the local developer has AI
    pull.start(["Fidelity"])
    assert pull.wait_idle(10)
    assert pull.snapshot()["companies"][0]["message"] == "1 job"
    assert "Target roles: Budget Analyst" in prompts[0] and "2-5 years" in prompts[0]


class Classifier:
    """A fake AI backend that matches each posting as a mid-level Budget Analyst, and says
    whose it is."""

    def __init__(self, whose: str, calls: list):
        self.whose, self.calls = whose, calls

    def run(self, prompt, web=False, task=None):
        self.calls.append((self.whose, task))
        if task != "classify":
            return "[]"
        return json.dumps([{"id": 0, "match": True, "level": "mid",
                            "category": "Budget Analyst", "reason": "ok"}])  # fmt: skip


def ai_seams(monkeypatch) -> tuple[list, list]:
    """The server's AI and an account's own-key router swapped for fakes: (the AI calls by
    whose backend, the own-key routers loaded with their ledger and keys)."""
    calls, loaded = [], []
    monkeypatch.setattr(cli.router, "backend_for", lambda *a, **kw: Classifier("server", calls))

    def load(path=None, ledger=None, own=None, own_cap=None, own_caps=None, own_logins=None):
        loaded.append((ledger, own))
        return Classifier("own", calls)

    monkeypatch.setattr(cli.router.Router, "load", load)
    return calls, loaded


def test_ui_pull_and_rescans_classify_with_the_accounts_own_key(finance_board, served, monkeypatch):
    app, _ = own_key_server(served, monkeypatch, "--sources", str(finance_board))
    calls, loaded = ai_seams(monkeypatch)
    friend = app.workspace_for(FRIEND)  # not allowed the server's AI
    friend.credential.save(API_KEY)
    survey_of(FRIEND, titles=["Budget Analyst"], experience="mid")
    friend.pull.start(["Fidelity"])
    assert friend.pull.wait_idle(10)
    assert friend.pull.snapshot()["companies"][0]["message"] == "1 job"  # the AI's one match
    assert friend.company_scans.submit(["Fidelity"]) == ["Fidelity"]  # the Companies tab's
    assert friend.company_scans.wait_idle(10)
    assert calls and {whose for whose, _ in calls} == {"own"}  # none of the server's AI
    own_ledger = folder_of(FRIEND) / "runs" / "ai-usage.jsonl"  # as its scan runs spend
    assert loaded and set(map(repr, loaded)) == {repr((own_ledger, {accounts.KEY_VAR: API_KEY}))}
    with JobDB(folder_of(FRIEND) / "jobs.db") as db:
        assert [(r["title"], r["category"]) for r in db.list()] == [
            ("Budget Analyst", "Budget Analyst")
        ]


def test_ui_pull_without_a_key_or_the_servers_ai_classifies_with_the_rules(
    finance_board, served, monkeypatch
):
    app, _ = own_key_server(served, monkeypatch, "--sources", str(finance_board))
    calls, loaded = ai_seams(monkeypatch)
    friend = app.workspace_for(FRIEND)
    friend.credential.save(API_KEY)
    friend.credential.remove()  # a key saved once, then removed: no AI again
    survey_of(FRIEND, titles=["Financial Analyst", "Budget Analyst"], experience="entry")
    friend.pull.start(["Fidelity"])
    assert friend.pull.wait_idle(10)
    assert friend.company_scans.submit(["Fidelity"]) == ["Fidelity"]
    assert friend.company_scans.wait_idle(10)
    assert friend.pull.snapshot()["companies"][0]["message"] == "2 jobs"  # the title rules
    assert (calls, loaded) == ([], [])


def test_ui_pull_without_survey_titles_keeps_the_ai_ml_scan(finance_board, served):
    assert cli.main(["ui", "--no-browser", "--sources", str(finance_board)]) == 0
    pull = served.servers[0].app.workspace_for(FRIEND).pull
    pull.start(["Fidelity"])
    assert pull.wait_idle(10)
    with JobDB(folder_of(FRIEND) / "jobs.db") as db:
        assert [r["title"] for r in db.list()] == ["Machine Learning Engineer"]


def test_ui_pull_has_an_ai_find_a_board_missing_from_the_sources_file_then_scans_it(
    finance_board, tmp_path, served, monkeypatch
):
    # The local developer uses the server's AI only because the owner opted in.
    monkeypatch.setenv(llm.HOST_AI_VAR, "1")
    sources, companies = finance_board, tmp_path / "companies.md"
    before = sources.read_text(encoding="utf-8")
    monkeypatch.setattr(boards, "registry", scan.registry)  # the fake board, for the probe
    asked = []

    def find_board(company, settings, backend, careers=""):
        asked.append((company, careers, "fake" in settings, backend.__class__.__name__))
        return {"source": "fake", "params": {"board": "globex"}, "notes": "custom"}

    class Classifier:
        def run(self, prompt, web=False, task=None):
            return json.dumps([{"id": 0, "match": True, "level": "entry",
                                "category": "Financial Analyst", "reason": "ok"}])  # fmt: skip

    monkeypatch.setattr(cli.llm, "find_board", find_board)
    monkeypatch.setattr(cli.router, "backend_for", lambda *a, **kw: Classifier())
    argv = ["ui", "--no-browser", "--sources", str(sources), "--companies", str(companies)]
    assert cli.main(argv) == 0
    app = served.servers[0].app
    survey_of(ME, titles=["Financial Analyst"], experience="entry",
              companies=[{"name": "Globex", "careers": "https://globex.com/careers"},
                         {"name": "Fidelity"}])  # fmt: skip
    theirs = app.workspace_for(FRIEND).pull  # an account without AI: reported, not found
    theirs.start(["Initech"])
    assert theirs.wait_idle(10)
    assert theirs.snapshot()["companies"][0]["message"] == "no job board on file yet"
    mine = app.workspace_for(ME).pull
    mine.start(["Globex", "Fidelity"])
    assert mine.wait_idle(10)
    globex, fidelity = mine.snapshot()["companies"]
    assert (globex["state"], globex["source"], globex["jobs"]) == ("done", "fake", 1)
    assert globex["message"] == "found its fake job board (4 postings): 1 job"
    assert (fidelity["state"], fidelity["message"]) == ("done", "1 job")  # on file: no AI
    assert asked == [("Globex", "https://globex.com/careers", True, "Router")]
    text = sources.read_text(encoding="utf-8")
    assert text.startswith(before) and "Globex:\n  source: fake\n  board: globex\n" in text
    assert "- [ ] Globex" in companies.read_text(encoding="utf-8")
    with JobDB(folder_of(ME) / "jobs.db") as db:
        assert ("Globex", "Financial Analyst") in {(r["company"], r["title"]) for r in db.list()}


@pytest.mark.parametrize("kept_in", ["sources.yaml", "companies.json"])
def test_ui_pull_scans_the_accounts_own_board_without_asking_the_ai(
    finance_board, tmp_path, served, monkeypatch, kept_in
):
    app, _ = own_key_server(served, monkeypatch, "--sources", str(finance_board),
                            "--companies", str(tmp_path / "companies.md"))  # fmt: skip
    ai_seams(monkeypatch)
    before = finance_board.read_text(encoding="utf-8")
    asked = []

    def find_board(company, settings, backend, careers=""):
        asked.append(company)
        return {"source": "none"}

    monkeypatch.setattr(cli.llm, "find_board", find_board)
    me, friend = app.workspace_for(ME), app.workspace_for(FRIEND)
    for user, ws in ((ME, me), (FRIEND, friend)):
        ws.credential.save(API_KEY)
        survey_of(user, titles=["Budget Analyst"], experience="mid",
                  companies=[company("Globex"), company("Initech")])  # fmt: skip
    board = {"source": "fake", "board": "globex"}
    if kept_in == "sources.yaml":  # found by a rescan
        me.book.own_sources.write_text(json.dumps({"Globex": board}), encoding="utf-8")
    else:
        kept = {"companies": {"globex": {"source": board}}}
        me.book.path.write_text(json.dumps(kept), encoding="utf-8")

    me.pull.start(["Globex", "Initech"])
    assert me.pull.wait_idle(10)
    globex, initech = me.pull.snapshot()["companies"]
    assert (globex["state"], globex["source"], globex["message"]) == ("done", "fake", "1 job")
    assert (initech["state"], initech["message"]) == ("skipped", "no job board found")
    assert asked == ["Initech"]  # only the company nobody has a board for

    friend.pull.start(["Globex"])  # another account never gets ME's board
    assert friend.pull.wait_idle(10)
    assert friend.pull.snapshot()["companies"][0]["message"] == "no job board found"
    assert asked == ["Initech", "Globex"]
    assert finance_board.read_text(encoding="utf-8") == before


def test_ui_refuses_an_agent_apply_cannot_run(served, capsys):
    assert cli.main(["ui", "--llm", "gpt"]) == 2
    assert "apply runs claude or copilot" in capsys.readouterr().out
    assert served.servers == []


def test_ui_says_when_the_port_is_taken(monkeypatch, capsys):
    def taken(app, port):
        raise OSError("address already in use")

    monkeypatch.setattr(ui, "serve", taken)
    assert cli.main(["ui", "--port", "9000", "--no-browser"]) == 2
    out = capsys.readouterr().out
    assert "can't serve on 127.0.0.1:9000" in out and "--port" in out


@pytest.mark.parametrize("port", ["-1", "65536", "http"])
def test_ui_refuses_a_port_that_cannot_exist(port, served, capsys):
    with pytest.raises(SystemExit) as stop:
        cli.main(["ui", "--port", port])
    assert stop.value.code == 2
    assert "--port" in capsys.readouterr().err
    assert served.servers == []


# --- job-pipeline import-account: a single-user setup's files into one account ---


def test_import_account_copies_the_servers_files_into_that_account(tmp_path, capsys):
    db_path = tmp_path / "jobs.db"
    with JobDB(db_path) as db:
        insert(db, title="My old job", status="ready", packet="1_Acme")
    (cli.ROOT / "applications" / "1_Acme").mkdir(parents=True)
    (cli.ROOT / "applications" / "1_Acme" / "x.docx").write_bytes(b"PK")
    assert cli.main(["import-account", "Me@Example.com", "--db", str(db_path)]) == 0
    folder = folder_of({"email": "me@example.com"})
    with JobDB(folder / "jobs.db", create=False) as db:
        assert [r["title"] for r in db.list()] == ["My old job"]
    assert (folder / "applications" / "1_Acme" / "x.docx").is_file()
    out = capsys.readouterr().out
    assert "me@example.com" in out and "job database (1 job)" in out and "1 packet folder" in out


def test_import_account_refuses_an_account_with_jobs(tmp_path, capsys):
    db_path = tmp_path / "jobs.db"
    with JobDB(db_path) as db:
        insert(db, title="My old job")
    folder = folder_of({"email": "me@example.com"})
    with JobDB(folder / "jobs.db") as db:
        insert(db, title="Already here")
    assert cli.main(["import-account", "me@example.com", "--db", str(db_path)]) == 1
    assert "already has 1 job" in capsys.readouterr().out


def test_import_account_says_why_it_refuses_an_account_whose_jobs_are_all_removed(tmp_path, capsys):
    db_path = tmp_path / "jobs.db"
    with JobDB(db_path) as db:
        insert(db, title="My old job")
    folder = folder_of({"email": "me@example.com"})
    with JobDB(folder / "jobs.db") as db:
        insert(db, title="Removed here")
        db.remove(1, "2026-01-02")
    assert cli.main(["import-account", "me@example.com", "--db", str(db_path)]) == 1
    out = capsys.readouterr().out
    assert "already has 1 removed job in" in out and "nothing was copied" in out
    with JobDB(folder / "jobs.db", create=False) as db:
        assert [r["title"] for r in db.list(removed=True)] == ["Removed here"]


def test_import_account_needs_an_email(capsys):
    assert cli.main(["import-account", "not-an-email"]) == 2
    out = capsys.readouterr().out
    assert "an email" in out and "--token" in out


def test_import_account_copies_into_a_service_tokens_account(tmp_path, capsys):
    db_path = tmp_path / "jobs.db"
    with JobDB(db_path) as db:
        insert(db, title="My old job")
    assert cli.main(["import-account", "--token", "Nightly-Bot", "--db", str(db_path)]) == 0
    folder = folder_of({"common_name": "Nightly-Bot"})
    with JobDB(folder / "jobs.db", create=False) as db:
        assert [r["title"] for r in db.list()] == ["My old job"]
    assert json.loads((folder / "account.json").read_text("utf-8")) == {"identity": "Nightly-Bot"}
    assert "Nightly-Bot" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [[], ["me@example.com", "--token", "Nightly-Bot"], ["--token", "  "]],
    ids=["neither", "both", "blank token"],
)
def test_account_commands_need_one_email_or_one_token_name(argv, capsys):
    for command in ("import-account", "remove-account"):
        assert cli.main([command, *argv]) == 2
        assert "--token" in capsys.readouterr().out


# --- job-pipeline remove-account: delete the files of someone who may no longer sign in ---


@pytest.fixture
def gone(monkeypatch):
    """An account with jobs that the owner, owner@example.com, is removing."""
    monkeypatch.setenv("OWNER_EMAIL", "Owner@Example.com")
    monkeypatch.delenv("ALLOWED_EMAILS", raising=False)
    folder = folder_of({"email": "gone@example.com"})
    with JobDB(folder / "jobs.db") as db:
        insert(db, title="Their job")
    return folder


def answer(monkeypatch, text: str) -> list[str]:
    """Have input() answer text; the questions it was asked."""
    asked = []
    monkeypatch.setattr("builtins.input", lambda q="": asked.append(q) or text)
    return asked


def test_remove_account_deletes_the_folder_once_the_email_is_typed_again(gone, monkeypatch, capsys):
    asked = answer(monkeypatch, " Gone@Example.com ")
    assert cli.main(["remove-account", "gone@example.com"]) == 0
    assert not gone.exists() and len(asked) == 1
    out = capsys.readouterr().out
    assert "job database (1 job)" in out and "Deleted gone@example.com's account" in out


def test_remove_account_deletes_nothing_without_the_confirmation(gone, monkeypatch, capsys):
    answer(monkeypatch, "yes")
    assert cli.main(["remove-account", "gone@example.com"]) == 1
    assert gone.is_dir() and "Nothing was deleted" in capsys.readouterr().out

    def no_terminal(q=""):
        raise EOFError

    monkeypatch.setattr("builtins.input", no_terminal)
    assert cli.main(["remove-account", "gone@example.com"]) == 1
    assert gone.is_dir()


def test_remove_account_with_yes_asks_nothing(gone, monkeypatch):
    asked = answer(monkeypatch, "")
    assert cli.main(["remove-account", "gone@example.com", "--yes"]) == 0
    assert not gone.exists() and asked == []


def test_remove_account_refuses_the_owners_own_account(gone, monkeypatch, capsys):
    folder = folder_of({"email": "owner@example.com"})
    folder.mkdir(parents=True)
    assert cli.main(["remove-account", "OWNER@example.com", "--yes"]) == 1
    assert folder.is_dir() and "your own account" in capsys.readouterr().out


def test_remove_account_locally_takes_the_development_user_as_the_owner(gone, monkeypatch):
    monkeypatch.delenv("OWNER_EMAIL")
    monkeypatch.setenv("DEV_AUTH_EMAIL", "me@example.com")
    folder = folder_of({"email": "me@example.com"})
    folder.mkdir(parents=True)
    assert cli.main(["remove-account", "me@example.com", "--yes"]) == 1
    assert folder.is_dir()


def test_remove_account_needs_to_know_whose_account_is_the_owners(gone, monkeypatch, capsys):
    monkeypatch.delenv("OWNER_EMAIL")
    monkeypatch.delenv("DEV_AUTH_EMAIL")
    assert cli.main(["remove-account", "gone@example.com", "--yes"]) == 2
    assert gone.is_dir() and "OWNER_EMAIL" in capsys.readouterr().out


def test_remove_account_refuses_someone_who_may_still_sign_in(gone, monkeypatch, capsys):
    monkeypatch.setenv("ALLOWED_EMAILS", "owner@example.com, GONE@example.com")
    assert cli.main(["remove-account", "gone@example.com", "--yes"]) == 1
    assert gone.is_dir() and "ALLOWED_EMAILS" in capsys.readouterr().out


def test_remove_account_says_when_there_is_no_such_account(gone, capsys):
    assert cli.main(["remove-account", "never@example.com", "--yes"]) == 1
    assert "no account folder" in capsys.readouterr().out
    assert cli.main(["remove-account", "not-an-email", "--yes"]) == 2


@pytest.fixture
def gone_token(monkeypatch):
    """A service token's account with jobs, its token no longer allowed to sign in."""
    monkeypatch.delenv("OWNER_EMAIL", raising=False)
    monkeypatch.delenv("DEV_AUTH_EMAIL", raising=False)
    monkeypatch.delenv("ALLOWED_SERVICE_TOKENS", raising=False)
    folder = folder_of({"common_name": "Nightly-Bot"})
    with JobDB(folder / "jobs.db") as db:
        insert(db, title="Its job")
    return folder


def test_remove_account_deletes_a_service_tokens_folder_once_its_name_is_typed(
    gone_token, monkeypatch, capsys
):
    answer(monkeypatch, "nightly-bot")  # the name as Access gives it, case and all
    assert cli.main(["remove-account", "--token", "Nightly-Bot"]) == 1
    assert gone_token.is_dir() and "Nothing was deleted" in capsys.readouterr().out
    asked = answer(monkeypatch, " Nightly-Bot ")
    assert cli.main(["remove-account", "--token", "Nightly-Bot"]) == 0
    assert not gone_token.exists() and "Type Nightly-Bot" in asked[0]
    out = capsys.readouterr().out
    assert "job database (1 job)" in out and "Deleted Nightly-Bot's account" in out


def test_remove_account_refuses_a_service_token_that_may_still_sign_in(
    gone_token, monkeypatch, capsys
):
    monkeypatch.setenv("ALLOWED_SERVICE_TOKENS", "other, Nightly-Bot")
    assert cli.main(["remove-account", "--token", "Nightly-Bot", "--yes"]) == 1
    assert gone_token.is_dir() and "ALLOWED_SERVICE_TOKENS" in capsys.readouterr().out


def test_remove_account_says_when_a_service_token_has_no_account(gone_token, capsys):
    assert cli.main(["remove-account", "--token", "nightly-bot", "--yes"]) == 1
    assert gone_token.is_dir() and "no account folder" in capsys.readouterr().out


# --- the page in a browser: the tabs before and after the profile is set up ---


class TracedBrowser:
    """A browser whose pages record a Playwright trace (screenshots, DOM snapshots, console
    messages), kept only when the test fails."""

    def __init__(self, browser):
        self.browser = browser
        self.contexts = []

    def new_page(self, **context_options):
        context = self.browser.new_context(**context_options)
        context.tracing.start(screenshots=True, snapshots=True)
        self.contexts.append(context)
        return context.new_page()

    def save(self, folder: Path) -> list[Path]:
        if not self.contexts:
            return []
        folder.mkdir(parents=True, exist_ok=True)
        saved = []
        for number, context in enumerate(self.contexts, 1):
            path = folder / f"page-{number}.zip"
            try:
                context.tracing.stop(path=str(path))
                saved.append(path)
            except Exception:  # noqa: BLE001 - a dead browser must not hide the test failure
                pass
        self.contexts = []
        return saved


@pytest.fixture
def browser(request):
    """Headless: Playwright's Chromium, else Chrome or Edge; skipped when none starts."""
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        found = browsers.launch(p)
        traced = request.node.browser_tracer = TracedBrowser(found)
        yield traced
        found.close()


def test_traced_browser_saves_each_opened_page_and_ignores_broken_contexts(tmp_path):
    events = []

    class FakeTracing:
        def __init__(self, index, fail=False):
            self.index = index
            self.fail = fail

        def start(self, **kwargs):
            events.append(("start", self.index, kwargs))

        def stop(self, path=None):
            if self.fail:
                raise RuntimeError("browser crashed")
            Path(path).write_bytes(b"zip")
            events.append(("stop", self.index, Path(path).name))

    class FakeContext:
        def __init__(self, index, fail=False):
            self.tracing = FakeTracing(index, fail=fail)
            self.index = index

        def new_page(self):
            return f"page-{self.index}"

    class FakeBrowser:
        def __init__(self, fail_first=False):
            self.count = 0
            self.fail_first = fail_first

        def new_context(self):
            self.count += 1
            return FakeContext(self.count, fail=self.fail_first and self.count == 1)

    empty = TracedBrowser(FakeBrowser())
    assert empty.save(tmp_path / "none") == []
    assert not (tmp_path / "none").exists()

    traced = TracedBrowser(FakeBrowser(fail_first=True))
    assert [traced.new_page(), traced.new_page()] == ["page-1", "page-2"]
    assert events[0] == ("start", 1, {"screenshots": True, "snapshots": True})
    saved = traced.save(tmp_path / "fail")
    assert saved == [tmp_path / "fail" / "page-2.zip"]
    assert saved[0].read_bytes() == b"zip"
    assert traced.save(tmp_path / "fail-again") == []


def _run_isolated_pytest(
    root: Path,
    target: Path,
    tmp_dir: Path,
    extra_env: dict[str, str] | None = None,
    timeout: float | None = None,
):
    """Run pytest on target inside root with private temp vars, --confcutdir and no bytecode;
    past timeout seconds the run is killed (subprocess.TimeoutExpired)."""
    import os
    import subprocess

    repo = Path(__file__).resolve().parent.parent
    tmp_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    env.pop("PYTEST_DEBUG_TEMPROOT", None)
    for var in ("TMP", "TEMP", "TMPDIR"):
        env[var] = str(tmp_dir)
    # Everything the inner run writes stays under tmp_dir's tree: no .pyc beside the repo's
    # tests/conftest.py and test_ui.py, which another suite in this checkout also imports.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--rootdir",
            str(root),
            "--confcutdir",
            str(root),
            "-c",
            str(repo / "pyproject.toml"),
            str(target),
        ],
        cwd=str(root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def test_run_isolated_pytest_sets_private_temp_vars_and_bounds_collection(tmp_path):
    suite = tmp_path / "suite"
    suite.mkdir()
    private_tmp = tmp_path / "private_tmp"
    # A broken conftest above suite must never be scanned or loaded when --confcutdir=suite.
    (tmp_path / "conftest.py").write_text(
        "raise RuntimeError('parent conftest should not be collected')\n",
        encoding="utf-8",
    )
    (suite / "test_env.py").write_text(
        "import json, os, tempfile\n"
        "from pathlib import Path\n"
        "\n"
        "def test_temp_env():\n"
        "    out = Path(os.environ['OUT'])\n"
        "    out.write_text(json.dumps({\n"
        "        'TMP': os.environ.get('TMP'),\n"
        "        'TEMP': os.environ.get('TEMP'),\n"
        "        'TMPDIR': os.environ.get('TMPDIR'),\n"
        "        'gettempdir': tempfile.gettempdir(),\n"
        "    }), encoding='utf-8')\n",
        encoding="utf-8",
    )
    out = tmp_path / "env.json"
    result = _run_isolated_pytest(suite, suite, private_tmp, {"OUT": str(out)})
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["TMP"] == str(private_tmp)
    assert data["TEMP"] == str(private_tmp)
    assert data["TMPDIR"] == str(private_tmp)
    assert Path(data["gettempdir"]).resolve() == private_tmp.resolve()


def test_run_isolated_pytest_writes_no_bytecode_beside_modules_it_imports(tmp_path, monkeypatch):
    # The inner runs import the repo's tests/conftest.py and test_ui.py; caching their bytecode
    # there would write into the checkout that another suite running at once also writes to.
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "plain_helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    (shared / "test_shared_helper.py").write_text("OTHER = 2\n", encoding="utf-8")
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_imports.py").write_text(
        "import importlib.util, os, sys\n"
        "from pathlib import Path\n"
        "\n"
        "def test_imports():\n"
        "    shared = Path(os.environ['SHARED'])\n"
        "    sys.path.insert(0, str(shared))\n"
        "    import test_shared_helper\n"
        "    spec = importlib.util.spec_from_file_location('plain', shared / 'plain_helper.py')\n"
        "    module = importlib.util.module_from_spec(spec)\n"
        "    spec.loader.exec_module(module)\n"
        "    assert module.VALUE + test_shared_helper.OTHER == 3\n",
        encoding="utf-8",
    )
    result = _run_isolated_pytest(suite, suite, tmp_path / "tmp", {"SHARED": str(shared)})
    assert result.returncode == 0, result.stdout + result.stderr
    assert list(shared.rglob("__pycache__")) == []


@pytest.mark.browser
def test_failing_browser_test_saves_trace_and_prints_path_while_passing_saves_nothing(tmp_path):
    import zipfile

    pytest.importorskip("playwright.sync_api")
    repo = Path(__file__).resolve().parent.parent
    suite = tmp_path / "suite"
    suite.mkdir()
    traces = tmp_path / "traces"
    (suite / "conftest.py").write_text(
        "import importlib.util, os, sys\n"
        "from pathlib import Path\n"
        'repo_tests = Path(os.environ["REPO_TESTS"])\n'
        "sys.path.insert(0, str(repo_tests))\n"
        "spec = importlib.util.spec_from_file_location(\n"
        '    "repo_conftest", repo_tests / "conftest.py"\n'
        ")\n"
        "repo_conftest = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(repo_conftest)\n"
        'repo_conftest.TRACE_DIR = Path(os.environ["TRACE_OUT"])\n'
        "pytest_runtest_makereport = repo_conftest.pytest_runtest_makereport\n"
        "from test_ui import browser  # noqa: F401\n",
        encoding="utf-8",
    )
    # The failing test waits for the trace's first screenshot: on macOS, a Chrome just started
    # may take longer to send it than the rest of so short a test. page.screencast shares the
    # frames the trace records.
    (suite / "test_probe.py").write_text(
        "import time\n"
        "\n"
        "def test_passing(browser):\n"
        "    page = browser.new_page()\n"
        "    page.set_content(\"<p>ok</p><script>console.log('ok-msg')</script>\")\n"
        '    page.click("p")\n'
        "\n"
        "def test_failing(browser):\n"
        "    page = browser.new_page()\n"
        "    page.set_content(\"<p>bad</p><script>console.error('trace-boom')</script>\")\n"
        '    page.click("p")\n'
        "    frames = []\n"
        "    page.screencast.start(on_frame=lambda frame: frames.append(frame))\n"
        "    deadline = time.monotonic() + 30\n"
        "    while not frames and time.monotonic() < deadline:\n"
        "        page.wait_for_timeout(20)\n"
        "    assert False, 'boom'\n"
        "\n"
        "def test_failing_before_opening_a_page(browser):\n"
        "    assert False, 'no-page'\n",
        encoding="utf-8",
    )
    result = _run_isolated_pytest(
        suite,
        suite,
        tmp_path / "tmp",
        {"REPO_TESTS": str(repo / "tests"), "TRACE_OUT": str(traces)},
    )
    if "1 skipped" in result.stdout or "3 skipped" in result.stdout:
        pytest.skip("no browser available to run Playwright trace test")
    assert result.returncode == 1
    assert "AssertionError: boom" in result.stdout, result.stdout
    zips = list(traces.rglob("*.zip"))
    assert len(zips) == 1
    assert zips[0].name == "page-1.zip"
    assert "test_failing" in zips[0].parent.name
    assert str(zips[0]) in result.stdout
    with zipfile.ZipFile(zips[0]) as archive:
        names = archive.namelist()
        assert any(name.startswith("screencast/") and name.endswith(".jpeg") for name in names)
        trace_data = b"".join(
            archive.read(name) for name in names if name.endswith(".trace")
        ).decode("utf-8", errors="replace")
        assert '"type":"console"' in trace_data and "trace-boom" in trace_data
        assert '"type":"frame-snapshot"' in trace_data
    assert [p for p in traces.iterdir() if p.is_dir()] == [zips[0].parent]


@pytest.mark.browser
def test_a_browser_test_that_never_finishes_fails_at_its_time_limit(tmp_path):
    # A Playwright action that never returns (a native header drag in headless Chrome on
    # macOS did) must fail its test at a time limit, not stall the whole suite.
    pytest.importorskip("playwright.sync_api")
    repo = Path(__file__).resolve().parent.parent
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "conftest.py").write_text(
        "import importlib.util, os, sys\n"
        "from pathlib import Path\n"
        'repo_tests = Path(os.environ["REPO_TESTS"])\n'
        "sys.path.insert(0, str(repo_tests))\n"
        "spec = importlib.util.spec_from_file_location(\n"
        '    "repo_conftest", repo_tests / "conftest.py"\n'
        ")\n"
        "repo_conftest = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(repo_conftest)\n"
        "repo_conftest.BROWSER_TIMEOUT = 5\n"
        "pytest_collection_modifyitems = repo_conftest.pytest_collection_modifyitems\n"
        "from test_ui import browser  # noqa: F401\n",
        encoding="utf-8",
    )
    (suite / "test_probe.py").write_text(
        "def test_a_wait_that_never_ends(browser):\n"
        "    page = browser.new_page()\n"
        "    page.wait_for_function('() => false', timeout=0)  # no Playwright limit\n"
        "\n"
        "def test_after_it(browser):\n"
        "    browser.new_page().set_content('<p>ok</p>')\n",
        encoding="utf-8",
    )
    started = time.monotonic()
    result = _run_isolated_pytest(
        suite, suite, tmp_path / "tmp", {"REPO_TESTS": str(repo / "tests")}, timeout=120
    )
    took = time.monotonic() - started
    out = result.stdout + result.stderr
    if "2 skipped" in result.stdout:
        pytest.skip("no browser available to run the time-limit test")
    assert result.returncode != 0 and "Timeout" in out, out
    assert took < 90, out
    if sys.platform != "win32":  # the signal method fails just that test; the run goes on
        assert "1 failed, 1 passed" in result.stdout, out


def test_trace_folder_is_gitignored():
    gitignore = (Path(__file__).resolve().parent.parent / ".gitignore").read_text(encoding="utf-8")
    assert "test-traces/" in gitignore.splitlines()


def test_unhandled_thread_exception_fails_pytest(tmp_path):
    suite = tmp_path / "suite"
    suite.mkdir()
    case = suite / "test_thread_error.py"
    case.write_text(
        "import threading\n"
        "\n"
        "def test_background_boom():\n"
        "    def boom():\n"
        "        raise RuntimeError('background boom')\n"
        "    t = threading.Thread(target=boom)\n"
        "    t.start()\n"
        "    t.join()\n",
        encoding="utf-8",
    )
    result = _run_isolated_pytest(suite, case, tmp_path / "tmp")
    assert result.returncode != 0
    assert "PytestUnhandledThreadExceptionWarning" in result.stdout + result.stderr


def test_pytest_in_pytest_ui_tests_pass_during_system_temp_churn(tmp_path):
    import subprocess
    import sys
    import tempfile

    churner_code = (
        "import os, shutil, sys, tempfile, time\n"
        "from pathlib import Path\n"
        "temp = Path(tempfile.gettempdir())\n"
        "ready, stop = Path(sys.argv[1]), Path(sys.argv[2])\n"
        "ready.write_text('ok', encoding='utf-8')\n"
        "deadline = time.monotonic() + 60\n"
        "i = 0\n"
        "while not stop.exists() and time.monotonic() < deadline:\n"
        "    d = temp / f'playwright_chromiumdev_profile-churn-{os.getpid()}-{i}'\n"
        "    try:\n"
        "        d.mkdir(exist_ok=True)\n"
        "        (d / 'sub').mkdir(exist_ok=True)\n"
        "        shutil.rmtree(d, ignore_errors=True)\n"
        "    except OSError:\n"
        "        pass\n"
        "    i += 1\n"
    )
    ready = tmp_path / "ready"
    stop = tmp_path / "stop"
    churner = subprocess.Popen([sys.executable, "-c", churner_code, str(ready), str(stop)])
    try:
        deadline = time.monotonic() + 10
        while not ready.exists():
            if time.monotonic() >= deadline or churner.poll() is not None:
                raise AssertionError("temp churn helper failed to start")
            time.sleep(0.02)

        thread_tmp = tmp_path / "thread"
        thread_tmp.mkdir()
        test_unhandled_thread_exception_fails_pytest(thread_tmp)

        trace_tmp = tmp_path / "trace"
        trace_tmp.mkdir()
        with contextlib.suppress(pytest.skip.Exception):
            test_failing_browser_test_saves_trace_and_prints_path_while_passing_saves_nothing(
                trace_tmp
            )
    finally:
        stop.write_text("stop", encoding="utf-8")
        try:
            churner.wait(timeout=5)
        except subprocess.TimeoutExpired:
            churner.terminate()
            churner.wait(timeout=5)
        for leftover in Path(tempfile.gettempdir()).glob(
            f"playwright_chromiumdev_profile-churn-{churner.pid}-*"
        ):
            shutil.rmtree(leftover, ignore_errors=True)


def set_up_profile(site, *, last: bool = True) -> None:
    """Answer every setup question (all but the last one unless last), as a person would."""
    from test_onboarding import ANSWERS, DOCX

    store = onboarding.Onboarding(site.onboarding)
    for step_id, value in ANSWERS.items():
        if last or step_id != onboarding.STEPS[-1]["id"]:
            store.answer(step_id, value)
    store.save_file("resume", "My CV.docx", DOCX)
    store.skip("cover_letter")
    store.answer("references", [])  # Next with none added


def open_page(browser, site, **context_options):
    page = browser.new_page(**context_options)
    page.goto(f"http://127.0.0.1:{site.port}/")
    page.wait_for_selector("#survey-q", state="attached")  # the survey has loaded
    return page


def shown_tabs(page) -> list[str]:
    return page.evaluate(
        "() => [...document.querySelectorAll('.tab')].filter(s => !s.hidden).map(s => s.id)"
    )  # noqa: E501


def test_only_the_profile_shows_until_it_is_set_up(unfinished, browser):
    page = open_page(browser, unfinished)
    assert shown_tabs(page) == ["tab-setup"]
    assert page.is_hidden("#tab-btn-jobs") and page.locator("#tab-btn-runs").count() == 0
    assert page.is_hidden("#account-menu")
    page.click("#account-button")
    assert page.is_visible("#signed-in-email") and page.is_visible("#menu-profile")
    assert page.is_visible("#menu-sign-out") and page.is_hidden("#menu-data")
    page.evaluate("() => window.showTab('jobs')")
    page.evaluate("() => window.showTab('data')")
    assert shown_tabs(page) == ["tab-setup"]


def test_the_profile_picture_menu_opens_profile_data_and_signs_out(site, browser):
    set_up_profile(site)
    page = open_page(browser, site)
    page.wait_for_function("() => !document.querySelector('#tab-jobs').hidden")
    box = page.locator("#account-button").bounding_box()
    width = page.evaluate("() => document.documentElement.clientWidth")
    assert box["x"] + box["width"] > width - 40 and box["y"] < 40  # the top right corner
    assert page.is_hidden("#account-menu")
    page.click("#account-button")
    assert page.get_attribute("#account-button", "aria-expanded") == "true"
    assert page.evaluate("() => document.activeElement.id") == "menu-profile"
    assert page.get_attribute("#menu-sign-out", "href") == "/cdn-cgi/access/logout"
    page.keyboard.press("ArrowDown")
    assert page.evaluate("() => document.activeElement.id") == "menu-data"
    page.keyboard.press("Enter")
    assert shown_tabs(page) == ["tab-data"] and page.is_hidden("#account-menu")
    assert page.get_attribute("#download-data", "href") == "/api/export"
    page.wait_for_selector("#download-data", state="visible")  # its answers are data
    page.click("#account-button")
    page.click("#menu-profile")
    assert shown_tabs(page) == ["tab-setup"] and page.is_hidden("#account-menu")
    page.click("#account-button")
    page.keyboard.press("Escape")
    assert page.is_hidden("#account-menu")
    assert page.evaluate("() => document.activeElement.id") == "account-button"
    page.click("#account-button")
    page.click("#tab-btn-companies")  # clicking elsewhere closes the menu
    assert page.is_hidden("#account-menu") and shown_tabs(page) == ["tab-companies"]


def test_the_page_asks_for_no_jobs_or_runs_until_the_profile_is_set_up(unfinished, browser):
    set_up_profile(unfinished, last=False)
    page = browser.new_page()
    asked = []
    page.on("request", lambda r: asked.append(r.url.split(str(unfinished.port), 1)[1]))
    page.goto(f"http://127.0.0.1:{unfinished.port}/")
    page.wait_for_selector("#survey-q", state="attached")
    page.wait_for_load_state("networkidle")
    assert "/api/jobs" not in asked and "/api/runs" not in asked
    assert page.is_hidden("#banner")
    page.click("#survey-next")  # the last question: Finish
    page.wait_for_selector("#tab-btn-jobs", state="visible")
    page.wait_for_load_state("networkidle")
    assert "/api/jobs" in asked and "/api/runs" in asked
    assert page.is_hidden("#banner")


def test_finishing_the_profile_unlocks_the_other_tabs(unfinished, browser):
    set_up_profile(unfinished, last=False)
    page = open_page(browser, unfinished)
    assert page.is_hidden("#tab-btn-jobs")
    page.click("#survey-next")  # the last question: Finish
    page.wait_for_selector("text=Your profile")
    assert page.is_visible("#tab-btn-jobs")
    page.click("#account-button")
    assert page.is_visible("#menu-data")
    page.keyboard.press("Escape")
    assert shown_tabs(page) == ["tab-setup"]  # the profile page stays up to review
    assert page.is_hidden("#survey-back") and page.is_hidden("#survey-progress")
    page.click("text=Go to Jobs")
    assert shown_tabs(page) == ["tab-jobs"]


def test_a_set_up_profile_opens_on_jobs_with_every_tab_open(site, browser):
    set_up_profile(site)
    page = open_page(browser, site)
    page.wait_for_function("() => !document.querySelector('#tab-jobs').hidden")
    assert shown_tabs(page) == ["tab-jobs"]
    assert page.is_visible("#tab-btn-jobs")


def test_a_new_account_opens_on_the_profile_and_its_jobs_tab_says_there_are_no_jobs(
    new_site, browser
):
    shutil.rmtree(new_site.onboarding)  # nothing answered yet
    page = open_page(browser, new_site)
    # the survey isn't done: the first stop, waited for like every state this test checks
    page.wait_for_function("() => !document.querySelector('#tab-setup').hidden")
    assert shown_tabs(page) == ["tab-setup"]
    page.close()  # it reads answers.json, which the next step replaces
    set_up_profile(new_site)
    page = open_page(browser, new_site)
    page.set_default_timeout(60_000)  # slow with another suite running
    # Jobs shows as soon as the profile is known to be set up, before its jobs have loaded:
    # wait for the table's note, which is only drawn once they have.
    page.wait_for_function("() => !document.querySelector('#tab-jobs').hidden")
    page.wait_for_selector("#grid tbody td.empty")
    note = page.inner_text("#grid tbody")
    assert "No jobs yet" in note and "Companies tab" in note
    assert "job-pipeline" not in note  # a user-facing page: no commands to run
    assert page.is_hidden("#banner")  # no error
    assert not new_site.missing.exists()


def test_a_page_that_cant_start_says_why_and_throws_nothing(site, browser):
    def no_account(user):
        raise accounts.AccountError("this account is switched off")

    site.app.workspace_for = no_account
    page = browser.new_page()
    thrown = []
    page.on("pageerror", lambda e: thrown.append(str(e)))

    def logged(message):  # the browser's own "Failed to load resource" lines aren't errors
        if message.type == "error" and not message.text.startswith("Failed to load resource"):
            thrown.append(message.text)

    page.on("console", logged)
    page.goto(f"http://127.0.0.1:{site.port}/")
    page.wait_for_selector("#banner", state="visible", timeout=10_000)
    assert page.inner_text("#banner-text") == (
        "Couldn't open the app: this account is switched off"
    )
    page.wait_for_load_state("networkidle")  # the other start-up requests have answered
    assert thrown == []


# --- the Jobs tab in a browser: what the table shows and what its clicks do ---


def jobs_page(site, browser, **context_options):
    """The page on a set-up profile, open on Jobs with the table drawn (context_options go to
    Playwright's new_context, such as has_touch for a phone)."""
    set_up_profile(site)
    page = open_page(browser, site, **context_options)
    page.wait_for_selector("#grid tbody tr[data-id]")
    assert shown_tabs(page) == ["tab-jobs"]
    return page


def row_ids(page) -> list[int]:
    return [int(i) for i in page.eval_on_selector_all(
        "#grid tbody tr[data-id]", "rows => rows.map(r => r.dataset.id)")]  # fmt: skip


def wait_for_rows(page, ids: list[int]) -> None:
    """Wait, up to the page's default timeout, until the table shows exactly these rows in
    this order."""
    page.wait_for_function(
        "ids => [...document.querySelectorAll('#grid tbody tr[data-id]')]"
        ".map(r => Number(r.dataset.id)).join() === ids.join()",
        arg=ids,
    )


def column(page, key: str) -> list[str]:
    return page.eval_on_selector_all(
        f"#grid tbody td.c-{key}", "cells => cells.map(c => c.textContent)"
    )


def ranked_ids(site) -> list[int]:
    return [j["id"] for j in call(site, "GET", "/api/jobs")[2]["jobs"]]


def test_the_table_shows_every_job_in_rank_order(site, browser):
    page = jobs_page(site, browser)
    assert row_ids(page) == ranked_ids(site)
    assert column(page, "rank") == [str(n) for n in range(1, len(ranked_ids(site)) + 1)]
    assert page.inner_text("#status-left") == "6 of 6 jobs shown"


def stored_order(site) -> list[int]:
    with JobDB(site.db_path) as db:
        rows = [r for r in db.list() if r["position"]]
    return [r["id"] for r in sorted(rows, key=lambda r: r["position"])]


def drag_row(page, job_id: int, onto: int, *, top: bool) -> None:
    """Drag a row by its number onto near the top or bottom edge of another row."""
    target = page.locator(f"#grid tr[data-id='{onto}'] td.c-company")
    height = target.bounding_box()["height"]
    page.drag_and_drop(
        f"#grid tr[data-id='{job_id}'] td.rownum",
        f"#grid tr[data-id='{onto}'] td.c-company",
        target_position={"x": 5, "y": 2 if top else height - 2},
    )


def test_a_row_dragged_by_its_number_moves_and_stays_moved(site, browser):
    page = jobs_page(site, browser)
    ranked = row_ids(page)
    last, first = ranked[-1], ranked[0]
    drag_row(page, last, first, top=True)
    moved = [last, *ranked[:-1]]
    page.wait_for_function(f"() => document.querySelector('#grid tbody tr').dataset.id == {last}")
    assert row_ids(page) == moved
    assert column(page, "rank")[0] == str(len(ranked))  # still its rank: only the order changed
    wait_for(lambda: stored_order(site) == moved)
    assert page.inner_text("#status-left") == "6 of 6 jobs shown in your order"
    page.reload()
    page.wait_for_selector("#grid tbody tr[data-id]")
    assert row_ids(page) == moved
    assert page.is_visible("#order-reset")


def test_alt_and_the_down_arrow_swap_the_selected_row_with_the_next(site, browser):
    page = jobs_page(site, browser)
    ranked = row_ids(page)
    page.click(f"#grid tr[data-id='{ranked[0]}'] td.c-company")
    page.keyboard.press("Alt+ArrowDown")
    swapped = [ranked[1], ranked[0], *ranked[2:]]
    wait_for(lambda: stored_order(site) == swapped)
    assert row_ids(page) == swapped
    assert page.locator("#grid td.sel").count() == 1  # the cell stays selected, in its new row


PHONE = {"has_touch": True, "is_mobile": True, "viewport": {"width": 480, "height": 800}}


def test_a_row_moves_with_a_tap_on_its_move_buttons_on_a_touch_screen(site, browser):
    page = jobs_page(site, browser, **PHONE)
    ranked = row_ids(page)
    first, second = ranked[0], ranked[1]
    up, down = f"[aria-label='Move #{first} up']", f"[aria-label='Move #{first} down']"
    assert page.is_visible(down) and page.is_disabled(up) and page.is_enabled(down)
    assert page.is_disabled(f"[aria-label='Move #{ranked[-1]} down']")
    page.tap(down)
    swapped = [second, first, *ranked[2:]]
    wait_for(lambda: stored_order(site) == swapped)  # saved through /api/order
    assert row_ids(page) == swapped
    page.tap(up)
    wait_for(lambda: stored_order(site) == ranked)
    assert row_ids(page) == ranked


def test_the_move_buttons_stay_hidden_with_a_mouse(site, browser):
    page = jobs_page(site, browser)
    first = row_ids(page)[0]
    assert page.locator(f"[aria-label='Move #{first} down']").count() == 1
    assert not page.is_visible(f"[aria-label='Move #{first} down']")
    assert page.inner_text(f"#grid tr[data-id='{first}'] td.rownum") == "1"


def test_back_to_rank_order_forgets_the_order_after_asking(site, browser):
    page = jobs_page(site, browser)
    ranked = row_ids(page)
    assert page.is_hidden("#order-reset")
    # Each step waits for the state it checks, in the page and in the database, for up to a
    # minute: a drop's or reset's save can be slow with another suite running.
    page.set_default_timeout(60_000)
    drag_row(page, ranked[0], ranked[2], top=False)
    moved = [ranked[1], ranked[2], ranked[0], *ranked[3:]]
    wait_for_rows(page, moved)
    page.wait_for_selector("#order-reset", state="visible")
    wait_for(lambda: stored_order(site) == moved, timeout=60)  # the drop's save went through
    page.once("dialog", lambda dialog: dialog.accept())
    page.click("#order-reset")
    wait_for_rows(page, ranked)
    page.wait_for_selector("#order-reset", state="hidden")
    wait_for(lambda: stored_order(site) == [], timeout=60)  # and the reset's


def test_a_column_sorts_up_then_down_then_back_to_rank_order(site, browser):
    page = jobs_page(site, browser)
    ids = site.ids
    by_title = [ids.uk, ids.ready, ids.gone, ids.fde, ids.fde2, ids.ml]  # A to Z
    header = "#grid th:has(button.sort:text-is('{}'))"
    page.click("#grid button.sort:text-is('Position')")
    assert row_ids(page) == by_title
    assert page.get_attribute(header.format("Position ▲"), "aria-sort") == "ascending"
    page.click("#grid button.sort:text-is('Position ▲')")
    assert row_ids(page) == by_title[::-1]
    assert page.get_attribute(header.format("Position ▼"), "aria-sort") == "descending"
    page.click("#grid button.sort:text-is('Position ▼')")
    assert row_ids(page) == ranked_ids(site)
    assert page.get_attribute(header.format("Position"), "aria-sort") == "none"


def header_keys(page) -> list[str]:
    return page.eval_on_selector_all(
        "#grid thead th[data-key]", "ths => ths.map(t => t.dataset.key)"
    )


def scroll_to(page, selector: str) -> None:
    """Scroll a control into view and wait for the scroll's event, which comes with the next
    frame: a scroll closes an open menu, so one opened before that event would shut at once."""
    page.locator(selector).scroll_into_view_if_needed()
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")


def column_menu(page, key: str) -> list[str]:
    """Right-click a column's header; the column menu's items."""
    scroll_to(page, f"#grid th[data-key='{key}']")
    page.click(f"#grid th[data-key='{key}']", button="right")
    page.wait_for_selector("#column-menu:not([hidden])")
    return page.eval_on_selector_all(
        "#column-menu [role=menuitem]", "items => items.map(i => i.textContent)"
    )


def column_item(page, key: str, text: str) -> None:
    """Right-click a column's header and press its column menu's item with that text."""
    column_menu(page, key)
    page.click(f"#column-menu [role=menuitem]:text-is('{text}')")
    page.wait_for_selector("#column-menu", state="hidden")


def html5_drag(page, source: str, target: str, across: float) -> None:
    """Drag source onto target, that share of the way across it (0 to 1), with the HTML5 drag
    events app.js listens for, sharing one DataTransfer. Playwright's mouse drag starts a native
    drag instead, which never finishes between two headers in headless Chrome on macOS and hung
    the suite there."""
    data = page.evaluate_handle("() => new DataTransfer()")
    page.dispatch_event(source, "dragstart", {"dataTransfer": data})
    x = page.eval_on_selector(
        target,
        "(t, f) => { const b = t.getBoundingClientRect(); return b.left + b.width * f; }",
        across,
    )
    page.dispatch_event(target, "dragover", {"dataTransfer": data, "clientX": x})
    page.dispatch_event(target, "drop", {"dataTransfer": data, "clientX": x})
    page.dispatch_event(source, "dragend", {"dataTransfer": data})


def saved_layout(site) -> dict:
    """The account's Jobs column layout as the server keeps it."""
    return ColumnPrefs(site.onboarding).load()


def test_dragging_a_header_puts_its_column_between_two_others(site, browser):
    page = jobs_page(site, browser)
    shown = header_keys(page)
    a, b = shown[1], shown[3]
    assert page.get_attribute(f"#grid th[data-key='{a}']", "draggable") == "true"
    html5_drag(page, f"#grid th[data-key='{a}']", f"#grid th[data-key='{b}']", across=0.75)
    moved = [shown[0], shown[2], b, a, *shown[4:]]
    page.wait_for_function(
        "keys => [...document.querySelectorAll('#grid thead th[data-key]')]"
        ".map(t => t.dataset.key).join() === keys.join()",
        arg=moved,
    )
    assert header_keys(page) == moved
    wait_for(lambda: saved_layout(site)["order"] == moved)  # kept with the account
    page.reload()
    page.wait_for_selector("#grid tbody tr[data-id]")
    assert header_keys(page) == moved
    column_item(page, a, "Reset columns")
    assert header_keys(page) == shown
    wait_for(lambda: saved_layout(site) == {"order": [], "hidden": []})
    page.reload()
    page.wait_for_selector("#grid tbody tr[data-id]")
    assert header_keys(page) == shown


def size_of(page, selector: str) -> dict:
    return page.locator(selector).bounding_box()


def drag_edge(page, handle: str, dx: int = 0, dy: int = 0) -> None:
    """Drag a column's or row's resize handle with the mouse."""
    page.locator(handle).scroll_into_view_if_needed()
    box = size_of(page, handle)
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + dx / 2, y + dy / 2)
    page.mouse.move(x + dx, y + dy)
    page.mouse.up()


APPLY_HEAD = "#grid thead th.sticky-2"


def test_dragging_a_columns_edge_resizes_it_and_is_remembered(site, browser):
    page = jobs_page(site, browser)
    order = header_keys(page)
    title = "#grid th[data-key='title']"
    apply_was, title_was = size_of(page, APPLY_HEAD)["width"], size_of(page, title)["width"]
    drag_edge(page, f"{APPLY_HEAD} .col-resize", dx=-150)
    drag_edge(page, f"{title} .col-resize", dx=60)

    def resized():
        assert size_of(page, APPLY_HEAD)["width"] == pytest.approx(apply_was - 150, abs=2)
        assert size_of(page, "#grid tbody td.actions >> nth=0")["width"] == pytest.approx(
            apply_was - 150, abs=2
        )
        assert size_of(page, title)["width"] == pytest.approx(title_was + 60, abs=2)

    resized()
    assert header_keys(page) == order  # not dragged onto another column, nor sorted by
    assert page.get_attribute(title, "aria-sort") == "none"
    wait_for(lambda: set(saved_layout(site).get("widths", {})) == {"actions", "title"})
    page.reload()
    page.wait_for_selector("#grid tbody tr[data-id]")
    resized()
    column_item(page, "title", "Reset columns")
    assert size_of(page, APPLY_HEAD)["width"] == pytest.approx(apply_was, abs=2)
    wait_for(lambda: saved_layout(site) == {"order": [], "hidden": []})


def test_double_clicking_a_columns_edge_fits_it_to_its_contents(site, browser):
    page = jobs_page(site, browser)
    drag_edge(page, f"{APPLY_HEAD} .col-resize", dx=200)
    wide = size_of(page, APPLY_HEAD)["width"]
    page.dblclick(f"{APPLY_HEAD} .col-resize")
    fitted = size_of(page, APPLY_HEAD)["width"]
    assert fitted < wide
    drag_edge(page, f"{APPLY_HEAD} .col-resize", dx=-200)
    assert size_of(page, APPLY_HEAD)["width"] < fitted
    page.dblclick(f"{APPLY_HEAD} .col-resize")
    assert size_of(page, APPLY_HEAD)["width"] == pytest.approx(fitted, abs=2)
    cut = page.eval_on_selector_all(
        "#grid td.actions", "tds => tds.filter(t => t.scrollWidth > t.clientWidth).length"
    )
    assert cut == 0  # every row's buttons show whole


def test_the_apply_column_resizes_from_the_keyboard(site, browser):
    page = jobs_page(site, browser)
    before = size_of(page, APPLY_HEAD)["width"]
    page.focus(f"{APPLY_HEAD} .col-resize")
    page.keyboard.press("ArrowLeft")
    page.keyboard.press("ArrowLeft")
    assert size_of(page, APPLY_HEAD)["width"] == pytest.approx(before - 20, abs=2)


def test_the_column_menu_sets_a_width_in_pixels(site, browser):
    page = jobs_page(site, browser)
    page.once("dialog", lambda dialog: dialog.accept("222"))
    column_item(page, "company", "Column width…")
    assert size_of(page, "#grid th[data-key='company']")["width"] == pytest.approx(222, abs=2)
    page.once("dialog", lambda dialog: dialog.accept("wide"))
    column_item(page, "company", "Column width…")
    assert size_of(page, "#grid th[data-key='company']")["width"] == pytest.approx(222, abs=2)
    column_item(page, "company", "Fit to contents")
    assert size_of(page, "#grid th[data-key='company']")["width"] < 222


def row_height(page, job_id: int) -> float:
    return size_of(page, f"#grid tr[data-id='{job_id}']")["height"]


def test_dragging_a_rows_edge_resizes_it_wraps_its_text_and_is_remembered(site, browser):
    long = "met them at a fair and they asked me to write again in the spring " * 5
    post(site, "/api/update", {"id": site.ids.ml, "notes": long})
    page = jobs_page(site, browser)
    ids = row_ids(page)
    ml, other = site.ids.ml, next(i for i in ids if i != site.ids.ml)
    was = row_height(page, ml)
    drag_edge(page, f"#grid tr[data-id='{ml}'] .row-resize", dy=40)
    assert row_height(page, ml) == pytest.approx(was + 40, abs=2)
    assert row_height(page, other) == pytest.approx(was, abs=2)
    assert size_of(page, f"#grid tr[data-id='{ml}'] td.c-notes .cell-text")["height"] > 40
    assert row_ids(page) == ids  # not moved
    wait_for(lambda: list(saved_layout(site).get("heights", {})) == [str(ml)])
    page.reload()
    page.wait_for_selector("#grid tbody tr[data-id]")
    assert row_height(page, ml) == pytest.approx(was + 40, abs=2)
    drag_edge(page, f"#grid tr[data-id='{ml}'] .row-resize", dy=-200)
    assert row_height(page, ml) == pytest.approx(26, abs=2)  # as short as a row gets
    page.dblclick(f"#grid tr[data-id='{ml}'] .row-resize")
    assert row_height(page, ml) == pytest.approx(was, abs=2)
    wait_for(lambda: "heights" not in saved_layout(site))


def touch_drag(page, handle: str, dy: int) -> None:
    """Drag a handle up or down with a finger, as real touch input: Playwright's own touchscreen
    only taps."""
    page.locator(handle).scroll_into_view_if_needed()
    box = size_of(page, handle)
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    client = page.context.new_cdp_session(page)

    def touch(kind: str, *points: dict) -> None:
        client.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": list(points)})

    touch("touchStart", {"x": x, "y": y})
    for step in range(1, 5):
        touch("touchMove", {"x": x, "y": y + dy * step / 4})
    touch("touchEnd")
    client.detach()


def test_a_rows_height_is_dragged_on_a_touch_screen_clear_of_its_move_buttons(site, browser):
    page = jobs_page(site, browser, **PHONE)
    ids = row_ids(page)
    first, second = ids[:2]
    row = f"#grid tr[data-id='{first}']"
    assert page.is_hidden(f"{row} .row-resize")
    # The edge covers neither a move button nor the tick box, on a row of the standard height.
    edge = size_of(page, f"{row} .row-resize-touch")
    for control in (".move-up", ".move-down", ".sticky-1 input"):
        box = size_of(page, f"{row} {control}")
        assert (
            box["x"] + box["width"] <= edge["x"] + 1 or box["y"] + box["height"] <= edge["y"] + 1
        ), control
    was, other = row_height(page, first), row_height(page, second)
    touch_drag(page, f"{row} .row-resize-touch", dy=40)
    assert row_height(page, first) == pytest.approx(was + 40, abs=2)
    assert row_height(page, second) == pytest.approx(other, abs=2)
    assert row_ids(page) == ids and not page.is_checked(f"{row} .sticky-1 input")
    wait_for(lambda: list(saved_layout(site).get("heights", {})) == [str(first)])
    # The drag was as quick as a flick, yet the first tap after it isn't swallowed.
    page.tap(f"{row} .move-down")
    wait_for(lambda: stored_order(site) == [second, first, *ids[2:]])
    page.tap(f"{row} .sticky-1 input")
    assert page.is_checked(f"{row} .sticky-1 input")
    assert row_height(page, first) == pytest.approx(was + 40, abs=2)


def test_the_touch_edge_stays_hidden_with_a_mouse(site, browser):
    page = jobs_page(site, browser)
    row = f"#grid tr[data-id='{row_ids(page)[0]}']"
    assert page.is_visible(f"{row} .row-resize") and page.is_hidden(f"{row} .row-resize-touch")


def test_resizing_a_ticked_row_resizes_every_ticked_row(site, browser):
    page = jobs_page(site, browser)
    ids = row_ids(page)
    was = row_height(page, ids[0])
    for i in ids[:2]:
        page.check(f"#grid tr[data-id='{i}'] .sticky-1 input")
    drag_edge(page, f"#grid tr[data-id='{ids[0]}'] .row-resize", dy=30)
    heights = [row_height(page, i) for i in ids[:3]]
    assert heights == pytest.approx([was + 30, was + 30, was], abs=2)


def test_alt_shift_and_an_arrow_resize_the_selected_row(site, browser):
    page = jobs_page(site, browser)
    ids = row_ids(page)
    was = row_height(page, ids[0])
    page.click(f"#grid tr[data-id='{ids[0]}'] td.c-company")
    page.keyboard.press("Alt+Shift+ArrowDown")
    assert row_height(page, ids[0]) == pytest.approx(was + 10, abs=2)
    page.keyboard.press("Alt+Shift+ArrowUp")
    assert row_height(page, ids[0]) == pytest.approx(was, abs=2)
    assert row_ids(page) == ids


def test_a_cell_of_a_resized_row_is_still_edited_in_place(site, browser):
    page = jobs_page(site, browser)
    drag_edge(page, f"#grid tr[data-id='{site.ids.ml}'] .row-resize", dy=40)
    cell = f"#grid tr[data-id='{site.ids.ml}'] td.c-notes"
    page.dblclick(cell)
    page.fill(f"{cell} input", "called Jane")
    page.keyboard.press("Enter")
    page.wait_for_selector(f"{cell}:not(:has(input))")
    assert page.inner_text(cell) == "called Jane"


def test_dragging_a_header_marks_the_edge_its_column_would_go_in_at(site, browser):
    page = jobs_page(site, browser)
    keys = header_keys(page)
    source, target = (f"#grid th[data-key='{k}']" for k in (keys[1], keys[3]))
    data = page.evaluate_handle("() => new DataTransfer()")
    box = page.eval_on_selector(
        target, "t => { const b = t.getBoundingClientRect(); return [b.left, b.right]; }"
    )
    marked = "() => [...document.querySelectorAll('#grid th')].flatMap(t => [...t.classList])"
    page.dispatch_event(source, "dragstart", {"dataTransfer": data})
    page.dispatch_event(target, "dragover", {"dataTransfer": data, "clientX": box[0] + 2})
    assert [c for c in page.evaluate(marked) if c.startswith("drop-")] == ["drop-before"]
    page.dispatch_event(target, "dragover", {"dataTransfer": data, "clientX": box[1] - 2})
    assert [c for c in page.evaluate(marked) if c.startswith("drop-")] == ["drop-after"]
    page.dispatch_event(target, "dragleave", {"dataTransfer": data})
    page.dispatch_event(source, "dragover", {"dataTransfer": data})  # nowhere to go: no mark
    assert [c for c in page.evaluate(marked) if c.startswith("drop-")] == []
    page.dispatch_event(source, "dragend", {"dataTransfer": data})


def test_the_column_menus_move_right_puts_a_column_past_its_neighbour(site, browser):
    page = jobs_page(site, browser)
    before = header_keys(page)
    column_item(page, before[1], "Move right")
    assert header_keys(page) == [before[0], before[2], before[1], *before[3:]]


def test_the_column_menu_opens_from_the_keyboard_and_escape_returns_focus(site, browser):
    page = jobs_page(site, browser)
    key = header_keys(page)[2]
    page.focus(f"#grid th[data-key='{key}'] button.sort")
    page.keyboard.press("Shift+F10")
    page.wait_for_selector("#column-menu:not([hidden])")
    assert page.evaluate("() => document.activeElement.getAttribute('role')") == "menuitem"
    page.keyboard.press("Escape")
    assert page.is_hidden("#column-menu")
    assert page.evaluate("() => document.activeElement.closest('th').dataset.key") == key


def count_column_menu_opens(page) -> None:
    """Count each time the column menu is filled, in window.columnMenuOpens."""
    page.evaluate(
        """() => {
            window.columnMenuOpens = 0;
            new MutationObserver((records) => {
                window.columnMenuOpens += records.filter((r) => r.addedNodes.length).length;
            }).observe(document.querySelector('#column-menu'), { childList: true });
        }"""
    )


@pytest.mark.parametrize("init", [{"key": "F10", "shiftKey": True}, {"key": "ContextMenu"}])
def test_a_menu_key_on_a_header_opens_the_column_menu_without_a_contextmenu_event(
    site, browser, init
):
    # Chromium on macOS sends no contextmenu event for these keys: a bare keydown is all
    # the page gets, so the header must open its menu from that.
    page = jobs_page(site, browser)
    key = header_keys(page)[2]
    count_column_menu_opens(page)
    sort = f"#grid th[data-key='{key}'] button.sort"
    page.focus(sort)
    page.eval_on_selector(
        sort,
        "(b, init) => b.dispatchEvent("
        "new KeyboardEvent('keydown', { ...init, bubbles: true, cancelable: true }))",
        init,
    )
    page.wait_for_selector("#column-menu:not([hidden])")
    assert page.evaluate("() => document.activeElement.getAttribute('role')") == "menuitem"
    assert page.evaluate("() => document.activeElement.closest('#column-menu') !== null")
    assert page.evaluate("() => window.columnMenuOpens") == 1
    page.keyboard.press("Escape")
    assert page.is_hidden("#column-menu")
    assert page.evaluate("() => document.activeElement.closest('th').dataset.key") == key


@pytest.mark.parametrize("press", ["Shift+F10", "ContextMenu"])
def test_a_menu_key_on_a_header_opens_the_column_menu_once(site, browser, press):
    # Where the browser also turns the key into a contextmenu event, the menu still opens
    # only once, and that event never brings up the browser's own menu over it.
    page = jobs_page(site, browser)
    key = header_keys(page)[2]
    count_column_menu_opens(page)
    page.focus(f"#grid th[data-key='{key}'] button.sort")
    page.keyboard.press(press)
    page.wait_for_selector("#column-menu:not([hidden])")
    page.wait_for_timeout(200)
    assert page.evaluate("() => window.columnMenuOpens") == 1
    assert page.evaluate("() => document.activeElement.getAttribute('role')") == "menuitem"
    late = page.evaluate(
        """() => {
            const e = new MouseEvent('contextmenu', { bubbles: true, cancelable: true });
            document.activeElement.dispatchEvent(e);
            return e.defaultPrevented;
        }"""
    )
    assert late, "a contextmenu that lands on the open menu must not show the browser's menu"
    assert page.evaluate("() => window.columnMenuOpens") == 1


def test_pressing_a_header_after_a_drag_still_sorts_by_it(site, browser):
    page = jobs_page(site, browser)
    shown = header_keys(page)
    a, b = "id", "status"
    at_b = shown.index(b)
    onto = page.locator(f"#grid th[data-key='{b}']")
    box = onto.bounding_box()
    right = {"x": box["width"] * 0.75, "y": box["height"] / 2}  # its right half: to go after it
    page.locator(f"#grid th[data-key='{a}']").drag_to(onto, target_position=right)
    page.wait_for_function(
        "([i, k]) => document.querySelectorAll('#grid thead th[data-key]')[i].dataset.key === k",
        arg=[at_b, a],
    )
    page.click(f"#grid th[data-key='{a}'] button.sort")
    assert page.get_attribute(f"#grid th[data-key='{a}']", "aria-sort") == "ascending"
    assert row_ids(page) == sorted(ranked_ids(site))


def test_the_sort_is_still_there_after_a_refresh(site, browser):
    page = jobs_page(site, browser)
    header = "#grid th[data-key='id']"
    page.click(f"{header} button.sort")
    page.click(f"{header} button.sort")
    by_id = sorted(ranked_ids(site), reverse=True)
    assert row_ids(page) == by_id
    wait_for(lambda: saved_layout(site).get("sort") == {"key": "id", "dir": -1})
    page.reload()
    page.wait_for_selector("#grid tbody tr[data-id]")
    assert page.get_attribute(header, "aria-sort") == "descending"
    assert row_ids(page) == by_id


def test_status_chips_filter_the_rows_and_all_clears_them(site, browser):
    page = jobs_page(site, browser)
    chips = "#status-chips button"
    assert page.eval_on_selector_all(chips, "bs => bs.map(b => b.textContent)") == [
        "All 6", "new 3", "ready 2", "applied 1"]  # fmt: skip
    page.click(f"{chips}:text-is('ready 2')")
    assert row_ids(page) == [i for i in ranked_ids(site) if i in (site.ids.ready, site.ids.gone)]
    assert page.get_attribute(f"{chips}:text-is('ready 2')", "aria-pressed") == "true"
    page.click(f"{chips}:text-is('applied 1')")  # a second status adds to the first
    assert sorted(row_ids(page)) == sorted([site.ids.ready, site.ids.gone, site.ids.uk])
    assert page.inner_text("#status-left") == "3 of 6 jobs shown"
    page.click(f"{chips}:text-is('All 6')")
    assert row_ids(page) == ranked_ids(site)
    assert page.get_attribute(f"{chips}:text-is('ready 2')", "aria-pressed") == "false"


def test_hiding_a_column_drops_it_from_the_table_and_is_remembered(site, browser):
    page = jobs_page(site, browser)
    assert len(column(page, "company")) == 6
    column_item(page, "company", "Hide Company")
    assert column(page, "company") == []
    assert page.locator("#grid button.sort:text-is('Company')").count() == 0
    assert page.inner_text("#status-left") == (
        "6 of 6 jobs shown · 1 column hidden: right-click a header to show it"
    )
    page.reload()
    page.wait_for_selector("#grid tbody tr[data-id]")
    assert column(page, "company") == [] and len(column(page, "title")) == 6
    column_item(page, "title", "Show Company")
    assert len(column(page, "company")) == 6


def test_clicking_a_cell_shows_all_of_it_in_the_formula_bar(site, browser):
    page = jobs_page(site, browser)
    assert page.inner_text("#cell-ref") == "—"
    ml = site.ids.ml
    page.click(f"#grid tr[data-id='{ml}'] td.c-notes")
    assert page.inner_text("#cell-ref") == f"#{ml} Notes"
    assert page.inner_text("#cell-value") == "met them at a fair"
    cls = page.get_attribute(f"#grid tr[data-id='{ml}'] td.c-notes", "class")
    assert cls == "c-notes editable sel"
    page.keyboard.press("ArrowLeft")  # the arrow keys move the selected cell, as in a sheet
    assert page.inner_text("#cell-ref") == f"#{ml} Interview"
    assert page.locator("#grid td.sel").count() == 1


def test_a_notes_cell_is_edited_in_place_enter_saves_and_escape_cancels(site, browser):
    page = jobs_page(site, browser)
    cell = f"#grid tr[data-id='{site.ids.ml}'] td.c-notes"
    page.dblclick(cell)
    page.fill(f"{cell} input", "called Jane")
    page.keyboard.press("Enter")
    page.wait_for_selector(f"{cell}:not(:has(input))")
    assert page.inner_text(cell) == "called Jane"
    assert stored(site, site.ids.ml)["notes"] == "called Jane"
    page.click(cell)  # select it, then Enter opens the editor too
    page.keyboard.press("Enter")
    page.fill(f"{cell} input", "never saved")
    page.keyboard.press("Escape")
    page.wait_for_selector(f"{cell}:not(:has(input))")
    assert page.inner_text(cell) == "called Jane"
    assert stored(site, site.ids.ml)["notes"] == "called Jane"


def test_a_date_that_cant_be_read_shows_the_error_and_saves_nothing(site, browser):
    page = jobs_page(site, browser)
    cell = f"#grid tr[data-id='{site.ids.ml}'] td.c-interview"
    page.dblclick(cell)
    page.fill(f"{cell} input", "next week")
    page.keyboard.press("Enter")
    page.wait_for_selector("#banner:not([hidden])")
    assert "Not a date for interview" in page.inner_text("#banner-text")
    assert page.inner_text(cell) == ""
    assert stored(site, site.ids.ml)["interview"] is None


def reload_jobs(page) -> None:
    """Redraw the table from the server, as a finished scan, run or pull does at any time."""
    page.evaluate("() => window.jobPipeline.loadJobs()")


@pytest.mark.parametrize("step, value, cell", [
    ("personal", BASICS | {"city": "Lowell"}, "td.c-where"),
    ("causes", "Clean energy", "td.c-mission"),
])  # fmt: skip
def test_the_table_shows_background_ranking_work_once_it_ends(site, browser, step, value, cell):
    set_up_profile(site)
    held = []
    site.app.background = held.append
    site.app.rate_mission = FakeRater(score=5)
    post(site, "/api/onboarding/answer", {"step": step, "value": value})
    page = open_page(browser, site)
    page.wait_for_selector(f"#grid {cell}", state="attached")
    column = "cell => [...document.querySelectorAll(`#grid ${cell}`)].map((c) => c.textContent)"
    before = page.evaluate(f"cell => ({column})(cell).join()", cell)
    (work,) = held
    work()  # the person is on the Jobs tab, and presses nothing
    page.wait_for_function(f"([cell, was]) => ({column})(cell).join() !== was", arg=[cell, before])


def test_a_table_reload_keeps_a_cell_that_is_being_edited_open(site, browser):
    page = jobs_page(site, browser)
    cell = f"#grid tr[data-id='{site.ids.ml}'] td.c-interview"
    page.dblclick(cell)
    reload_jobs(page)  # before anything is typed
    page.fill(f"{cell} input", "2026-12-03")
    page.keyboard.press("Enter")
    page.wait_for_selector(f"{cell}:not(:has(input))")
    assert page.inner_text(cell) == "2026-12-03"
    assert stored(site, site.ids.ml)["interview"] == "2026-12-03"


def test_a_table_reload_saves_nothing_and_keeps_what_is_being_typed(site, browser):
    page = jobs_page(site, browser)
    cell = f"#grid tr[data-id='{site.ids.ml}'] td.c-notes"
    page.dblclick(cell)
    page.fill(f"{cell} input", "called")
    reload_jobs(page)
    assert stored(site, site.ids.ml)["notes"] == "met them at a fair"  # not saved half-typed
    page.keyboard.type(" Jane")  # still in the editor, at the end of what was typed
    page.keyboard.press("Enter")
    page.wait_for_selector(f"{cell}:not(:has(input))")
    assert page.inner_text(cell) == "called Jane"
    assert stored(site, site.ids.ml)["notes"] == "called Jane"
    assert page.is_hidden("#banner")


FOCUSED = """() => {
  const e = document.activeElement;
  return [e.tagName.toLowerCase(), e.closest("[data-id]")?.dataset.id || "", e.textContent];
}"""


def holds_focus(page, selector: str) -> bool:
    return page.evaluate("s => document.activeElement === document.querySelector(s)", selector)


def test_enter_on_a_job_link_follows_it_and_never_edits_the_selected_cell(site, browser):
    page = jobs_page(site, browser)
    # A followed link is recorded, not opened: nothing is asked of the posting's site.
    page.evaluate(
        "() => { window.followed = []; document.addEventListener('click', e => {"
        " const a = e.target.closest('a'); if (a) { e.preventDefault(); followed.push(a.href); }"
        " }); }"
    )
    row = f"#grid tr[data-id='{site.ids.ml}']"
    page.click(f"{row} td.c-notes")
    link = f"{row} td.c-title a"
    page.focus(link)
    page.keyboard.press("Enter")
    assert page.evaluate("() => followed") == [page.get_attribute(link, "href")]
    assert page.locator("#grid .cell-edit").count() == 0


def test_an_arrow_key_on_a_job_link_moves_on_so_enter_edits_the_cell_reached(site, browser):
    page = jobs_page(site, browser)
    row = f"#grid tr[data-id='{site.ids.ml}']"
    page.click(f"{row} td.c-interview")
    page.focus(f"{row} td.c-title a")
    page.keyboard.press("ArrowRight")
    assert page.inner_text("#cell-ref") == f"#{site.ids.ml} Notes"
    assert holds_focus(page, "#grid-wrap")
    page.keyboard.press("Enter")
    assert holds_focus(page, f"{row} td.c-notes input.cell-edit")


def test_sorting_from_the_keyboard_keeps_the_focus_on_the_sort_button(site, browser):
    page = jobs_page(site, browser)
    button = "#grid th[data-key='title'] button.sort"
    page.focus(button)
    for order in ("ascending", "descending", "none"):  # each press redraws the table
        page.keyboard.press("Enter")
        assert page.get_attribute("#grid th[data-key='title']", "aria-sort") == order
        assert holds_focus(page, button)


def test_filtering_from_the_keyboard_keeps_the_focus_on_the_chip(site, browser):
    page = jobs_page(site, browser)
    page.focus("#status-chips button:text-is('ready 2')")
    for pressed in ("true", "false"):
        page.keyboard.press("Space")
        assert page.evaluate(FOCUSED) == ["button", "", "ready 2"]
        assert page.evaluate("() => document.activeElement.ariaPressed") == pressed
    page.focus("#status-chips button:text-is('All 6')")
    page.keyboard.press("Space")
    assert page.evaluate(FOCUSED) == ["button", "", "All 6"]


@pytest.mark.parametrize(
    "control",
    ["td.c-title a", "input[type=checkbox]", "select.status-picker", "button.remove-job"],
)
def test_a_table_reload_keeps_the_focus_on_a_rows_control(site, browser, control):
    page = jobs_page(site, browser)
    selector = f"#grid tr[data-id='{site.ids.ml}'] {control}"
    page.focus(selector)
    reload_jobs(page)
    assert holds_focus(page, selector)


def test_a_reload_that_drops_the_focused_row_leaves_the_focus_on_the_table(site, browser):
    page = jobs_page(site, browser)
    page.focus(f"#grid tr[data-id='{site.ids.ml}'] td.c-title a")
    with JobDB(site.db_path) as db, db.write():
        db.conn.execute("DELETE FROM jobs WHERE id = ?", (site.ids.ml,))
    reload_jobs(page)
    page.wait_for_selector(f"#grid tr[data-id='{site.ids.ml}']", state="detached")
    assert holds_focus(page, "#grid-wrap")


def test_a_reload_never_takes_the_focus_from_outside_the_table(site, browser):
    page = jobs_page(site, browser)
    page.focus("#search")
    reload_jobs(page)
    assert holds_focus(page, "#search")


def key_menu_item(page, menu: str, text: str) -> None:
    """Open a menu from the focused control with Shift+F10, and press its item with that text."""
    scroll_to(page, ":focus")
    page.keyboard.press("Shift+F10")
    page.wait_for_selector(f"{menu}:not([hidden])")
    page.focus(f"{menu} [role=menuitem]:text-is('{text}')")
    page.keyboard.press("Enter")
    page.wait_for_selector(menu, state="hidden")


def sort_button(key: str) -> str:
    return f"#grid th[data-key='{key}'] button.sort"


@pytest.mark.parametrize("item, at", [("Move left", 1), ("Move right", 3)])
def test_moving_a_column_from_its_menu_keeps_the_focus_on_it(site, browser, item, at):
    page = jobs_page(site, browser)
    key = header_keys(page)[2]
    page.focus(sort_button(key))
    key_menu_item(page, "#column-menu", item)
    assert header_keys(page)[at] == key
    assert holds_focus(page, sort_button(key))


def test_hiding_a_column_from_its_menu_moves_the_focus_to_its_neighbour(site, browser):
    page = jobs_page(site, browser)
    *_, before, last = header_keys(page)
    first, second = header_keys(page)[:2]
    for key, neighbour in ((first, second), (last, before)):  # the next one, else the one before
        page.focus(sort_button(key))
        key_menu_item(page, "#column-menu", f"Hide {page.inner_text(sort_button(key))}")
        assert key not in header_keys(page)
        assert holds_focus(page, sort_button(neighbour))


def test_showing_columns_from_a_menu_returns_the_focus_to_its_column(site, browser):
    page = jobs_page(site, browser)
    every = header_keys(page)
    button = sort_button("title")
    for item in ("Show Company", "Show all columns", "Reset columns"):
        column_item(page, "company", "Hide Company")
        column_item(page, "notes", "Hide Notes")
        page.focus(button)
        key_menu_item(page, "#column-menu", item)
        assert "company" in header_keys(page)
        assert holds_focus(page, button)
        if "notes" not in header_keys(page):
            column_item(page, "title", "Show Notes")
    assert header_keys(page) == every


def correct_pay(page, site) -> str:
    """Correct a job's pay in the table, leaving that cell selected; the cell's selector."""
    cell = f"#grid tr[data-id='{site.ids.ml}'] td.c-pay"
    page.dblclick(cell)
    page.fill(f"{cell} input", "$150,000/year")
    page.keyboard.press("Enter")
    page.wait_for_selector(f"{cell}.corrected")
    return cell


def test_the_cell_menus_action_returns_the_focus_to_the_table(site, browser):
    page = jobs_page(site, browser)
    cell = correct_pay(page, site)
    page.focus("#grid-wrap")
    key_menu_item(page, "#cell-menu", "Let scans update this again")
    assert holds_focus(page, "#grid-wrap")  # at once, not only when the server has answered
    page.wait_for_selector(f"{cell}:not(.corrected)")
    assert holds_focus(page, "#grid-wrap")


def holds_selection(page, cell: str) -> bool:
    return page.locator(f"{cell}.sel").count() == 1


def press_cell_reset(page) -> None:
    """Press the formula bar's reset button from the keyboard."""
    page.wait_for_selector("#cell-reset:not([hidden])")
    scroll_to(page, "#cell-reset")
    page.focus("#cell-reset")
    page.keyboard.press("Enter")


def test_the_formula_bars_reset_returns_the_focus_to_the_table(site, browser):
    page = jobs_page(site, browser)
    cell = correct_pay(page, site)
    press_cell_reset(page)
    page.wait_for_selector(f"{cell}:not(.corrected)")
    assert page.is_hidden("#cell-reset")
    assert holds_focus(page, "#grid-wrap")
    assert holds_selection(page, cell)
    page.keyboard.press("ArrowLeft")  # the arrow keys go on from that cell
    assert page.locator("#grid td.sel").count() == 1
    assert not holds_selection(page, cell)


def test_a_formula_bar_reset_that_fails_keeps_the_focus_on_its_button(site, browser):
    page = jobs_page(site, browser)
    cell = correct_pay(page, site)
    page.route(
        "**/api/jobs/unmark", lambda r: r.fulfill(status=500, json={"error": "database locked"})
    )
    press_cell_reset(page)
    page.wait_for_selector("#banner:not([hidden])")
    assert page.is_visible("#cell-reset")
    assert holds_focus(page, "#cell-reset")
    assert page.locator(f"{cell}.corrected.sel").count() == 1


def test_a_formula_bar_reset_never_takes_the_focus_from_where_the_person_went(site, browser):
    page = jobs_page(site, browser)
    cell = correct_pay(page, site)
    held = []
    page.route("**/api/jobs/unmark", lambda route: held.append(route))
    press_cell_reset(page)
    page.focus("#search")  # before the server has answered
    deadline = time.monotonic() + 30
    while not held and time.monotonic() < deadline:
        page.wait_for_timeout(20)  # lets Playwright hand over the request
    held.pop().continue_()
    page.wait_for_selector(f"{cell}:not(.corrected)")
    assert page.is_hidden("#cell-reset")
    assert holds_focus(page, "#search")


def test_a_table_reload_keeps_the_focus_in_a_dropdown_editor(site, browser):
    page = jobs_page(site, browser)
    cell = f"#grid tr[data-id='{site.ids.ml}'] td.c-category"
    page.dblclick(cell)
    assert holds_focus(page, f"{cell} select")
    reload_jobs(page)
    assert holds_focus(page, f"{cell} select")
    page.click("#cell-value")  # clicking elsewhere still closes it
    page.wait_for_selector(f"{cell}:not(:has(select))")


def test_a_table_reload_keeps_the_focus_in_a_checklist_editor(site, browser):
    page = jobs_page(site, browser)
    cell = f"#grid tr[data-id='{site.ids.ml}'] td.c-materials"
    page.dblclick(cell)
    page.focus(f"{cell} button.save")  # not the first control, which it opens on
    reload_jobs(page)
    assert holds_focus(page, f"{cell} button.save")
    assert page.locator(f"{cell} .multi-edit").count() == 1


def test_a_reload_that_drops_the_job_being_edited_closes_its_editor(site, browser):
    page = jobs_page(site, browser)
    page.dblclick(f"#grid tr[data-id='{site.ids.ml}'] td.c-notes")
    with JobDB(site.db_path) as db, db.write():
        db.conn.execute("DELETE FROM jobs WHERE id = ?", (site.ids.ml,))
    reload_jobs(page)
    page.wait_for_selector(f"#grid tr[data-id='{site.ids.ml}']", state="detached")
    assert page.locator("#grid input.cell-edit").count() == 0
    assert page.is_hidden("#banner")


def test_corrected_cell_is_marked_and_can_be_reset_for_scans_in_browser(site, browser):
    page = jobs_page(site, browser)
    # Each mark is waited for, not read once, and for up to a minute (Playwright's default is
    # 30 s, which a save, reload or redraw can use up with another suite running): the page
    # draws the cell from the server's answer, so once it shows, the job is stored that way.
    # A cell that never gets (or loses) its mark still fails at the deadline.
    page.set_default_timeout(60_000)
    cell = f"#grid tr[data-id='{site.ids.ml}'] td.c-pay"
    marked = f"{cell}.corrected[title='Corrected by you']"
    page.dblclick(cell)
    page.fill(f"{cell} input", "")
    page.keyboard.press("Enter")
    page.wait_for_selector(marked)
    assert page.get_attribute(cell, "title") == "Corrected by you"
    assert stored(site, site.ids.ml)["edited"] == ["pay"]

    page.reload()
    page.wait_for_selector(marked)
    page.click(cell)
    page.wait_for_selector("#cell-reset:not([hidden])")
    assert page.inner_text("#cell-reset") == "Let scans update this again"

    page.click(cell, button="right")
    page.wait_for_selector("#cell-menu:not([hidden])")
    page.click("#cell-menu [role=menuitem]:text-is('Let scans update this again')")
    page.wait_for_selector("#cell-menu", state="hidden")
    page.wait_for_selector(f"{cell}:not(.corrected)")
    page.wait_for_selector("#cell-reset", state="hidden")
    assert stored(site, site.ids.ml)["edited"] == []


def test_mark_applied_records_today_and_the_button_goes(site, browser):
    page = jobs_page(site, browser)
    row = f"#grid tr[data-id='{site.ids.ready}']"
    assert page.locator("#grid button.mark-applied").count() == 2  # the two ready jobs
    page.click(f"{row} button.mark-applied")
    page.wait_for_selector(f"{row}:not(:has(button.mark-applied))")
    today = date.today().isoformat()
    assert page.inner_text(f"{row} td.c-submitted") == today
    assert (stored(site, site.ids.ready)["status"], stored(site, site.ids.ready)["submitted"]) == (
        "applied",
        today,
    )


def test_picking_a_status_in_the_table_saves_it(site, browser):
    page = jobs_page(site, browser)
    page.select_option(f"#grid tr[data-id='{site.ids.fde}'] select", "interviewing")
    page.wait_for_selector("#toast:not([hidden])")
    assert stored(site, site.ids.fde)["status"] == "interviewing"


def test_apply_sends_the_ids_picked_and_shows_the_run_until_it_ends(site, browser):
    page = jobs_page(site, browser)
    ids = site.ids
    page.check(f"#grid input[data-id='{ids.ml}']")
    page.check(f"#grid input[data-id='{ids.fde}']")
    assert page.inner_text("#apply-selected") == "Apply to 2 jobs"
    page.check(f"#grid input[data-id='{ids.ready}']")  # ticked to remove: only new jobs are built
    assert page.inner_text("#apply-selected") == "Apply to 2 jobs"
    assert page.inner_text("#remove-selected") == "Remove 3 jobs"
    page.click("#apply-selected")
    page.wait_for_selector("#apply-dialog", state="visible")
    assert page.inner_text("#apply-title") == "Build 2 application packets"
    page.click("#apply-cancel")  # Cancel: nothing starts
    page.wait_for_selector("#apply-dialog", state="hidden")
    assert site.launch.calls == [] and site.ws.runs.snapshot() == []
    site.launch.release.clear()  # hold the run so the page can show it building
    page.click("#apply-selected")
    page.click("#apply-go")
    page.wait_for_selector(f"#grid tr[data-id='{ids.ml}'] .badge")
    words = {page.inner_text(f"#grid tr[data-id='{i}'] .badge") for i in (ids.ml, ids.fde)}
    assert words <= {"Queued", "Starting…"}  # FakeLaunch reports no step: the row says so
    in_rank = [str(i) for i in ranked_ids(site) if i in (ids.ml, ids.fde)]
    tail = ["--db", str(site.db_path), "--llm", "claude"]
    wait_for(lambda: site.launch.calls)  # the run starts in its own thread
    assert site.launch.calls == [["apply", *in_rank, *tail]]
    assert page.is_disabled("#apply-selected")  # the picked jobs are building
    site.launch.release.set()
    page.wait_for_selector(f"#grid tr[data-id='{ids.ml}'] .badge", state="detached", timeout=10000)
    page.click(f"#grid tr[data-id='{ids.fde2}'] button.apply")  # one row's own Apply
    page.check("#apply-essays")  # this run drafts the essays too
    page.click("#apply-go")
    wait_for(lambda: len(site.launch.calls) == 2)
    assert site.launch.calls[-1] == ["apply", str(ids.fde2), *tail, "--essays"]


def test_a_ready_packet_is_rebuilt_from_its_row_with_the_options_picked(site, browser):
    site.ws.apply_args = [*site.ws.apply_args, "--essays"]  # the server drafts essays by default
    page = jobs_page(site, browser)
    row = f"#grid tr[data-id='{site.ids.ready}']"
    assert page.query_selector(f"{row} button.apply") is None  # built: Rebuild, not Apply
    page.click(f"{row} button.rebuild")
    page.wait_for_selector("#apply-dialog", state="visible")
    assert page.inner_text("#apply-title") == "Rebuild an application packet"
    assert "old- folder" in page.inner_text("#apply-note")
    assert page.is_checked("#apply-essays") and not page.is_checked("#apply-optional-letters")
    page.uncheck("#apply-essays")
    page.check("#apply-optional-letters")
    page.click("#apply-go")
    wait_for(lambda: site.launch.calls)
    tail = ["--db", str(site.db_path), "--llm", "claude", "--optional-letters"]
    assert site.launch.calls == [["apply", str(site.ids.ready), "--rebuild", *tail]]


def test_ticked_ready_packets_are_rebuilt_together(site, browser):
    with JobDB(site.db_path) as db:
        db.edit(site.ids.fde, date.today().isoformat(), status="ready")
    page = jobs_page(site, browser)
    page.check(f"#grid input[data-id='{site.ids.ml}']")  # new: Apply builds it, not Rebuild
    assert page.is_hidden("#rebuild-selected")
    page.check(f"#grid input[data-id='{site.ids.ready}']")
    page.check(f"#grid input[data-id='{site.ids.fde}']")
    assert page.inner_text("#rebuild-selected") == "Rebuild 2 jobs"
    assert page.inner_text("#apply-selected") == "Apply to 1 job"
    page.click("#rebuild-selected")
    page.wait_for_selector("#apply-dialog", state="visible")
    assert page.inner_text("#apply-title") == "Rebuild 2 application packets"
    page.click("#apply-go")
    wait_for(lambda: site.launch.calls)
    in_rank = [str(i) for i in ranked_ids(site) if i in (site.ids.ready, site.ids.fde)]
    tail = ["--db", str(site.db_path), "--llm", "claude"]
    assert site.launch.calls == [["apply", *in_rank, "--rebuild", *tail]]


def test_the_rebuild_dialog_can_redraft_only_the_essays(site, browser):
    page = jobs_page(site, browser)
    page.click(f"#grid tr[data-id='{site.ids.fde}'] button.apply")
    page.wait_for_selector("#apply-dialog", state="visible")
    assert page.is_hidden("#apply-essays-only")  # nothing built yet to redraft
    page.click("#apply-cancel")
    page.click(f"#grid tr[data-id='{site.ids.ready}'] button.rebuild")
    page.check("#apply-essays-only")
    assert page.is_disabled("#apply-essays") and page.is_disabled("#apply-optional-letters")
    assert page.inner_text("#apply-go") == "Redraft essays"
    page.click("#apply-go")
    wait_for(lambda: site.launch.calls)
    tail = ["--db", str(site.db_path), "--llm", "claude"]
    assert site.launch.calls == [["apply", str(site.ids.ready), "--essays-only", *tail]]


def test_a_run_that_asks_waits_for_your_answers_in_a_dialog(site, browser):
    seen = []
    site.launch.during = asking(seen, job=site.ids.ml)
    page = jobs_page(site, browser)
    page.click(f"#grid tr[data-id='{site.ids.ml}'] button.apply")
    page.click("#apply-go")
    button = f"#grid tr[data-id='{site.ids.ml}'] button.answer"
    page.wait_for_selector(button, timeout=30000)  # the page polls every 2 s; slow under load
    assert page.is_hidden("#questions-dialog")  # it waits for you to press the button
    page.click(button)
    page.wait_for_selector("#questions-dialog", state="visible")
    assert "questions about your resume" in page.inner_text("#questions-title")
    assert "Did you lead it?" in page.inner_text("#questions-list")
    page.fill("#question-0", "Yes, four of us")
    page.click("#questions-send")
    page.wait_for_selector("#questions-dialog", state="hidden")
    assert site.ws.runs.wait_idle(30)
    assert seen == [["Yes, four of us", ""]]


def test_a_built_packet_is_reviewed_revised_and_downloaded_from_a_dialog(site, browser):
    packet(site)
    page = jobs_page(site, browser)
    page.click(f"#grid tr[data-id='{site.ids.ready}'] button.review")
    page.wait_for_selector("#review-dialog", state="visible")
    assert "Built agents at Acme." in page.inner_text("#review-preview")
    assert "check the dates" in page.inner_text("#review-checks")
    assert page.get_attribute("#review-zip", "href") is None  # not approved: no download
    assert page.get_attribute("#review-zip", "aria-disabled") == "true"
    page.click("#review-approve")
    page.wait_for_function("() => document.querySelector('#review-zip').hasAttribute('href')")
    href = page.get_attribute("#review-zip", "href")
    assert href == f"/api/review/{site.ids.ready}/packet.zip"
    page.click("#review-tabs button[data-piece='letter']")
    assert "Dear Acme," in page.inner_text("#review-preview")
    letter = site.applications / "4_Acme_AI" / "4_Acme_AI_Cover_Letter.docx"

    def revising(folder):  # the revise run: keeps the letter it replaces, writes the new one
        from test_apply_build import write_docx

        from job_pipeline import progress

        kept = letter.parent / apply.REVISIONS
        kept.mkdir()
        os.replace(letter, kept / f"1-{letter.name}")
        write_docx(letter, ["Dear Acme,", "Warmer opening."])
        progress.FileProgress(folder).finished(site.ids.ready, "revised", "")

    site.launch.during = revising
    page.fill("#review-request", "Warmer opening")
    page.click("#review-revise")
    wait_for(lambda: site.launch.calls)
    assert site.launch.calls[-1][:4] == [
        "revise", str(site.ids.ready), "letter", "--request=Warmer opening"
    ]  # fmt: skip
    page.wait_for_function(
        "() => document.querySelector('#review-preview').innerText.includes('Warmer opening.')",
        timeout=30000,  # the page polls every 2 s; slow under load
    )
    page.once("dialog", lambda d: d.accept())  # the confirm: the change is discarded
    page.click("#review-undo")
    page.wait_for_function(
        "() => document.querySelector('#review-preview').innerText.includes('I want to [why].')",
        timeout=30000,
    )
    assert "Warmer opening." not in page.inner_text("#review-preview")
    assert "Put back your cover letter" in page.inner_text("#review-busy")
    assert page.is_hidden("#review-undo")  # nothing earlier is left to go back to
    page.click("#review-done")
    page.wait_for_selector("#review-dialog", state="hidden")


@pytest.mark.parametrize("size", [(1440, 900), (1100, 620), (390, 800)])
def test_the_reviews_lower_sections_never_overlap_or_hide_its_buttons(site, browser, size):
    packet(site)
    page = jobs_page(site, browser)
    page.click(f"#grid tr[data-id='{site.ids.ready}'] button.review")
    page.wait_for_selector("#review-dialog", state="visible")
    page.set_viewport_size({"width": size[0], "height": size[1]})
    for summary in page.query_selector_all("#review-packet summary"):
        summary.click()
    found = page.evaluate(
        """() => {
          const box = (s) => document.querySelector(s).getBoundingClientRect();
          const text = document.querySelector("#review-packet-text");
          const dialog = box("#review-dialog");
          return {
            clipped: text.scrollHeight - text.clientHeight,
            order: ["#review-packet-text", "#packet-revise-form", ".review-actions"]
              .map(box).every((b, i, all) => !i || i === 2 || b.top >= all[i - 1].bottom),
            wide: document.querySelector(".review").scrollWidth
              - document.querySelector(".review").clientWidth,
            footer: ["#review-approve", "#review-zip"]
              .every((s) => box(s).top >= dialog.top && box(s).bottom <= dialog.bottom),
          };
        }"""
    )
    assert found["clipped"] <= 0  # the plain text is whole, not a sliver of its first line
    assert found["order"]
    assert found["wide"] <= 0
    if size[0] > 760:  # a phone scrolls the whole review instead
        assert found["footer"]  # approving and downloading stay in view


def test_the_review_keeps_the_pdf_being_read_until_its_document_changes(site, browser):
    """A real browser loads a frame again whenever it is put back in the page, losing the
    reader's place. Headless browsers may have no PDF viewer, so each PDF the server sends is
    shown as a tall page saying how many pages it has, which scrolls like the viewer."""
    from pypdf import PdfReader
    from test_apply_build import write_docx
    from test_pages import write_pdf

    folder = packet(site, answers=False)
    resume = folder / "4_Acme_AI_Resume.docx"
    letter_may_finish = threading.Event()
    versions = []  # each version of the resume rendered: the nth has n pages

    letters = []  # each version of the letter rendered: the nth has 8 + n pages

    def export(src, out):
        if src.read_bytes() == resume.read_bytes():
            versions.append(src)
            return write_pdf(out / "rendered.pdf", len(versions))
        letters.append(src)
        return write_pdf(out / "rendered.pdf", 8 + len(letters))

    with_pdfs(site, {"Fake": export})
    make_pdf = site.ws.previews.pdf

    def pdf(docx):
        # Held here, not in export: renders run one at a time, so a letter held while it
        # renders would keep the resume waiting whenever its request came first.
        if docx.name != resume.name:
            letter_may_finish.wait(30)
        return make_pdf(docx)

    site.ws.previews.pdf = pdf
    page = jobs_page(site, browser)
    loads = []

    def show(route):
        path = re.split("[?#]", route.request.url)[0]
        loads.append(path.rsplit("/", 1)[1])
        pages = len(PdfReader(io.BytesIO(route.fetch().body())).pages)
        body = f"<body style='height: 5000px'>pages: {pages}</body>"
        route.fulfill(status=200, content_type="text/html", body=body)

    page.route(re.compile(r"/api/review/\d+/(resume|letter)\.pdf"), show)

    def wait_for_pdf(pages):
        page.wait_for_function(
            "text => { const f = document.querySelector('#review-preview iframe');"
            " return f?.contentDocument?.body?.textContent === text; }",
            arg=f"pages: {pages}",
            timeout=30000,
        )

    scrolled = "document.querySelector('#review-preview iframe').contentWindow.scrollY"
    try:
        page.click(f"#grid tr[data-id='{site.ids.ready}'] button.review")
        wait_for_pdf(1)
        assert page.is_disabled("#review-with-pdfs")  # the letter's PDF isn't ready
        page.evaluate(
            "document.querySelector('#review-preview iframe').contentWindow.scrollTo(0, 700)"
        )
    finally:
        letter_may_finish.set()
    page.wait_for_function("() => !document.querySelector('#review-with-pdfs').disabled")
    page.click("#review-approve")
    page.wait_for_function("() => document.querySelector('#review-zip').hasAttribute('href')")
    page.wait_for_timeout(300)  # a frame put back would have loaded by now
    assert loads == ["resume.pdf"]
    assert page.evaluate(scrolled) == 700

    # The letter changes and the review reloads: the resume stays where it was being read.
    letter = folder / "4_Acme_AI_Cover_Letter.docx"
    first_letter = letter.read_bytes()
    write_docx(letter, ["Dear Acme,", "Warmer opening."])
    page.evaluate("reloadReview()")
    wait_for(lambda: len(letters) == 2)
    page.wait_for_function("() => !document.querySelector('#review-with-pdfs').disabled")
    page.wait_for_timeout(300)
    assert loads == ["resume.pdf"]
    assert page.evaluate(scrolled) == 700
    page.click("#review-tabs button[data-piece='letter']")
    wait_for_pdf(10)
    letter.write_bytes(first_letter)  # put back, as an undo does
    page.evaluate("reloadReview()")
    wait_for_pdf(9)
    page.click("#review-tabs button[data-piece='resume']")
    wait_for_pdf(1)
    del loads[1:]

    page.click("#review-tabs button[data-piece='letter']")
    wait_for_pdf(9)
    page.click("#review-tabs button[data-piece='resume']")
    wait_for_pdf(1)
    write_docx(resume, ["Jane Doe", "Shorter now."])  # a revision
    page.evaluate("reloadReview()")
    wait_for_pdf(2)
    assert loads == ["resume.pdf", "letter.pdf", "resume.pdf", "resume.pdf"]


def test_a_document_edited_by_hand_replaces_the_packets_from_the_review(site, browser, tmp_path):
    from test_apply_build import write_docx

    folder = packet(site)
    with_pdfs(site)
    edited = tmp_path / "My edit.docx"
    write_docx(edited, ["Jane Doe", "Edited by hand"])
    page = jobs_page(site, browser)
    page.click(f"#grid tr[data-id='{site.ids.ready}'] button.review")
    page.wait_for_selector("iframe.review-pdf")
    before = page.get_attribute("iframe.review-pdf", "src")
    page.set_input_files("#review-replace-file", edited)
    page.wait_for_selector("#review-busy:has-text('Replaced your resume with My edit.docx.')")
    page.wait_for_function(
        "(old) => document.querySelector('iframe.review-pdf')?.getAttribute('src') !== old"
        " && document.querySelector('iframe.review-pdf')",
        arg=before,
    )  # the new version's PDF
    assert (folder / "4_Acme_AI_Resume.docx").read_bytes() == edited.read_bytes()
    assert page.is_visible("#review-undo")
    page.click("#review-tabs button[data-piece='answers']")
    assert page.is_hidden("#review-replace")


def test_a_requirement_the_build_missed_is_added_from_the_review(site, browser):
    packet(site, letter=False, answers=False)
    page = jobs_page(site, browser)
    page.click(f"#grid tr[data-id='{site.ids.ready}'] button.review")
    page.wait_for_selector("#review-add", state="visible")
    assert "Found another application requirement?" in page.inner_text("#review-add")
    assert page.locator("#review-add-piece option").all_inner_texts() == [
        "Cover letter", "Essay answers", "References"
    ]  # fmt: skip
    page.select_option("#review-add-piece", "answers")
    assert page.inner_text("#review-add-details-label") == "Paste the form's essay questions"
    page.fill("#review-add-details", "Why Acme?\n\nWhat would you build first?")
    page.click("#review-add-submit")
    wait_for(lambda: site.launch.calls)
    assert site.launch.calls[-1][:5] == [
        "revise", str(site.ids.ready), "answers", "--add",
        "--request=Why Acme?\n\nWhat would you build first?",
    ]  # fmt: skip


def test_the_review_draws_a_word_document_as_pages_with_its_tab_stops(site, browser):
    """A real browser lays the page out: a right tab stop puts the dates at the stop, and a
    document longer than a page goes onto a second sheet."""
    import zipfile

    from test_apply_build import CONTENT_TYPES, RELS, W

    folder = packet(site, letter=False, answers=False)
    line = (
        '<w:p><w:pPr><w:tabs><w:tab w:val="right" w:pos="9360"/></w:tabs></w:pPr>'
        "<w:r><w:t>Acme, Boston</w:t><w:tab/><w:t>06/2026 - Present</w:t></w:r></w:p>"
    )
    with zipfile.ZipFile(folder / "4_Acme_AI_Resume.docx", "w") as z:
        z.writestr("[Content_Types].xml", CONTENT_TYPES)
        z.writestr("_rels/.rels", RELS)
        body = f"<w:body>{line * 80}</w:body>"
        z.writestr("word/document.xml", f'<?xml version="1.0"?><w:document {W}>{body}</w:document>')
    page = jobs_page(site, browser)
    page.click(f"#grid tr[data-id='{site.ids.ready}'] button.review")
    page.wait_for_selector("#review-preview .doc-sheet")
    assert page.locator("#review-preview .doc-sheet").count() == 2
    # where the dates end, from the left margin, in the page's own (unscaled) points
    end = page.evaluate(
        """() => {
            const body = document.querySelector("#review-preview .doc-body");
            const pages = document.querySelector("#review-preview .doc-pages");
            const scale = pages.getBoundingClientRect().width / pages.offsetWidth;
            const dates = body.querySelectorAll(".doc-seg")[1];
            const px = (dates.getBoundingClientRect().right - body.getBoundingClientRect().left);
            return px / scale * 3 / 4;
        }"""
    )
    assert abs(end - 468) < 2  # the stop at 9360 twips
    sheet = "#review-preview .doc-sheet"
    color = page.eval_on_selector(sheet, "s => getComputedStyle(s).backgroundColor")
    assert color == "rgb(255, 255, 255)"


def test_a_title_that_looks_like_html_is_shown_as_text(site, browser):
    title = '<img src=x onerror="window.injected = 1"><b>Bold</b> Engineer'
    with JobDB(site.db_path) as db:
        hostile = insert(db, title=title, url="javascript:window.injected = 2", notes=title)
    page = jobs_page(site, browser)
    row = f"#grid tr[data-id='{hostile}']"
    assert page.inner_text(f"{row} td.c-title") == title
    assert page.inner_text(f"{row} td.c-notes") == title
    assert page.locator("#grid img, #grid b").count() == 0
    assert page.locator(f"{row} a").count() == 0  # not a web link: never a link
    page.click(f"{row} td.c-notes")
    assert page.inner_text("#cell-value") == title
    assert page.locator(".formula-bar img").count() == 0
    assert page.evaluate("() => window.injected") is None


def test_review_opens_the_packet_with_its_files_to_download_and_the_posting_link(site, browser):
    """A built packet's Review (the table's Open): each file is a download link from the
    server, and the posting opens in a new tab, here answered locally, never the real site."""
    packet(site)
    page = jobs_page(site, browser)
    page.context.route(
        "https://example.com/**",
        lambda route: route.fulfill(status=200, content_type="text/html", body="<p>posting</p>"),
    )
    page.click(f"#grid tr[data-id='{site.ids.ready}'] button.review")
    page.wait_for_selector("#review-dialog", state="visible")
    assert page.inner_text("#review-title") == f"#{site.ids.ready} Acme — AI Engineer"
    files = {}
    for piece, name in (("resume", "4_Acme_AI_Resume.docx"), ("answers", "answers.md")):
        page.click(f"#review-tabs button[data-piece='{piece}']")
        assert page.get_attribute("#review-file", "download") == name
        files[name] = page.get_attribute("#review-file", "href")
        assert files[name] == f"/api/packet/{site.ids.ready}/{name}"
    got = page.request.get(f"http://127.0.0.1:{site.port}{files['answers.md']}")
    assert got.ok and got.body() == (site.applications / "4_Acme_AI" / "answers.md").read_bytes()
    assert page.get_attribute("#review-link", "target") == "_blank"
    with page.expect_popup() as opened:
        page.click("#review-link")
    posting = opened.value
    posting.wait_for_load_state()
    assert posting.url == "https://example.com/AI-Engineer"
    assert posting.inner_text("p") == "posting"  # the stand-in page, not example.com's own
    assert page.is_visible("#review-dialog")  # the review stays open behind it


def test_add_job_saves_a_job_from_the_dialog_and_shows_its_new_row(site, browser):
    page = jobs_page(site, browser)
    before = set(row_ids(page))
    page.click("#add-job")
    page.wait_for_selector("#add-job-dialog", state="visible")
    page.fill("#add-company", "Manual Co")
    page.fill("#add-title", "Applied AI Engineer")
    page.fill("#add-url", "https://example.com/jobs/99")
    page.click("#add-job-save")
    page.wait_for_selector("#add-job-dialog", state="hidden")
    page.wait_for_function("n => document.querySelectorAll('#grid tbody tr[data-id]').length > n",
                           arg=len(before))  # fmt: skip
    (added,) = set(row_ids(page)) - before
    row = f"#grid tr[data-id='{added}']"
    assert page.inner_text(f"{row} td.c-company") == "Manual Co"
    assert page.inner_text(f"{row} td.c-title") == "Applied AI Engineer"
    assert page.get_attribute(f"{row} td.c-title a", "href") == "https://example.com/jobs/99"
    assert page.inner_text("#toast") == f"Added #{added}"
    assert (stored(site, added)["company"], stored(site, added)["url"]) == (
        "Manual Co", "https://example.com/jobs/99")  # fmt: skip


def test_add_job_shows_the_servers_refusal_in_the_dialog_and_adds_nothing(site, browser):
    page = jobs_page(site, browser)
    page.click("#add-job")
    page.fill("#add-company", "   ")  # filled in, so the form sends it, but blank to the server
    page.fill("#add-title", "Applied AI Engineer")
    page.click("#add-job-save")
    page.wait_for_selector("#add-job-error:not([hidden])")
    assert page.inner_text("#add-job-error") == (
        "Couldn't add this job: title and company are required"
    )
    assert page.is_visible("#add-job-dialog") and page.is_enabled("#add-job-save")
    assert len(ranked_ids(site)) == 6
    page.click("#add-job-cancel")
    page.wait_for_selector("#add-job-dialog", state="hidden")
    assert len(row_ids(page)) == 6


def chip_texts(page) -> list[str]:
    return page.eval_on_selector_all("#status-chips button", "bs => bs.map(b => b.textContent)")


def test_the_status_picker_saves_the_status_and_updates_the_chips(site, browser):
    page = jobs_page(site, browser)
    picker = f"#grid tr[data-id='{site.ids.fde}'] select.status-picker"
    with page.expect_response(lambda r: r.url.endswith("/api/update")) as answered:
        page.select_option(picker, "interviewing")
    assert answered.value.status == 200
    assert answered.value.request.post_data_json == {"id": site.ids.fde, "status": "interviewing"}
    page.wait_for_function("() => [...document.querySelectorAll('#status-chips button')]"
                           ".some(b => b.textContent === 'interviewing 1')")  # fmt: skip
    assert chip_texts(page) == ["All 6", "new 2", "ready 2", "applied 1", "interviewing 1"]
    assert page.input_value(picker) == "interviewing"
    assert stored(site, site.ids.fde)["status"] == "interviewing"


def test_a_status_the_server_refuses_puts_the_old_one_back_and_says_why(site, browser):
    page = jobs_page(site, browser)
    with JobDB(site.db_path) as db, db.write():  # gone from the server since the page loaded
        db.conn.execute("DELETE FROM jobs WHERE id = ?", (site.ids.fde,))
    picker = f"#grid tr[data-id='{site.ids.fde}'] select.status-picker"
    with page.expect_response(lambda r: r.url.endswith("/api/update")) as answered:
        page.select_option(picker, "interviewing")
    assert answered.value.status == 404
    page.wait_for_selector("#banner:not([hidden])")
    assert page.inner_text("#banner-text").startswith(f"Couldn't update #{site.ids.fde}: ")
    assert page.input_value(picker) == "new"
    assert chip_texts(page) == ["All 6", "new 3", "ready 2", "applied 1"]


CUSTOM_STATUSES = "() => localStorage.getItem('job-pipeline.custom-statuses')"


def picker_options(page, job_id: int) -> list[str]:
    return page.eval_on_selector_all(
        f"#grid tr[data-id='{job_id}'] select.status-picker option", "os => os.map(o => o.value)"
    )


def test_add_custom_status_saves_it_and_offers_it_on_every_row(site, browser):
    page = jobs_page(site, browser)
    fde, ml = site.ids.fde, site.ids.ml
    assert "on hold" not in picker_options(page, ml)
    page.once("dialog", lambda d: d.accept("  on hold "))
    with page.expect_response(lambda r: r.url.endswith("/api/update")) as answered:
        page.select_option(f"#grid tr[data-id='{fde}'] select.status-picker", "__custom__")
    assert answered.value.status == 200
    assert answered.value.request.post_data_json == {"id": fde, "status": "on hold"}
    page.wait_for_function("() => [...document.querySelectorAll('#status-chips button')]"
                           ".some(b => b.textContent === 'on hold 1')")  # fmt: skip
    assert chip_texts(page) == ["All 6", "new 2", "ready 2", "applied 1", "on hold 1"]
    assert stored(site, fde)["status"] == "on hold"
    assert "on hold" in picker_options(page, ml)
    # Offered for being saved in the browser, not only because a job has it now.
    with JobDB(site.db_path) as db:
        db.edit(fde, date.today().isoformat(), status="new")
    page.reload()
    page.wait_for_selector("#grid tbody tr[data-id]")
    assert chip_texts(page) == ["All 6", "new 3", "ready 2", "applied 1"]
    assert "on hold" in picker_options(page, ml)


@pytest.mark.parametrize("name", [None, "   "], ids=["dismissed", "blank"])
def test_a_custom_status_with_no_name_saves_nothing_and_puts_the_old_one_back(site, browser, name):
    page = jobs_page(site, browser)
    sent = []
    page.on("request", lambda r: sent.append(r.url) if r.url.endswith("/api/update") else None)
    page.once("dialog", lambda d: d.dismiss() if name is None else d.accept(name))
    picker = f"#grid tr[data-id='{site.ids.fde}'] select.status-picker"
    page.select_option(picker, "__custom__")
    page.wait_for_function("s => document.querySelector(s).value === 'new'", arg=picker)
    assert sent == [] and page.evaluate(CUSTOM_STATUSES) is None
    assert stored(site, site.ids.fde)["status"] == "new"
    assert chip_texts(page) == ["All 6", "new 3", "ready 2", "applied 1"]


def search(page, text: str, shows: list[int]) -> None:
    """Type into the search box and wait until the table shows just these rows, in any order
    (it redraws once typing stops)."""
    page.fill("#search", text)
    page.wait_for_function(
        "ids => [...document.querySelectorAll('#grid tbody tr[data-id]')]"
        ".map(r => Number(r.dataset.id)).sort((a, b) => a - b).join() === ids.join()",
        arg=sorted(shows),
    )


def test_the_search_box_matches_any_columns_full_text_and_clearing_it_shows_every_row(
    site, browser
):
    with JobDB(site.db_path) as db:
        far = insert(db, title="Research Engineer", locations=["Boston, MA", "Denver, CO"])
    page = jobs_page(site, browser)
    every = row_ids(page)
    where = f"#grid tr[data-id='{far}'] td.c-where"
    assert "Denver" not in page.inner_text(where)  # the cell counts the other places only
    search(page, "denver", [far])  # but the search reads them all, whatever the case
    assert page.inner_text("#status-left") == "1 of 7 jobs shown"
    search(page, "zeta", [site.ids.fde, site.ids.fde2])  # another column: the company
    search(page, "met them at a", [site.ids.ml])  # and the notes, part of a cell's text
    search(page, "no job says this", [])
    assert "No jobs match these filters." in page.inner_text("#grid tbody")
    search(page, "", every)
    assert row_ids(page) == every  # back in rank order too


def test_jobs_the_prefs_rule_out_are_hidden_until_asked_for(site, browser):
    site.ws.prefs = lambda: Prefs(filter_countries=frozenset({"US"}))
    page = jobs_page(site, browser)
    uk = f"#grid tr[data-id='{site.ids.uk}']"
    assert site.ids.uk not in row_ids(page) and len(row_ids(page)) == 5
    toggle = "#show-filtered-toggle"
    assert page.is_visible(toggle)
    assert page.inner_text(toggle) == "Show 1 job your preferences rule out"
    page.check("#show-filtered")
    page.wait_for_selector(uk)
    assert page.get_attribute(uk, "class") == "dim"
    assert page.get_attribute(uk, "title") == "Ruled out by your preferences: no location in US"
    assert len(row_ids(page)) == 6
    page.uncheck("#show-filtered")
    page.wait_for_selector(uk, state="detached")
    assert len(row_ids(page)) == 5


def test_the_show_ruled_out_toggle_is_hidden_when_the_prefs_rule_nothing_out(site, browser):
    page = jobs_page(site, browser)
    assert page.is_hidden("#show-filtered-toggle") and len(row_ids(page)) == 6


# --- the Interview Prep tab in a browser: a redraw keeps what is being typed ---


def interviews_page(site, browser):
    """The page open on Interview Prep, with two tracked jobs; the first has two upcoming
    interviews (returned as their ids)."""
    first, second = site.ids.ml, site.ids.fde
    for job_id in (first, second):
        post(site, "/api/interviews/stage", {"job_id": job_id, "stage": "applied"})
    upcoming = [
        post(site, "/api/interviews/upcoming", {"job_id": first, "scheduled_at": at})[2][
            "interview"
        ]["id"]
        for at in ("2026-12-20T14:30", "2026-12-21T09:00")
    ]
    page = jobs_page(site, browser)
    page.click("#tab-btn-interviews")
    page.wait_for_selector(interview_card(second))
    return page, first, second, upcoming


def interview_card(job_id: int) -> str:
    return f"#interview-list article[data-id='{job_id}']"


def start_notes(page, form: str, text: str) -> None:
    """Open the section holding form and type text in its Notes, leaving the caret after its
    first letter."""
    page.locator(form).locator("xpath=ancestor::details/summary").click()
    page.click(f"{form} textarea")
    page.keyboard.type(text)
    # not with the Home key, which doesn't always move the caret on macOS
    page.locator(f"{form} textarea").evaluate("box => box.setSelectionRange(1, 1)")


def test_a_prep_arriving_keeps_half_typed_interview_forms(site, browser):
    page, first, second, _ = interviews_page(site, browser)
    held = []
    page.route("**/api/interviews/prep", lambda route: held.append(route))
    page.click(f"{interview_card(first)} .prep-generate")
    form = f"{interview_card(first)} form.log-prior"
    other = f"{interview_card(second)} form.new-upcoming"
    start_notes(page, other, "Ask for Grace")
    start_notes(page, form, "Went well")
    prep = {"questions": [{"question": "Why us?"}], "advice": [], "generated_at": "2026-12-01"}
    held[0].fulfill(json={"prep": prep})
    page.wait_for_selector(f"{interview_card(first)} .prep-question")
    page.keyboard.type("+")  # still in the box, at the same place
    assert page.input_value(f"{form} textarea") == "W+ent well"
    assert page.is_visible(f"{form} textarea")
    assert page.input_value(f"{other} textarea") == "Ask for Grace"
    assert page.is_visible(f"{other} textarea")


def test_a_stage_change_and_refresh_keep_half_typed_interview_forms(site, browser):
    page, first, second, (early, late) = interviews_page(site, browser)
    page.click(f"{interview_card(first)} [data-interview='{early}'] button.edit-upcoming")
    edit = f"{interview_card(first)} form.edit-upcoming"
    page.fill(f"{edit} textarea", "Bring slides")
    form = f"{interview_card(first)} form.log-prior"
    start_notes(page, form, "Went well")
    page.select_option("#interview-track-job", str(site.ids.ready))
    page.select_option("#interview-track-stage", "offer")
    # another interview of the job moves ahead of the one being edited
    moved = {"id": late, "scheduled_at": "2026-12-01T09:00"}
    assert post(site, "/api/interviews/upcoming/edit", moved)[0] == 200
    picker = f"{interview_card(second)} select.stage-picker"
    page.focus(picker)
    page.select_option(picker, "offer")
    page.wait_for_selector(f"{interview_card(first)} li:first-child[data-interview='{late}']")
    assert page.input_value(picker) == "offer"
    assert page.evaluate("s => document.activeElement === document.querySelector(s)", picker)
    for _ in range(2):  # after the stage change, then after Refresh
        assert page.input_value(f"{edit} textarea") == "Bring slides"
        assert page.input_value(f"{form} textarea") == "Went well"
        assert page.is_visible(f"{form} textarea")
        assert page.input_value("#interview-track-job") == str(site.ids.ready)
        assert page.input_value("#interview-track-stage") == "offer"
        later = {"id": late, "scheduled_at": "2026-12-25T09:00"}
        assert post(site, "/api/interviews/upcoming/edit", later)[0] == 200
        page.click("#interviews-refresh")
        page.wait_for_selector(f"{interview_card(first)} li:last-child[data-interview='{late}']")


def test_saving_an_interview_form_clears_only_that_form(site, browser):
    page, first, _, (early, _) = interviews_page(site, browser)
    edit_button = f"{interview_card(first)} [data-interview='{early}'] button.edit-upcoming"
    page.click(edit_button)
    edit = f"{interview_card(first)} form.edit-upcoming"
    page.fill(f"{edit} textarea", "Bring slides")
    form = f"{interview_card(first)} form.log-prior"
    start_notes(page, form, "Went well")
    page.fill(f"{form} [data-field='occurred_at']", "2026-12-10")
    page.click(f"{form} button[type='submit']")
    page.wait_for_selector(f"{interview_card(first)} .interview-history li")
    assert page.input_value(f"{form} textarea") == ""
    assert page.is_hidden(f"{form} textarea")
    new = f"{interview_card(first)} form.new-upcoming"
    start_notes(page, new, "Panel")
    page.fill(f"{new} [data-field='scheduled_at']", "2026-12-28T10:00")
    page.click(f"{new} button[type='submit']")
    page.wait_for_selector(f"{interview_card(first)} .interview-upcoming li:nth-child(3)")
    assert page.input_value(f"{new} textarea") == ""
    assert page.input_value(f"{edit} textarea") == "Bring slides"  # still being edited
    page.click(f"{edit} button[type='submit']")
    page.wait_for_selector(edit, state="detached")
    page.click(edit_button)
    assert page.input_value(f"{edit} textarea") == "Bring slides"  # as saved
    page.fill(f"{edit} textarea", "Never mind")
    page.click(f"{edit} button.cancel")
    page.click(edit_button)
    assert page.input_value(f"{edit} textarea") == "Bring slides"


# --- the Companies tab in a browser: its wiring to Jobs and the server, and its layout ---


def companies_page(site, browser):
    """The page on a set-up profile whose companies are Acme and Zeta, open on Companies."""
    set_up_profile(site)  # first: it answers the companies question too
    list_companies(site)
    page = open_page(browser, site)
    page.wait_for_selector("#grid tbody tr[data-id]")
    page.click("#tab-btn-companies")
    page.wait_for_selector("#company-list tr[data-company='acme']")
    assert shown_tabs(page) == ["tab-companies"]
    return page


def shown_job_ids(page) -> list[int]:
    page.click("#tab-btn-jobs")
    return row_ids(page)


def test_unticking_a_company_hides_its_jobs_from_jobs_and_ticking_it_brings_them_back(
    site, browser
):
    page = companies_page(site, browser)
    zeta = [site.ids.fde, site.ids.fde2]
    box = "#company-list tr[data-company='zeta'] input[type=checkbox]"
    assert page.is_checked(box)
    page.uncheck(box)
    page.wait_for_selector("#company-list tr[data-company='zeta'].dim")
    page.click("#tab-btn-jobs")
    page.wait_for_selector(f"#grid tr[data-id='{zeta[0]}']", state="detached")
    assert not set(zeta) & set(row_ids(page))
    assert set(row_ids(page)) == set(ranked_ids(site)) and len(ranked_ids(site)) == 4
    page.click("#tab-btn-companies")
    page.check(box)
    page.wait_for_selector("#company-list tr[data-company='zeta']:not(.dim)")
    page.click("#tab-btn-jobs")
    page.wait_for_selector(f"#grid tr[data-id='{zeta[0]}']")
    assert set(zeta) <= set(row_ids(page)) and len(row_ids(page)) == 6


def test_saving_companies_on_the_profile_undoes_nothing_done_on_the_companies_tab(site, browser):
    set_up_profile(site)
    list_companies(site, company("Acme"), company("Globex"), company("Zeta"))
    page, second = open_page(browser, site), open_page(browser, site)
    for tab in (page, second):
        tab.wait_for_selector("#grid tbody tr[data-id]")

    def edit(tab) -> None:
        tab.click("#account-button")
        tab.click("#menu-profile")
        tab.click("#edit-companies")
        tab.wait_for_selector(".summary-editor .company-list")

    def save(tab) -> None:
        with tab.expect_response(lambda r: r.url.endswith("/api/onboarding/answer")) as saved:
            tab.click("#survey-next")
        assert saved.value.status == 200
        tab.wait_for_selector(".summary-editor", state="detached")

    edit(second)  # it shows all three, ticked, from before the changes below
    page.click("#tab-btn-companies")
    page.uncheck("#company-list tr[data-company='zeta'] input[type=checkbox]")
    page.wait_for_selector("#company-list tr[data-company='zeta'].dim")
    post(site, "/api/companies/remove", {"name": "Acme"})
    post(site, "/api/companies/add", {"name": "Initech"})
    left = {"Globex": True, "Zeta": False, "Initech": True}
    edit(page)
    assert "Acme" not in page.inner_text(".summary-editor .company-list")  # as it is now
    save(page)
    assert {c["name"]: c["selected"] for c in saved_companies(site)} == left
    second.fill("#survey-company", "Hooli")
    save(second)
    assert {c["name"]: c["selected"] for c in saved_companies(site)} == left | {"Hooli": True}


def test_a_note_typed_on_a_company_is_still_there_after_a_reload(site, browser):
    page = companies_page(site, browser)
    note = "Met their recruiter at the fair; ask about the FDE team."
    box = "#company-list textarea[aria-label='Notes on Acme']"
    with page.expect_response(lambda r: r.url.endswith("/api/companies/notes")):
        page.fill(box, note)
        page.press(box, "Tab")  # leaving the box saves it
    page.reload()
    page.wait_for_selector("#grid tbody tr[data-id]")
    page.click("#tab-btn-companies")
    # Waited for, not read once: on a busy machine the box can be read before the list it
    # was drawn from is the one the server gave after the save. A lost note still times out.
    page.wait_for_function(
        "([box, note]) => document.querySelector(box)?.value === note", arg=[box, note]
    )
    assert page.input_value("#company-list textarea[aria-label='Notes on Zeta']") == ""


def company_head(key: str) -> str:
    return f"#company-grid th[data-key='{key}']"


def company_widths(site) -> dict:
    """The Companies table's widths as the server keeps them."""
    return ColumnPrefs(site.onboarding).company_widths()


def test_dragging_a_companies_columns_edge_resizes_it_and_is_remembered(site, browser):
    page = companies_page(site, browser)
    was = size_of(page, company_head("company"))["width"]
    drag_edge(page, f"{company_head('company')} .col-resize", dx=80)

    def resized():
        for cell in (company_head("company"), "#company-list tr[data-company='acme'] td.c-title"):
            assert size_of(page, cell)["width"] == pytest.approx(was + 80, abs=2)

    resized()
    wait_for(lambda: set(company_widths(site)) == {"company"})
    assert "widths" not in saved_layout(site)  # the Jobs table has a Company column too
    page.reload()
    page.wait_for_selector("#grid tbody tr[data-id]")
    page.click("#tab-btn-companies")
    page.wait_for_selector("#company-list tr[data-company='acme']")
    resized()


def test_double_clicking_a_companies_columns_edge_fits_it_to_its_contents(site, browser):
    page = companies_page(site, browser)
    edge = f"{company_head('company')} .col-resize"
    drag_edge(page, edge, dx=200)
    wide = size_of(page, company_head("company"))["width"]
    page.dblclick(edge)
    fitted = size_of(page, company_head("company"))["width"]
    assert fitted < wide
    cut = page.eval_on_selector_all(
        "#company-list td.c-title",
        "tds => tds.filter(t => t.scrollWidth > t.clientWidth).length",
    )
    assert cut == 0  # every name shows whole
    page.focus(edge)
    page.keyboard.press("ArrowRight")
    assert size_of(page, company_head("company"))["width"] == pytest.approx(fitted + 10, abs=2)


def test_the_companies_header_does_not_cover_the_first_row(site, browser):
    page = companies_page(site, browser)
    # Waited for, not read once: the list can still be laying out (or redrawing on a poll) on
    # a busy machine. A header that covers the row for good still fails at the timeout.
    page.wait_for_function(
        """() => {
            const head = document.querySelector('#company-grid thead tr.heads');
            const cell = document.querySelector('#company-list tr td.c-title');
            if (!head || !cell) return false;
            const box = cell.getBoundingClientRect();
            if (head.getBoundingClientRect().bottom > box.top + 1) return false;
            const top = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
            return !!top && !top.closest('thead');
        }""",
        timeout=10_000,
    )


# --- the Profile tab's own AI key panel in a browser ---


def open_profile(page) -> None:
    page.click("#account-button")
    page.click("#menu-profile")
    assert shown_tabs(page) == ["tab-setup"]


def ai_key_page(site, browser):
    """The page on Profile for an account that may not use the server's AI, on a server that
    can keep the account's own key."""
    site.ws.ai = False
    site.ws.credential = accounts.Credential(site.tmp_path / "own-key", SECRET)
    page = jobs_page(site, browser)
    open_profile(page)
    page.wait_for_selector("#ai-key", state="visible")
    return page


def apply_button(site) -> str:
    return f"#grid tr[data-id='{site.ids.ml}'] button.apply"


@pytest.mark.parametrize("credential", ["none", "no secret"])
def test_the_ai_key_panel_stays_hidden_without_the_servers_secret(site, browser, credential):
    site.ws.ai = False
    if credential == "no secret":
        site.ws.credential = accounts.Credential(site.tmp_path / "own-key", None)
    page = jobs_page(site, browser)
    with page.expect_response(lambda r: r.url.endswith("/api/ai-key")):
        page.reload()  # the panel's answer has come back
    page.wait_for_selector("#grid tbody tr[data-id]")
    page.wait_for_load_state("networkidle")
    open_profile(page)
    assert page.get_attribute("#ai-key", "hidden") is not None
    assert page.is_hidden("#ai-key")
    page.click("#tab-btn-jobs")
    title = page.get_attribute(apply_button(site), "title")
    assert "isn't allowed" in title and "Profile" not in title  # no key to offer


ANTHROPIC_CARD = "#ai-providers li[data-provider='anthropic']"
KEY_INPUT = f"{ANTHROPIC_CARD} input[type='password']"
KEY_SAVE = f"{ANTHROPIC_CARD} button[type='submit']"
DISCONNECT = f"{ANTHROPIC_CARD} .ai-disconnect"


def test_with_no_ai_the_connect_panel_comes_before_the_questions(site, browser):
    page = ai_key_page(site, browser)
    assert page.inner_text("#ai-key-title") == "Connect your AI to get started"
    panel = page.locator("#ai-key").bounding_box()
    stage = page.locator("#survey-stage").bounding_box()
    assert panel["y"] < stage["y"]
    cards = page.eval_on_selector_all("#ai-providers li", "els => els.map(e => e.dataset.provider)")
    assert cards == [
        "claude",
        "anthropic",
        "openrouter",
        "copilot",
        "openai",
        "gemini",
        "deepseek",
        "groq",
        "xai",
        "mistral",
    ]
    assert page.is_visible("#ai-providers li[data-provider='openrouter'] .ai-sign-in")


def test_saving_an_ai_key_says_it_is_saved_and_never_shows_it_again(site, browser):
    page = ai_key_page(site, browser)
    assert page.inner_text(KEY_SAVE) == "Save key" and page.locator(DISCONNECT).count() == 0
    page.fill(KEY_INPUT, API_KEY)
    page.click(KEY_SAVE)
    page.wait_for_selector(DISCONNECT, state="visible")
    assert page.inner_text(KEY_SAVE) == "Replace key"
    assert "Connected: Anthropic" in page.inner_text("#ai-key-status")
    assert page.input_value(KEY_INPUT) == ""
    assert page.is_hidden("#ai-key-error") and site.ws.credential.saved()
    page.reload()
    page.wait_for_selector("#grid tbody tr[data-id]")
    open_profile(page)
    page.wait_for_selector(DISCONNECT, state="visible")
    assert page.inner_text(KEY_SAVE) == "Replace key"
    assert page.input_value(KEY_INPUT) == ""
    kept = page.evaluate(
        "() => document.documentElement.outerHTML"
        " + JSON.stringify(localStorage) + JSON.stringify(sessionStorage)"
    )
    assert API_KEY not in kept


def test_a_refused_ai_key_shows_the_servers_error_and_saves_nothing(site, browser):
    page = ai_key_page(site, browser)
    page.fill(KEY_INPUT, "hello")
    page.click(KEY_SAVE)
    page.wait_for_selector("#ai-key-error", state="visible")
    refused = post(site, "/api/ai-key", {"key": "hello", "provider": "anthropic"})[2]["error"]
    assert page.inner_text("#ai-key-error") == refused
    assert "isn't an Anthropic API key" in refused
    assert not site.ws.credential.saved()
    assert page.locator(DISCONNECT).count() == 0 and page.inner_text(KEY_SAVE) == "Save key"


def test_saving_an_ai_key_turns_apply_on_and_removing_it_turns_apply_off(site, browser):
    page = ai_key_page(site, browser)
    button = apply_button(site)
    page.click("#tab-btn-jobs")
    assert page.is_disabled(button)
    open_profile(page)
    page.fill(KEY_INPUT, API_KEY)
    page.click(KEY_SAVE)
    page.click("#tab-btn-jobs")
    page.wait_for_selector(f"{button}:not([disabled])")  # no reload
    assert page.get_attribute(button, "title") == "Build this job's application packet"
    open_profile(page)
    page.click(DISCONNECT)
    page.wait_for_selector(DISCONNECT, state="detached")
    assert page.inner_text(KEY_SAVE) == "Save key" and not site.ws.credential.saved()
    page.click("#tab-btn-jobs")
    page.wait_for_selector(f"{button}[disabled]")
    assert page.get_attribute(button, "title").startswith("Apply needs AI:")


# --- finishing the survey fills the account's prefs and applicant profile ---


def test_finishing_the_survey_writes_the_prefs_and_applicant_profile(site):
    from job_pipeline import applicant
    from job_pipeline.prefs import load_prefs

    site.ws.prefs_path = site.tmp_path / "prefs.yaml"
    site.ws.applicant_path = site.tmp_path / "applicant.yaml"
    set_up_profile(site, last=False)
    order = [o["value"] for o in onboarding.step("priorities")["options"]]
    status, _, view = post(site, "/api/onboarding/answer", {"step": "priorities", "value": order})
    assert status == 200 and view["complete"]
    assert view["profile_sync"]["written"] == ["prefs.yaml", "applicant.yaml"]
    unused = view["profile_sync"]["unused"]
    assert "Benefits" not in unused and "Team and culture" not in unused  # rank keys measure them
    assert "Career growth" not in unused  # and the growth key this
    assert unused == []  # every priority ranks by its own key
    prefs = load_prefs(site.ws.prefs_path)
    assert (prefs.home, prefs.rank, prefs.mission) == (
        "Boston, MA",
        (
            "comp",
            "location",
            "benefits",
            "growth",
            "balance",
            "mission",
            "stability",
            "culture",
            "size",
            "fit",
            "fde",
        ),  # fmt: skip
        "Climate and clean energy",
    )
    person = applicant.load(site.ws.applicant_path)
    assert (person.email, person.authorized, person.sponsorship) == ("ada@example.com", True, False)


def test_a_prefs_file_with_its_own_values_is_kept_and_the_page_is_told(site):
    site.ws.prefs_path = site.tmp_path / "prefs.yaml"
    site.ws.prefs_path.write_text("home: Arden, ME\n", encoding="utf-8")
    set_up_profile(site, last=False)
    order = [o["value"] for o in onboarding.step("priorities")["options"]]
    _, _, view = post(site, "/api/onboarding/answer", {"step": "priorities", "value": order})
    synced = view["profile_sync"]
    assert synced["held"] == ["prefs.yaml"] and synced["written"] == []
    assert {"file": "prefs.yaml", "key": "home", "old": "Arden, ME", "new": "Boston, MA",
            "conflict": True} in synced["changes"]  # fmt: skip
    assert site.ws.prefs_path.read_text(encoding="utf-8") == "home: Arden, ME\n"


def finish_with_a_kept_home(site) -> dict:
    """Finish the survey over a prefs file whose own home differs: what the save answers."""
    site.ws.prefs_path = site.tmp_path / "prefs.yaml"
    site.ws.prefs_path.write_text("# mine\nhome: Arden, ME\ncomp_band: 7000\n", encoding="utf-8")
    set_up_profile(site, last=False)
    order = [o["value"] for o in onboarding.step("priorities")["options"]]
    _, _, view = post(site, "/api/onboarding/answer", {"step": "priorities", "value": order})
    assert view["profile_sync"]["held"] == ["prefs.yaml"]
    return view


def test_using_the_answers_replaces_the_kept_values(site):
    from job_pipeline.prefs import load_prefs

    finish_with_a_kept_home(site)
    site.ws.prefs = lambda: load_prefs(site.ws.prefs_path)  # as `job-pipeline ui` reads it
    status, _, view = post(site, "/api/onboarding/use-answers", {})
    assert status == 200 and view["complete"]
    synced = view["profile_sync"]
    assert (synced["written"], synced["held"], synced["error"]) == (["prefs.yaml"], [], "")
    prefs = load_prefs(site.ws.prefs_path)
    assert (prefs.home, prefs.comp_band) == ("Boston, MA", 7000)  # the person's other keys stay
    assert "# mine" in site.ws.prefs_path.read_text(encoding="utf-8")
    assert call(site, "GET", "/api/jobs")[0] == 200  # the table ranks from the new file
    # the survey wrote it now, so a later save updates it without holding it again
    _, _, again = post(site, "/api/onboarding/skip", {"step": "cover_letter"})
    assert again["profile_sync"]["held"] == []


def test_reloading_the_profile_reports_the_kept_values_without_writing_anything(site):
    finish_with_a_kept_home(site)
    prefs_before = site.ws.prefs_path.read_text(encoding="utf-8")
    answers = site.ws.onboarding.folder / "answers.json"
    answers_before = answers.read_bytes()
    status, _, view = call(site, "GET", "/api/onboarding")
    assert status == 200 and view["complete"]
    synced = view["profile_sync"]
    assert (synced["held"], synced["written"], synced["error"]) == (["prefs.yaml"], [], "")
    assert {"file": "prefs.yaml", "key": "home", "old": "Arden, ME", "new": "Boston, MA",
            "conflict": True} in synced["changes"]  # fmt: skip
    assert site.ws.prefs_path.read_text(encoding="utf-8") == prefs_before
    assert answers.read_bytes() == answers_before  # no synced record written either


def test_a_dry_run_sync_writes_no_file_or_synced_record(site):
    site.ws.prefs_path = site.tmp_path / "prefs.yaml"
    site.ws.applicant_path = site.tmp_path / "applicant.yaml"
    set_up_profile(site)  # finished without a save route syncing it
    view = site.ws.sync_profile(site.ws.onboarding.view(), dry_run=True)
    assert view["profile_sync"]["written"] == [] and view["profile_sync"]["changes"]
    assert not site.ws.prefs_path.exists() and not site.ws.applicant_path.exists()
    assert site.ws.onboarding.synced() == {}


def test_reloading_an_unfinished_survey_reports_no_profile_sync(unfinished):
    unfinished.ws.prefs_path = unfinished.tmp_path / "prefs.yaml"
    status, _, view = call(unfinished, "GET", "/api/onboarding")
    assert status == 200 and "profile_sync" not in view
    assert not unfinished.ws.prefs_path.exists()


def test_using_the_answers_needs_the_page_token_and_a_finished_survey(unfinished):
    unfinished.ws.prefs_path = unfinished.tmp_path / "prefs.yaml"
    status, _, _ = call(unfinished, "POST", "/api/onboarding/use-answers", {})
    assert status == 403  # no page token
    status, _, body = post(unfinished, "/api/onboarding/use-answers", {})
    assert status == 409 and "finish" in body["error"]
    assert not unfinished.ws.prefs_path.exists()


def test_using_the_answers_changes_only_the_signed_in_accounts_files(accounts_site):
    paths = {}
    for email, ws in accounts_site.spaces.items():
        ws.prefs_path = ws.onboarding.folder.parent / "prefs.yaml"
        ws.prefs_path.write_text("home: Arden, ME\n", encoding="utf-8")
        set_up_profile(SimpleNamespace(onboarding=ws.onboarding.folder))
        assert ws.sync_profile(ws.onboarding.view())["profile_sync"]["held"] == ["prefs.yaml"]
        paths[email] = ws.prefs_path
    status, _, view = as_user(accounts_site, "a@example.com", "POST",
                              "/api/onboarding/use-answers", {})  # fmt: skip
    assert status == 200 and view["profile_sync"]["written"] == ["prefs.yaml"]
    assert "Boston, MA" in paths["a@example.com"].read_text(encoding="utf-8")
    assert paths["b@example.com"].read_text(encoding="utf-8") == "home: Arden, ME\n"


def test_a_failed_profile_sync_shows_a_plain_message_and_logs_the_error(site, caplog):
    site.ws.prefs_path = site.tmp_path / "prefs.yaml"
    site.ws.prefs_path.mkdir()  # a folder where the prefs file goes: it can't be read
    set_up_profile(site)
    view = site.ws.sync_profile(site.ws.onboarding.view())
    synced = view["profile_sync"]
    assert synced["error"] == "couldn't update your preferences" and synced["written"] == []
    assert server_paths(view, site.tmp_path) == []
    assert "prefs.yaml" in caplog.text


def test_an_unfinished_survey_writes_no_prefs(unfinished):
    unfinished.ws.prefs_path = unfinished.tmp_path / "prefs.yaml"
    _, _, view = post(unfinished, "/api/onboarding/answer", {"step": "personal", "value": BASICS})
    assert "profile_sync" not in view
    assert not unfinished.ws.prefs_path.exists()


def test_commute_tiers_drafted_after_the_survey_reach_the_prefs_file(site):
    from job_pipeline.prefs import load_prefs

    site.ws.prefs_path = site.tmp_path / "prefs.yaml"
    set_up_profile(site)
    post(site, "/api/onboarding/answer", {"step": "personal", "value": BASICS})  # drafts tiers
    assert load_prefs(site.ws.prefs_path).tier_of("Lowell, MA") == "B"


# --- removing a job (/api/jobs/remove) ---


def test_removing_a_job_takes_it_off_the_table_for_good(site):
    status, _, data = post(site, "/api/jobs/remove", {"id": site.ids.fde})
    assert status == 200 and data["ok"] is True and data["id"] == site.ids.fde
    assert site.ids.fde not in [j["id"] for j in data["jobs"]]
    assert site.ids.fde not in [j["id"] for j in call(site, "GET", "/api/jobs")[2]["jobs"]]
    with JobDB(site.db_path) as db:
        assert db.get(site.ids.fde)["removed"] == date.today().isoformat()
        # a scan that finds it again leaves it out
        found = Job("Zeta", "Forward Deployed Engineer", "", category="FDE")
        assert db.add([found], "2026-11-30").removed == 1


def test_removing_a_job_you_have_applied_to_is_allowed_too(site):
    assert post(site, "/api/jobs/remove", {"id": site.ids.uk})[0] == 200
    assert site.ids.uk not in [j["id"] for j in call(site, "GET", "/api/jobs")[2]["jobs"]]


@pytest.mark.parametrize("body", [{}, {"id": "3"}, {"id": True}, {"id": 0}, [1]])
def test_removing_needs_a_job_id(site, body):
    status, _, data = post(site, "/api/jobs/remove", body)
    assert status == 400 and "id" in data["error"]


def test_removing_a_job_that_is_not_there_is_not_found(site):
    status, _, data = post(site, "/api/jobs/remove", {"id": 999})
    assert status == 404 and "job-pipeline" not in data["error"]


def test_removing_a_job_without_a_database_is_not_found_and_creates_nothing(new_site):
    assert post(new_site, "/api/jobs/remove", {"id": 1})[0] == 404
    assert not new_site.missing.exists()


def test_the_days_first_removal_backs_up_the_database(site):
    site.ws.backups = site.tmp_path / "runs"
    assert post(site, "/api/jobs/remove", {"id": site.ids.ml})[0] == 200
    (backup,) = (site.ws.backups / date.today().isoformat() / "backup").glob("jobs-*.db")
    with JobDB(backup) as db:
        assert db.get(site.ids.ml)["removed"] == ""


# --- removing several jobs, and putting removed jobs back (/api/jobs/restore) ---


def test_removing_several_jobs_takes_them_all_off_the_table(site):
    ids = [site.ids.fde, site.ids.ml]
    status, _, data = post(site, "/api/jobs/remove", {"ids": ids})
    assert status == 200 and data["ok"] is True and data["ids"] == ids
    assert not set(ids) & {j["id"] for j in data["jobs"]}
    assert data["removed"] == 2
    with JobDB(site.db_path) as db:
        assert {r["id"] for r in db.list(removed=True)} == set(ids)


def test_removing_several_with_one_not_there_removes_none(site):
    status, _, data = post(site, "/api/jobs/remove", {"ids": [site.ids.fde, 999]})
    assert status == 404 and "999" in data["error"]
    with JobDB(site.db_path) as db:
        assert db.list(removed=True) == []


@pytest.mark.parametrize("body", [{"ids": []}, {"ids": [0]}, {"ids": "1"}, {"ids": [1, "2"]}])
def test_removing_several_needs_job_ids(site, body):
    status, _, data = post(site, "/api/jobs/remove", body)
    assert status == 400 and "id" in data["error"]


def test_the_jobs_view_counts_the_removed_jobs(site):
    assert call(site, "GET", "/api/jobs")[2]["removed"] == 0
    post(site, "/api/jobs/remove", {"id": site.ids.fde})
    assert call(site, "GET", "/api/jobs")[2]["removed"] == 1


def test_the_removed_jobs_list_shows_what_was_removed_and_when(site):
    assert call(site, "GET", "/api/jobs/removed")[2] == {"jobs": []}
    post(site, "/api/jobs/remove", {"id": site.ids.uk})
    status, _, data = call(site, "GET", "/api/jobs/removed")
    assert status == 200
    (gone,) = data["jobs"]
    assert gone["id"] == site.ids.uk and gone["title"] == "AI Automation Engineer"
    assert gone["company"] == "Acme" and gone["status"] == "applied"
    assert gone["removed"] == date.today().isoformat()
    assert server_paths(data, site.tmp_path) == []


def test_the_removed_jobs_list_leaves_out_unticked_companies_like_the_table(site):
    post(site, "/api/jobs/remove", {"ids": [site.ids.fde, site.ids.ml]})
    list_companies(site)
    post(site, "/api/companies/select", {"name": "Zeta", "selected": False})
    assert [j["id"] for j in call(site, "GET", "/api/jobs/removed")[2]["jobs"]] == [site.ids.ml]
    assert call(site, "GET", "/api/jobs")[2]["removed"] == 1


@pytest.fixture
def dead_links(site, monkeypatch):
    """Fake links: the ML Engineer's leads nowhere and Zeta's first one can't be read; every
    link checked is recorded in .asked."""
    forget_note(site)
    asked = []
    reasons = {
        "https://example.com/ML-Engineer": link_check.MISSING,
        "https://example.com/Forward-Deployed-Engineer": link_check.UNREADABLE,
    }

    def problem(job, *, listed=False):
        asked.append(job.url)
        return reasons.get(job.url, "")

    monkeypatch.setattr(link_check, "problem", problem)
    monkeypatch.setattr(link_check.time, "sleep", lambda s: None)  # every link is on one host
    site.asked = asked
    return site


def check_links(site) -> dict:
    status, _, data = post(site, "/api/jobs/links", {})
    assert status == 202, data
    assert site.ws.links.wait_idle(10)
    status, _, data = call(site, "GET", "/api/jobs/links")
    assert status == 200
    return data


def test_checking_links_lists_dead_ones_apart_from_unchecked_and_removes_nothing(dead_links):
    site = dead_links
    assert call(site, "GET", "/api/jobs/links")[2] == {"state": "idle"}
    data = check_links(site)
    assert (data["state"], data["total"], data["checked"], data["error"]) == ("done", 3, 3, "")
    jobs = {j["id"]: j for j in data["jobs"]}
    assert set(jobs) == {site.ids.ml, site.ids.fde}
    assert jobs[site.ids.ml]["problem"] == link_check.MISSING and jobs[site.ids.ml]["dead"]
    assert jobs[site.ids.fde]["problem"] == link_check.UNREADABLE
    assert jobs[site.ids.fde]["dead"] is False
    assert jobs[site.ids.ml]["title"] == "ML Engineer" and jobs[site.ids.ml]["company"] == "Acme"
    # the jobs started on (ready, applied) are never checked
    assert sorted(site.asked) == sorted(
        f"https://example.com/{t}"
        for t in ("ML-Engineer", "Forward-Deployed-Engineer", "Forward-Deployed-Engineer-II")
    )
    with JobDB(site.db_path) as db:
        assert db.list(removed=True) == []
    assert server_paths(data, site.tmp_path) == []


def test_a_job_removed_from_the_list_leaves_it_and_its_undo_brings_it_back(dead_links):
    site = dead_links
    check_links(site)
    post(site, "/api/jobs/remove", {"id": site.ids.ml})
    assert [j["id"] for j in call(site, "GET", "/api/jobs/links")[2]["jobs"]] == [site.ids.fde]
    post(site, "/api/jobs/restore", {"ids": [site.ids.ml]})
    listed = {j["id"] for j in call(site, "GET", "/api/jobs/links")[2]["jobs"]}
    assert listed == {site.ids.ml, site.ids.fde}


def test_a_job_started_on_since_the_check_leaves_its_list(dead_links):
    site = dead_links
    check_links(site)
    post(site, "/api/update", {"id": site.ids.ml, "status": "applied"})
    assert [j["id"] for j in call(site, "GET", "/api/jobs/links")[2]["jobs"]] == [site.ids.fde]


def test_checking_links_leaves_out_unticked_companies_like_the_table(dead_links):
    site = dead_links
    list_companies(site)
    post(site, "/api/companies/select", {"name": "Zeta", "selected": False})
    data = check_links(site)
    assert data["total"] == 1 and [j["id"] for j in data["jobs"]] == [site.ids.ml]
    assert site.asked == ["https://example.com/ML-Engineer"]


def test_a_check_that_fails_says_why_without_server_paths(site, monkeypatch):
    def broken(job, *, listed=False):
        raise OSError(f"can't open {site.tmp_path / 'secret.db'}")

    monkeypatch.setattr(link_check, "problem", broken)
    monkeypatch.setattr(link_check.time, "sleep", lambda s: None)
    data = check_links(site)
    assert data["state"] == "failed" and "can't open" in data["error"]
    assert server_paths(data, site.tmp_path) == []


@pytest.mark.parametrize("body", [{"ids": [1]}, [1], "now"])
def test_checking_links_takes_an_empty_request(site, body):
    status, _, data = post(site, "/api/jobs/links", body)
    assert status == 400 and data == {"error": "send {}"}


def test_checking_links_without_a_database_creates_nothing(new_site):
    data = check_links(new_site)
    assert (data["state"], data["total"], data["jobs"]) == ("done", 0, [])
    assert not new_site.missing.exists()


def test_restoring_puts_removed_jobs_back_on_the_table(site):
    ids = [site.ids.fde, site.ids.uk]
    post(site, "/api/jobs/remove", {"ids": ids})
    status, _, data = post(site, "/api/jobs/restore", {"ids": ids})
    assert status == 200 and data["ok"] is True and data["ids"] == ids
    assert set(ids) <= {j["id"] for j in data["jobs"]}
    assert data["removed"] == 0
    assert call(site, "GET", "/api/jobs/removed")[2] == {"jobs": []}
    with JobDB(site.db_path) as db:
        assert db.get(site.ids.uk)["status"] == "applied"  # back as it was


def test_restoring_one_job_by_its_id_works_too(site):
    post(site, "/api/jobs/remove", {"id": site.ids.fde})
    status, _, data = post(site, "/api/jobs/restore", {"id": site.ids.fde})
    assert status == 200 and data["ids"] == [site.ids.fde]


@pytest.mark.parametrize("body", [{}, {"ids": []}, {"id": "3"}, {"ids": [True]}, [1]])
def test_restoring_needs_job_ids(site, body):
    status, _, data = post(site, "/api/jobs/restore", body)
    assert status == 400 and "id" in data["error"]


def test_restoring_a_job_that_is_not_there_is_not_found_and_restores_none(site):
    post(site, "/api/jobs/remove", {"id": site.ids.fde})
    status, _, data = post(site, "/api/jobs/restore", {"ids": [site.ids.fde, 999]})
    assert status == 404 and "job-pipeline" not in data["error"]
    with JobDB(site.db_path) as db:
        assert db.get(site.ids.fde)["removed"]


def test_restoring_or_listing_removed_jobs_without_a_database_creates_nothing(new_site):
    assert post(new_site, "/api/jobs/restore", {"ids": [1]})[0] == 404
    status, _, data = call(new_site, "GET", "/api/jobs/removed")
    assert status == 200 and data == {"jobs": []}
    assert not new_site.missing.exists()


def test_the_days_first_restore_backs_up_the_database(site):
    with JobDB(site.db_path) as db:
        db.remove(site.ids.ml, "2026-11-20")
    site.ws.backups = site.tmp_path / "runs"
    assert post(site, "/api/jobs/restore", {"ids": [site.ids.ml]})[0] == 200
    (backup,) = (site.ws.backups / date.today().isoformat() / "backup").glob("jobs-*.db")
    with JobDB(backup) as db:
        assert db.get(site.ids.ml)["removed"] == "2026-11-20"


# --- aggregator URL rejection, company/job toggles, refresh, and discovery ---


@pytest.mark.parametrize(
    "agg_url",
    [
        "https://www.linkedin.com/jobs/view/1234567890",
        "https://www.indeed.com/viewjob?jk=abcdef123456",
        "https://www.glassdoor.com/job-listing/ml-engineer-acme-JV_IC1154532.htm",
        "https://www.ziprecruiter.com/c/Acme/Job/Tech/-in-Denver,CO",
        "https://example.com/privacy",
        "https://example.com/privacy-policy",
        "https://example.com/terms-of-use",
        "https://facebook.com/acme/jobs",
        "https://discord.com/invite/jobs",
        "javascript:alert(1)",
    ],
)
def test_api_add_rejects_aggregator_and_non_career_urls_even_before_survey_is_complete(
    unfinished, agg_url
):
    before_db = unfinished.db_path.read_bytes()
    status, _, data = post(
        unfinished,
        "/api/add",
        {"company": "Acme Corp", "title": "Maintenance Technician", "url": agg_url},
    )
    assert status == 400
    assert data.get("error")
    assert unfinished.db_path.read_bytes() == before_db


def test_api_add_accepts_resolved_aggregator_redirect_and_ats_url(site):
    redir = (
        "https://www.indeed.com/rc/clk?jk=abc&url="
        "https%3A%2F%2Fboards.greenhouse.io%2Facme%2Fjobs%2F42"
    )
    status, _, data = post(
        site,
        "/api/add",
        {"company": "Acme", "title": "Field Engineer", "url": redir},
    )
    assert status == 201 and data["added"] is True
    assert data["job"]["url"] == "https://boards.greenhouse.io/acme/jobs/42"

    # Direct ATS posting and company career-site URLs are accepted.
    status, _, ats = post(
        site,
        "/api/add",
        {
            "company": "Acme",
            "title": "Systems Engineer",
            "url": "https://jobs.lever.co/acme/111",
        },
    )
    assert status == 201 and ats["job"]["url"] == "https://jobs.lever.co/acme/111"

    # Direct aggregator postings and unverified redirects are rejected with HTTP 400.
    for bad_url in (
        "https://www.linkedin.com/jobs/view/999",
        "https://www.indeed.com/viewjob?jk=bad",
        "https://www.indeed.com/rc/clk?jk=abc&url=https%3A%2F%2Fexample.org%2Fprivacy",
        "https://www.indeed.com/rc/clk?jk=abc&url=https%3A%2F%2Fwww.linkedin.com%2Fjobs%2Fview%2F1",
    ):
        status, _, bad = post(
            site,
            "/api/add",
            {"company": "Acme", "title": "Control Tech", "url": bad_url},
        )
        assert status == 400 and "aggregator" in bad["error"].lower()


@pytest.mark.parametrize(
    "url",
    [
        "https://careers.example.com/careers/privacy-engineer",
        "https://acme.wd1.myworkdayjobs.com/Careers/job/Boston/Privacy-Engineer_R1",
        "https://www.cloudflare.com/careers/jobs/123",
    ],
)
def test_api_add_accepts_a_job_whose_link_looks_like_a_policy_or_social_page(site, url):
    status, _, data = post(
        site, "/api/add", {"company": "Acme", "title": "Privacy Engineer", "url": url}
    )
    assert status == 201 and data["job"]["url"] == url


def test_api_add_without_url_still_works_after_setup(site):
    status, _, data = post(site, "/api/add", {"company": "Local Co", "title": "Plant Operator"})
    assert status == 201 and data["added"] is True and data["job"]["url"] == ""


def test_companies_add_supports_url_only_and_maps_ats_boards_via_boards_py(site):
    list_companies(site)
    status, _, added = post(
        site,
        "/api/companies/add",
        {"url": "https://boards.greenhouse.io/beacon-builders"},
    )
    assert status == 201 and added["added"] is True
    assert added["company"]["name"] == "Beacon Builders"
    assert added["company"]["source"] == {"source": "greenhouse", "board": "beacon-builders"}
    assert site.ws.effective_sources()["Beacon Builders"] == {
        "source": "greenhouse",
        "board": "beacon-builders",
    }
    assert site.ws.company_scans.wait_idle(10)
    assert "Beacon Builders" in site.rescan.calls

    # Named company with career URL maps as llm career site and rejects aggregators.
    status, _, named = post(
        site,
        "/api/companies/add",
        {"name": "Harbor Tech", "url": "https://harbortech.example/careers"},
    )
    assert status == 201 and named["company"]["source"] == {
        "source": "llm",
        "careers_url": "https://harbortech.example/careers",
    }
    for bad_url in ("https://www.linkedin.com/company/bad", "http://127.0.0.1/careers"):
        status, _, err = post(site, "/api/companies/add", {"name": "Bad", "url": bad_url})
        assert status == 400 and err.get("error")


def test_companies_toggle_flips_and_sets_selection_and_hides_jobs(site):
    list_companies(site)
    status, _, off = post(site, "/api/companies/toggle", {"name": "zeta"})
    assert status == 200 and off["company"]["selected"] is False
    assert "Zeta" not in shown_companies(site)

    status, _, on = post(site, "/api/companies/toggle", {"name": "Zeta"})
    assert status == 200 and on["company"]["selected"] is True
    assert "Zeta" in shown_companies(site)

    # Explicit false on Zeta, then cannot untick the last checked company (Acme).
    assert post(site, "/api/companies/toggle", {"name": "Zeta", "selected": False})[0] == 200
    status, _, err = post(site, "/api/companies/toggle", {"name": "Acme"})
    assert status == 400 and "select at least 1" in err["error"]
    assert post(site, "/api/companies/toggle", {"name": "Missing"})[0] == 404
    assert post(site, "/api/companies/toggle", {"name": "Acme", "selected": "no"})[0] == 400


def test_jobs_toggle_switches_job_off_and_back_on_with_backup(site):
    site.ws.backups = site.tmp_path / "runs"
    status, _, off = post(site, "/api/jobs/toggle", {"id": site.ids.uk})
    assert status == 200 and off["ok"] is True and off["active"] is False
    assert off["removed"] == 1
    assert site.ids.uk not in [j["id"] for j in off["jobs"]]
    (backup,) = (site.ws.backups / date.today().isoformat() / "backup").glob("jobs-*.db")
    with JobDB(backup) as db:
        assert db.get(site.ids.uk)["removed"] == ""

    status, _, on = post(site, "/api/jobs/toggle", {"id": site.ids.uk})
    assert status == 200 and on["active"] is True and on["removed"] == 0
    assert site.ids.uk in [j["id"] for j in on["jobs"]]
    with JobDB(site.db_path) as db:
        assert db.get(site.ids.uk)["status"] == "applied"  # status preserved

    assert (
        post(site, "/api/jobs/toggle", {"id": site.ids.fde, "active": False})[2]["active"] is False
    )
    assert post(site, "/api/jobs/toggle", {"id": site.ids.fde, "active": True})[2]["active"] is True
    assert post(site, "/api/jobs/toggle", {"id": 9999})[0] == 404
    assert post(site, "/api/jobs/toggle", {"id": "bad"})[0] == 400
    assert post(site, "/api/jobs/toggle", {"id": site.ids.fde, "active": "yes"})[0] == 400


def test_companies_refresh_queues_one_or_all_checked_companies(site):
    list_companies(site, company("Acme"), company("Zeta"), company("OffCo", selected=False))
    status, _, one = post(site, "/api/companies/refresh", {"name": "acme"})
    assert status == 202 and one["queued"] == ["Acme"]
    assert site.ws.company_scans.wait_idle(10)
    assert site.rescan.calls == ["Acme"]

    site.rescan.calls.clear()
    status, _, all_checked = post(site, "/api/companies/refresh", {})
    assert status == 202 and all_checked["queued"] == ["Acme", "Zeta"]
    assert site.ws.company_scans.wait_idle(10)
    assert site.rescan.calls == ["Acme", "Zeta"]

    site.rescan.calls.clear()
    status, _, explicit_all = post(site, "/api/companies/refresh", {"all": True})
    assert status == 202 and explicit_all["queued"] == ["Acme", "Zeta"]
    assert site.ws.company_scans.wait_idle(10)
    assert site.rescan.calls == ["Acme", "Zeta"]

    site.rescan.calls.clear()
    for bad_body in (
        {"name": None},
        {"name": ""},
        {"names": None},
        {"names": []},
        {"names": "Acme"},
        {"foo": "bar"},
        {"all": False},
        {"name": "Acme", "all": True},
        {"name": "Acme", "names": ["Zeta"]},
    ):
        assert post(site, "/api/companies/refresh", bad_body)[0] == 400
    assert site.rescan.calls == []

    assert post(site, "/api/companies/refresh", {"name": "OffCo"})[0] == 409
    assert post(site, "/api/companies/refresh", {"name": "Missing"})[0] == 404

    site.ws.company_scans = None
    assert post(site, "/api/companies/refresh", {})[0] == 503


class NoBoardAI:
    """An account's own AI that finds no job board for any company it is asked about."""

    def __init__(self):
        self.asked: list[str] = []

    def run(self, prompt: str, web: bool = False, task: str | None = None) -> str:
        self.asked.append(task or "")
        return json.dumps({"source": "none", "notes": "no careers site found"})


def own_ai_for(ws, backend) -> None:
    """Give a test Workspace its own AI connected (discovery runs only on that)."""
    ws.credential = SimpleNamespace(saved=lambda: True, available=lambda: True)
    ws.own_ai = lambda: backend


def test_discover_runs_aggregator_discovery_and_saves_only_canonical_jobs(site):
    assert call(site, "GET", "/api/discover")[2] == {"state": "idle"}
    own_ai_for(site.ws, NoBoardAI())

    pages = {
        "https://www.indeed.com/viewjob?jk=resolved1": (
            '<html><body><div id="applyButtonLinkContainer">'
            '<a href="https://boards.greenhouse.io/beacon/jobs/101">Apply</a>'
            "</div></body></html>"
        ),
        "https://www.indeed.com/viewjob?jk=unresolved2": (
            "<html><body><p>Sign in to apply on Indeed</p></body></html>"
        ),
    }
    adapter = discovery.FixtureAdapter(
        "indeed",
        [
            {
                "title": "HVAC Controls Engineer",
                "company": "Beacon",
                "url": "https://www.indeed.com/viewjob?jk=resolved1",
                "location": "Denver, CO",
            },
            {
                "title": "Blocked Role",
                "company": "Shadow Co",
                "url": "https://www.indeed.com/viewjob?jk=unresolved2",
            },
            {
                "title": "Direct LinkedIn Only",
                "company": "NoSite Co",
                "url": "https://www.linkedin.com/jobs/view/777",
            },
        ],
    )
    failing_adapter = discovery.FunctionAdapter(
        "broken",
        lambda _q: (_ for _ in ()).throw(
            RuntimeError(f"failed reading {site.tmp_path / 'secret.txt'}")
        ),
    )
    site.ws.discovery_adapters = lambda: [adapter, failing_adapter]
    site.ws.discovery_fetch_page = lambda u: pages.get(u, "")

    status, _, started = post(site, "/api/discover", {"queries": ["HVAC Controls"]})
    assert status == 202 and started["state"] in ("queued", "running", "done")
    assert site.ws.discovery.wait_idle(10)

    status, _, done = call(site, "GET", "/api/discover")
    assert status == 200 and done["state"] == "done"
    assert (done["fetched"], done["discovered"], done["added"], done["discarded"]) == (3, 1, 1, 2)
    assert done["jobs"] == [
        {
            "company": "Beacon",
            "title": "HVAC Controls Engineer",
            "url": "https://boards.greenhouse.io/beacon/jobs/101",
            "aggregator": "indeed",
            "resolution": "page_link",
        }
    ]
    assert server_paths(done, site.tmp_path) == []
    assert done["errors"] and "secret.txt" in done["errors"][0]["error"]
    assert "HVAC Controls" in adapter.queries[0].keywords

    with JobDB(site.db_path) as db:
        urls = {r["url"] for r in db.list()}
    assert "https://boards.greenhouse.io/beacon/jobs/101" in urls
    assert "https://www.linkedin.com/jobs/view/777" not in urls

    # Re-running discovery deduplicates the already-saved canonical job.
    assert post(site, "/api/discover", {})[0] == 202
    assert site.ws.discovery.wait_idle(10)
    assert call(site, "GET", "/api/discover")[2]["added"] == 0


def test_new_routes_are_isolated_per_account_and_reject_unauthenticated_requests(
    accounts_site, tmp_path
):
    # Unauthenticated (missing Access assertion / wrong token) requests are rejected.
    for method, path, body in (
        ("POST", "/api/companies/add", {"url": "https://boards.greenhouse.io/beacon"}),
        ("POST", "/api/companies/toggle", {"name": "Acme"}),
        ("POST", "/api/companies/refresh", {}),
        ("POST", "/api/jobs/toggle", {"id": 1}),
        ("GET", "/api/discover", None),
        ("POST", "/api/discover", {}),
    ):
        status, _, _ = call(accounts_site, method, path, body)
        assert status == 403, f"expected 403 without auth/token on {method} {path}, got {status}"

    # User A adds a company by ATS URL, toggles a company, refreshes companies, toggles a job,
    # and runs discovery; none of these affect User B.
    space_a = accounts_site.app.workspace_for({"email": "a@example.com"})
    space_b = accounts_site.app.workspace_for({"email": "b@example.com"})
    fetch_a, fetch_b = HeldFetch(hold=False), HeldFetch(hold=False)
    space_a.company_scans = ui.CompanyScans(fetch_a, on_done=space_a.book.record_scan)
    space_b.company_scans = ui.CompanyScans(fetch_b, on_done=space_b.book.record_scan)
    for email in ("a@example.com", "b@example.com"):
        as_user(
            accounts_site,
            email,
            "POST",
            "/api/onboarding/answer",
            {
                "step": "companies",
                "value": [company("Acme"), company("Zeta")],
                "base": as_user(accounts_site, email, "GET", "/api/onboarding")[2]["answers"].get(
                    "companies", []
                ),
            },
        )
    fetch_a.calls.clear()
    fetch_b.calls.clear()

    assert (
        as_user(
            accounts_site,
            "a@example.com",
            "POST",
            "/api/companies/add",
            {"url": "https://boards.greenhouse.io/alpha-robotics"},
        )[0]
        == 201
    )
    assert space_a.company_scans.wait_idle(10)
    assert fetch_a.calls == ["Alpha Robotics"] and fetch_b.calls == []
    b_companies = by_name(
        as_user(accounts_site, "b@example.com", "GET", "/api/companies")[2]["companies"]
    )
    assert "Alpha Robotics" not in b_companies
    assert b_companies["Zeta"]["selected"] is True

    # Toggling a company for User A only changes User A's selection.
    status, _, toggled_a = as_user(
        accounts_site, "a@example.com", "POST", "/api/companies/toggle", {"name": "Zeta"}
    )
    assert status == 200 and toggled_a["company"]["selected"] is False
    b_companies_after = by_name(
        as_user(accounts_site, "b@example.com", "GET", "/api/companies")[2]["companies"]
    )
    assert b_companies_after["Zeta"]["selected"] is True

    # Refreshing one company and all checked companies for User A never queues User B's scans.
    fetch_a.calls.clear()
    assert (
        as_user(accounts_site, "a@example.com", "POST", "/api/companies/refresh", {"name": "Acme"})[
            0
        ]
        == 202
    )
    assert space_a.company_scans.wait_idle(10)
    assert fetch_a.calls == ["Acme"] and fetch_b.calls == []

    fetch_a.calls.clear()
    assert as_user(accounts_site, "a@example.com", "POST", "/api/companies/refresh", {})[0] == 202
    assert space_a.company_scans.wait_idle(10)
    assert set(fetch_a.calls) == {"Acme", "Alpha Robotics"} and fetch_b.calls == []
    assert (
        by_name(as_user(accounts_site, "b@example.com", "GET", "/api/companies")[2]["companies"])[
            "Acme"
        ]["scanned_at"]
        is None
    )

    a_jobs = as_user(accounts_site, "a@example.com", "GET", "/api/jobs")[2]["jobs"]
    b_jobs_before = as_user(accounts_site, "b@example.com", "GET", "/api/jobs")[2]["jobs"]
    assert (
        as_user(
            accounts_site, "a@example.com", "POST", "/api/jobs/toggle", {"id": a_jobs[0]["id"]}
        )[0]
        == 200
    )
    b_jobs_after = as_user(accounts_site, "b@example.com", "GET", "/api/jobs")[2]["jobs"]
    assert len(b_jobs_after) == len(b_jobs_before)

    # User A's discovery saves only to User A's workspace and never appears in User B's.
    space_a.discovery_adapters = lambda: [
        discovery.FixtureAdapter(
            "indeed",
            [
                {
                    "title": "Controls Engineer",
                    "company": "Alpha Robotics",
                    "url": "https://www.indeed.com/viewjob?jk=a1",
                    "apply_url": "https://boards.greenhouse.io/alpharobotics/jobs/55",
                }
            ],
        )
    ]
    space_b.discovery_adapters = lambda: []
    own_ai_for(space_a, NoBoardAI())  # discovery runs on the account's own AI
    assert as_user(accounts_site, "a@example.com", "POST", "/api/discover", {})[0] == 202
    assert space_a.discovery.wait_idle(10)
    assert as_user(accounts_site, "a@example.com", "GET", "/api/discover")[2]["added"] == 1
    assert as_user(accounts_site, "b@example.com", "GET", "/api/discover")[2] == {"state": "idle"}
    b_urls = {
        j["url"] for j in as_user(accounts_site, "b@example.com", "GET", "/api/jobs")[2]["jobs"]
    }
    assert "https://boards.greenhouse.io/alpharobotics/jobs/55" not in b_urls


def test_name_only_company_scan_finds_board_inside_accounts_profile_only(
    finance_board, tmp_path, served, monkeypatch
):
    # The local developer uses the server's AI only because the owner opted in.
    monkeypatch.setenv(llm.HOST_AI_VAR, "1")
    sources, companies = finance_board, tmp_path / "companies.md"
    companies.write_text("# Companies\n", encoding="utf-8")
    before_sources = sources.read_text(encoding="utf-8")
    before_companies = companies.read_text(encoding="utf-8")

    monkeypatch.setattr(boards, "registry", scan.registry)
    monkeypatch.setattr(
        cli.llm,
        "find_board",
        lambda company, settings, backend, careers="": {
            "source": "fake",
            "params": {"board": "globex"},
            "notes": "found",
        },
    )

    class Classifier:
        def run(self, prompt, web=False, task=None):
            return json.dumps(
                [
                    {
                        "id": 0,
                        "match": True,
                        "level": "entry",
                        "category": "Financial Analyst",
                        "reason": "ok",
                    }
                ]
            )

    monkeypatch.setattr(cli.router, "backend_for", lambda *a, **kw: Classifier())
    assert (
        cli.main(["ui", "--no-browser", "--sources", str(sources), "--companies", str(companies)])
        == 0
    )
    app = served.servers[0].app
    app.access = FakeAccess()
    srv = ui.UIServer(("127.0.0.1", 0), app)
    threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
    try:
        site_handle = SimpleNamespace(app=app, port=srv.server_address[1])
        for user in (ME, FRIEND):
            set_up_profile(SimpleNamespace(onboarding=folder_of(user) / "onboarding"))
            store = onboarding.Onboarding(folder_of(user) / "onboarding")
            store.answer("companies", [{"name": "Fidelity", "selected": True}])
            store.answer("titles", ["Financial Analyst"])
            store.answer("experience", "entry")

        status, _, added = as_user(
            site_handle, ME["email"], "POST", "/api/companies/add", {"name": "Globex"}
        )
        assert status == 201 and added["added"] is True
        me_ws = app.workspace_for(ME)
        friend_ws = app.workspace_for(FRIEND)
        assert me_ws.company_scans.wait_idle(10)

        # Shared server files must remain untouched, and ME's learned board stays in ME's profile.
        assert sources.read_text(encoding="utf-8") == before_sources
        assert companies.read_text(encoding="utf-8") == before_companies
        assert (folder_of(ME) / "onboarding" / "sources.yaml").is_file()
        assert "Globex" in me_ws.effective_sources()
        assert "Globex" not in friend_ws.effective_sources()

        # ME got the scanned job; FRIEND sees neither the company nor its board.
        with JobDB(folder_of(ME) / "jobs.db") as db:
            assert ("Globex", "Financial Analyst") in {
                (r["company"], r["title"]) for r in db.list()
            }
        assert not (folder_of(FRIEND) / "jobs.db").exists()
        friend_companies = by_name(
            as_user(site_handle, FRIEND["email"], "GET", "/api/companies")[2]["companies"]
        )
        assert "Globex" not in friend_companies
    finally:
        srv.shutdown()
        srv.server_close()


def test_app_users_signed_out_requests_get_401_and_profiles_stay_scoped(tmp_path):
    from job_pipeline.auth import users as app_users

    profiles = tmp_path / "profiles"
    store = app_users.UserStore(profiles / app_users.FILE, "owner@example.com")

    def make_ws(user: dict) -> ui.Workspace:
        paths = accounts.own_paths(profiles, user)
        paths.prepare()
        return ui.Workspace(
            open_db=lambda create=False, p=paths.db: JobDB(p, create=create),
            prefs=Prefs,
            applications=paths.applications,
            apply_args=[],
            runs=ui.Runs(FakeLaunch(), paths.runs),
            onboarding=onboarding.Onboarding(paths.onboarding),
            pull=onboarding.Pull(FakeFetch()),
            company_scans=ui.CompanyScans(FakeFetch()),
        )

    spaces = ui.Workspaces(make_ws)
    app = ui.App(workspace_for=spaces, suggest=FakeSuggest(), users=store, local_owner=True)
    srv = ui.serve(app, port=0)
    threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
    try:
        port = srv.server_address[1]
        for method, path, body in (
            ("GET", "/api/discover", None),
            ("POST", "/api/discover", {}),
            ("POST", "/api/companies/toggle", {"name": "Acme"}),
            ("POST", "/api/companies/refresh", {}),
            ("POST", "/api/jobs/toggle", {"id": 1}),
            (
                "POST",
                "/api/add",
                {"company": "Acme", "title": "Tech", "url": "https://www.linkedin.com/jobs/view/1"},
            ),
        ):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            headers = {"Host": f"127.0.0.1:{port}", "X-Job-Pipeline-Token": app.token}
            payload = None
            if body is not None:
                headers["Content-Type"] = "application/json"
                payload = json.dumps(body).encode("utf-8")
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            resp.read()
            conn.close()
            assert resp.status == 401, (
                f"expected 401 for signed-out {method} {path}, got {resp.status}"
            )

        # Signed-in owner stores company mapping and discovered jobs inside profiles/<key>/.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "POST",
            "/api/auth/signup",
            body=json.dumps(
                {"email": "owner@example.com", "name": "Owner", "password": "correct-password"}
            ).encode("utf-8"),
            headers={
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "application/json",
                "X-Job-Pipeline-Token": app.token,
            },
        )
        signup = conn.getresponse()
        cookie = signup.getheader("Set-Cookie", "").split(";", 1)[0]
        signup.read()
        conn.close()
        assert signup.status == 201 and cookie

        owner = {"email": "owner@example.com"}
        owner_paths = accounts.own_paths(profiles, owner)
        set_up_profile(SimpleNamespace(onboarding=owner_paths.onboarding))
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "POST",
            "/api/companies/add",
            body=json.dumps({"url": "https://boards.greenhouse.io/scoped-co"}).encode("utf-8"),
            headers={
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "application/json",
                "Cookie": cookie,
                "X-Job-Pipeline-Token": app.token,
            },
        )
        resp = conn.getresponse()
        resp.read()
        conn.close()
        assert resp.status == 201
        assert (owner_paths.onboarding / "companies.json").is_file()
    finally:
        srv.shutdown()
        srv.server_close()


# --- the Interview Prep section's routes (interview_api) ---


class FakeOwnAI:
    """An account's own AI: records each prompt and answers with practice questions."""

    REPLY = json.dumps(
        {
            "questions": [
                {"question": "Tell me about a model you shipped.", "category": "experience",
                 "why": "They build models", "tips": "Name the metric you moved"},
            ],
            "advice": ["Read their latest paper"],
        }
    )  # fmt: skip

    def __init__(self):
        self.prompts: list[str] = []

    def run(self, prompt: str, web: bool = False, task: str | None = None) -> str:
        self.prompts.append(prompt)
        return self.REPLY


@pytest.fixture
def interview_site(tmp_path, monkeypatch):
    """The server's own sign-in over profiles/, with two signed-in accounts (each with one job
    in its own profiles/<key>/jobs.db), every account allowed the server's AI account, which
    must never be asked for interview prep."""
    from job_pipeline.auth import users as app_users

    profiles = tmp_path / "profiles"
    store = app_users.UserStore(profiles / app_users.FILE, "owner@example.com")
    own_ais: dict[str, FakeOwnAI | None] = {}
    host_ai = FakeOwnAI()
    reads: list[tuple[dict, dict | None]] = []

    def read(row, entry, *, form=True, listings=None):
        assert form is False  # prep needs only the text
        reads.append((row, entry))
        return ui.posting.Posting(text=f"The posting for {row['title']}. " * 20)

    monkeypatch.setattr(ui.posting, "read", read)

    def make_ws(user: dict) -> ui.Workspace:
        paths = accounts.own_paths(profiles, user)
        paths.prepare()
        email = user["email"]
        return ui.Workspace(
            open_db=lambda create=False, p=paths.db: JobDB(p, create=create),
            prefs=Prefs,
            applications=paths.applications,
            apply_args=[],
            runs=ui.Runs(FakeLaunch(), paths.runs),
            onboarding=onboarding.Onboarding(paths.onboarding),
            pull=onboarding.Pull(FakeFetch()),
            database=str(paths.db),
            ai=True,  # allowed the server's AI: interview prep still never uses it
            credential=SimpleNamespace(saved=lambda: own_ais.get(email) is not None),
            # without its own key, the AI it would otherwise get is the server's
            own_ai=lambda: own_ais.get(email) or host_ai,
            folder=paths.folder,
            sources=lambda: {"Acme": {"source": "greenhouse", "token": "acme"}},
        )

    app = ui.App(workspace_for=ui.Workspaces(make_ws), suggest=FakeSuggest(), users=store)
    srv = ui.serve(app, port=0)
    threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
    port = srv.server_address[1]
    cookies, jobs = {}, {}
    for email in ("a@example.com", "b@example.com"):
        paths = accounts.own_paths(profiles, {"email": email})
        with JobDB(paths.db) as db:
            jobs[email] = insert(db, title=f"Job for {email}")
        set_up_profile(SimpleNamespace(onboarding=paths.onboarding))
        store.sign_up(email, email.split("@")[0], "correct-password", code=store.invite(email))
        cookies[email] = store.sign_in(email, "correct-password")
    site = SimpleNamespace(
        app=app, port=port, profiles=profiles, cookies=cookies, jobs=jobs, own_ais=own_ais,
        host_ai=host_ai, reads=reads,
    )  # fmt: skip
    yield site
    srv.shutdown()
    srv.server_close()


def as_member(site, email: str | None, method: str, path: str, body=None):
    """One request signed in as email (None: signed out), with the page's token."""
    headers = {"X-Job-Pipeline-Token": site.app.token} if method == "POST" else {}
    if email is not None:
        headers["Cookie"] = f"{app_users_cookie()}={site.cookies[email]}"
    return call(site, method, path, body, headers)


def app_users_cookie() -> str:
    from job_pipeline.auth import users as app_users

    return app_users.COOKIE


INTERVIEW_ROUTES = [
    ("GET", "/api/interviews", None),
    ("POST", "/api/interviews/stage", {"job_id": 1, "stage": "screening"}),
    ("POST", "/api/interviews/upcoming", {"job_id": 1, "scheduled_at": "2026-12-20T14:30"}),
    ("POST", "/api/interviews/upcoming/edit", {"id": 1, "notes": "x"}),
    ("POST", "/api/interviews/prior", {"job_id": 1, "occurred_at": "2026-12-10"}),
    ("GET", "/api/interviews/prior", None),
    ("POST", "/api/interviews/prep", {"job_id": 1}),
    ("POST", "/api/interviews/prep/refresh", {"job_id": 1}),
]


def test_ui_routes_every_interview_endpoint_interview_api_has():
    routed = {("GET", p) for p in ui.INTERVIEW_GETS} | {("POST", p) for p in ui.INTERVIEW_POSTS}
    assert routed == set(ui.interview_api.ENDPOINTS)
    assert {(m, p) for m, p, _ in INTERVIEW_ROUTES} == routed


@pytest.mark.parametrize(("method", "path", "body"), INTERVIEW_ROUTES)
def test_interview_routes_refuse_a_signed_out_request(interview_site, method, path, body):
    status, _, answer = as_member(interview_site, None, method, path, body)
    assert status == 401 and "error" in answer
    for email in ("a@example.com", "b@example.com"):  # nothing was written for anybody
        folder = accounts.own_paths(interview_site.profiles, {"email": email}).folder
        assert not (folder / "interview_prep.json").exists()


@pytest.mark.parametrize(("method", "path", "body"), INTERVIEW_ROUTES)
def test_interview_routes_wait_for_the_profile_to_be_set_up(interview_site, method, path, body):
    folder = accounts.own_paths(interview_site.profiles, {"email": "a@example.com"}).onboarding
    shutil.rmtree(folder)
    status, _, answer = as_member(interview_site, "a@example.com", method, path, body)
    assert status == 409 and answer.get("code") != "ai_setup_required"


def test_interview_routes_need_the_pages_token(interview_site):
    headers = {"Cookie": f"{app_users_cookie()}={interview_site.cookies['a@example.com']}"}
    body = {"job_id": interview_site.jobs["a@example.com"], "stage": "offer"}
    assert call(interview_site, "POST", "/api/interviews/stage", body, headers)[0] == 403


def test_each_accounts_interviews_stay_in_its_own_profile_folder(interview_site):
    site = interview_site
    a, b = "a@example.com", "b@example.com"
    a_job = site.jobs[a]

    status, _, stage = as_member(
        site, a, "POST", "/api/interviews/stage", {"job_id": a_job, "stage": "screening"}
    )
    assert (status, stage) == (200, {"job_id": a_job, "stage": "screening"})
    upcoming = {"job_id": a_job, "scheduled_at": "2026-12-20T14:30", "round": "Panel",
                "format": "video", "interviewer": "Ada", "notes": "bring the demo"}  # fmt: skip
    status, _, made = as_member(site, a, "POST", "/api/interviews/upcoming", upcoming)
    assert status == 201 and made["interview"]["interviewer"] == "Ada"
    status, _, edited = as_member(
        site, a, "POST", "/api/interviews/upcoming/edit",
        {"id": made["interview"]["id"], "interviewer": "Grace"},
    )  # fmt: skip
    assert status == 200 and edited["interview"]["interviewer"] == "Grace"
    prior = {"job_id": a_job, "occurred_at": "2026-12-10", "outcome": "advanced"}
    assert as_member(site, a, "POST", "/api/interviews/prior", prior)[0] == 201

    status, _, view = as_member(site, a, "GET", "/api/interviews")
    assert status == 200 and view["stages"] == list(ui.interview_api.STAGES)
    [tracked] = view["jobs"]
    assert (tracked["id"], tracked["title"], tracked["stage"]) == (
        a_job,
        f"Job for {a}",
        "screening",
    )
    assert [i["interviewer"] for i in tracked["upcoming"]] == ["Grace"]
    assert [i["outcome"] for i in tracked["prior"]] == ["advanced"]
    status, _, log = as_member(site, a, "GET", f"/api/interviews/prior?job_id={a_job}")
    assert status == 200 and [i["occurred_at"] for i in log["interviews"]] == ["2026-12-10"]

    # B sees none of it: only its own untracked job, and no prior interviews.
    status, _, b_view = as_member(site, b, "GET", "/api/interviews")
    assert status == 200 and b_view["jobs"] == []
    assert [j["title"] for j in b_view["others"]] == [f"Job for {b}"]
    assert as_member(site, b, "GET", "/api/interviews/prior")[2] == {"interviews": []}
    # Its stage for its own job (the same id in its own database) leaves A's alone.
    b_job = site.jobs[b]
    status, _, _ = as_member(
        site, b, "POST", "/api/interviews/stage", {"job_id": b_job, "stage": "offer"}
    )
    assert status == 200
    status, _, _ = as_member(
        site, b, "POST", "/api/interviews/stage", {"job_id": b_job + 100, "stage": "offer"}
    )
    assert status == 404
    assert as_member(site, a, "GET", "/api/interviews")[2]["jobs"][0]["stage"] == "screening"
    # A's interview isn't in B's folder to edit.
    status, _, _ = as_member(
        site, b, "POST", "/api/interviews/upcoming/edit",
        {"id": made["interview"]["id"], "notes": "B was here"},
    )  # fmt: skip
    assert status == 404
    status, _, view = as_member(site, a, "GET", "/api/interviews")
    assert view["jobs"][0]["upcoming"][0]["notes"] == "bring the demo"


def test_interview_prep_without_the_accounts_own_ai_asks_it_to_set_one_up(interview_site):
    site = interview_site
    a = "a@example.com"
    for path in ("/api/interviews/prep", "/api/interviews/prep/refresh"):
        status, _, answer = as_member(site, a, "POST", path, {"job_id": site.jobs[a]})
        assert status == 409
        assert answer["code"] == ui.interview_api.SETUP_REQUIRED == "ai_setup_required"
        assert answer["error"] == ui.INTERVIEW_NO_AI
    # The server's AI account (this account may use it) was never asked, and nothing was saved.
    assert site.host_ai.prompts == []
    folder = accounts.own_paths(site.profiles, {"email": a}).folder
    assert not (folder / "interview_prep.json").exists()


def test_interview_prep_asks_only_the_signed_in_accounts_own_ai(interview_site):
    site = interview_site
    a, b = "a@example.com", "b@example.com"
    site.own_ais[a] = mine = FakeOwnAI()
    site.own_ais[b] = theirs = FakeOwnAI()
    stage = {"job_id": site.jobs[a], "stage": "interviewing"}
    assert as_member(site, a, "POST", "/api/interviews/stage", stage)[0] == 200

    status, _, made = as_member(site, a, "POST", "/api/interviews/prep", {"job_id": site.jobs[a]})
    assert status == 200
    assert made["prep"]["questions"][0]["question"] == "Tell me about a model you shipped."
    assert len(mine.prompts) == 1 and f"Job for {a}" in mine.prompts[0]
    assert theirs.prompts == [] and site.host_ai.prompts == []

    # The saved prep comes back without asking again; refresh asks again.
    assert as_member(site, a, "POST", "/api/interviews/prep", {"job_id": site.jobs[a]})[0] == 200
    assert len(mine.prompts) == 1
    status, _, _ = as_member(
        site, a, "POST", "/api/interviews/prep/refresh", {"job_id": site.jobs[a]}
    )
    assert status == 200 and len(mine.prompts) == 2

    a_folder = accounts.own_paths(site.profiles, {"email": a}).folder
    b_folder = accounts.own_paths(site.profiles, {"email": b}).folder
    assert (a_folder / "interview_prep.json").is_file()
    assert not (b_folder / "interview_prep.json").exists()
    [tracked] = as_member(site, a, "GET", "/api/interviews")[2]["jobs"]
    assert tracked["prep"]["advice"] == ["Read their latest paper"]
    assert as_member(site, b, "GET", "/api/interviews")[2]["jobs"] == []

    # Its own AI disconnected again: back to the set-up prompt, still no server AI.
    site.own_ais[a] = None
    status, _, answer = as_member(
        site, a, "POST", "/api/interviews/prep/refresh", {"job_id": site.jobs[a]}
    )
    assert status == 409 and answer["code"] == "ai_setup_required"
    assert site.host_ai.prompts == []


def test_interview_prep_reads_the_posting_and_the_accounts_own_profile(interview_site, monkeypatch):
    site = interview_site
    a = "a@example.com"
    prep = {"job_id": site.jobs[a]}
    assert as_member(site, a, "POST", "/api/interviews/prep", prep)[0] == 409
    assert site.reads == []  # nothing is fetched for an account with no AI

    site.own_ais[a] = mine = FakeOwnAI()
    assert as_member(site, a, "POST", "/api/interviews/prep", prep)[0] == 200
    assert f"The posting for Job for {a}." in mine.prompts[0]
    assert "Built a risk model." in mine.prompts[0]  # the experience in its survey answers
    [(row, entry)] = site.reads
    assert row["id"] == site.jobs[a] and entry == {"source": "greenhouse", "token": "acme"}

    # A page with no more than an error on it isn't passed off as the posting.
    blank = ui.posting.Posting(text="Please turn on JavaScript")
    monkeypatch.setattr(ui.posting, "read", lambda row, entry, **kw: blank)
    assert as_member(site, a, "POST", "/api/interviews/prep/refresh", prep)[0] == 200
    assert "JavaScript" not in mine.prompts[1]


# --- packet approval gates the archive download ---


def approve(site, job_id=None, **extra):
    """Approve the packet as its preview shows it now."""
    job_id = job_id or site.ids.ready
    shown = call(site, "GET", f"/api/review/preview?job_id={job_id}")[2]
    return post(site, "/api/review/approve", {"job_id": job_id, "digest": shown["digest"], **extra})


def test_an_unapproved_packet_archive_is_refused_then_downloads_once_approved(site):
    import io
    import zipfile

    packet(site)
    for path in (
        f"/api/review/{site.ids.ready}/packet.zip",
        f"/api/review/packet.zip?job_id={site.ids.ready}",
    ):
        assert raw_get(site, path)[0] == 403
    status, _, data = approve(site)
    assert status == 200 and data["approved"] is True
    for path in (
        f"/api/review/{site.ids.ready}/packet.zip",
        f"/api/review/packet.zip?job_id={site.ids.ready}",
    ):
        status, headers, body = raw_get(site, path)
        assert status == 200 and headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            assert "4_Acme_AI_Resume.docx" in z.namelist()


RESUME, LETTER = "4_Acme_AI_Resume.docx", "4_Acme_AI_Cover_Letter.docx"


@pytest.mark.parametrize("name", [RESUME, LETTER, "answers.md"])
def test_a_piece_changed_while_the_pdfs_render_refuses_the_zip(site, name):
    folder = packet(site)
    renders = with_pdfs(site)
    export = site.ws.previews.exporters["Fake"]

    def changing(src, out):
        (folder / name).write_bytes((folder / name).read_bytes() + b"unapproved")
        return export(src, out)

    site.ws.previews.exporters = {"Fake": changing}
    assert approve(site)[0] == 200
    path = f"/api/review/{site.ids.ready}/packet-with-pdfs.zip"
    status, headers, body = raw_get(site, path)
    assert renders and status == 403 and "Approve 4_Acme_AI first" in json.loads(body)["error"]
    assert "content-disposition" not in headers  # nothing of the zip was sent
    assert raw_get(site, f"/api/review/{site.ids.ready}/packet.zip")[0] == 403  # approval's gone


def test_a_piece_added_while_the_pdfs_render_refuses_the_zip(site):
    folder = packet(site, answers=False)
    with_pdfs(site)
    export = site.ws.previews.exporters["Fake"]

    def adding(src, out):
        (folder / "answers.md").write_text("unapproved", encoding="utf-8")
        return export(src, out)

    site.ws.previews.exporters = {"Fake": adding}
    assert approve(site)[0] == 200
    assert raw_get(site, f"/api/review/{site.ids.ready}/packet-with-pdfs.zip")[0] == 403


def test_a_packet_changed_and_approved_again_while_the_pdfs_render_refuses_the_zip(site):
    folder = packet(site)
    with_pdfs(site)
    export = site.ws.previews.exporters["Fake"]
    again = []

    def approving(src, out):
        if not again:
            (folder / "answers.md").write_text("a newer answer", encoding="utf-8")
            again.append(approve(site)[0])
        return export(src, out)

    site.ws.previews.exporters = {"Fake": approving}
    assert approve(site)[0] == 200
    path = f"/api/review/{site.ids.ready}/packet-with-pdfs.zip"
    assert raw_get(site, path)[0] == 403 and again == [200]
    assert raw_get(site, path)[0] == 200  # the newer version, as approved


@pytest.mark.parametrize("name", [RESUME, "answers.md"])
def test_a_piece_changed_just_after_the_approval_check_refuses_the_zip(site, monkeypatch, name):
    folder = packet(site)
    assert approve(site)[0] == 200
    real = previews.Previews.approval

    def then_changed(self, checked):
        found = real(self, checked)
        monkeypatch.setattr(previews.Previews, "approval", real)
        (folder / name).write_bytes(b"unapproved")
        return found

    monkeypatch.setattr(previews.Previews, "approval", then_changed)
    assert raw_get(site, f"/api/review/{site.ids.ready}/packet.zip")[0] == 403


def test_the_zip_and_its_pdfs_are_of_the_approved_bytes_whatever_the_files_hold(site):
    """A document rewritten and put back while the zip is made never gets into it."""
    import io
    import zipfile

    folder = packet(site)
    approved = {n: (folder / n).read_bytes() for n in (RESUME, LETTER, "answers.md")}
    renders = with_pdfs(site)
    export = site.ws.previews.exporters["Fake"]

    def swapping(src, out):
        (folder / LETTER).write_bytes(approved[LETTER] if renders else b"unapproved")
        return export(src, out)

    site.ws.previews.exporters = {"Fake": swapping}
    assert approve(site)[0] == 200
    status, _, body = raw_get(site, f"/api/review/{site.ids.ready}/packet-with-pdfs.zip")
    assert status == 200 and renders == [approved[RESUME], approved[LETTER]]
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        assert {n: z.read(n) for n in approved} == approved


def test_the_preview_is_plain_text_and_says_whether_the_packet_is_approved(site):
    packet(site)
    path = f"/api/review/preview?job_id={site.ids.ready}"
    status, _, data = call(site, "GET", path)
    assert status == 200 and data["approved"] is False
    assert any("Built agents at Acme." in d["text"] for d in data["documents"])
    approve(site)
    assert call(site, "GET", path)[2]["approved"] is True


def test_a_change_to_an_approved_packet_blocks_its_download_again(site):
    packet(site)
    approve(site)
    (site.applications / "4_Acme_AI" / "answers.md").write_text("changed", encoding="utf-8")
    assert raw_get(site, f"/api/review/{site.ids.ready}/packet.zip")[0] == 403


def test_approving_records_the_signed_in_account_not_what_the_page_sent(site):
    packet(site)
    status, _, data = approve(site, approved_by="someone else")
    assert status == 200 and data["approval"]["approved_by"] != "someone else"


def test_packet_generation_without_the_accounts_own_ai_asks_to_connect_one(site):
    packet(site)
    status, _, data = post(site, "/api/review/generate", {"job_id": site.ids.ready})
    assert status == 409 and data["code"] == "ai_setup_required"


def upload_headers(site, name="cv.txt", kind="application/octet-stream"):
    return {"X-Job-Pipeline-Token": site.app.token, "Content-Type": kind, "X-File-Name": name}


def test_a_resume_uploads_as_raw_bytes_into_the_accounts_own_uploads_folder(site):
    status, _, data = call(
        site,
        "POST",
        "/api/review/upload",
        headers=upload_headers(site, "My%20CV.txt"),
        raw=b"Jane Doe\nBuilt agents at Acme.",
    )
    assert status == 201 and data["name"] == "My CV.txt" and data["type"] == "txt"
    assert "/" not in json.dumps(data) and "\\" not in json.dumps(data)


def test_a_resume_upload_refuses_other_types_and_big_files_without_paths(site):
    status, _, data = call(
        site,
        "POST",
        "/api/review/upload",
        headers=upload_headers(site, "evil.exe"),
        raw=b"MZ",
    )
    assert status == 415 and "error" in data
    status, _, data = call(
        site,
        "POST",
        "/api/review/upload",
        headers=upload_headers(site, "cv.txt")
        | {"Content-Length": str(onboarding.UPLOAD_LIMIT + 1)},
        raw=b"",
    )
    assert status == 413
    plain = upload_headers(site, kind="text/plain")
    assert call(site, "POST", "/api/review/upload", headers=plain, raw=b"x")[0] == 415


def test_an_edited_document_uploads_as_raw_bytes_and_replaces_the_packets(site, tmp_path):
    from test_apply_build import write_docx

    folder = packet(site)
    file = apply.piece_file(folder, "resume")
    edited = tmp_path / "edited.docx"
    write_docx(edited, ["Jane Doe", "Edited by hand"])
    path = f"/api/review/replace?job_id={site.ids.ready}&piece=resume"
    headers = upload_headers(site, "My%20edit.docx")
    status, _, data = call(site, "POST", path, headers=headers, raw=edited.read_bytes())
    assert status == 200 and data["replaced"]["file"] == file
    assert (folder / file).read_bytes() == edited.read_bytes()
    review = call(site, "GET", f"/api/review/{site.ids.ready}")[2]
    assert next(p for p in review["pieces"] if p["piece"] == "resume")["undo"] is True
    unsigned = {k: v for k, v in headers.items() if k != "X-Job-Pipeline-Token"}
    assert call(site, "POST", path, headers=unsigned, raw=b"x")[0] == 403


def test_a_resume_upload_needs_the_page_token(site):
    status, _, _ = call(
        site,
        "POST",
        "/api/review/upload",
        headers={"Content-Type": "application/octet-stream", "X-File-Name": "cv.txt"},
        raw=b"Jane",
    )
    assert status == 403


def test_tailoring_and_custom_questions_without_the_accounts_own_ai_ask_to_connect_one(site):
    packet(site)
    for path, body in (
        ("/api/review/tailor", {"job_id": site.ids.ready, "upload_id": "0" * 32}),
        ("/api/review/questions", {"job_id": site.ids.ready, "questions": ["Why?"]}),
    ):
        status, _, data = post(site, path, body)
        assert status == 409 and data["code"] == "ai_setup_required"


def test_saved_pay_shows_without_its_boards_wording():
    saved = {"min": 500_000, "max": 850_000, "location": "Annual Salary:"}
    assert ui.pay_text(ui._pay(saved)) == "$500,000–$850,000 USD/year"
    weekly = {"min": 3850, "max": 3850, "interval": "week"}
    assert ui.pay_text(ui._pay(weekly)) == "$3,850 USD/week"


# --- a job applied to somewhere other than its posting's page (its apply link) ---

APPLY_LINK = "https://forms.example.com/apply/1"


def test_apply_with_a_link_saves_it_reads_its_form_and_builds(site):
    kept = browser_forms(site)
    body = {"ids": [site.ids.ml], "apply_url": f" {APPLY_LINK} ", "essays": True}
    status, _, data = post(site, "/api/apply", body)
    assert status == 202 and data["form"] == "browser"
    assert site.ws.runs.wait_idle(10)
    ml, out = str(site.ids.ml), str(kept.path(site.ids.ml))
    tail = ["--db", str(site.db_path), "--llm", "claude", "--essays"]
    assert site.launch.calls == [
        ["read-form", ml, "--out", out, "--headless", "--db", "jobs.db"],
        ["apply", ml, *tail],
    ]
    assert stored(site, site.ids.ml)["apply_url"] == APPLY_LINK
    assert data["run"]["what"] == "apply"


def test_a_job_with_a_saved_link_has_its_form_read_first_too(site):
    browser_forms(site)
    with JobDB(site.db_path) as db:
        db.update(site.ids.ready, apply_url=APPLY_LINK)
    assert post(site, "/api/apply", {"ids": [site.ids.ready], "rebuild": True})[0] == 202
    assert site.ws.runs.wait_idle(10)
    assert [c[0] for c in site.launch.calls] == ["read-form", "apply"]


def test_a_link_on_a_known_board_or_already_read_needs_no_browser(site):
    from job_pipeline import agent_fill

    kept = browser_forms(site)
    board = "https://job-boards.greenhouse.io/acme/jobs/123"
    data = post(site, "/api/apply", {"ids": [site.ids.ml], "apply_url": board})[2]
    assert data["form"] == "board"
    with JobDB(site.db_path) as db:
        db.update(site.ids.fde, apply_url=APPLY_LINK)
    agent_fill.save_form(kept.path(site.ids.fde), FORM, url=APPLY_LINK)
    assert post(site, "/api/apply", {"ids": [site.ids.fde]})[2]["form"] == "read"
    assert site.ws.runs.wait_idle(10)
    assert [c[0] for c in site.launch.calls] == ["apply", "apply"]


def test_a_server_that_cant_read_the_links_form_says_so_and_still_builds(site):
    body = {"ids": [site.ids.ml], "apply_url": APPLY_LINK}
    status, _, data = post(site, "/api/apply", body)
    assert status == 202 and data["form"] == "unread"
    assert site.ws.runs.wait_idle(10)
    assert [c[0] for c in site.launch.calls] == ["apply"]


@pytest.mark.parametrize(
    "link", ["forms.example.com", "https://www.linkedin.com/jobs/view/1", 5, None]
)
def test_a_bad_apply_link_starts_and_saves_nothing(site, link):
    status, _, data = post(site, "/api/apply", {"ids": [site.ids.ml], "apply_url": link})
    assert status == 400 and data["error"]
    assert site.launch.calls == [] and stored(site, site.ids.ml)["apply_url"] == ""


def test_an_apply_link_is_for_one_job(site):
    body = {"ids": [site.ids.ml, site.ids.fde], "apply_url": APPLY_LINK}
    assert post(site, "/api/apply", body)[0] == 400
    assert site.launch.calls == []


def test_a_form_read_that_fails_still_builds_and_the_run_says_why(tmp_path):
    from job_pipeline import progress

    seen = []

    def during(folder):
        first = not seen
        files = progress.FileProgress(folder)
        files.step(3, "Reading" if first else "Tailoring")
        files.finished(3, "failed" if first else "built", "stopped at a sign-in" if first else "")
        seen.append(runs.snapshot()[0])

    launch = FakeLaunch(1, 0, during=during)
    runs = ui.Runs(launch, tmp_path / "logs")
    runs.submit([3], ["apply", "3"], first=[["read-form", "3"]])
    assert runs.wait_idle(10)
    assert launch.calls == [["read-form", "3"], ["apply", "3"]]
    # While the form is read the job isn't finished, whatever that step reports.
    assert (seen[0]["step"], seen[0]["results"]) == ("Reading", {})
    view = runs.snapshot()[0]
    assert (view["state"], view["results"]["3"]["state"]) == ("done", "built")
    assert view["unread"] == {"3": "stopped at a sign-in"}
    assert len(list((tmp_path / "logs").glob("*.log"))) == 2


def test_the_review_opens_the_apply_link(site):
    packet(site)
    with JobDB(site.db_path) as db:
        db.update(site.ids.ready, apply_url=APPLY_LINK)
    assert call(site, "GET", f"/api/review/{site.ids.ready}")[2]["url"] == APPLY_LINK
    assert post(site, "/api/open", {"id": site.ids.ready})[2]["url"] == APPLY_LINK


def test_the_form_check_uses_only_a_read_of_the_apply_link_and_records_it(site):
    from job_pipeline import agent_fill

    packet(site, letter=False, answers=False)
    site.ws.read_form = FakeForm(None)
    kept = browser_forms(site).path(site.ids.ready)
    agent_fill.save_form(kept, FORM, url="https://boards.example.com/old")
    with JobDB(site.db_path) as db:
        db.update(site.ids.ready, apply_url=APPLY_LINK)
    data = post(site, "/api/review/form", {"id": site.ids.ready})[2]
    assert data["read"] is False and data["browser"] is True
    agent_fill.save_form(kept, FORM, url=APPLY_LINK)
    data = post(site, "/api/review/form", {"id": site.ids.ready})[2]
    assert [m["piece"] for m in data["missing"]] == ["letter", "answers"]
    row = stored(site, site.ids.ready)
    assert row["form_read"] is True and "Cover Letter" in row["materials"] and row["essays"] == 2


def test_changing_the_apply_link_drops_the_last_links_read(site):
    from job_pipeline import agent_fill

    kept = browser_forms(site).path(site.ids.ml)
    assert post(site, "/api/update", {"id": site.ids.ml, "apply_url": APPLY_LINK})[0] == 200
    agent_fill.save_form(kept, FORM, url=APPLY_LINK)
    assert post(site, "/api/update", {"id": site.ids.ml, "notes": "hi"})[0] == 200
    assert kept.is_file()
    assert post(site, "/api/update", {"id": site.ids.ml, "apply_url": ""})[0] == 200
    assert not kept.exists()


def test_a_link_pasted_in_the_apply_dialog_is_saved_and_its_form_read_first(site, browser):
    browser_forms(site)
    page = jobs_page(site, browser)
    page.click(f"#grid tr[data-id='{site.ids.ml}'] button.apply")
    page.wait_for_selector("#apply-dialog", state="visible")
    assert not page.is_checked("#apply-essays")
    page.fill("#apply-link", APPLY_LINK)
    assert page.is_checked("#apply-essays")  # what that form asks for, essays included
    page.click("#apply-go")
    wait_for(lambda: len(site.launch.calls) == 2)
    assert [c[0] for c in site.launch.calls] == ["read-form", "apply"]
    link = f"#grid tr[data-id='{site.ids.ml}'] a[href='{APPLY_LINK}']"
    page.wait_for_selector(link, state="attached")
    # Several jobs have a link each, so the dialog for them doesn't ask for one.
    page.check(f"#grid input[data-id='{site.ids.fde}']")
    page.check(f"#grid input[data-id='{site.ids.fde2}']")
    page.click("#apply-selected")
    page.wait_for_selector("#apply-dialog", state="visible")
    assert page.is_hidden("#apply-link")
