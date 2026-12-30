"""The Jobs tab's page script (ui_files/app.js), run in Node against a fake DOM.

The page is user-facing: it never shows a CLI command line or a server file path. Skipped when
Node isn't installed: the harness in tests/js/ stands in for a browser.
"""

import json
import shutil
from pathlib import Path

import pytest
from node_pool import NodePool

from job_pipeline import ui

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node.js")

HARNESS = Path(__file__).parent / "js" / "app_harness.js"
SCRIPT = Path(ui.__file__).parent / "ui_files" / "app.js"
INDEX = Path(ui.__file__).parent / "ui_files" / "index.html"

PAGES = NodePool(NODE, HARNESS)  # one Node process runs every page in this file


@pytest.fixture(scope="module", autouse=True)
def _stop_pages():
    yield
    PAGES.close()


DB = "/data/profiles/abc123/jobs.db"
LOG = "/data/profiles/abc123/logs/20261126-101500-run1.log"


def run_page(
    views: dict,
    failing: dict | None = None,
    pending: list[str] | None = None,
    actions: list[str] | None = None,
    *,
    locked: bool = False,
    confirm: bool = False,
    storage: dict | None = None,
    call: list | None = None,
    search: str = "",
    statuses: dict | None = None,
    held: list[str] | None = None,
    clock: bool = False,
) -> dict:
    """What the page shows and asks for; locked: the profile isn't set up (the page stays locked
    until an "unlock" action), else it is unlocked once started, as onboarding.js does; storage:
    what localStorage holds when the page loads; confirm: answer every window.confirm OK; call:
    [function name, *args], a page function to call, its result in "called"; statuses: {path:
    {status, body}}, answers with that status; clock: timers fire as {"wait": ms} actions pass."""
    setup = {
        "script": SCRIPT.read_text(encoding="utf-8"),
        "views": views,
        "failing": failing or {},
        "pending": pending or [],
        "actions": actions or [],
        "locked": locked,
        "confirm": confirm,
        "storage": storage or {},
        "call": call,
        "search": search,
        "statuses": statuses or {},
        "held": held or [],
        "clock": clock,
    }
    out, err, code = PAGES.run(setup)
    assert code == 0, err
    return json.loads(out)


# One failed answer in a view's list: the server down for a moment, or the session ended.
DOWN = {"failsWith": 500, "error": "The server had a problem"}
SIGNED_OUT = {"failsWith": 401, "error": "You're signed out."}


def job(id_: int, **extra) -> dict:
    return {
        "id": id_,
        "rank": id_,
        "company": "Acme",
        "title": f"ML Engineer {id_}",
        "status": "new",
        "can_apply": True,
        "can_open": False,
    } | extra


def jobs_view(jobs: list[dict], **extra) -> dict:
    # What older servers sent too: the page must not show it even if it is there.
    legacy = {"apply_command": f"job-pipeline apply ID --db {DB} --llm claude", "database": DB}
    return (
        {
            "columns": [
                {"key": "company", "label": "Company"},
                {"key": "title", "label": "Position"},
            ],
            "layout": {"order": [], "hidden": []},
            "jobs": jobs,
            "statuses": list(ui.STATUSES),
            "ai": True,
        }
        | legacy
        | extra
    )


def run(id_: int, ids: list[int], state: str, **extra) -> dict:
    """A run as /api/runs gives it; "args", "log" and "output" are what older servers sent,
    which the page must never show."""
    return {
        "id": id_,
        "ids": ids,
        "what": "apply",
        "job": None,
        "step": "",
        "ask": 0,
        "kind": "",
        "questions": [],
        "results": {},
        "args": ["apply", *map(str, ids), "--db", DB, "--llm", "claude"],
        "state": state,
        "code": 0 if state == "done" else None,
        "error": "",
        "started": 1_790_000_000 if state != "queued" else None,
        "ended": None,
        "log": LOG if state != "queued" else None,
        "output": "building…" if state != "queued" else "",
    } | extra


def views(jobs: list[dict], runs: list[dict] | None = None) -> dict:
    return {
        "/api/auth/me": {"user": {"email": "a@example.com"}},
        "/api/jobs": jobs_view(jobs),
        "/api/runs": {"runs": runs or []},
        "/api/scan": {"state": "idle"},
    }


def assert_no_cli_details(strings: list[str]) -> None:
    for s in strings:
        assert "job-pipeline" not in s, s
        assert "--db" not in s and "--llm" not in s, s
        assert "/data/" not in s, s


def test_a_failed_sign_in_check_shows_an_error_banner():
    shown = run_page(views([]), failing={"/api/auth/me": "Access token expired"})
    assert shown["banner"] == "Couldn't open the app: Access token expired"


def test_the_page_shows_no_command_lines_or_server_paths():
    shown = run_page(
        views([job(12), job(14)], [run(2, [14], "queued"), run(1, [12], "done", code=1)])
    )
    assert shown["banner"] == ""
    assert any("ML Engineer 12" in s for s in shown["text"])  # the page did draw
    assert_no_cli_details(shown["text"])


def test_index_html_has_no_place_for_the_database_path():
    page = INDEX.read_text(encoding="utf-8")
    assert 'id="db-path"' not in page
    assert "apply-cmd" not in page


def test_the_apply_dialog_and_tooltip_have_no_command_line():
    shown = run_page(views([job(12), job(14)]), actions=["apply"])
    assert shown["confirms"] == []  # the page's own dialog asks, with this run's options
    assert "Build an application packet" in shown["text"]
    assert "#12 Acme — ML Engineer 12" in shown["text"]
    assert_no_cli_details(shown["text"])
    assert "Build this job's application packet" in shown["text"]
    shown = run_page(views([job(12), job(14)]), actions=["apply-selected"])
    assert "Build 2 application packets" in shown["text"]
    assert "#14 Acme — ML Engineer 14" in shown["text"]
    assert_no_cli_details(shown["text"])


def test_build_sends_the_ticked_switches_and_rebuild_for_a_ready_job():
    ready = job(12, status="ready", can_apply=False, can_open=True)
    page = views([ready, job(14)]) | {"/api/apply": {"run": {"ids": [12]}}}
    shown = run_page(page, actions=[{"click": "rebuild", "id": 12}, "apply-go"])
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/apply"]
    assert sent == [{"ids": [12], "optional_letters": False, "essays": False, "rebuild": True}]
    assert any(t.startswith("Rebuilding the packet for #12") for t in shown["text"])


def test_ticked_ready_jobs_are_rebuilt_in_one_run():
    ready = [job(i, status="ready", can_apply=False, can_open=True) for i in (12, 13)]
    page = views([*ready, job(14)]) | {"/api/apply": {"run": {"ids": [12, 13]}}}
    ticks = [{"tick": 12}, {"tick": 13}, {"tick": 14}]
    assert "Rebuild 2 jobs" in run_page(page, actions=ticks)["text"]
    assert not any(t.startswith("Rebuild 1") for t in run_page(page, actions=ticks[2:])["text"])
    shown = run_page(page, actions=[*ticks, {"press": "rebuild-selected"}])
    assert "Rebuild 2 application packets" in shown["text"]
    shown = run_page(page, actions=[*ticks, {"press": "rebuild-selected"}, "apply-go"])
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/apply"]
    assert sent == [{"ids": [12, 13], "optional_letters": False, "essays": False, "rebuild": True}]


def test_ticked_ready_jobs_are_not_offered_a_rebuild_without_an_agent():
    ready = job(12, status="ready", can_apply=False, can_open=True)
    page = views([ready])
    page["/api/jobs"] = jobs_view([ready], ai=False)
    assert "Rebuild 1 job" not in run_page(page, actions=[{"tick": 12}])["text"]


def test_the_rebuild_dialog_can_only_redraft_the_essays():
    ready = job(12, status="ready", can_apply=False, can_open=True)
    page = views([ready, job(14)]) | {"/api/apply": {"run": {"ids": [12]}}}
    only = "Only redraft the essays"
    essays = [{"click": "rebuild", "id": 12}, {"check": "apply-essays-only"}]
    shown = run_page(page, actions=essays)
    assert "Redraft essays" in shown["text"]
    assert any(t.startswith("Only the essay answers are written again") for t in shown["text"])
    shown = run_page(page, actions=[*essays, "apply-go"])
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/apply"]
    assert sent == [{"ids": [12], "essays_only": True}]
    assert any(t.startswith("Redrafting the essays for #12") for t in shown["text"])
    # Not carried over to the next dialog: a plain Rebuild, or a new job's Build.
    shown = run_page(page, actions=[*essays, {"click": "rebuild", "id": 12}, "apply-go"])
    assert [c["body"].get("rebuild") for c in shown["calls"] if c["path"] == "/api/apply"] == [True]
    assert only in INDEX.read_text(encoding="utf-8")


def offers(letters: bool, essays: bool) -> dict:
    return {"offers": {"optional_letters": letters, "essays": essays}}


@pytest.mark.parametrize("letters", [True, False])
@pytest.mark.parametrize("essays", [True, False])
def test_the_apply_dialog_shows_only_the_options_the_form_has(letters, essays):
    page = views([job(12, **offers(letters, essays))]) | {"/api/apply": {"run": {"ids": [12]}}}
    shown = run_page(page, actions=["apply"])["applyDialog"]
    assert shown == {
        "options": letters or essays,
        "letters": letters,
        "essays": essays,
        "essaysOnly": False,
    }
    # an option not shown isn't sent: the server's own setting stands
    calls = run_page(page, actions=["apply", "apply-go"])["calls"]
    want = {"optional_letters": False} if letters else {}
    want |= {"essays": False} if essays else {}
    assert [c["body"] for c in calls if c["path"] == "/api/apply"] == [{"ids": [12], **want}]


def test_a_rebuild_offers_only_the_essays_when_the_form_has_some():
    for essays in (True, False):
        ready = job(12, status="ready", can_apply=False, can_open=True, **offers(False, essays))
        shown = run_page(views([ready]), actions=[{"click": "rebuild", "id": 12}])
        assert shown["applyDialog"]["essaysOnly"] is essays


def test_several_jobs_show_an_option_any_of_them_has():
    jobs = [job(12, **offers(True, False)), job(14, **offers(False, False))]
    shown = run_page(views(jobs), actions=["apply-selected"])["applyDialog"]
    assert (shown["letters"], shown["essays"]) == (True, False)


def test_another_apply_link_brings_the_options_back_as_its_form_is_unread():
    page = views([job(12, **offers(False, False))])
    link = {"type": "apply-link", "text": "https://forms.example.com/1"}
    shown = run_page(page, actions=["apply", link])["applyDialog"]
    assert shown["options"] and shown["letters"] and shown["essays"]
    shown = run_page(page, actions=["apply", link, {"type": "apply-link", "text": ""}])
    assert shown["applyDialog"]["options"] is False


def test_a_ready_job_offers_rebuild_with_no_command_line():
    ready = job(12, status="ready", can_apply=False, can_open=True)
    shown = run_page(views([ready, job(14)]))
    assert "Rebuild" in shown["text"]
    assert any(s.startswith("Build this job's packet again") for s in shown["text"])
    assert_no_cli_details(shown["text"])


def test_an_empty_jobs_table_points_at_the_companies_tab_and_add_job():
    shown = run_page(views([]))
    empty = [s for s in shown["text"] if s.startswith("No jobs yet")]
    assert len(empty) == 1
    assert "Companies tab" in empty[0]
    assert "Add job" in empty[0]


def tab_html(tab: str) -> str:
    """index.html's section for one tab, up to the next tab's."""
    page = INDEX.read_text(encoding="utf-8")
    start = page.index(f'id="tab-{tab}"')
    end = page.find('<section class="tab"', start)
    return page[start : end if end >= 0 else len(page)]


def test_scanning_companies_lives_on_the_companies_tab_not_jobs():
    assert 'id="scan-selected"' not in tab_html("jobs")
    assert 'id="scan-selected"' in tab_html("companies")


def test_the_scan_button_names_the_companies_tabs_checked_companies():
    shown = run_page(views([job(1)]))
    assert "Scan checked companies" in shown["text"]
    assert "Scan every company ticked on this tab" in shown["text"]
    assert not any("Scan selected companies" in t for t in shown["text"])


def scan_done(*companies, state: str = "done") -> dict:
    """A finished page Scan with how each (name, state, message) company went."""
    rows = [{"name": n, "state": st, "jobs": 2 if st == "done" else None, "source": None,
             "message": m} for n, st, m in companies]  # fmt: skip
    count = lambda st: sum(r["state"] == st for r in rows)  # noqa: E731
    summary = {"scanned": count("done"), "skipped": count("skipped"), "failed": count("failed"),
               "companies": rows}  # fmt: skip
    return {"state": state, "companies": [r["name"] for r in rows], "code": 1, "error": "",
            "summary": summary, "output": "ran scan"}  # fmt: skip


RUNNING_SCAN = {"state": "running", "companies": ["Fidelity", "Broken", "Globex"]}
MIXED_SCAN = scan_done(("Fidelity", "done", "2 jobs"), ("Broken", "failed", "board is down"),
                       ("Globex", "skipped", "no job board on file yet"))  # fmt: skip


def finished_scan(view: dict) -> dict:
    """The page as a scan it saw running finishes with view."""
    return run_page(views([job(1)]) | {"/api/scan": [RUNNING_SCAN, view]}, actions=["scan-poll"])


def test_a_scan_with_problems_says_what_it_scanned_skipped_and_failed():
    shown = finished_scan(MIXED_SCAN)
    toast = shown["toast"]
    assert toast.startswith("Scan finished with problems")
    assert "1 company scanned, 1 skipped (no job board), 1 failed" in toast
    assert "try it again" not in toast
    text = " | ".join(shown["text"])
    assert "Broken: board is down" in text and "Globex: no job board on file yet" in text


def test_a_clean_scan_says_how_many_companies_it_scanned():
    shown = finished_scan(scan_done(("Fidelity", "done", "2 jobs"), ("Zeta", "done", "1 job")))
    assert shown["toast"] == "Scan complete: 2 companies scanned; jobs are ranked below"
    assert any("Last scan: 2 companies scanned" in s for s in shown["text"])


def test_a_scan_where_every_company_failed_names_each_reason_not_a_retry():
    view = scan_done(("Broken", "failed", "board is down"),
                     ("Globex", "skipped", "no job board on file yet"), state="failed")  # fmt: skip
    shown = finished_scan(view)
    assert shown["toast"].startswith("Scan failed: no company could be scanned")
    assert "try it again" not in shown["toast"]
    assert any("Broken: board is down" in s for s in shown["text"])


def test_a_scan_that_could_not_run_still_says_try_it_again():
    shown = finished_scan({"state": "failed", "companies": ["Acme"], "error": "couldn't run scan",
                           "summary": None, "output": ""})  # fmt: skip
    assert shown["toast"] == "Scan couldn't run; try it again"


def test_a_finished_scan_reloads_the_jobs_and_companies():
    shown = finished_scan(MIXED_SCAN)
    assert requested(shown, "/api/jobs") == 2 and requested(shown, "/api/companies") == 2


def test_the_last_scans_summary_shows_when_the_page_opens():
    shown = run_page(views([job(1)]) | {"/api/scan": MIXED_SCAN})
    assert any("Last scan: 1 company scanned, 1 skipped (no job board), 1 failed" in s
               for s in shown["text"])  # fmt: skip
    assert any("Broken: board is down" in s for s in shown["text"])
    assert shown["toast"] == ""  # nothing finished while the page watched


def test_no_scan_yet_shows_no_summary():
    shown = run_page(views([job(1)]))
    assert not any(s.startswith("Last scan") for s in shown["text"])


def test_the_jobs_tab_has_no_columns_dropdown():
    jobs = tab_html("jobs")
    assert 'id="columns-menu"' not in jobs
    assert "Columns</summary>" not in jobs
    assert 'id="column-menu"' in INDEX.read_text(encoding="utf-8")


# --- the setup survey's company pull, still adding jobs ---


def pull(done: int, total: int, jobs: int) -> str:
    return "pull:" + json.dumps({"done": done, "total": total, "jobs": jobs})


def test_a_running_pull_shows_its_progress_on_the_jobs_tab():
    shown = run_page(views([job(12)]), actions=[pull(12, 100, 18)])
    assert "Checking your companies: 12 of 100, 18 jobs so far" in shown["text"]


def test_the_pull_progress_counts_one_job_in_the_singular():
    shown = run_page(views([job(12)]), actions=[pull(1, 3, 1)])
    assert "Checking your companies: 1 of 3, 1 job so far" in shown["text"]


def test_the_pull_progress_line_goes_away_when_the_pull_ends():
    shown = run_page(views([job(12)]), actions=[pull(1, 2, 2), "pull:null"])
    assert not [s for s in shown["text"] if s.startswith("Checking your companies")]


def test_an_empty_jobs_table_during_a_pull_says_jobs_will_appear():
    shown = run_page(views([]), actions=[pull(3, 100, 0)])
    empty = [s for s in shown["text"] if s.startswith("No jobs yet")]
    assert len(empty) == 1
    assert "as your companies are checked" in empty[0]
    assert "Companies tab" not in empty[0]


def test_an_empty_jobs_table_points_at_the_companies_tab_again_once_the_pull_ends():
    shown = run_page(views([]), actions=[pull(3, 100, 0), "pull:null"])
    empty = [s for s in shown["text"] if s.startswith("No jobs yet")]
    assert len(empty) == 1
    assert "Companies tab" in empty[0]


def test_the_pull_progress_stays_when_the_jobs_reload():
    shown = run_page(views([job(12)]), actions=[pull(5, 10, 4), "load"])
    assert "Checking your companies: 5 of 10, 4 jobs so far" in shown["text"]


def test_index_html_has_a_place_for_the_pull_progress():
    page = INDEX.read_text(encoding="utf-8")
    assert 'id="pull-progress"' in page


def test_index_html_has_no_runs_tab():
    page = INDEX.read_text(encoding="utf-8")
    assert 'data-tab="runs"' not in page and 'id="tab-runs"' not in page
    assert "run-list" not in page


def apply_buttons(shown: dict) -> int:
    return shown["text"].count("Build this job's application packet")


def test_a_job_being_built_shows_what_its_run_is_doing_in_its_row():
    building = run(1, [12, 14], "running", job=12, step="Tailoring your resume")
    shown = run_page(views([job(12), job(14), job(16)], [building]))
    assert "Tailoring your resume…" in shown["text"]
    assert "Queued" in shown["text"]  # #14 waits its turn in the same run
    assert apply_buttons(shown) == 1  # only #16 can be applied to now


def test_a_job_whose_run_has_not_started_says_it_is_queued():
    shown = run_page(views([job(12)], [run(1, [12], "queued")]))
    assert "Queued" in shown["text"] and apply_buttons(shown) == 0


QUESTIONS = ["Did you lead the team on the agents project?", "Roughly how many users?"]


def waiting(**extra):
    return run(1, [12], "waiting", job=12, step="Tailoring your resume", ask=1, kind="resume",
               questions=QUESTIONS, **extra)  # fmt: skip


def test_a_run_with_questions_waits_for_you_to_open_them():
    shown = run_page(views([job(12)], [waiting()]))
    assert "Answer questions" in shown["text"]
    assert "questions-dialog" not in shown["opened"]  # it waits for the button


def test_the_answer_button_opens_the_questions_and_sends_your_answers():
    shown = run_page(
        views([job(12)], [waiting()]),
        actions=[{"click": "answer", "id": 12}, {"answers": ["Yes, four of us", "About 2,000"]}],
    )
    assert all(q in shown["text"] for q in QUESTIONS)
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/runs/answer"]
    assert sent == [{"run": 1, "ask": 1, "answers": ["Yes, four of us", "About 2,000"]}]
    assert "questions-dialog" not in shown["opened"]  # closed once sent
    assert shown["banner"] == ""
    # the run still says it is waiting until it reads them: the row doesn't ask again
    assert "Answer questions" not in shown["text"] and "Tailoring your resume…" in shown["text"]


def test_the_questions_say_what_they_are_about():
    shown = run_page(views([job(12)], [waiting()]), actions=[{"click": "answer", "id": 12}])
    assert "questions-dialog" in shown["opened"]
    assert "#12 Acme — ML Engineer 12: questions about your resume" in shown["text"]


def test_the_questions_can_be_skipped():
    shown = run_page(
        views([job(12)], [waiting()]), actions=[{"click": "answer", "id": 12}, "skip-questions"]
    )
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/runs/answer"]
    assert sent == [{"run": 1, "ask": 1, "skip": True}]


def poll_views(jobs: list[dict], before: dict, after: dict, jobs_after: list[dict]) -> dict:
    out = views(jobs)
    out["/api/runs"] = [{"runs": [before]}, {"runs": [after]}]
    out["/api/jobs"] = [jobs_view(jobs), jobs_view(jobs_after)]
    return out


def test_a_finished_build_says_its_packet_is_ready_to_review():
    before = run(1, [12], "running", job=12, step="Checking your packet")
    after = run(1, [12], "done", results={"12": {"state": "built", "message": ""}})
    ready = job(12, status="ready", can_apply=False, can_open=True)
    shown = run_page(poll_views([job(12)], before, after, [ready]), actions=["poll"])
    assert any("#12's packet is ready" in s for s in shown["text"])
    assert "Review" in shown["text"]


def test_a_failed_build_says_why():
    before = run(1, [12], "running", job=12, step="Tailoring your resume")
    failed = {"12": {"state": "failed", "message": "the agent isn't signed in"}}
    after = run(1, [12], "failed", code=1, results=failed)
    shown = run_page(poll_views([job(12)], before, after, [job(12)]), actions=["poll"])
    assert shown["banner"] == "Couldn't build #12's packet: the agent isn't signed in"


# --- reviewing a built packet ---

REVIEW = {
    "id": 12,
    "title": "ML Engineer 12",
    "company": "Acme",
    "status": "ready",
    "url": "https://acme.example/jobs/12",
    "checks": ["12_Acme_Cover_Letter.docx has blanks to fill: [why]"],
    "pieces": [
        {"piece": "resume", "label": "Resume", "file": "12_Acme_Resume.docx",
         "text": "Jane Doe\nBuilt agents at Acme."},
        {"piece": "letter", "label": "Cover letter", "file": "12_Acme_Cover_Letter.docx",
         "text": "Dear Acme,\nI want to [why]."},
    ],
    "files": ["12_Acme_Cover_Letter.docx", "12_Acme_Resume.docx", "notes.md"],
}  # fmt: skip


def packet_preview(approved, digest="first", text="Jane <b>Doe</b>"):
    return {
        "packet": "12_Acme",
        "digest": digest,
        "approved": approved,
        "documents": [
            {"name": "12_Acme_Resume.docx", "kind": "resume", "text": text},
        ],
        "answers": {
            "present": True,
            "file": "answers.md",
            "text": "## 1. Why?\nAgents.",
            "items": [],
        },
    }


def review_views(jobs=None, runs=None, approved=True):
    out = views(jobs or [job(12, status="ready", can_apply=False, can_open=True)], runs)
    out["/api/review/12"] = REVIEW
    out["/api/review/preview?job_id=12"] = packet_preview(approved)
    out["/api/review/approve"] = {"job_id": 12, "approved": True}
    out["/api/review/revise"] = {"run": run(2, [12], "queued", what="revise")}
    return out


def test_a_built_packet_opens_for_review_over_the_page():
    shown = run_page(review_views(), actions=[{"click": "review", "id": 12}])
    assert "review-dialog" in shown["opened"]
    assert "Jane Doe" in shown["text"] and "Built agents at Acme." in shown["text"]
    assert "12_Acme_Cover_Letter.docx has blanks to fill: [why]" in shown["text"]
    assert "/api/review/12/packet.zip" in shown["links"]
    assert "/api/packet/12/12_Acme_Resume.docx" in shown["links"]
    assert "https://acme.example/jobs/12" in shown["links"]


def test_the_review_shows_the_packet_as_plain_text_with_an_approve_button():
    shown = run_page(review_views(approved=False), actions=[{"click": "review", "id": 12}])
    assert "Jane <b>Doe</b>" in shown["packetPreview"]  # text, so the tag is not markup
    assert "Agents." in shown["packetPreview"]
    assert shown["reviewApprove"]["shown"] and not shown["reviewApprove"]["disabled"]


def test_the_archive_download_stays_off_until_the_packet_is_approved():
    shown = run_page(review_views(approved=False), actions=[{"click": "review", "id": 12}])
    assert shown["reviewZip"] == {"href": "", "disabled": True}
    assert "/api/review/12/packet.zip" not in shown["links"]
    assert "Not approved" in shown["reviewApprove"]["status"]


def test_approving_enables_the_archive_download():
    out = review_views(approved=False)
    out["/api/review/preview?job_id=12"] = [packet_preview(False), packet_preview(True)]
    shown = run_page(out, actions=[{"click": "review", "id": 12}, "approve"])
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/review/approve"]
    assert sent == [{"job_id": 12, "digest": "first"}]  # the version shown
    assert shown["reviewApprove"]["disabled"]  # approved: nothing more to press
    assert shown["reviewZip"]["href"] == "/api/review/12/packet.zip"


def test_a_packet_revision_goes_to_the_packet_route_with_the_job_id():
    shown = run_page(
        review_views(),
        actions=[{"click": "review", "id": 12}, {"packetRevise": "Shorter"}],
    )
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/review/revise"]
    assert sent == [{"job_id": 12, "piece": "resume", "notes": "Shorter"}]


def test_an_approved_packet_offers_its_archive():
    shown = run_page(review_views(approved=True), actions=[{"click": "review", "id": 12}])
    assert shown["reviewZip"] == {"href": "/api/review/12/packet.zip", "disabled": False}


def test_the_review_says_when_it_left_out_a_stored_link_that_is_not_a_web_page():
    out = review_views()
    out["/api/review/12"] = REVIEW | {"url": "", "skipped": "https://[bad"}
    shown = run_page(out, actions=[{"click": "review", "id": 12}])
    note = [t for t in shown["text"] if "https://[bad" in t]
    assert note == ["This job's stored link isn't a web page, so it can't open: https://[bad"]
    assert "https://[bad" not in shown["links"]


def test_the_review_says_nothing_about_a_link_it_opens():
    shown = run_page(review_views(), actions=[{"click": "review", "id": 12}])
    assert not [t for t in shown["text"] if "isn't a web page" in t]
    assert "https://acme.example/jobs/12" in shown["links"]


def test_the_review_shows_each_piece_in_turn():
    shown = run_page(review_views(), actions=[{"click": "review", "id": 12}, {"tab": "letter"}])
    assert "Dear Acme," in shown["text"] and "Jane Doe" not in shown["text"]
    assert "/api/packet/12/12_Acme_Cover_Letter.docx" in shown["links"]


def test_the_review_asks_the_ai_to_change_the_piece_shown():
    shown = run_page(
        review_views(),
        actions=[{"click": "review", "id": 12}, {"tab": "letter"}, {"revise": "Warmer opening"}],
    )
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/review/revise"]
    assert sent == [{"id": 12, "piece": "letter", "request": "Warmer opening"}]
    assert shown["banner"] == ""


def test_the_review_says_why_an_applied_jobs_documents_cant_be_revised():
    def shown(**changed):
        out = undo_views()
        out["/api/review/12"] = [page | changed for page in out["/api/review/12"]]
        return run_page(out, actions=[{"click": "review", "id": 12}])

    kept = "#12 is marked applied, so its documents stay as they are"
    applied = shown(status="applied", kept=kept)
    assert applied["reviewRevise"] == {"disabled": True, "request": True, "kept": kept}
    assert applied["reviewUndo"] == {"shown": True, "disabled": False}
    ready = shown(kept="")
    assert ready["reviewRevise"] == {"disabled": False, "request": False, "kept": ""}


def ended_revise_views(result: dict, state: str) -> dict:
    """#12's review, whose change request runs and ends before the page's first look at its
    runs: the page never sees it run."""
    out = review_views()
    done = run(2, [12], state, what="revise", results={"12": result})
    out["/api/runs"] = [{"runs": []}, {"runs": [done]}]
    return out


def test_a_change_that_ends_before_the_page_sees_it_run_still_shows_in_the_review():
    page = ended_revise_views({"state": "revised", "message": "letter revised"}, "done")
    actions = [{"click": "review", "id": 12}, {"tab": "letter"}, {"revise": "Warmer opening"}]
    shown = run_page(page, actions=actions)
    assert "Made your change: the preview shows it" in shown["text"]
    assert len([c for c in shown["calls"] if c["path"] == "/api/review/12"]) == 2  # reloaded


def test_a_change_that_fails_before_the_page_sees_it_run_says_why_in_the_review():
    page = ended_revise_views({"state": "failed", "message": "claude isn't signed in"}, "failed")
    actions = [{"click": "review", "id": 12}, {"revise": "Warmer opening"}]
    shown = run_page(page, actions=actions)
    assert "Couldn't make your change: claude isn't signed in" in shown["text"]
    assert shown["banner"] == ""


def test_an_empty_change_request_is_not_sent():
    shown = run_page(review_views(), actions=[{"click": "review", "id": 12}, {"revise": "  "}])
    assert not [c for c in shown["calls"] if c["path"] == "/api/review/revise"]


def test_the_review_says_while_the_ai_revises_a_piece():
    revising = run(2, [12], "running", what="revise", job=12, step="Revising your resume")
    shown = run_page(review_views(runs=[revising]), actions=[{"click": "review", "id": 12}])
    assert "Revising your resume…" in shown["text"]


# --- the review's PDFs, where the server can make them ---


def pdf_review(**versions):
    """#12's review with a PDF of each document, at the version of its file given ("" for one
    the server couldn't read)."""
    versions = {"resume": "r1", "letter": "l1"} | versions
    pieces = [
        p | {"pdf": p["file"].replace(".docx", ".pdf"), "version": versions.get(p["piece"], "")}
        for p in REVIEW["pieces"]
    ]
    return REVIEW | {"pdf": True, "pieces": pieces}


def pdf_views():
    out = review_views()
    out["/api/review/12"] = pdf_review()
    out["/api/review/12/pdf/resume"] = {"pdf": "12_Acme_Resume.pdf", "version": "r1"}
    out["/api/review/12/pdf/letter"] = {"pdf": "12_Acme_Cover_Letter.pdf", "version": "l1"}
    return out


# LibreOffice's PDFs ask the viewer to open its sidebar, which in Firefox covers the page: the
# frame asks Firefox (pagemode) and Chrome (navpanes) for the page alone.
PAGE_ONLY = "#pagemode=none&navpanes=0"
RESUME_FRAME = "/api/review/12/resume.pdf?version=r1" + PAGE_ONLY
LETTER_FRAME = "/api/review/12/letter.pdf?version=l1" + PAGE_ONLY


def test_the_review_shows_each_document_as_its_rendered_pdf():
    shown = run_page(pdf_views(), actions=[{"click": "review", "id": 12}])
    assert "/api/review/12/pdf/resume" in [c["path"] for c in shown["calls"]]
    assert shown["frames"] == [RESUME_FRAME]
    assert "Jane Doe" not in shown["text"]  # the pages, not the text
    assert "/api/review/12/resume.pdf" in shown["links"]  # Download 12_Acme_Resume.pdf
    assert "Download 12_Acme_Resume.pdf" in shown["text"]
    assert "/api/packet/12/12_Acme_Resume.docx" in shown["links"]  # the .docx still downloads


def test_the_review_renders_every_documents_pdf_as_it_opens():
    shown = run_page(pdf_views(), actions=[{"click": "review", "id": 12}])
    renders = [c["path"] for c in shown["calls"] if "/pdf/" in c["path"]]
    assert renders == ["/api/review/12/pdf/resume", "/api/review/12/pdf/letter"]
    shown = run_page(pdf_views(), actions=[{"click": "review", "id": 12}, {"tab": "letter"}])
    assert shown["frames"] == [LETTER_FRAME]
    renders = [c["path"] for c in shown["calls"] if "/pdf/" in c["path"]]
    assert len(renders) == 2  # picking the tab asks for nothing more


def test_the_pdf_shown_is_not_loaded_again_when_another_documents_pdf_is_ready():
    letter = "/api/review/12/pdf/letter"
    shown = run_page(
        pdf_views(),
        held=[letter],  # the resume shows first, the letter's PDF comes after
        actions=[{"click": "review", "id": 12}, {"release": letter, "n": 1}],
    )
    assert shown["withPdfs"]["disabled"] is False  # drawn again: every PDF is ready
    assert shown["frames"] == [RESUME_FRAME]
    assert shown["frameLoads"] == [RESUME_FRAME]


def test_the_pdf_shown_is_not_loaded_again_on_approving_or_unticking_the_pdfs():
    out = pdf_views()
    out["/api/review/preview?job_id=12"] = [packet_preview(False), packet_preview(True)]
    shown = run_page(
        out, actions=[{"click": "review", "id": 12}, "approve", {"uncheck": "review-with-pdfs"}]
    )
    assert shown["reviewZip"]["href"] == "/api/review/12/packet.zip"
    assert shown["frames"] == [RESUME_FRAME]
    assert shown["frameLoads"].count(RESUME_FRAME) == 1


def test_changing_tab_shows_that_documents_pdf_and_coming_back_the_first():
    opened = {"click": "review", "id": 12}
    shown = run_page(pdf_views(), actions=[opened, {"tab": "letter"}])
    assert shown["frames"] == [LETTER_FRAME]
    shown = run_page(pdf_views(), actions=[opened, {"tab": "letter"}, {"tab": "resume"}])
    assert shown["frames"] == [RESUME_FRAME]


NEW_RESUME_FRAME = RESUME_FRAME.replace("r1", "r2")
RENDER_RESUME = "/api/review/12/pdf/resume"


def test_a_review_reloaded_after_an_undo_loads_the_documents_new_pdf():
    out = pdf_views()
    before = pdf_review(resume="r2")
    before["pieces"][0]["undo"] = True
    out["/api/review/12"] = [before, pdf_review()]
    out[RENDER_RESUME] = [{"pdf": "12_Acme_Resume.pdf", "version": v} for v in ("r2", "r1")]
    out["/api/review/undo"] = {"undone": "resume", "flags": []}
    shown = run_page(out, actions=[{"click": "review", "id": 12}, "undo"], confirm=True)
    assert shown["frames"] == [RESUME_FRAME]
    assert shown["frameLoads"] == [NEW_RESUME_FRAME, RESUME_FRAME]


def revised_pdf_views(**versions):
    """#12's review, its files at these versions once a change request has ended."""
    out = pdf_views()
    done = run(2, [12], "done", what="revise", results={"12": {"state": "revised"}})
    out["/api/runs"] = [{"runs": []}, {"runs": [done]}]
    out["/api/review/12"] = [pdf_review(), pdf_review(**versions)]
    return out


REVISED = [{"click": "review", "id": 12}, {"revise": "Shorter"}]


def test_a_change_to_another_document_keeps_the_pdf_being_read():
    shown = run_page(revised_pdf_views(letter="l2"), actions=REVISED)
    assert "Made your change: the preview shows it" in shown["text"]
    assert shown["frames"] == shown["frameLoads"] == [RESUME_FRAME]
    renders = [c["path"] for c in shown["calls"] if "/pdf/" in c["path"]]
    assert renders.count(RENDER_RESUME) == 1
    assert renders.count("/api/review/12/pdf/letter") == 2  # the changed one is made again


def test_a_change_to_the_document_being_read_shows_its_new_pdf():
    out = revised_pdf_views(resume="r2")
    out[RENDER_RESUME] = [{"pdf": "12_Acme_Resume.pdf", "version": v} for v in ("r1", "r2")]
    shown = run_page(out, actions=REVISED)
    assert shown["frames"] == [NEW_RESUME_FRAME]
    assert shown["frameLoads"] == [RESUME_FRAME, NEW_RESUME_FRAME]


def test_a_pdf_made_from_a_newer_file_than_the_review_read_is_known_by_its_own_version():
    """The file changed after the review's answer and before its PDF was made, then was put
    back: the PDF shown is the changed one's, so the reload must not keep it."""
    out = revised_pdf_views()
    out[RENDER_RESUME] = [{"pdf": "12_Acme_Resume.pdf", "version": v} for v in ("r2", "r1")]
    shown = run_page(out, actions=REVISED)
    assert shown["frameLoads"] == [NEW_RESUME_FRAME, RESUME_FRAME]


def test_a_document_whose_version_is_unknown_loads_again():
    out = revised_pdf_views(resume="")
    shown = run_page(out, actions=REVISED)
    assert shown["frameLoads"] == [RESUME_FRAME, RESUME_FRAME]


def test_a_rebuild_that_ends_while_its_review_is_open_shows_the_new_pdf():
    out = pdf_views()
    going = run(2, [12], "running", job=12)
    done = run(2, [12], "done", results={"12": {"state": "built", "message": ""}})
    out["/api/runs"] = [{"runs": [going]}, {"runs": [done]}]
    out["/api/review/12"] = [pdf_review(), pdf_review(resume="r2")]
    out[RENDER_RESUME] = [{"pdf": "12_Acme_Resume.pdf", "version": v} for v in ("r1", "r2")]
    shown = run_page(out, actions=[{"click": "review", "id": 12}, "poll"])
    assert shown["frameLoads"] == [RESUME_FRAME, NEW_RESUME_FRAME]


def test_download_for_submission_includes_the_pdfs_unless_unticked():
    shown = run_page(pdf_views(), actions=[{"click": "review", "id": 12}])
    assert "/api/review/12/packet-with-pdfs.zip" in shown["links"]
    assert "/api/review/12/packet.zip" not in shown["links"]
    shown = run_page(
        pdf_views(), actions=[{"click": "review", "id": 12}, {"uncheck": "review-with-pdfs"}]
    )
    assert "/api/review/12/packet.zip" in shown["links"]
    assert "/api/review/12/packet-with-pdfs.zip" not in shown["links"]


def test_download_for_submission_offers_the_pdfs_only_once_every_one_is_ready():
    shown = run_page(pdf_views(), actions=[{"click": "review", "id": 12}])
    assert shown["withPdfs"] == {"shown": True, "checked": True, "disabled": False}
    shown = run_page(
        pdf_views(),
        pending=["/api/review/12/pdf/letter"],  # the resume is ready, the letter still renders
        actions=[{"click": "review", "id": 12}],
    )
    assert shown["withPdfs"]["disabled"] is True
    assert "/api/review/12/packet.zip" in shown["links"]
    assert "/api/review/12/packet-with-pdfs.zip" not in shown["links"]
    assert any("Making the PDFs" in s for s in shown["text"])


def test_a_pdf_that_failed_unticks_include_pdfs_and_the_review_says_why():
    shown = run_page(
        pdf_views(),
        failing={"/api/review/12/pdf/letter": "Couldn't make the PDF: Word crashed"},
        actions=[{"click": "review", "id": 12}],  # the resume, which rendered, is showing
    )
    assert shown["frames"] == [RESUME_FRAME]
    assert shown["withPdfs"] == {"shown": True, "checked": False, "disabled": True}
    assert "/api/review/12/packet.zip" in shown["links"]
    assert "/api/review/12/packet-with-pdfs.zip" not in shown["links"]
    assert any("Cover letter" in s and "Couldn't make the PDF: Word crashed" in s
               for s in shown["text"])  # fmt: skip
    assert shown["banner"] == ""


def test_a_server_without_pdfs_hides_include_pdfs():
    shown = run_page(review_views(), actions=[{"click": "review", "id": 12}])
    assert shown["withPdfs"]["shown"] is False


def test_a_server_without_pdfs_shows_the_text_and_says_why():
    shown = run_page(review_views(), actions=[{"click": "review", "id": 12}])
    assert shown["frames"] == []
    assert "Jane Doe" in shown["text"]
    assert any("isn't available on this server" in s for s in shown["text"])
    assert not [c for c in shown["calls"] if "/pdf/" in c["path"]]
    assert not [link for link in shown["links"] if link.endswith(".pdf")]


def test_a_pdf_that_fails_to_render_falls_back_to_the_text():
    shown = run_page(
        pdf_views(),
        failing={"/api/review/12/pdf/resume": "Couldn't make the PDF: Word crashed"},
        actions=[{"click": "review", "id": 12}],
    )
    assert shown["frames"] == []
    assert "Jane Doe" in shown["text"]
    assert any("Couldn't make the PDF: Word crashed" in s for s in shown["text"])
    assert "/api/review/12/resume.pdf" not in shown["links"]
    assert shown["banner"] == ""  # said in the review, not over the page


# --- the review's Word pages, drawn from each document's layout ---


def word_page(*paragraphs, breaks=()):
    """A docx_page layout: one paragraph per text, a page break before each index in breaks."""
    blocks = []
    for i, text in enumerate(paragraphs):
        if i in breaks:
            blocks.append({"kind": "break"})
        blocks.append(
            {"kind": "p", "align": "left", "left": 0, "right": 0, "first": 0, "before": 0,
             "after": 0, "line": 1, "rule": "auto", "font": "Garamond", "size": 11,
             "tabs": [{"pos": 504, "align": "right"}],
             "marker": {"text": "•", "suffix": "tab", "font": "Garamond", "size": 11},
             "runs": [{"text": text, "font": "Garamond", "size": 11, "bold": True},
                      {"tab": True}, {"text": "2026", "font": "Garamond", "size": 11}]}
        )  # fmt: skip
    return {
        "page": {"width": 612, "height": 792, "top": 72, "right": 72, "bottom": 72, "left": 72},
        "tab": 36,
        "blocks": blocks,
    }


def page_views(pdf=False, **page):
    out = pdf_views() if pdf else review_views()
    review = out["/api/review/12"]
    resume, *rest = review["pieces"]
    layout = word_page("Jane Doe", "Built agents at Acme.", **page)
    out["/api/review/12"] = review | {"pieces": [resume | {"page": layout}, *rest]}
    return out


def test_the_review_draws_a_word_document_as_its_page():
    shown = run_page(page_views(), actions=[{"click": "review", "id": 12}])
    assert shown["sheets"] == ["•|Jane Doe|2026|•|Built agents at Acme.|2026"]
    assert shown["frames"] == []
    assert any("Word may break a line" in s for s in shown["text"])


def test_the_review_says_what_the_drawn_page_leaves_out_until_the_pdf_shows():
    views = page_views()
    views["/api/review/12"]["pieces"][0]["page"]["notes"] = ["A chart <b>isn't</b> shown."]
    shown = run_page(views, actions=[{"click": "review", "id": 12}])
    assert any(s.endswith("differently. A chart <b>isn't</b> shown.") for s in shown["text"])
    views = page_views(pdf=True)
    views["/api/review/12"]["pieces"][0]["page"]["notes"] = ["A chart isn't shown."]
    shown = run_page(views, actions=[{"click": "review", "id": 12}])
    assert not any("A chart" in s for s in shown["text"])


def test_every_sheet_has_the_documents_header_and_footer():
    views = page_views(breaks=(1,))
    layout = views["/api/review/12"]["pieces"][0]["page"]
    [name] = word_page("Jane Doe, page header")["blocks"]
    [foot] = word_page("Page footer")["blocks"]
    layout["header"] = {"blocks": [name], "distance": 36}
    layout["footer"] = {"blocks": [foot], "distance": 36}
    shown = run_page(views, actions=[{"click": "review", "id": 12}])
    assert shown["sheets"] == [
        "•|Jane Doe, page header|2026|•|Jane Doe|2026|•|Page footer|2026",
        "•|Jane Doe, page header|2026|•|Built agents at Acme.|2026|•|Page footer|2026",
    ]


def test_an_image_is_drawn_at_its_size_from_the_reviews_own_route():
    views = page_views()
    [p, *_] = views["/api/review/12"]["pieces"][0]["page"]["blocks"]
    alt = '<img src=x onerror="alert(1)">'
    p["runs"] += [
        {"image": "my photo.png", "width": 72, "height": 36.5, "alt": alt},
        {"image": None, "width": 10, "height": 10, "alt": "a type the page can't show"},
    ]
    shown = run_page(views, actions=[{"click": "review", "id": 12}])
    assert shown["pageImages"] == [
        {"src": "/api/review/12/image/resume/my%20photo.png", "alt": alt,
         "width": "72pt", "height": "36.5pt"}
    ]  # fmt: skip
    assert shown["markup"] == []  # the document's words are never parsed as markup


def test_a_page_break_starts_a_new_sheet():
    shown = run_page(page_views(breaks=(1,)), actions=[{"click": "review", "id": 12}])
    assert shown["sheets"] == ["•|Jane Doe|2026", "•|Built agents at Acme.|2026"]


def test_the_page_shows_until_the_pdf_is_ready_and_then_the_pdf():
    shown = run_page(page_views(pdf=True), actions=[{"click": "review", "id": 12}])
    assert shown["frames"] == [RESUME_FRAME]
    assert shown["sheets"] == []
    failed = run_page(
        page_views(pdf=True),
        failing={"/api/review/12/pdf/resume": "Couldn't make the PDF: Word crashed"},
        actions=[{"click": "review", "id": 12}],
    )
    assert len(failed["sheets"]) == 1 and failed["frames"] == []
    assert any("Couldn't make the PDF: Word crashed" in s for s in failed["text"])


# Where the drawn page breaks: planPages lays measured blocks (px from each block's top: its
# height, where its text ends, its space before, the boundaries between its lines and, in a
# table, which of those to avoid and where its header rows end) onto
# sheets with room px each, as a list of sheets of pieces {at: block, from, to}.

ROOM = 100


def block(height, *, bottom=None, before=0, lines=1, **flags):
    """A measured block: lines of equal height filling it below its space before."""
    bottom = height if bottom is None else bottom
    step = (bottom - before) / lines
    cuts = [round(before + step * k, 2) for k in range(1, lines)]
    return {"height": height, "bottom": bottom, "before": before, "cuts": cuts} | flags


def plan(*items):
    shown = run_page(views([]), call=["planPages", list(items), ROOM])
    return [[(p["at"], p["from"], p["to"]) for p in sheet] for sheet in shown["called"]]


def test_blocks_that_fit_share_a_sheet():
    assert plan(block(40), block(40)) == [[(0, 0, None), (1, 0, None)]]


def test_a_page_break_starts_a_sheet_and_keeps_the_space_before():
    assert plan(block(10), {"kind": "break"}, block(20, before=5)) == [
        [(0, 0, None)],
        [(2, 0, None)],
    ]


def test_a_block_that_runs_past_the_margin_starts_the_next_sheet_without_its_space_before():
    assert plan(block(70), block(50, before=10)) == [[(0, 0, None)], [(1, 10, None)]]


def test_space_after_may_run_past_the_bottom_margin():
    assert plan(block(105, bottom=95), block(10)) == [[(0, 0, None)], [(1, 0, None)]]


def test_a_paragraph_taller_than_the_space_left_splits_at_a_line_boundary():
    assert plan(block(70), block(50, lines=5)) == [[(0, 0, None), (1, 0, 30)], [(1, 30, None)]]


def test_a_paragraph_longer_than_a_sheet_runs_over_as_many_as_it_needs():
    assert plan(block(250, lines=25)) == [[(0, 0, 100)], [(0, 100, 200)], [(0, 200, None)]]


def test_keep_lines_moves_the_paragraph_whole():
    assert plan(block(70), block(50, lines=5, keep_lines=True)) == [
        [(0, 0, None)],
        [(1, 0, None)],
    ]


def test_keep_lines_still_splits_a_paragraph_taller_than_a_sheet():
    assert plan(block(10), block(150, lines=15, keep_lines=True)) == [
        [(0, 0, None)],
        [(1, 0, 100)],
        [(1, 100, None)],
    ]


def test_widow_control_leaves_no_last_line_alone_at_the_top():
    assert plan(block(60), block(50, lines=5)) == [[(0, 0, None), (1, 0, 40)], [(1, 40, None)]]
    assert plan(block(60), block(50, lines=5, widow=True)) == [
        [(0, 0, None), (1, 0, 30)],
        [(1, 30, None)],
    ]


def test_widow_control_leaves_no_first_line_alone_at_the_bottom():
    assert plan(block(85), block(50, lines=5, widow=True)) == [
        [(0, 0, None)],
        [(1, 0, None)],
    ]


def test_keep_with_next_moves_a_heading_to_the_sheet_its_paragraph_starts_on():
    body, heading, para = block(80), block(15, before=5), block(30, lines=3)
    assert plan(body, heading, para) == [[(0, 0, None), (1, 0, None)], [(2, 0, None)]]
    kept = heading | {"keep_next": True}
    assert plan(body, kept, para) == [[(0, 0, None)], [(1, 5, None), (2, 0, None)]]


def test_keep_with_next_is_dropped_when_what_it_keeps_together_is_taller_than_a_sheet():
    kept = block(60, lines=6, keep_next=True)
    assert plan(block(10), kept, kept, block(10)) == [
        [(0, 0, None), (1, 0, None), (2, 0, 30)],
        [(2, 30, None), (3, 0, None)],
    ]


def test_a_table_split_across_sheets_repeats_its_header_rows_atop_the_next():
    table = block(60, lines=6, header=10)  # rows 10 px tall, the first a header row
    assert plan(block(70), table) == [[(0, 0, None), (1, 0, 30)], [(1, 0, 10), (1, 30, None)]]
    assert plan(block(70), block(60, lines=6)) == [[(0, 0, None), (1, 0, 30)], [(1, 30, None)]]


def test_a_table_longer_than_two_sheets_repeats_its_header_rows_on_each():
    table = block(250, lines=25, header=10)
    assert plan(table) == [[(0, 0, 100)], [(0, 0, 10), (0, 100, 190)], [(0, 0, 10), (0, 190, None)]]


def test_a_table_moved_whole_to_the_next_sheet_has_its_header_rows_once():
    assert plan(block(95), block(30, lines=3, header=10)) == [[(0, 0, None)], [(1, 0, None)]]


def test_a_row_is_not_split_at_a_cut_that_breaks_a_rule_of_a_cell_paragraph():
    # one row of a five-line, widow-controlled paragraph: its first and last line never go alone
    row = block(50, lines=5, avoid=[10, 40])
    assert plan(block(60), row) == [[(0, 0, None), (1, 0, 30)], [(1, 30, None)]]
    assert plan(block(90), row) == [[(0, 0, None)], [(1, 0, None)]]


def test_a_row_is_not_split_inside_a_cell_paragraph_that_keeps_its_lines_together():
    # rows end at 20 and 50; the second row's three lines keep together
    table = block(50, lines=5, avoid=[30, 40])
    assert plan(block(55), table) == [[(0, 0, None), (1, 0, 20)], [(1, 20, None)]]


def test_a_cell_paragraphs_rules_are_dropped_in_a_row_taller_than_a_sheet():
    row = block(150, lines=15, avoid=[10 * n for n in range(1, 15)])
    assert plan(block(10), row) == [[(0, 0, None)], [(1, 0, 100)], [(1, 100, None)]]


def test_a_tables_header_rows_are_not_left_alone_at_the_bottom_of_a_sheet():
    # two header rows of 10 px, then rows of 20 px that can't split
    table = block(60, header=20) | {"cuts": [10, 20, 40]}
    for above in (75, 65):  # room for both header rows, and for part of a row under them
        assert plan(block(above), table) == [[(0, 0, None)], [(1, 0, None)]]
    assert plan(block(60), table) == [[(0, 0, None), (1, 0, 40)], [(1, 0, 20), (1, 40, None)]]


def test_a_heading_kept_with_a_table_goes_with_it_when_only_its_header_rows_would_fit():
    heading = block(10, keep_next=True)
    table = block(50, header=10) | {"cuts": [10, 30]}
    assert plan(block(75), heading, table) == [[(0, 0, None)], [(1, 0, None), (2, 0, None)]]


def test_a_piece_without_a_layout_still_shows_its_text():
    shown = run_page(page_views(), actions=[{"click": "review", "id": 12}, {"tab": "letter"}])
    assert shown["sheets"] == []
    assert "Dear Acme," in shown["text"]


def test_a_document_made_from_another_piece_is_only_shown_and_says_what_changes_it():
    views = review_views()
    references = {
        "piece": "references",
        "label": "References",
        "file": "references.md",
        "text": "Lee Park",
        "page": None,
        "undo": True,
        "remove": True,
        "pdf": "",
    }
    made = {**references, "piece": "references_doc", "label": "References document",
            "file": "Jane_Doe_References.docx", "undo": False, "remove": False,
            "follows": "references"}  # fmt: skip
    views["/api/review/12"] = {**REVIEW, "pieces": [*REVIEW["pieces"], references, made]}
    shown = run_page(views, actions=[{"click": "review", "id": 12}, {"tab": "references"}])
    assert shown["reviewForm"] and shown["reviewUndo"]["shown"]
    shown = run_page(views, actions=[{"click": "review", "id": 12}, {"tab": "references_doc"}])
    assert not shown["reviewForm"] and not shown["reviewUndo"]["shown"]
    said = " ".join(shown["text"])
    assert "Made from your references" in said and "Lee Park" in said


def undo_views(runs=None, failing=False):
    """The review of #12, whose resume a revision changed (an earlier version to put back)."""
    out = review_views(runs=runs)
    resume, letter = REVIEW["pieces"]
    changed = {**REVIEW, "pieces": [{**resume, "undo": True}, {**letter, "undo": False}]}
    undone = {**REVIEW, "pieces": [{**resume, "undo": False}, {**letter, "undo": False}]}
    out["/api/review/12"] = [changed, undone]
    out["/api/review/undo"] = {"undone": "resume", "flags": []}
    return out


def test_the_review_offers_undo_only_for_a_piece_a_revision_changed():
    shown = run_page(undo_views(), actions=[{"click": "review", "id": 12}])
    assert shown["reviewUndo"] == {"shown": True, "disabled": False}
    shown = run_page(undo_views(), actions=[{"click": "review", "id": 12}, {"tab": "letter"}])
    assert shown["reviewUndo"]["shown"] is False


def test_undo_asks_first_then_puts_the_last_version_back():
    shown = run_page(undo_views(), actions=[{"click": "review", "id": 12}, "undo"], confirm=True)
    assert shown["confirms"] == [
        "Put back your resume as it was before its last change? That change is discarded."
    ]
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/review/undo"]
    assert sent == [{"id": 12, "piece": "resume"}]
    assert len([c for c in shown["calls"] if c["path"] == "/api/review/12"]) == 2  # reloaded
    assert shown["reviewUndo"]["shown"] is False and shown["banner"] == ""
    assert "Put back your resume as it was before its last change" in shown["text"]


def test_undo_does_nothing_when_the_person_cancels():
    shown = run_page(undo_views(), actions=[{"click": "review", "id": 12}, "undo"])
    assert len(shown["confirms"]) == 1
    assert not [c for c in shown["calls"] if c["path"] == "/api/review/undo"]


def test_undo_says_why_it_could_not_put_the_version_back():
    shown = run_page(
        undo_views(),
        failing={"/api/review/undo": "a run is working on #12's packet"},
        actions=[{"click": "review", "id": 12}, "undo"],
        confirm=True,
    )
    assert "Couldn't undo that change: a run is working on #12's packet" in shown["text"]


def test_undo_waits_while_a_run_works_on_the_packet():
    revising = run(2, [12], "running", what="revise", job=12, step="Revising your letter")
    shown = run_page(undo_views(runs=[revising]), actions=[{"click": "review", "id": 12}])
    assert shown["reviewUndo"] == {"shown": True, "disabled": True}


REPLACE = "/api/review/replace?job_id=12&piece=resume"
MY_EDIT = {"ownDocument": {"name": "Mine.docx"}}


def replace_views(**kw):
    out = review_views(**kw)
    out[REPLACE] = {"replaced": {"piece": "resume", "file": "12_Acme_Resume.docx", "pages": 2}}
    return out


def test_your_own_edited_document_replaces_the_piece_shown():
    shown = run_page(replace_views(), actions=[OPEN_REVIEW, MY_EDIT])
    sent = [c for c in shown["calls"] if c["path"] == REPLACE]
    assert [c["body"] for c in sent] == [{"file": "Mine.docx"}]
    assert sent[0]["headers"]["X-File-Name"] == "Mine.docx"
    assert len([c for c in shown["calls"] if c["path"] == "/api/review/12"]) == 2  # reloaded
    said = " ".join(shown["text"])
    assert "Replaced your resume with Mine.docx. Its PDF is 2 pages." in said
    assert shown["reviewReplace"] == {"shown": True, "disabled": False, "status": "", "error": "",
                                      "label": "Your edited resume (.docx)"}  # fmt: skip


def test_replacing_says_it_is_working_and_blocks_approving_meanwhile():
    shown = run_page(replace_views(approved=False), pending=[REPLACE],
                     actions=[OPEN_REVIEW, MY_EDIT, MY_EDIT, "approve"])  # fmt: skip
    assert len([c for c in shown["calls"] if c["path"] == REPLACE]) == 1
    assert not [c for c in shown["calls"] if c["path"] == "/api/review/approve"]
    assert shown["reviewReplace"]["disabled"] is True
    assert "making its PDF" in shown["reviewReplace"]["status"]


def test_a_refused_document_says_why():
    shown = run_page(replace_views(), failing={REPLACE: "it couldn't be made into a PDF"},
                     actions=[OPEN_REVIEW, MY_EDIT])  # fmt: skip
    why = "Couldn't replace your resume: it couldn't be made into a PDF"
    assert shown["reviewReplace"]["error"] == why
    assert shown["reviewReplace"]["disabled"] is False


def test_only_a_docx_is_sent():
    shown = run_page(replace_views(), actions=[OPEN_REVIEW, {"ownDocument": {"name": "cv.pdf"}}])
    assert not [c for c in shown["calls"] if c["path"] == REPLACE]
    assert "isn't a Word document" in shown["reviewReplace"]["error"]


def test_replacing_is_off_for_answers_and_for_a_job_applied_to():
    views = replace_views()
    answers = {"piece": "answers", "label": "Essay answers", "file": "answers.md", "text": "Hi"}
    views["/api/review/12"] = {**REVIEW, "pieces": [*REVIEW["pieces"], answers]}
    shown = run_page(views, actions=[OPEN_REVIEW, {"tab": "answers"}])
    assert shown["reviewReplace"]["shown"] is False
    views["/api/review/12"] = {**REVIEW, "status": "applied", "kept": "#12 is marked applied"}
    assert run_page(views, actions=[OPEN_REVIEW])["reviewReplace"]["shown"] is False


def test_replacing_waits_while_a_run_works_on_the_packet():
    revising = run(2, [12], "running", what="revise", job=12, step="Revising your letter")
    shown = run_page(replace_views(runs=[revising]), actions=[OPEN_REVIEW])
    assert shown["reviewReplace"]["disabled"] is True


def revision_views(after_results: dict, state: str = "done") -> dict:
    """The review's job with a revision running, then ended with after_results by the poll."""
    out = review_views()
    before = run(2, [12], "running", what="revise", job=12, step="Revising your resume")
    after = run(2, [12], state, what="revise", results=after_results)
    out["/api/runs"] = [{"runs": [before]}, {"runs": [after]}]
    return out


def test_a_failed_revision_says_why_inside_the_open_review():
    failed = {"12": {"state": "failed", "message": "the agent isn't signed in"}}
    shown = run_page(
        revision_views(failed, "failed"), actions=[{"click": "review", "id": 12}, "poll"]
    )
    assert "review-dialog" in shown["opened"]
    assert "Couldn't make your change: the agent isn't signed in" in shown["text"]
    assert shown["banner"] == ""  # not behind the review, where it can't be seen
    assert "Revising your resume…" not in shown["text"]


def test_a_finished_revision_says_so_inside_the_open_review():
    done = {"12": {"state": "revised", "message": ""}}
    shown = run_page(revision_views(done), actions=[{"click": "review", "id": 12}, "poll"])
    assert "Made your change: the preview shows it" in shown["text"]  # the review's own line
    assert "Made your change to #12's packet" not in shown["text"]  # no toast behind it
    reloads = [c for c in shown["calls"] if c["path"] == "/api/review/12"]
    assert len(reloads) == 2  # opened, then reloaded to show the change


def test_a_revision_outcome_clears_when_you_ask_for_another_change():
    failed = {"12": {"state": "failed", "message": "the agent isn't signed in"}}
    shown = run_page(
        revision_views(failed, "failed"),
        actions=[{"click": "review", "id": 12}, "poll", {"revise": "Shorter summary"}],
    )
    assert not any("Couldn't make your change" in s for s in shown["text"])


def test_a_revision_ending_with_the_review_closed_tells_the_page():
    failed = {"12": {"state": "failed", "message": "the agent isn't signed in"}}
    shown = run_page(revision_views(failed, "failed"), actions=["poll"])
    assert shown["banner"] == "Couldn't change #12's packet: the agent isn't signed in"


# --- Found another application requirement?: adding a piece the packet lacks ---

RESUME_ONLY = {
    **REVIEW,
    "pieces": REVIEW["pieces"][:1],
    "addable": [
        {"piece": "letter", "label": "Cover letter"},
        {"piece": "answers", "label": "Essay answers"},
    ],
}


def add_views(runs=None, review=None):
    out = review_views(runs=runs)
    out["/api/review/12"] = review if review is not None else RESUME_ONLY
    out["/api/review/add"] = {"run": run(2, [12], "queued", what="revise")}
    return out


def test_the_review_offers_to_add_what_the_packet_lacks():
    assert ">Found another application requirement?</h3>" in INDEX.read_text(encoding="utf-8")
    shown = run_page(add_views(), actions=[{"click": "review", "id": 12}])
    assert shown["reviewAdd"]["shown"] is True
    assert shown["reviewAdd"]["options"] == ["letter", "answers"]
    assert shown["reviewAdd"]["label"] == "What the form says about the cover letter (optional)"
    full = {**REVIEW, "addable": []}
    shown = run_page(add_views(review=full), actions=[{"click": "review", "id": 12}])
    assert shown["reviewAdd"]["shown"] is False


def test_a_form_that_asks_for_nothing_more_can_still_be_checked_again():
    asks = {"letter": False, "answers": False}
    review = {**RESUME_ONLY, "addable": [], "asks": asks}
    shown = run_page(add_views(review=review), actions=[{"click": "review", "id": 12}])
    assert shown["reviewAdd"]["shown"] is True and shown["reviewAdd"]["form"] is False


@pytest.mark.parametrize("letter", [True, False])
@pytest.mark.parametrize("answers", [True, False])
def test_the_packet_builder_offers_only_what_the_form_asks_for(letter, answers):
    review = {**RESUME_ONLY, "asks": {"letter": letter, "answers": answers}}
    shown = run_page(add_views(review=review), actions=[{"click": "review", "id": 12}])
    assert shown["packetBuild"]["questionsShown"] is answers
    want = ["resume"] + ["letter"] * letter + ["answers"] * answers
    assert shown["packetRevise"]["pieces"] == want


def test_pieces_the_packet_has_stay_revisable_whatever_the_form_asks():
    review = {**REVIEW, "asks": {"letter": False, "answers": False}}
    shown = run_page(add_views(review=review), actions=[{"click": "review", "id": 12}])
    have = [p["piece"] for p in REVIEW["pieces"]]
    assert shown["packetRevise"]["pieces"] == [
        p for p in ("resume", "letter", "answers") if p in have
    ]
    assert shown["packetBuild"]["questionsShown"] is ("answers" in have)


def test_an_older_server_without_addable_pieces_shows_no_add_section():
    shown = run_page(add_views(review=REVIEW), actions=[{"click": "review", "id": 12}])
    assert shown["reviewAdd"]["shown"] is False


def test_adding_a_cover_letter_asks_the_ai_to_write_it():
    shown = run_page(
        add_views(),
        actions=[{"click": "review", "id": 12}, {"add": "letter", "details": "  To Dana Lee "}],
    )
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/review/add"]
    assert sent == [{"id": 12, "piece": "letter", "details": "To Dana Lee"}]
    assert (
        "The AI is writing your cover letter: the review shows it once it's done" in shown["text"]
    )
    assert shown["banner"] == ""


def test_the_details_box_asks_for_the_essay_questions():
    shown = run_page(
        add_views(), actions=[{"click": "review", "id": 12}, {"add": "answers", "details": " "}]
    )
    assert shown["reviewAdd"]["label"] == "Paste the form's essay questions"
    assert "One question per line" in shown["reviewAdd"]["placeholder"]
    assert 'starting "Help text:"' in shown["reviewAdd"]["placeholder"]
    assert not [c for c in shown["calls"] if c["path"] == "/api/review/add"]
    assert "Paste the essay questions from the application form first" in shown["text"]


def test_an_add_the_server_refuses_says_why():
    shown = run_page(
        add_views(),
        failing={"/api/review/add": "the packet already has a cover letter"},
        actions=[{"click": "review", "id": 12}, {"add": "letter"}],
    )
    assert "Couldn't ask for that: the packet already has a cover letter" in shown["text"]


FOUND = {
    "read": True,
    "materials": ["Resume", "Cover Letter (optional)"],
    "missing": [
        {"piece": "letter", "label": "Cover letter",
         "why": "The form asks for a cover letter (optional)", "details": "Address it to Dana."},
        {"piece": "answers", "label": "Essay answers", "why": "The form asks 1 essay question",
         "details": "Why Acme?\nIn 200 words or fewer."},
    ],
    "rule": "",
    "message": "The form asks for what's picked below: check it, then have the AI write it.",
    "addable": RESUME_ONLY["addable"],
}  # fmt: skip


def check_views(found=None, review=None):
    out = add_views(review=review)
    out["/api/review/form"] = FOUND if found is None else found
    return out


def test_checking_the_form_again_marks_and_fills_in_what_it_asks_for():
    shown = run_page(check_views(), actions=[{"click": "review", "id": 12}, "check-form"])
    assert [c["body"] for c in shown["calls"] if c["path"] == "/api/review/form"] == [{"id": 12}]
    add = shown["reviewAdd"]
    assert add["check"] == {"text": "Check the form again", "disabled": False}
    assert add["suggested"] == ["letter", "answers"] and add["picked"] == "letter"
    assert add["details"] == "Address it to Dana."
    assert "The form asks for a cover letter (optional)" in add["found"]
    assert "The form asks 1 essay question" in add["found"]
    assert "The form asks for what's picked below" in add["found"]


def test_picking_another_suggested_piece_fills_in_its_essay_questions():
    shown = run_page(
        check_views(), actions=[{"click": "review", "id": 12}, "check-form", {"pickAdd": "answers"}]
    )
    assert shown["reviewAdd"]["details"] == "Why Acme?\nIn 200 words or fewer."
    assert shown["reviewAdd"]["label"] == "Paste the form's essay questions"


def test_the_filled_in_questions_are_sent_as_the_person_leaves_them():
    shown = run_page(
        check_views(),
        actions=[
            {"click": "review", "id": 12}, "check-form", {"add": "answers", "keep": True},
        ],
    )  # fmt: skip
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/review/add"]
    assert sent == [{"id": 12, "piece": "answers", "details": "Why Acme?\nIn 200 words or fewer."}]


def test_what_the_person_typed_is_never_replaced_by_a_suggestion():
    page = check_views()
    actions = [{"click": "review", "id": 12}, {"pickAdd": "answers"}]
    shown = run_page(page, actions=[*actions, "check-form"])
    assert shown["reviewAdd"]["picked"] == "letter"  # nothing typed yet: the first suggestion
    typed = {"type": "review-add-details", "text": "My own questions"}
    shown = run_page(page, actions=[*actions, typed, "check-form", {"pickAdd": "letter"}])
    assert shown["reviewAdd"]["details"] == "My own questions"


def test_a_form_that_cant_be_read_says_so_and_the_add_still_works():
    unread = {"read": False, "materials": [], "missing": [], "rule": "",
              "message": "Couldn't read the application form from the job's board.",
              "addable": RESUME_ONLY["addable"]}  # fmt: skip
    shown = run_page(
        check_views(found=unread),
        actions=[{"click": "review", "id": 12}, "check-form", {"add": "letter"}],
    )
    assert shown["reviewAdd"]["found"] == "Couldn't read the application form from the job's board."
    assert shown["reviewAdd"]["suggested"] == []
    assert [c["body"]["piece"] for c in shown["calls"] if c["path"] == "/api/review/add"] == [
        "letter"
    ]


def test_a_check_the_server_refuses_says_why():
    shown = run_page(
        check_views(),
        failing={"/api/review/form": "#12 has no packet folder"},
        actions=[{"click": "review", "id": 12}, "check-form"],
    )
    assert "Couldn't check the form: #12 has no packet folder" in shown["text"]


def test_checking_the_form_marks_more_essay_questions_with_only_the_unanswered_ones():
    more = {"piece": "answers", "label": "More essay questions", "more": True}
    review = {**REVIEW, "addable": [more]}
    found = {**FOUND, "addable": [more],
             "missing": [{**more, "why": "The form asks 1 essay question your essay answers "
                                         "don't answer yet", "details": "Why you?"}]}  # fmt: skip
    actions = [{"click": "review", "id": 12}, "check-form"]
    shown = run_page(check_views(found=found, review=review), actions=actions)
    add = shown["reviewAdd"]
    assert add["suggested"] == ["answers"] and add["picked"] == "answers"
    assert add["details"] == "Why you?"
    assert "your essay answers don't answer yet" in add["found"]


def test_a_rule_the_form_shows_drops_the_essays_from_the_add_section():
    ruled = {**FOUND, "missing": FOUND["missing"][:1], "rule": "Do not use AI.",
             "addable": RESUME_ONLY["addable"][:1]}  # fmt: skip
    shown = run_page(
        check_views(found=ruled), actions=[{"click": "review", "id": 12}, "check-form"]
    )
    assert shown["reviewAdd"]["options"] == ["letter"]


UNREAD_BROWSER = {
    "read": False, "materials": [], "missing": [], "rule": "", "source": "", "browser": True,
    "message": "Couldn't read the application form from the job's board. The AI can read it "
               "in a browser instead.",
    "addable": RESUME_ONLY["addable"],
}  # fmt: skip


def test_a_form_the_board_cant_read_offers_a_browser_read():
    shown = run_page(
        check_views(found=UNREAD_BROWSER), actions=[{"click": "review", "id": 12}, "check-form"]
    )
    assert shown["reviewAdd"]["browser"] == {
        "shown": True, "text": "Read it in a browser", "disabled": False
    }  # fmt: skip
    assert "The AI can read it in a browser instead." in shown["reviewAdd"]["found"]


def test_no_browser_read_is_offered_unless_the_server_says_so():
    shown = run_page(check_views(), actions=[{"click": "review", "id": 12}])
    assert shown["reviewAdd"]["browser"]["shown"] is False  # before any check
    unread = {**UNREAD_BROWSER, "browser": False}
    shown = run_page(
        check_views(found=unread), actions=[{"click": "review", "id": 12}, "check-form"]
    )
    assert shown["reviewAdd"]["browser"]["shown"] is False


def browser_views(result: dict, state: str = "done", found=None) -> dict:
    """#12's review: its board can't read the form, a browser read is queued, runs, then
    ends; the check after it finds what the form asks (found)."""
    before = run(3, [12], "running", what="form", job=12,
                 step="Reading the application form in a browser")  # fmt: skip
    after = run(3, [12], state, what="form", results={"12": result})
    out = check_views(found=[UNREAD_BROWSER, {**FOUND, "source": "browser", "browser": True}])
    if found is not None:
        out["/api/review/form"] = found
    out["/api/review/form/browser"] = {"run": before}
    out["/api/runs"] = [{"runs": []}, {"runs": [before]}, {"runs": [after]}]
    return out


def test_reading_the_form_in_a_browser_marks_what_it_asks_once_done():
    page = browser_views({"state": "read", "message": "Read the application form: 5 fields"})
    actions = [{"click": "review", "id": 12}, "check-form", "read-form-in-browser"]
    shown = run_page(page, actions=actions)
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/review/form/browser"]
    assert sent == [{"id": 12}]
    assert (
        "The AI is reading the form in a browser: the review marks what it asks for once it's "
        "done" in shown["text"]
    )
    assert shown["reviewAdd"]["browser"]["disabled"] is True  # while it reads
    shown = run_page(page, actions=[*actions, "poll"])
    checks = [c for c in shown["calls"] if c["path"] == "/api/review/form"]
    assert len(checks) == 2  # checked again once the read was done
    add = shown["reviewAdd"]
    assert add["suggested"] == ["letter", "answers"] and add["details"] == "Address it to Dana."


def test_a_browser_read_that_stopped_says_why_inside_the_review():
    page = browser_views(
        {"state": "failed", "message": "the browser agent stopped at a sign-in or account step"},
        "failed",
    )
    actions = [{"click": "review", "id": 12}, "check-form", "read-form-in-browser", "poll"]
    shown = run_page(page, actions=actions)
    assert (
        "Couldn't read the form in a browser: the browser agent stopped at a sign-in or "
        "account step" in shown["text"]
    )
    assert len([c for c in shown["calls"] if c["path"] == "/api/review/form"]) == 1
    assert shown["banner"] == ""


def test_a_browser_read_that_ends_before_the_page_sees_it_run_still_says_how_it_went():
    page = browser_views({"state": "failed", "message": "claude isn't signed in"}, "failed")
    page["/api/runs"] = [{"runs": []}, {"runs": [page["/api/runs"][2]["runs"][0]]}]
    shown = run_page(
        page, actions=[{"click": "review", "id": 12}, "check-form", "read-form-in-browser"]
    )
    assert "Couldn't read the form in a browser: claude isn't signed in" in shown["text"]
    assert shown["reviewAdd"]["browser"] == {
        "shown": True, "text": "Read it in a browser", "disabled": False
    }  # fmt: skip


def test_a_browser_read_the_server_refuses_says_why():
    shown = run_page(
        check_views(found=UNREAD_BROWSER),
        failing={"/api/review/form/browser": "This server can't read forms in a browser"},
        actions=[{"click": "review", "id": 12}, "check-form", "read-form-in-browser"],
    )
    assert (
        "Couldn't read the form in a browser: This server can't read forms in a browser"
        in shown["text"]
    )


def added_views(result: dict, state: str = "done") -> dict:
    """The review of a resume-only packet: an add queued, then running, then ended."""
    before = run(2, [12], "running", what="revise", job=12, step="Writing your cover letter")
    after = run(2, [12], state, what="revise", results={"12": result})
    with_letter = {**REVIEW, "addable": [{"piece": "answers", "label": "Essay answers"}]}
    out = add_views(
        review=[RESUME_ONLY, with_letter if result["state"] == "added" else RESUME_ONLY]
    )
    out["/api/runs"] = [{"runs": []}, {"runs": [before]}, {"runs": [after]}]
    return out


def test_an_added_piece_shows_in_the_review_once_written():
    page = added_views({"state": "added", "message": ""})
    shown = run_page(page, actions=[{"click": "review", "id": 12}, {"add": "letter"}, "poll"])
    assert "Added your cover letter: the preview shows it" in shown["text"]
    assert "Dear Acme," in shown["text"] and "Jane Doe" not in shown["text"]  # its tab is shown
    assert shown["reviewAdd"]["options"] == ["answers"]
    assert shown["banner"] == ""


def test_an_add_that_failed_says_why_inside_the_review():
    page = added_views({"state": "failed", "message": "the agent isn't signed in"}, "failed")
    shown = run_page(page, actions=[{"click": "review", "id": 12}, {"add": "letter"}, "poll"])
    assert "Couldn't add your cover letter: the agent isn't signed in" in shown["text"]
    assert shown["banner"] == ""


def test_the_add_waits_while_a_run_works_on_the_packet():
    busy = run(2, [12], "running", what="revise", job=12, step="Revising your resume")
    shown = run_page(add_views(runs=[busy]), actions=[{"click": "review", "id": 12}])
    assert shown["reviewAdd"]["disabled"] is True


# --- taking out a piece added from the review, and more essay questions ---

WITH_ANSWERS = {
    **REVIEW,
    "pieces": [
        *REVIEW["pieces"],
        {"piece": "answers", "label": "Essay answers", "file": "answers.md",
         "text": "## 1. Why Acme?"},
    ],
    "addable": [{"piece": "answers", "label": "More essay questions", "more": True}],
}  # fmt: skip


def removable_views(runs=None):
    """The review of #12, whose cover letter was added from the review (so it may be removed)."""
    out = review_views(runs=runs)
    resume, letter = REVIEW["pieces"]
    added = {**REVIEW, "pieces": [{**resume, "remove": False}, {**letter, "remove": True}]}
    removed = {**REVIEW, "pieces": [{**resume, "remove": False}], "addable": RESUME_ONLY["addable"]}
    out["/api/review/12"] = [added, removed]
    out["/api/review/remove"] = {"removed": "letter", "flags": []}
    return out


def test_the_review_offers_to_remove_only_a_piece_added_from_it():
    shown = run_page(removable_views(), actions=[{"click": "review", "id": 12}])
    assert shown["reviewRemove"]["shown"] is False  # the resume came with the build
    shown = run_page(removable_views(), actions=[{"click": "review", "id": 12}, {"tab": "letter"}])
    assert shown["reviewRemove"] == {
        "shown": True, "disabled": False, "text": "Remove this cover letter"
    }  # fmt: skip


def test_an_older_server_without_remove_shows_no_remove_button():
    shown = run_page(review_views(), actions=[{"click": "review", "id": 12}, {"tab": "letter"}])
    assert shown["reviewRemove"]["shown"] is False


def test_remove_asks_first_then_takes_the_piece_out():
    shown = run_page(
        removable_views(),
        actions=[{"click": "review", "id": 12}, {"tab": "letter"}, "remove"],
        confirm=True,
    )
    assert shown["confirms"] == [
        "Remove the cover letter you added? It's deleted from this packet, with any changes "
        "made to it."
    ]
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/review/remove"]
    assert sent == [{"id": 12, "piece": "letter"}]
    assert len([c for c in shown["calls"] if c["path"] == "/api/review/12"]) == 2  # reloaded
    assert "Removed your cover letter" in shown["text"]
    assert "Jane Doe" in shown["text"]  # the resume shows in its place
    assert shown["reviewRemove"]["shown"] is False and shown["banner"] == ""
    assert shown["reviewAdd"]["options"] == ["letter", "answers"]  # it can be added again


def test_remove_does_nothing_when_the_person_cancels():
    shown = run_page(
        removable_views(), actions=[{"click": "review", "id": 12}, {"tab": "letter"}, "remove"]
    )
    assert len(shown["confirms"]) == 1
    assert not [c for c in shown["calls"] if c["path"] == "/api/review/remove"]


def test_remove_says_why_it_could_not_take_the_piece_out():
    shown = run_page(
        removable_views(),
        failing={"/api/review/remove": "a run is working on #12's packet"},
        actions=[{"click": "review", "id": 12}, {"tab": "letter"}, "remove"],
        confirm=True,
    )
    assert "Couldn't remove it: a run is working on #12's packet" in shown["text"]


def test_remove_waits_while_a_run_works_on_the_packet():
    revising = run(2, [12], "running", what="revise", job=12, step="Revising your letter")
    shown = run_page(
        removable_views(runs=[revising]), actions=[{"click": "review", "id": 12}, {"tab": "letter"}]
    )
    assert shown["reviewRemove"]["disabled"] is True


def test_a_packet_with_essay_answers_offers_more_questions():
    shown = run_page(add_views(review=WITH_ANSWERS), actions=[{"click": "review", "id": 12}])
    assert shown["reviewAdd"]["shown"] is True
    assert shown["reviewAdd"]["options"] == ["answers"]
    assert "More essay questions" in shown["text"]
    assert shown["reviewAdd"]["label"] == "Paste the form's essay questions"
    shown = run_page(
        add_views(review=WITH_ANSWERS),
        actions=[{"click": "review", "id": 12}, {"add": "answers", "details": "Why now?"}],
    )
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/review/add"]
    assert sent == [{"id": 12, "piece": "answers", "details": "Why now?"}]
    assert (
        "The AI is drafting your new essay questions: the review shows them once it's done"
        in shown["text"]
    )


def test_more_questions_once_drafted_show_in_the_answers():
    before = run(2, [12], "running", what="revise", job=12, step="Drafting your essay answers")
    after = run(2, [12], "done", what="revise", results={"12": {"state": "added", "message": ""}})
    page = add_views(review=WITH_ANSWERS)
    page["/api/runs"] = [{"runs": []}, {"runs": [before]}, {"runs": [after]}]
    shown = run_page(
        page,
        actions=[{"click": "review", "id": 12}, {"add": "answers", "details": "Why now?"}, "poll"],
    )
    assert "Added your new essay questions: the preview shows them" in shown["text"]
    assert "## 1. Why Acme?" in shown["text"]  # the answers tab is shown


def test_a_toast_raised_over_an_open_dialog_shows_above_it():
    shown = run_page(review_views(), actions=[{"click": "review", "id": 12}, {"revise": "Warmer"}])
    assert shown["top"] == ["review-dialog", "toast"]


def test_a_showing_toast_stays_above_a_dialog_opened_after_it():
    before = run(1, [12], "running", job=12, step="Checking your packet")
    after = run(1, [12], "done", results={"12": {"state": "built", "message": ""}})
    ready = job(12, status="ready", can_apply=False, can_open=True)
    page = poll_views([job(12)], before, after, [ready])
    page["/api/review/12"] = REVIEW
    shown = run_page(page, actions=["poll", {"click": "review", "id": 12}])
    assert shown["top"] == ["review-dialog", "toast"]


def other_build_fails_views() -> dict:
    """The review of #12 can open, and the poll finds #13's build failed."""
    ready = job(12, status="ready", can_apply=False, can_open=True)
    before = run(1, [13], "running", job=13, step="Tailoring your resume")
    failed = {"13": {"state": "failed", "message": "the agent isn't signed in"}}
    after = run(1, [13], "failed", code=1, results=failed)
    out = poll_views([ready, job(13)], before, after, [ready, job(13)])
    out["/api/review/12"] = REVIEW
    return out


OTHER_BUILD_FAILED = "Couldn't build #13's packet: the agent isn't signed in"


def test_an_error_raised_while_the_review_is_open_shows_inside_it():
    shown = run_page(other_build_fails_views(), actions=[{"click": "review", "id": 12}, "poll"])
    assert "review-dialog" in shown["opened"]
    assert shown["banner"] == OTHER_BUILD_FAILED
    assert shown["bannerIn"] == "review-dialog"  # the page behind a modal dialog is inert


def test_an_error_raised_with_no_dialog_open_stays_on_the_page():
    shown = run_page(other_build_fails_views(), actions=["poll"])
    assert shown["banner"] == OTHER_BUILD_FAILED and shown["bannerIn"] == "banner-slot"


def test_the_error_can_be_dismissed_inside_the_open_review():
    shown = run_page(
        other_build_fails_views(),
        actions=[{"click": "review", "id": 12}, "poll", {"press": "banner-close"}],
    )
    assert "review-dialog" in shown["opened"] and shown["banner"] == ""


def test_an_error_shown_in_the_review_goes_back_to_the_page_when_it_closes():
    shown = run_page(
        other_build_fails_views(),
        actions=[{"click": "review", "id": 12}, "poll", {"press": "review-done"}],
    )
    assert "review-dialog" not in shown["opened"]
    assert shown["banner"] == OTHER_BUILD_FAILED and shown["bannerIn"] == "banner-slot"


def test_the_error_banner_has_a_home_on_the_page_to_return_to():
    page = INDEX.read_text(encoding="utf-8")
    slot = page[page.index('<div id="banner-slot">') : page.index("<main>")]
    assert 'id="banner"' in slot and 'id="banner-close"' in slot


def test_index_html_shows_the_toast_in_the_top_layer():
    page = INDEX.read_text(encoding="utf-8")
    assert '<div class="toast" id="toast" role="status" popover="manual" hidden>' in page


# --- editing what you track, and correcting what a scan got wrong, in the table ---

EDIT_KEYS = ("company", "status", "submitted", "notes", "title", "clearance", "materials",
             "effort", "job_id")  # fmt: skip
TRACKING = [c for c in ui.COLUMNS if c["key"] in EDIT_KEYS]  # as the server sends them


def edit_views(jobs: list[dict], saved: dict | None = None) -> dict:
    """The page over jobs with the tracking columns; /api/update answers with saved."""
    out = views(jobs)
    out["/api/jobs"] = jobs_view(jobs, columns=TRACKING)
    out["/api/update"] = {"ok": True, "id": jobs[0]["id"], "job": saved or {}}
    return out


def updates(shown: dict) -> list[dict]:
    return [c["body"] for c in shown["calls"] if c["path"] == "/api/update"]


def saved(**fields) -> dict:
    base = {"status": "new", "submitted": None, "network": None, "interview": None, "notes": None}
    return base | fields | {"can_apply": (base | fields)["status"] == "new"}


def test_a_ready_job_has_a_mark_applied_button_next_to_open():
    ready = job(12, status="ready", can_apply=False, can_open=True)
    shown = run_page(edit_views([ready, job(14)]))
    assert shown["text"].count("Mark applied") == 1  # only the ready job has one
    shown = run_page(
        edit_views([ready, job(14)], saved(status="applied", submitted="2026-11-26")),
        actions=[{"click": "mark-applied", "id": 12}],
    )
    assert updates(shown) == [{"id": 12, "status": "applied"}]
    assert "Mark applied" not in shown["text"]  # it is applied now
    assert "2026-11-26" in shown["text"]  # with the submitted date the server recorded
    assert shown["banner"] == ""


def test_picking_a_status_saves_it():
    shown = run_page(
        edit_views([job(12)], saved(status="interviewing")),
        actions=[{"status": "interviewing", "id": 12}],
    )
    assert updates(shown) == [{"id": 12, "status": "interviewing"}]
    assert "#12 is now interviewing" in shown["text"]


@pytest.mark.parametrize("how", ["dblclick", "enter"])
def test_a_notes_cell_is_edited_in_place_and_saved_on_enter(how):
    shown = run_page(
        edit_views([job(12, notes="met at a fair")], saved(notes="called Jane")),
        actions=[{"edit": "notes", "id": 12, "how": how, "value": "called Jane"}],
    )
    assert shown["noEditor"] == []
    assert updates(shown) == [{"id": 12, "notes": "called Jane"}]
    assert "called Jane" in shown["text"] and "met at a fair" not in shown["text"]


def test_escape_cancels_an_edit():
    shown = run_page(
        edit_views([job(12, notes="met at a fair")]),
        actions=[{"edit": "notes", "id": 12, "value": "oops", "press": "Escape"}],
    )
    assert updates(shown) == []
    assert "met at a fair" in shown["text"]


def test_a_refused_date_shows_the_error_and_keeps_the_old_value():
    error = "Not a date for submitted: 'next week' (try YYYY-MM-DD)"
    shown = run_page(
        edit_views([job(12, submitted="2026-11-02")]),
        failing={"/api/update": error},
        actions=[{"edit": "submitted", "id": 12, "value": "next week"}],
    )
    assert updates(shown) == [{"id": 12, "submitted": "next week"}]
    assert shown["banner"] == f"Couldn't update #12: {error}"
    assert "2026-11-02" in shown["text"]


@pytest.mark.parametrize("key", ["job_id", "effort"])
def test_what_identifies_a_job_or_is_worked_out_opens_no_editor(key):
    shown = run_page(edit_views([job(12, job_id="77", effort=2)]),
                     actions=[{"edit": key, "id": 12, "value": "5"}])  # fmt: skip
    assert shown["noEditor"] == [f"#12 {key}"]
    assert updates(shown) == []


def test_a_title_a_scan_got_wrong_is_corrected_and_the_table_reranked():
    wrong = job(12, title="ML Enginer", materials="Resume", effort=0)
    fixed = wrong | {"title": "ML Engineer", "materials": "Resume, Cover Letter", "effort": 2}
    view = edit_views([wrong, job(14)])
    view["/api/update"] = {"ok": True, "id": 12, "job": fixed, "jobs": [fixed, job(14)]}
    shown = run_page(view, actions=[{"edit": "title", "id": 12, "value": "ML Engineer"}])
    assert updates(shown) == [{"id": 12, "title": "ML Engineer"}]
    assert "ML Engineer" in shown["text"] and "ML Enginer" not in shown["text"]
    assert "2" in shown["text"]  # the effort the server worked out again
    assert "Saved #12's position" in shown["text"]


def test_a_choice_is_picked_from_a_dropdown():
    shown = run_page(
        edit_views([job(12, clearance="")], saved(clearance="obtainable")),
        actions=[{"choose": "clearance", "id": 12, "value": "obtainable"}],
    )
    assert shown["noEditor"] == []
    assert updates(shown) == [{"id": 12, "clearance": "obtainable"}]


def test_escape_leaves_a_dropdown_without_saving():
    shown = run_page(
        edit_views([job(12, clearance="active")]),
        actions=[{"choose": "clearance", "id": 12, "value": "obtainable", "press": "Escape"}],
    )
    assert updates(shown) == []
    assert "active" in shown["text"]


def test_materials_are_a_multi_select_with_an_optional_flag():
    shown = run_page(
        edit_views([job(12, materials="Resume, Transcript (optional)")],
                   saved(materials="Resume, Cover Letter (optional)")),
        actions=[{"multi": "materials", "id": 12, "press": "save",
                  "pick": {"Transcript": "none", "Cover Letter": "optional"}}],
    )  # fmt: skip
    assert shown["noEditor"] == []
    # It opened with what the job asks for ticked, each optional one marked so.
    assert shown["picked"] == [["Resume", "Transcript (optional)"]]
    assert updates(shown) == [{"id": 12, "materials": ["Resume", "Cover Letter (optional)"]}]
    assert "Resume, Cover Letter (optional)" in shown["text"]


def test_a_document_a_form_named_stays_on_the_list():
    shown = run_page(
        edit_views([job(12, materials="Resume, Design Exercise")]),
        actions=[{"multi": "materials", "id": 12, "press": "save",
                  "pick": {"Resume": "required"}}],
    )  # fmt: skip
    assert shown["picked"] == [["Resume", "Design Exercise"]]
    assert updates(shown) == []  # nothing changed: nothing to save


def test_cancel_leaves_the_materials_as_they_were():
    shown = run_page(
        edit_views([job(12, materials="Resume")]),
        actions=[{"multi": "materials", "id": 12, "press": "cancel",
                  "pick": {"Portfolio": "required"}}],
    )  # fmt: skip
    assert updates(shown) == []
    assert "Resume" in shown["text"]


def test_clicking_outside_the_open_checklist_closes_it_and_saves():
    shown = run_page(
        edit_views([job(12, materials="Resume")], saved(materials="Resume, Portfolio")),
        actions=[
            {"multi": "materials", "id": 12, "press": "none", "pick": {"Portfolio": "required"}},
            "outside-click",
        ],
    )
    assert shown["multiOpen"] is False
    assert updates(shown) == [{"id": 12, "materials": ["Resume", "Portfolio"]}]
    assert "Resume, Portfolio" in shown["text"]


def test_clicking_outside_an_unchanged_checklist_closes_it_without_saving():
    shown = run_page(
        edit_views([job(12, materials="Resume")]),
        actions=[{"multi": "materials", "id": 12, "press": "none"}, "outside-click"],
    )
    assert shown["multiOpen"] is False
    assert updates(shown) == []


def test_tabbing_out_of_the_checklist_closes_it_and_saves_without_stealing_focus():
    shown = run_page(
        edit_views([job(12, materials="Resume")], saved(materials="Resume, Portfolio")),
        actions=[{"multi": "materials", "id": 12, "press": "blur-to-search",
                  "pick": {"Portfolio": "required"}}],
    )  # fmt: skip
    assert shown["multiOpen"] is False
    assert updates(shown) == [{"id": 12, "materials": ["Resume", "Portfolio"]}]
    assert shown["focused"] == "search"


def test_blurring_outside_with_no_target_closes_the_checklist_and_saves():
    shown = run_page(
        edit_views([job(12, materials="Resume")], saved(materials="Resume, Portfolio")),
        actions=[{"multi": "materials", "id": 12, "press": "blur-outside",
                  "pick": {"Portfolio": "required"}}],
    )  # fmt: skip
    assert shown["multiOpen"] is False
    assert updates(shown) == [{"id": 12, "materials": ["Resume", "Portfolio"]}]


def test_tabbing_or_clicking_inside_the_checklist_keeps_it_open():
    for press in ("blur-inside", "click-inside"):
        shown = run_page(
            edit_views([job(12, materials="Resume")]),
            actions=[{"multi": "materials", "id": 12, "press": press,
                      "pick": {"Portfolio": "required"}}],
        )  # fmt: skip
        assert shown["multiOpen"] is True, press
        assert updates(shown) == [], press


def test_clicking_cancel_when_button_does_not_take_focus_still_cancels():
    shown = run_page(
        edit_views([job(12, materials="Resume")]),
        actions=[{"multi": "materials", "id": 12, "press": "safari-cancel",
                  "pick": {"Portfolio": "required"}}],
    )  # fmt: skip
    assert shown["multiOpen"] is False
    assert updates(shown) == []


def test_double_clicking_another_cell_saves_an_open_checklist():
    views_ = edit_views(
        [job(12, materials="Resume"), job(14, notes="")], saved(materials="Resume, Portfolio")
    )
    views_["/api/update"] = [
        {"ok": True, "id": 12, "job": saved(materials="Resume, Portfolio")},
        {"ok": True, "id": 14, "job": saved(notes="call Jane")},
    ]
    shown = run_page(
        views_,
        actions=[
            {"multi": "materials", "id": 12, "press": "none", "pick": {"Portfolio": "required"}},
            {"edit": "notes", "id": 14, "value": "call Jane"},
        ],
    )
    assert shown["multiOpen"] is False
    assert updates(shown) == [
        {"id": 12, "materials": ["Resume", "Portfolio"]},
        {"id": 14, "notes": "call Jane"},
    ]


@pytest.mark.parametrize("press", ["Enter", "Enter-optional"])
def test_enter_on_a_focused_checkbox_saves_the_checklist(press):
    shown = run_page(
        edit_views([job(12, materials="Resume")], saved(materials="Resume, Portfolio")),
        actions=[{"multi": "materials", "id": 12, "press": press,
                  "pick": {"Portfolio": "required"}}],
    )  # fmt: skip
    assert shown["multiOpen"] is False
    assert updates(shown) == [{"id": 12, "materials": ["Resume", "Portfolio"]}]


def test_enter_on_the_cancel_button_does_not_save_the_checklist():
    shown = run_page(
        edit_views([job(12, materials="Resume")]),
        actions=[{"multi": "materials", "id": 12, "press": "Enter-cancel",
                  "pick": {"Portfolio": "required"}}],
    )  # fmt: skip
    assert shown["multiOpen"] is False
    assert updates(shown) == []


def corrected_views(jobs: list[dict], after: list[dict] | None = None) -> dict:
    cols = [c for c in ui.COLUMNS if c["key"] in (*EDIT_KEYS, "pay", "where")]
    out = views(jobs)
    out["/api/jobs"] = jobs_view(jobs, columns=cols)
    if after is not None:
        out["/api/jobs/unmark"] = {"ok": True, "id": jobs[0]["id"], "job": after[0], "jobs": after}
    return out


def unmarks(shown: dict) -> list[dict]:
    return [c["body"] for c in shown["calls"] if c["path"] == "/api/jobs/unmark"]


def test_corrected_cells_are_marked_with_tooltip_and_offer_reset():
    edited_job = job(
        12,
        pay="",
        where="Boston, MA (A)",
        notes="met at fair",
        edited=["pay", "locations"],
    )
    reset_job = edited_job | {"edited": ["locations"]}
    shown = run_page(corrected_views([edited_job]))
    assert shown["correctedCells"] == [
        {"id": 12, "key": "where", "title": "Boston, MA (A)\nCorrected by you"},
        {"id": 12, "key": "pay", "title": "Corrected by you"},
    ]
    assert shown["cellReset"]["shown"] is False

    # Right-clicking an uncorrected cell leaves the browser menu alone; selecting it hides reset.
    plain = run_page(
        corrected_views([edited_job]),
        actions=[{"select": "notes", "id": 12}, {"rightClickCell": {"id": 12, "key": "notes"}}],
    )
    assert plain["cellMenu"] == {"open": False, "items": [], "prevented": False}
    assert plain["cellReset"]["shown"] is False

    # Right-clicking a corrected cell offers "Let scans update this again" and un-marks it.
    opened = run_page(
        corrected_views([edited_job]),
        actions=[{"rightClickCell": {"id": 12, "key": "pay"}}],
    )
    assert opened["cellMenu"] == {
        "open": True,
        "items": ["Let scans update this again"],
        "prevented": True,
    }
    done = run_page(
        corrected_views([edited_job], [reset_job]),
        actions=[
            {"rightClickCell": {"id": 12, "key": "pay"}},
            {"cellItem": "Let scans update this again"},
        ],
    )
    assert unmarks(done) == [{"id": 12, "fields": ["pay"]}]
    assert done["cellMenu"]["open"] is False
    assert [c["key"] for c in done["correctedCells"]] == ["where"]
    assert "Scans can update #12's pay again" in done["text"]


def test_selecting_a_corrected_cell_offers_reset_in_the_formula_bar():
    edited_job = job(12, where="Boston, MA (A)", edited=["locations", "workplace"])
    reset_job = edited_job | {"edited": []}
    shown = run_page(
        corrected_views([edited_job], [reset_job]),
        actions=[{"select": "where", "id": 12}],
    )
    assert shown["cellReset"] == {"shown": True, "text": "Let scans update this again"}

    done = run_page(
        corrected_views([edited_job], [reset_job]),
        actions=[{"select": "where", "id": 12}, {"press": "cell-reset"}],
    )
    assert unmarks(done) == [{"id": 12, "fields": ["locations", "workplace"]}]
    assert done["cellReset"]["shown"] is False
    assert done["correctedCells"] == []


def test_cell_menu_closes_on_escape_and_shows_error_when_reset_fails():
    edited_job = job(12, pay="$120,000/year", edited=["pay"])
    closed = run_page(
        corrected_views([edited_job]),
        actions=[{"rightClickCell": {"id": 12, "key": "pay"}}, {"cellKey": "Escape"}],
    )
    assert closed["cellMenu"]["open"] is False

    failed = run_page(
        corrected_views([edited_job]),
        failing={"/api/jobs/unmark": "database locked"},
        actions=[
            {"rightClickCell": {"id": 12, "key": "pay"}},
            {"cellItem": "Let scans update this again"},
        ],
    )
    assert failed["banner"] == "Couldn't reset #12's pay: database locked"
    assert [c["key"] for c in failed["correctedCells"]] == ["pay"]


# --- what shows before the profile is set up ---


def test_only_the_profile_shows_until_the_profile_is_set_up():
    shown = run_page(views([job(1)]), actions=["lock"])
    assert shown["tabs"] == {
        "setup": True,
        "jobs": False,
        "companies": False,
        "data": False,
        "interviews": False,
    }
    assert shown["download"] is False


def test_jobs_runs_and_data_show_once_the_profile_is_set_up():
    shown = run_page(views([job(1)]) | {"/api/jobs": jobs_view([job(1)], has_data=True)},
                     actions=["unlock"])  # fmt: skip
    assert shown["tabs"] == {
        "setup": True,
        "jobs": True,
        "companies": True,
        "data": True,
        "interviews": True,
    }
    assert shown["download"] is True and shown["noData"] is False


def test_the_data_page_says_there_is_nothing_to_download_while_there_is_no_data():
    shown = run_page(views([]) | {"/api/jobs": jobs_view([], has_data=False)}, actions=["unlock"])
    assert shown["tabs"]["data"] is True
    assert shown["download"] is False and shown["noData"] is True


# --- the account menu: the profile picture at the top right ---


def test_the_account_menu_starts_closed_and_opens_from_the_profile_picture():
    assert run_page(views([]))["menu"]["open"] is False
    shown = run_page(views([]), actions=["menu"])
    assert shown["menu"]["open"] is True and shown["menu"]["expanded"] is True
    assert shown["menu"]["focused"] == "menu-profile"  # the first item, for the keyboard


def test_the_account_menu_names_the_signed_in_account():
    shown = run_page(views([]), actions=["menu"])
    assert shown["menu"]["email"] == "a@example.com"


def test_pressing_the_profile_picture_again_closes_the_menu():
    shown = run_page(views([]), actions=["menu", "menu"])
    assert shown["menu"]["open"] is False and shown["menu"]["expanded"] is False


def test_profile_in_the_menu_opens_the_profile_page_and_closes_the_menu():
    shown = run_page(views([job(1)]), actions=["menu", {"menu": "setup"}])
    assert shown["views"] == ["tab-setup"]
    assert shown["menu"]["open"] is False
    assert shown["profileReads"] == 1  # the Companies tab may have changed what it shows


def test_data_in_the_menu_opens_the_data_page():
    view = views([job(1)]) | {"/api/jobs": jobs_view([job(1)], has_data=True)}
    shown = run_page(view, actions=["menu", {"menu": "data"}])
    assert shown["views"] == ["tab-data"]
    assert shown["menu"]["open"] is False and shown["download"] is True


def test_the_data_page_cannot_open_before_the_profile_is_set_up():
    shown = run_page(views([job(1)]), actions=["menu", {"menu": "data"}], locked=True)
    assert shown["views"] == ["tab-setup"]


def test_locking_again_leaves_the_data_page_for_the_profile():
    shown = run_page(views([job(1)]), actions=["menu", {"menu": "data"}, "lock"])
    assert shown["views"] == ["tab-setup"] and shown["tabs"]["data"] is False


def test_escape_closes_the_menu_and_returns_to_the_profile_picture():
    shown = run_page(views([]), actions=["menu", {"menuKey": "Escape"}])
    assert shown["menu"]["open"] is False and shown["menu"]["focused"] == "account-button"


def test_clicking_elsewhere_closes_the_menu():
    shown = run_page(views([]), actions=["menu", "outside-click"])
    assert shown["menu"]["open"] is False


def test_index_html_puts_profile_data_and_sign_out_in_the_account_menu():
    page = INDEX.read_text(encoding="utf-8")
    header = page[page.index('<header class="top">') : page.index("</header>")]
    menu = header[header.index('id="account-menu"') :]
    assert 'id="account-button"' in header and 'aria-haspopup="menu"' in header
    for item in ('id="menu-profile"', 'id="menu-data"', 'href="/cdn-cgi/access/logout"'):
        assert item in menu, item
    assert 'data-tab="setup"' not in header[: header.index('id="account-menu"')]  # no Profile tab
    assert "Download my data" not in header  # the download is on the Data page
    assert 'id="tab-data"' in page and 'id="download-data"' in page


def sign_out(status: int) -> dict:
    view = views([])
    view["/api/auth/me"] |= {"provider": "app"}
    return run_page(
        view,
        actions=["menu", {"press": "menu-sign-out"}],
        statuses={"/api/auth/signout": {"status": status, "body": {"error": "no"}}},
    )


def test_sign_out_opens_the_sign_in_page():
    shown = sign_out(200)
    assert shown["assigned"] == ["/signin"] and shown["banner"] == ""


def test_a_refused_sign_out_stays_on_the_page_and_says_so():
    # the server restarted since the page was opened: the session is kept, the token is new
    shown = sign_out(403)
    assert shown["assigned"] == []
    assert shown["banner"].startswith("Sign out didn't work, so you may still be signed in")


def test_signing_out_when_signed_out_already_opens_the_sign_in_page_once():
    shown = sign_out(401)
    assert shown["assigned"] == ["/signin"] and shown["banner"] == ""


def requested(shown: dict, path: str) -> int:
    return sum(c["path"] == path for c in shown["calls"])


def test_jobs_and_runs_are_not_asked_for_while_the_profile_is_being_set_up():
    shown = run_page(views([job(1)], [run(1, [1], "done")]), locked=True)
    assert requested(shown, "/api/jobs") == 0 and requested(shown, "/api/runs") == 0
    assert "ML Engineer 1" not in shown["text"] and shown["banner"] == ""


def test_the_survey_reloading_jobs_during_setup_does_nothing():
    # The company pull saves jobs during setup and asks the page to reload them.
    shown = run_page(views([job(1)]), actions=["load"], locked=True)
    assert requested(shown, "/api/jobs") == 0


def test_no_jobs_error_shows_on_the_profile_during_setup():
    failing = {"/api/jobs": "Finish your profile first", "/api/runs": "Finish your profile first"}
    shown = run_page(views([job(1)]), failing=failing, actions=["load"], locked=True)
    assert shown["banner"] == ""
    assert not [s for s in shown["text"] if "jobs" in s.lower() and "couldn't" in s.lower()]


def test_jobs_and_runs_load_once_the_profile_is_set_up():
    shown = run_page(views([job(1)], [run(1, [1], "done")]), actions=["unlock"], locked=True)
    assert requested(shown, "/api/jobs") == 1 and requested(shown, "/api/runs") == 1
    assert "ML Engineer 1" in shown["text"]


def test_unlocking_again_does_not_load_everything_again():
    shown = run_page(views([job(1)]), actions=["unlock", "lock", "unlock"], locked=True)
    assert requested(shown, "/api/jobs") == 1 and requested(shown, "/api/runs") == 1


def test_locking_again_hides_jobs_runs_and_the_download():
    view = views([job(1)]) | {"/api/jobs": jobs_view([job(1)], has_data=True)}
    shown = run_page(view, actions=["unlock", "lock"])
    assert shown["tabs"] == {
        "setup": True,
        "jobs": False,
        "companies": False,
        "data": False,
        "interviews": False,
    }
    assert shown["download"] is False


# --- moving the Jobs table's columns ---

ORDER_KEY = "job-pipeline.column-order"
HIDDEN_KEY = "job-pipeline.hidden-columns"
SIZE_ITEMS = ["Fit to contents", "Column width…"]
FOUR = [
    {"key": "company", "label": "Company"},
    {"key": "title", "label": "Position"},
    {"key": "status", "label": "Status"},
    {"key": "notes", "label": "Notes"},
]


def four_views(jobs: list[dict] | None = None) -> dict:
    return views(jobs or [job(1)]) | {"/api/jobs": jobs_view(jobs or [job(1)], columns=FOUR)}


def four_views_with_layout(order=(), hidden=()) -> dict:
    """four_views, with the account's saved column layout as /api/jobs gives it."""
    layout = {"order": list(order), "hidden": list(hidden)}
    return four_views() | {"/api/jobs": jobs_view([job(1)], columns=FOUR, layout=layout)}


def columns_calls(shown: dict) -> list[dict]:
    """Each column layout the page saved to the account, in order."""
    return [c["body"] for c in shown["calls"] if c["path"] == "/api/columns"]


@pytest.mark.parametrize(
    ("drag", "drop", "half", "heads"),
    [
        ("company", "status", "left", ["Position", "Company", "Status", "Notes"]),
        ("company", "status", "right", ["Position", "Status", "Company", "Notes"]),
        ("notes", "title", "left", ["Company", "Notes", "Position", "Status"]),
        ("notes", "title", "right", ["Company", "Position", "Notes", "Status"]),
        ("status", "company", "left", ["Status", "Company", "Position", "Notes"]),
        ("company", "notes", "right", ["Position", "Status", "Notes", "Company"]),
    ],
)
def test_a_dropped_column_goes_between_two_others_which_keep_their_order(drag, drop, half, heads):
    shown = run_page(four_views(), actions=[{"drag": drag, "drop": drop, "half": half}])
    assert shown["heads"] == heads


@pytest.mark.parametrize(
    ("drop", "half"),
    [("title", "left"), ("title", "right"), ("company", "right"), ("status", "left")],
)
def test_dropping_a_column_where_it_already_is_changes_nothing(drop, half):
    shown = run_page(four_views(), actions=[{"drag": "title", "drop": drop, "half": half}])
    assert shown["heads"] == ["Company", "Position", "Status", "Notes"]
    assert columns_calls(shown) == []


def test_right_clicking_a_header_opens_its_column_menu():
    shown = run_page(four_views(), actions=[{"rightClick": "title"}])
    assert shown["columnMenu"]["open"] is True
    assert shown["columnMenu"]["prevented"] is True  # not the browser's own menu
    assert shown["columnMenu"]["items"] == ["Hide Position", "Move left", "Move right", *SIZE_ITEMS]
    assert shown["columnMenu"]["off"] == []


@pytest.mark.parametrize(
    "press", [{"hit": "F10", "shift": True}, {"hit": "ContextMenu"}], ids=["shift-f10", "menu-key"]
)
def test_the_menu_keys_on_a_header_open_its_column_menu_on_the_first_item(press):
    shown = run_page(four_views(), actions=[{"headerKey": "title", **press}])
    assert shown["columnMenu"]["open"] is True
    assert shown["columnMenu"]["prevented"] is True  # not the browser's own menu
    assert shown["columnMenu"]["items"] == ["Hide Position", "Move left", "Move right", *SIZE_ITEMS]
    assert shown["columnMenu"]["focused"] == "menuitem"


def test_other_keys_on_a_header_leave_the_column_menu_shut():
    for press in [{"hit": "F10"}, {"hit": "Enter"}, {"hit": "a", "shift": True}]:
        shown = run_page(four_views(), actions=[{"headerKey": "title", **press}])
        assert shown["columnMenu"]["open"] is False, press


def test_the_browsers_own_contextmenu_after_the_key_doesnt_open_the_menu_again():
    shown = run_page(
        four_views(),
        actions=[{"headerKey": "title", "hit": "F10", "shift": True}, "focused-contextmenu"],
    )
    assert shown["columnMenu"]["open"] is True
    assert shown["columnMenu"]["opens"] == 1
    assert shown["columnMenu"]["prevented"] is True
    assert shown["columnMenu"]["focused"] == "menuitem"


def test_escape_puts_the_keyboard_back_on_the_header_the_menu_key_opened_it_from():
    shown = run_page(
        four_views(),
        actions=[{"headerKey": "title", "hit": "ContextMenu"}, {"columnKey": "Escape"}],
    )
    assert shown["columnMenu"]["open"] is False
    assert shown["columnMenu"]["focused"] == ""  # the sort button: no role
    assert shown["focusedSort"] == "title"


def test_hide_in_the_column_menu_drops_the_column_and_remembers_it():
    shown = run_page(
        four_views(), actions=[{"rightClick": "title"}, {"columnItem": "Hide Position"}]
    )
    assert shown["heads"] == ["Company", "Status", "Notes"]
    assert columns_calls(shown)[-1] == {"order": [], "hidden": ["title"]}
    assert shown["columnMenu"]["open"] is False
    assert any("1 column hidden" in t and "right-click a header" in t for t in shown["text"])


def test_the_column_menu_offers_each_hidden_column_back():
    hidden = four_views_with_layout(hidden=["title", "notes"])
    shown = run_page(hidden, actions=[{"rightClick": "status"}])
    assert shown["columnMenu"]["items"] == [
        "Hide Status", "Move left", "Move right", *SIZE_ITEMS,
        "Show Position", "Show Notes", "Show all columns", "Reset columns",
    ]  # fmt: skip
    shown = run_page(
        hidden,
        actions=[{"rightClick": "status"}, {"columnItem": "Show Position"}],
    )
    assert shown["heads"] == ["Company", "Position", "Status"]
    assert columns_calls(shown)[-1] == {"order": [], "hidden": ["notes"]}


def test_show_all_columns_brings_every_hidden_column_back():
    hidden = four_views_with_layout(hidden=["title", "notes"])
    shown = run_page(
        hidden,
        actions=[{"rightClick": "status"}, {"columnItem": "Show all columns"}],
    )
    assert shown["heads"] == ["Company", "Position", "Status", "Notes"]
    assert columns_calls(shown)[-1] == {"order": [], "hidden": []}


def test_the_last_shown_column_cant_be_hidden():
    hidden = four_views_with_layout(hidden=["title", "status", "notes"])
    shown = run_page(hidden, actions=[{"rightClick": "company"}])
    assert "Hide Company" in shown["columnMenu"]["off"]


def test_column_menu_moves_go_past_the_neighbouring_shown_column():
    shown = run_page(four_views(), actions=[{"rightClick": "title"}, {"columnItem": "Move left"}])
    assert shown["heads"] == ["Position", "Company", "Status", "Notes"]
    shown = run_page(four_views(), actions=[{"rightClick": "title"}, {"columnItem": "Move right"}])
    assert shown["heads"] == ["Company", "Status", "Position", "Notes"]
    # a hidden column between them is stepped over too, and keeps its place
    hidden = four_views_with_layout(hidden=["title"])
    shown = run_page(
        hidden,
        actions=[{"rightClick": "status"}, {"columnItem": "Move left"}],
    )
    assert shown["heads"] == ["Status", "Company", "Notes"]
    assert columns_calls(shown)[-1]["order"] == ["status", "company", "title", "notes"]


def test_the_first_and_last_columns_cant_move_past_the_ends():
    first = run_page(four_views(), actions=[{"rightClick": "company"}])
    assert first["columnMenu"]["off"] == ["Move left"]
    last = run_page(four_views(), actions=[{"rightClick": "notes"}])
    assert last["columnMenu"]["off"] == ["Move right"]


def test_escape_or_a_click_elsewhere_closes_the_column_menu():
    shown = run_page(four_views(), actions=[{"rightClick": "title"}, {"columnKey": "Escape"}])
    assert shown["columnMenu"]["open"] is False
    shown = run_page(four_views(), actions=[{"rightClick": "title"}, "outside-click"])
    assert shown["columnMenu"]["open"] is False


def test_a_dragged_column_order_is_saved_to_the_account():
    action = {"drag": "company", "drop": "notes", "half": "right"}
    moved = run_page(four_views(), actions=[action])
    assert columns_calls(moved)[-1] == {
        "order": ["title", "status", "notes", "company"],
        "hidden": [],
    }


def test_the_accounts_saved_order_is_used_on_the_next_visit():
    again = run_page(four_views_with_layout(order=["notes", "title", "status", "company"]))
    assert again["heads"] == ["Notes", "Position", "Status", "Company"]


def test_a_saved_order_skips_gone_columns_and_puts_new_ones_where_the_server_has_them():
    # title and notes are new since the order was saved; "gone" no longer exists
    shown = run_page(four_views_with_layout(order=["status", "gone", "company"]))
    assert shown["heads"] == ["Status", "Position", "Company", "Notes"]


def test_hidden_columns_keep_their_order_when_a_shown_column_moves():
    shown = run_page(
        four_views_with_layout(hidden=["title"]),
        actions=[{"drag": "company", "drop": "status", "half": "right"}],
    )
    assert shown["heads"] == ["Status", "Company", "Notes"]
    assert columns_calls(shown)[-1] == {
        "order": ["title", "status", "company", "notes"],
        "hidden": ["title"],
    }


def test_reset_columns_puts_back_the_servers_order_and_shows_every_column():
    actions = [
        {"drag": "company", "drop": "notes", "half": "right"},
        {"rightClick": "title"},
        {"columnItem": "Reset columns"},
    ]
    shown = run_page(four_views_with_layout(hidden=["status"]), actions=actions)
    assert shown["heads"] == ["Company", "Position", "Status", "Notes"]
    assert columns_calls(shown)[-1] == {"order": [], "hidden": []}


def test_a_layout_saved_before_the_account_change_is_moved_to_the_account_once():
    storage = {ORDER_KEY: json.dumps(["status", "company"]), HIDDEN_KEY: json.dumps(["title"])}
    shown = run_page(four_views(), storage=storage)
    assert columns_calls(shown) == [{"order": ["status", "company"], "hidden": ["title"]}]
    assert ORDER_KEY not in shown["storage"] and HIDDEN_KEY not in shown["storage"]
    assert shown["heads"] == ["Status", "Company", "Notes"]


def test_a_local_layout_is_kept_until_the_account_has_it():
    storage = {ORDER_KEY: json.dumps(["status", "company"]), HIDDEN_KEY: json.dumps(["title"])}
    shown = run_page(four_views(), failing={"/api/columns": "disk full"}, storage=storage)
    assert shown["heads"] == ["Status", "Company", "Notes"]  # used for now all the same
    assert ORDER_KEY in shown["storage"] and HIDDEN_KEY in shown["storage"]  # tried again next time


def test_the_accounts_layout_wins_over_one_left_in_the_browser():
    storage = {ORDER_KEY: json.dumps(["status", "company"])}
    shown = run_page(four_views_with_layout(hidden=["notes"]), storage=storage)
    assert columns_calls(shown) == []
    assert shown["heads"] == ["Company", "Position", "Status"]
    assert ORDER_KEY not in shown["storage"]


@pytest.mark.parametrize("saved", ["not json", '{"a": 1}', "[1, null]"])
def test_a_broken_local_layout_falls_back_to_the_servers_order(saved):
    shown = run_page(four_views(), storage={ORDER_KEY: saved})
    assert shown["heads"] == ["Company", "Position", "Status", "Notes"]
    assert ORDER_KEY not in shown["storage"]


def test_the_column_menu_has_no_reset_when_nothing_was_changed():
    shown = run_page(four_views(), actions=[{"rightClick": "title"}])
    assert "Reset columns" not in shown["columnMenu"]["items"]


# --- the Jobs table's sort, kept with the account ---

SORTED = {"key": "company", "dir": -1}


def sorted_views(sort: dict | None = SORTED, **layout) -> dict:
    """Three jobs whose rank order is Beta, Acme, Zeta, with sort saved to the account."""
    jobs = [job(1, company="Beta"), job(2, company="Acme"), job(3, company="Zeta")]
    saved = {"order": [], "hidden": []} | layout | ({"sort": sort} if sort else {})
    changed = {"/api/order": {"ok": True}}
    return views(jobs) | {"/api/jobs": jobs_view(jobs, columns=FOUR, layout=saved)} | changed


def test_sorting_the_jobs_saves_the_sort_to_the_account():
    press = {"sort": "Company"}
    shown = run_page(sorted_views(None), actions=[press] * 3)
    none = {"order": [], "hidden": []}
    assert columns_calls(shown) == [
        none | {"sort": {"key": "company", "dir": 1}},
        none | {"sort": SORTED},
        none,  # the third press goes back to rank order
    ]


def test_the_accounts_saved_sort_is_used_on_the_next_visit():
    shown = run_page(sorted_views())
    assert shown["rows"] == [3, 1, 2]
    assert "Company ▼" in shown["text"]
    assert columns_calls(shown) == []


def test_a_saved_sort_by_a_column_that_is_gone_is_ignored():
    shown = run_page(sorted_views({"key": "gone", "dir": 1}))
    assert shown["rows"] == [1, 2, 3]


def test_changing_the_columns_keeps_the_saved_sort():
    actions = [{"rightClick": "notes"}, {"columnItem": "Hide Notes"}]
    shown = run_page(sorted_views(), actions=actions)
    assert columns_calls(shown)[-1] == {"order": [], "hidden": ["notes"], "sort": SORTED}


def test_reset_columns_forgets_the_saved_sort():
    actions = [{"rightClick": "title"}, {"columnItem": "Reset columns"}]
    shown = run_page(sorted_views(hidden=["notes"]), actions=actions)
    assert shown["rows"] == [1, 2, 3]
    assert columns_calls(shown)[-1] == {"order": [], "hidden": []}


def test_moving_a_row_of_a_sorted_table_clears_the_saved_sort():
    # The rows as moved are now the person's own order, which a refresh must show.
    shown = run_page(sorted_views(), actions=[{"dragRow": 2, "onto": 3, "half": "top"}])
    assert shown["rows"] == [2, 3, 1]
    assert columns_calls(shown) == [{"order": [], "hidden": []}]


def test_moving_a_row_of_an_unsorted_table_saves_no_layout():
    shown = run_page(sorted_views(None), actions=[{"dragRow": 2, "onto": 1, "half": "top"}])
    assert columns_calls(shown) == []


def test_a_browsers_old_layout_moves_to_the_account_without_losing_its_sort():
    storage = {HIDDEN_KEY: json.dumps(["notes"])}
    shown = run_page(sorted_views(), storage=storage)
    assert columns_calls(shown) == [{"order": [], "hidden": ["notes"], "sort": SORTED}]
    assert shown["rows"] == [3, 1, 2]


def test_the_selected_cell_moves_with_its_column():
    shown = run_page(
        four_views(),
        actions=[
            {"select": "company", "id": 1},
            {"drag": "company", "drop": "status", "half": "right"},
        ],
    )
    assert shown["cellRef"] == "#1 Company"
    assert shown["selectedColumn"] == shown["heads"].index("Company") == 2


def test_a_moved_column_keeps_its_cells():
    jobs = [job(1, notes="first"), job(2, notes="second")]
    shown = run_page(four_views(jobs), actions=[{"drag": "notes", "drop": "company"}])
    assert shown["heads"][0] == "Notes"
    assert shown["text"].index("first") < shown["text"].index("second")


# --- the Companies tab ---


def firm(name: str, status: str = "scanned", **extra) -> dict:
    return {
        "name": name, "listed": status != "unlisted",
        "selected": status not in ("unchecked", "unlisted"), "custom": False, "type": "startup",
        "why": f"{name} builds robots", "careers": "", "notes": "", "jobs": 3, "new_jobs": 3,
        "untouched_jobs": 2, "last_found": "2026-11-20", "status": status, "message": "",
        "source": None, "scanned_at": None,
    } | extra  # fmt: skip


def company_views(companies: list[dict], **answers) -> dict:
    """The page over companies; each company route answers with answers[path] (or the list)."""
    out = views([job(1)]) | {"/api/companies": {"companies": companies, "can_rescan": True}}
    for path in ("add", "select", "notes", "remove", "rescan"):
        out[f"/api/companies/{path}"] = answers.get(path) or {"companies": companies}
    return out


def company_calls(shown: dict, path: str) -> list[dict]:
    return [c["body"] for c in shown["calls"] if c["path"] == f"/api/companies/{path}"]


def test_the_companies_tab_lists_each_company_with_its_status_and_jobs():
    shown = run_page(
        company_views(
            [firm("Acme", message="3 jobs", scanned_at=1_790_000_000),
             firm("Zeta", "no_board", message="no job board on file yet", jobs=0),
             firm("Kappa", "unchecked"), firm("Iota", "failed", message="board is down")]
        )
    )  # fmt: skip
    assert shown["companies"] == ["acme", "iota", "kappa", "zeta"]  # by name
    text = "\n".join(shown["text"])
    assert "Scanned" in text and "3 jobs ·" in text  # with the day it was scanned
    assert "No job board" in text and "no job board on file yet" in text
    assert "Unchecked" in text and "Scan failed" in text and "board is down" in text
    assert "Acme builds robots" in text
    assert "4 companies · 3 checked" in text
    assert_no_cli_details(shown["text"])


def test_the_companies_are_not_asked_for_until_the_profile_is_set_up():
    shown = run_page(company_views([firm("Acme")]), locked=True)
    assert requested(shown, "/api/companies") == 0


def test_unticking_a_company_saves_it_and_reloads_the_jobs():
    after = {"companies": [firm("Acme", "unchecked")]}
    shown = run_page(
        company_views([firm("Acme")], select=after),
        actions=[{"company": "Acme", "do": "uncheck"}],
    )
    assert company_calls(shown, "select") == [{"name": "Acme", "selected": False}]
    assert requested(shown, "/api/jobs") == 2  # once to open, again for the jobs it hid
    assert "Unchecked" in shown["text"]
    assert any("Acme unchecked" in s for s in shown["text"])


def test_a_refused_untick_shows_why_and_keeps_the_box_ticked():
    shown = run_page(
        company_views([firm("Acme")]),
        failing={"/api/companies/select": "Companies: select at least 1"},
        actions=[{"company": "Acme", "do": "uncheck"}],
    )
    assert shown["banner"] == "Couldn't change Acme: Companies: select at least 1"
    assert "Scanned" in shown["text"]


def test_notes_on_a_company_are_saved_when_changed():
    after = {"companies": [firm("Acme", notes="met at a fair")]}
    shown = run_page(
        company_views([firm("Acme")], notes=after),
        actions=[{"company": "Acme", "do": "notes", "value": "met at a fair"}],
    )
    assert company_calls(shown, "notes") == [{"name": "Acme", "notes": "met at a fair"}]
    assert any("Saved your notes on Acme" in s for s in shown["text"])


def test_rescan_queues_the_company_and_shows_it_scanning():
    after = {"companies": [firm("Acme", "scanning")], "queued": ["Acme"]}
    shown = run_page(
        company_views([firm("Acme")], rescan=after),
        actions=[{"company": "Acme", "do": "rescan"}],
    )
    assert company_calls(shown, "rescan") == [{"names": ["Acme"]}]
    assert "Scanning…" in shown["text"]


def test_an_unticked_company_has_no_rescan_button():
    shown = run_page(company_views([firm("Acme", "unchecked"), firm("Zeta")]))
    rescans = [s for s in shown["text"] if s == "Rescan"]
    assert len(rescans) == 1


def test_removing_a_company_asks_first_and_does_nothing_when_cancelled():
    shown = run_page(company_views([firm("Acme")]), actions=[{"company": "Acme", "do": "remove"}])
    assert len(shown["confirms"]) == 1
    assert "Remove Acme" in shown["confirms"][0] and "2 untouched jobs" in shown["confirms"][0]
    assert company_calls(shown, "remove") == []


def test_removing_a_company_once_confirmed_says_what_went():
    after = {"companies": [], "removed": "Acme", "deleted_jobs": 2, "kept_jobs": 1}
    shown = run_page(
        company_views([firm("Acme")], remove=after),
        actions=[{"company": "Acme", "do": "remove"}],
        confirm=True,
    )
    assert company_calls(shown, "remove") == [{"name": "Acme"}]
    assert shown["companies"] == []
    assert any("Removed Acme: 2 jobs deleted, 1 kept" in s for s in shown["text"])
    assert requested(shown, "/api/jobs") == 2


def test_adding_a_company_lists_it_and_says_it_is_being_scanned():
    after = {"companies": [firm("Acme"), firm("Globex", "queued")], "added": True,
             "queued": ["Globex"]}  # fmt: skip
    shown = run_page(
        company_views([firm("Acme")], add=after),
        actions=[{"addCompany": "Globex", "careers": "https://globex.example/jobs"}],
    )
    assert company_calls(shown, "add") == [
        {"name": "Globex", "careers": "https://globex.example/jobs"}
    ]
    assert shown["companies"] == ["acme", "globex"]
    assert any("Added Globex: scanning it for jobs now" in s for s in shown["text"])


MORE = "/api/companies/more"


def found(*names: str, state: str = "done", error: str = "") -> dict:
    """The search for more companies as the server answers it, with these found so far."""
    companies = [{"name": n, "why": f"{n} hires analysts", "type": "large", "selected": True,
                  "careers": f"https://{n.lower()}.example/jobs"} for n in names]  # fmt: skip
    return {"state": state, "error": error, "companies": companies}


def more_calls(shown: dict, path: str = MORE) -> list[dict]:
    return [c["body"] for c in shown["calls"] if c["path"] == path and c["method"] == "POST"]


def test_finding_more_companies_lists_them_and_adds_only_the_ticked_ones():
    after = {"companies": [firm("Acme"), firm("Globex", "queued")], "added": ["Globex"],
             "queued": ["Globex"], "more": found("Initech")}  # fmt: skip
    page = company_views([firm("Acme")]) | {
        MORE: [found(state="idle"), found(state="running"), found("Globex", "Initech")],
        f"{MORE}/add": after,
    }
    search = [{"press": "find-more"}, {"findMore": 5}, {"wait": 10_000}]
    shown = run_page(page, clock=True, actions=search)
    assert "more-dialog" in shown["opened"]
    assert more_calls(shown) == [{"count": 5}]
    assert "large · Globex hires analysts" in shown["text"] and "Add 2 companies" in shown["text"]
    assert shown["companies"] == ["acme"]  # nothing is added until you say so
    assert_no_cli_details(shown["text"])

    shown = run_page(
        page, clock=True, actions=[*search, {"untickMore": "Initech"}, {"press": "more-add"}]
    )
    assert more_calls(shown, f"{MORE}/add") == [{"names": ["Globex"]}]
    assert shown["companies"] == ["acme", "globex"]
    assert any("Added 1 company: scanning for jobs now" in s for s in shown["text"])


def test_a_failed_search_for_more_companies_says_why_and_can_be_asked_again():
    page = company_views([firm("Acme")]) | {
        MORE: [found(state="idle"), found(state="failed", error="the AI timed out")]
    }
    shown = run_page(page, actions=[{"press": "find-more"}, {"findMore": 5}, {"findMore": 6}])
    assert "the AI timed out" in shown["text"]
    assert more_calls(shown) == [{"count": 5}, {"count": 6}]


def test_a_refused_search_for_more_companies_shows_the_reason_in_the_dialog():
    refused = {"failsWith": 409, "error": "your list is full"}
    page = company_views([firm("Acme")]) | {MORE: [found(state="idle"), refused]}
    shown = run_page(page, actions=[{"press": "find-more"}, {"findMore": 5}])
    assert "your list is full" in shown["text"]


def test_a_search_can_start_before_the_last_one_has_loaded():
    page = company_views([firm("Acme")]) | {MORE: [found(state="idle"), found("Globex")]}
    release = {"release": MORE, "n": 1}
    shown = run_page(page, held=[MORE], actions=[{"press": "find-more"}, {"findMore": 5},
                                                 {"release": MORE, "n": 2}, release])  # fmt: skip
    assert "Add 1 company" in shown["text"]  # the late first read doesn't replace the search


def test_finding_more_companies_without_an_ai_offers_to_connect_one():
    page = company_views([firm("Acme")]) | {MORE: found(state="idle")}
    page["/api/jobs"] = page["/api/jobs"] | {"ai": False}
    shown = run_page(page, actions=[{"press": "find-more"}, {"findMore": 5}])
    assert "Finding more companies needs AI: connect yours first." in shown["text"]
    assert more_calls(shown) == []


def test_an_unlisted_company_shows_not_on_your_list_and_can_be_added_or_removed():
    unlisted = firm("Beta", "unlisted", type="", why="")
    shown = run_page(
        company_views([unlisted]),
        actions=[{"company": "Beta", "do": "remove"}],
    )
    assert "Not on your list" in shown["text"]
    assert "Add to list" in shown["text"]
    assert "Delete its untouched jobs and notes" in shown["text"]
    assert "Tick to scan it and show its jobs" not in shown["text"]
    assert "1 company · 0 checked" in shown["text"]
    assert shown["confirms"] and "Remove Beta?" in shown["confirms"][0]
    assert "from your companies" not in shown["confirms"][0]

    after_add = {"companies": [firm("Beta", "queued", custom=True)], "added": True,
                 "queued": ["Beta"]}  # fmt: skip
    added = run_page(
        company_views([unlisted], add=after_add),
        actions=[{"company": "Beta", "do": "add-to-list"}],
    )
    assert company_calls(added, "add") == [{"name": "Beta"}]
    assert any("Added Beta: scanning it for jobs now" in s for s in added["text"])
    assert "1 company · 1 checked" in added["text"]


def test_a_company_with_no_job_board_offers_to_add_its_link():
    shown = run_page(
        company_views(
            [firm("Acme"), firm("Zeta", "no_board"), firm("Iota", "failed", source="lever"),
             firm("Kappa", "scanning"), firm("Beta", "unlisted")]
        )
    )  # fmt: skip
    assert shown["text"].count("Add job board link") == 1  # Zeta's
    assert shown["text"].count("Change job board link") == 1  # Iota's, whose board failed


BOARD_LINK = "https://boards.greenhouse.io/zeta"


def test_adding_a_job_board_link_sends_it_and_says_the_company_is_being_scanned():
    after = {"companies": [firm("Zeta", "queued")], "queued": ["Zeta"]}
    shown = run_page(
        company_views([firm("Zeta", "no_board")]) | {"/api/companies/board": after},
        actions=[{"company": "Zeta", "do": "board-link"}, {"boardLink": f" {BOARD_LINK} "}],
    )
    assert company_calls(shown, "board") == [{"name": "Zeta", "url": BOARD_LINK}]
    assert any("Saved Zeta's job board link: scanning it for jobs now" in s for s in shown["text"])
    assert shown["opened"] == []
    assert "Add job board link" not in shown["text"]
    assert_no_cli_details(shown["text"])


def test_a_refused_job_board_link_keeps_the_dialog_open_with_the_reason():
    shown = run_page(
        company_views([firm("Zeta", "no_board")]),
        failing={"/api/companies/board": "that is a job aggregator"},
        actions=[{"company": "Zeta", "do": "board-link"}, {"boardLink": BOARD_LINK}],
    )
    assert shown["opened"] == ["board-dialog"]
    assert "that is a job aggregator" in shown["banner"]


def test_a_blank_job_board_link_is_not_sent():
    shown = run_page(
        company_views([firm("Zeta", "no_board")]),
        actions=[{"company": "Zeta", "do": "board-link"}, {"boardLink": "  "}],
    )
    assert company_calls(shown, "board") == [] and shown["opened"] == ["board-dialog"]


def test_a_finished_rescan_reloads_the_jobs():
    busy = {"companies": [firm("Acme", "scanning")], "can_rescan": True}
    done = {"companies": [firm("Acme")], "can_rescan": True}
    page = company_views([firm("Acme")]) | {"/api/companies": [busy, done]}
    shown = run_page(page, actions=["companies-load"])
    assert requested(shown, "/api/jobs") == 2


def left(title: str, reason: str = "link couldn't be checked", url: str = "") -> dict:
    """A job a company's last scan left out for its link, as /api/companies gives it."""
    return {"title": title, "url": url or f"https://jobs.example.com/{title.split()[-1]}",
            "reason": reason}  # fmt: skip


LEFT_OUT = [
    left("ML Engineer 1"),
    left("ML Engineer 2", "link leads nowhere"),
    left("<b>Data</b> Scientist 3"),
    left("Research Engineer 4", "link opens another page", url="javascript:alert(1)"),
]


def test_a_company_shows_how_many_jobs_its_scan_left_out_for_their_link_by_reason():
    shown = run_page(company_views([firm("Acme", left_out=LEFT_OUT), firm("Zeta")]))
    text = shown["text"]
    assert text.count("4 jobs left out for their link") == 1  # Zeta left none out
    assert (
        "link couldn't be checked (2), link leads nowhere (1), link opens another page (1)" in text
    )
    assert_no_cli_details(text)


def test_the_left_out_jobs_show_each_title_link_and_reason_as_text():
    shown = run_page(
        company_views([firm("Acme", left_out=LEFT_OUT)]),
        actions=[{"company": "Acme", "do": "left-out-open"}],
    )
    assert "left-out-dialog" in shown["opened"]
    text = shown["text"]
    assert "Jobs left out at Acme" in text
    assert "Link couldn't be checked (2)" in text and "Link leads nowhere (1)" in text
    assert text.index("ML Engineer 1") < text.index("Link leads nowhere (1)")
    assert any("may still be open" in t for t in text)  # the couldn't-be-checked note
    assert "<b>Data</b> Scientist 3" in text and shown["markup"] == []  # text, never markup
    assert "https://jobs.example.com/1" in shown["links"]
    assert "javascript:alert(1)" in text  # shown so the person sees it, never a link
    assert not any(link.startswith("javascript:") for link in shown["links"])
    assert text.count("Add anyway") == 4
    assert_no_cli_details(text)


def test_add_anyway_opens_add_job_with_the_job_filled_in():
    shown = run_page(
        company_views([firm("Acme", left_out=LEFT_OUT)]),
        actions=[{"company": "Acme", "do": "left-out-open"}, {"addLeftOut": "ML Engineer 1"}],
    )
    assert shown["opened"] == ["add-job-dialog"]
    assert shown["addJob"] == {
        "company": "Acme", "title": "ML Engineer 1", "url": "https://jobs.example.com/1"
    }  # fmt: skip
    assert not [c for c in shown["calls"] if c["path"] == "/api/add"]  # the person saves it


def test_add_anyway_leaves_out_a_link_that_is_not_a_web_link():
    shown = run_page(
        company_views([firm("Acme", left_out=LEFT_OUT)]),
        actions=[
            {"company": "Acme", "do": "left-out-open"},
            {"addLeftOut": "Research Engineer 4"},
        ],
    )
    assert shown["addJob"] == {"company": "Acme", "title": "Research Engineer 4", "url": ""}


def test_add_job_from_the_jobs_tab_still_opens_empty():
    page = company_views([firm("Acme", left_out=LEFT_OUT)])
    shown = run_page(page, actions=[{"press": "add-job"}])
    assert shown["opened"] == ["add-job-dialog"]
    assert shown["addJob"] == {"company": "", "title": "", "url": ""}


def test_the_last_scans_summary_says_how_many_jobs_were_left_out_for_their_link():
    view = scan_done(("Fidelity", "done", "2 jobs"), ("Zeta", "done", "1 job"))
    view["summary"]["companies"][0]["left_out"] = LEFT_OUT[:3]
    shown = run_page(views([job(1)]) | {"/api/scan": view})
    assert any(s.startswith("3 jobs were left out for their link") for s in shown["text"])
    clean = run_page(views([job(1)]) | {"/api/scan": scan_done(("Zeta", "done", "1 job"))})
    assert not any("left out" in s for s in clean["text"])


def test_a_scan_says_how_many_removed_matches_it_skipped_and_restores_the_ones_still_removed():
    scan = scan_done(("Acme", "done", "2 jobs"), ("Zeta", "done", "1 job"))
    scan["summary"]["companies"][0]["was_removed"] = [7, 8]
    scan["summary"]["companies"][1]["was_removed"] = [9]
    before = [firm("Acme", was_removed=[7, 8]), firm("Zeta")]  # 9 was restored since
    after = [firm("Acme", was_removed=[]), firm("Zeta")]
    page = company_views(before) | {
        "/api/scan": scan,
        "/api/companies": [{"companies": c, "can_rescan": True} for c in (before, after)],
        "/api/jobs/restore": {"ok": True, "ids": [7, 8], "jobs": [job(1), job(7)], "removed": 0},
    }
    shown = run_page(page)
    line = "3 matches were skipped because you removed them earlier. "
    assert line in shown["text"]
    assert "2 matches skipped because you removed them " in shown["text"]  # Acme's row
    assert shown["text"].count("Restore 2 jobs") == 2
    assert "null" not in shown["text"]  # a line with nothing to say is left out, not drawn
    for press in ("restore-skipped", {"company": "Acme", "do": "restore-skipped"}):
        put_back = run_page(page, actions=[press])
        sent = [c["body"] for c in put_back["calls"] if c["path"] == "/api/jobs/restore"]
        assert sent == [{"ids": [7, 8]}]
        assert put_back["rows"] == [1, 7]
        assert line in put_back["text"] and "Restore 2 jobs" not in put_back["text"]
        assert_no_cli_details(put_back["text"])


def test_a_scan_that_skipped_no_removed_match_says_nothing_of_them():
    shown = run_page(company_views([firm("Acme")]) | {"/api/scan": scan_done(("Acme", "done", ""))})
    assert not any("because you removed" in s or s.startswith("Restore ") for s in shown["text"])


@pytest.mark.parametrize("other", ["done", "failed"])
def test_a_finished_scans_toast_counts_the_removed_matches_it_skipped(other):
    done = scan_done(("Acme", "done", "1 job"), ("Zeta", other, "board is down"))
    done["summary"]["companies"][0]["was_removed"] = [7]
    assert "1 match skipped because you removed it earlier" in finished_scan(done)["toast"]


def test_the_page_has_the_left_out_dialog():
    page = INDEX.read_text(encoding="utf-8")
    assert 'id="left-out-dialog"' in page and 'id="left-out-groups"' in page


def test_the_jobs_tab_says_how_many_jobs_unticked_companies_hide():
    page = views([job(1)]) | {"/api/jobs": jobs_view([job(1)], hidden=4)}
    shown = run_page(page)
    assert any("4 jobs from unchecked companies hidden" in s for s in shown["text"])


def test_index_html_has_the_companies_tab_hidden_until_set_up():
    page = INDEX.read_text(encoding="utf-8")
    assert 'id="tab-companies"' in page and 'id="company-list"' in page
    assert 'data-tab="companies" aria-selected="false" hidden' in page


def test_an_empty_jobs_table_says_when_unticked_companies_hide_its_jobs():
    page = views([]) | {"/api/jobs": jobs_view([], hidden=3)}
    empty = [s for s in run_page(page)["text"] if s.startswith("No jobs to show")]
    assert len(empty) == 1 and "Companies tab" in empty[0]


# --- moving rows: drag a row's number, Shift to swap, Alt+arrows, back to rank order ---


def four_jobs() -> list[dict]:
    return [job(1), job(2), job(3), job(4)]  # in rank order, as the server sends them


def orders(shown: dict) -> list[list[int]]:
    return [c["body"]["ids"] for c in shown["calls"] if c["path"] == "/api/order"]


def test_the_rows_show_in_rank_order_until_they_are_moved():
    shown = run_page(views(four_jobs()))
    assert shown["rows"] == [1, 2, 3, 4]
    assert shown["orderReset"] is False
    assert orders(shown) == []


def test_each_rows_number_says_how_to_move_it():
    shown = run_page(views(four_jobs()))
    hint = "Drag to move this row; hold Shift as you drop to swap it with that row"
    assert any(s.startswith(hint) for s in shown["text"])


def test_dropping_a_row_on_the_top_half_of_another_puts_it_above():
    shown = run_page(views(four_jobs()), actions=[{"dragRow": 4, "onto": 2, "half": "top"}])
    assert shown["rows"] == [1, 4, 2, 3]
    assert orders(shown) == [[1, 4, 2, 3]]
    assert shown["orderReset"] is True
    assert shown["banner"] == ""


def test_dropping_a_row_on_the_bottom_half_of_another_puts_it_below():
    shown = run_page(views(four_jobs()), actions=[{"dragRow": 1, "onto": 3, "half": "bottom"}])
    assert shown["rows"] == [2, 3, 1, 4]
    assert orders(shown) == [[2, 3, 1, 4]]


def test_holding_shift_as_a_row_drops_swaps_the_two_rows():
    shown = run_page(views(four_jobs()), actions=[{"dragRow": 1, "onto": 4, "shift": True}])
    assert shown["rows"] == [4, 2, 3, 1]
    assert orders(shown) == [[4, 2, 3, 1]]


def test_dropping_a_row_on_itself_moves_nothing():
    shown = run_page(views(four_jobs()), actions=[{"dragRow": 2, "onto": 2, "half": "bottom"}])
    assert shown["rows"] == [1, 2, 3, 4]
    assert orders(shown) == []


def test_saved_positions_show_and_jobs_not_yet_placed_come_first_in_rank_order():
    placed = [job(1, position=2), job(2), job(3, position=1), job(4)]
    shown = run_page(views(placed))
    assert shown["rows"] == [2, 4, 3, 1]
    assert shown["orderReset"] is True
    assert any("in your order" in s for s in shown["text"])


def test_moving_a_row_while_sorted_keeps_the_sorted_order_as_yours():
    companies = ["Delta", "Alpha", "Charlie", "Bravo"]
    jobs = [job(i, company=c) for i, c in enumerate(companies, start=1)]
    shown = run_page(
        views(jobs), actions=[{"sort": "Company"}, {"dragRow": 1, "onto": 2, "half": "top"}]
    )
    assert orders(shown) == [[1, 2, 4, 3]]  # A, B, C sorted, with Delta moved to the top
    assert shown["rows"] == [1, 2, 4, 3]
    assert "Company ▲" not in shown["text"]  # the sort gives way to your order


def test_moving_a_row_among_the_shown_ones_keeps_the_hidden_ones_in_place():
    jobs = [job(1), job(2, filtered="outside your countries"), job(3), job(4)]
    shown = run_page(views(jobs), actions=[{"dragRow": 4, "onto": 1, "half": "top"}])
    assert shown["rows"] == [4, 1, 3]
    assert orders(shown) == [[4, 1, 2, 3]]


def test_alt_and_an_arrow_key_swap_the_selected_row_with_its_neighbour():
    shown = run_page(views(four_jobs()), actions=[{"key": "ArrowDown", "alt": True, "id": 1}])
    assert shown["rows"] == [2, 1, 3, 4]
    assert orders(shown) == [[2, 1, 3, 4]]
    shown = run_page(views(four_jobs()), actions=[{"key": "ArrowUp", "alt": True, "id": 3}])
    assert shown["rows"] == [1, 3, 2, 4]


def test_alt_and_an_arrow_key_past_the_end_moves_nothing():
    shown = run_page(views(four_jobs()), actions=[{"key": "ArrowUp", "alt": True, "id": 1}])
    assert shown["rows"] == [1, 2, 3, 4]
    assert orders(shown) == []


def test_back_to_rank_order_asks_then_forgets_your_order():
    placed = [job(1, position=2), job(2, position=1), job(3), job(4)]
    shown = run_page(views(placed), actions=[{"press": "order-reset"}], confirm=True)
    assert len(shown["confirms"]) == 1
    assert orders(shown) == [[]]
    assert shown["rows"] == [1, 2, 3, 4]
    assert shown["orderReset"] is False


def test_back_to_rank_order_cancelled_keeps_your_order():
    placed = [job(1, position=2), job(2, position=1), job(3), job(4)]
    shown = run_page(views(placed), actions=[{"press": "order-reset"}])
    assert orders(shown) == []
    assert shown["rows"] == [3, 4, 2, 1]


def test_an_order_that_cant_be_saved_says_so_and_puts_the_rows_back():
    failing = {"/api/order": "database is locked"}
    drag = {"dragRow": 4, "onto": 1, "half": "top"}
    shown = run_page(views(four_jobs()), failing, actions=[drag])
    assert shown["banner"] == "Couldn't save the order: database is locked"
    assert shown["rows"] == [1, 2, 3, 4]
    assert shown["orderReset"] is False


@pytest.mark.parametrize(
    ("second", "order"),
    [({}, [2, 1, 4, 3]), ({"failsWith": 500, "error": "locked"}, [1, 2, 3, 4])],
)
def test_a_failed_move_shows_the_last_order_saved(second, order):
    page = views(four_jobs())
    page["/api/order"] = [{"failsWith": 500, "error": "locked"}, second]
    moves = [{"click": "move-down", "id": 1}, {"click": "move-down", "id": 3}]
    held = [release("/api/order", 1), release("/api/order", 2)]
    shown = run_page(page, held=["/api/order"], actions=[*moves, *held])
    assert orders(shown) == [[2, 1, 3, 4], [2, 1, 4, 3]]  # the later move holds the first
    assert shown["rows"] == order
    assert shown["banner"] == ("Couldn't save the order: locked" if second else "")


def test_a_failed_move_puts_back_the_move_saved_before_it():
    page = views(four_jobs())
    page["/api/order"] = [{}, {"failsWith": 500, "error": "locked"}]
    moves = [{"click": "move-down", "id": 1}, {"click": "move-down", "id": 3}]
    assert run_page(page, actions=moves)["rows"] == [2, 1, 3, 4]


# --- the signal columns: Benefits and Growth (0-N scores) and Culture (a labelled score) ---

SIGNAL_COLUMNS = [
    {"key": "company", "label": "Company"},
    {"key": "title", "label": "Position"},
    {"key": "benefits", "label": "Benefits"},
    {"key": "growth", "label": "Growth"},
    {"key": "culture", "label": "Culture"},
]


def signal_views(jobs: list[dict]) -> dict:
    return views(jobs) | {"/api/jobs": jobs_view(jobs, columns=SIGNAL_COLUMNS)}


def column(shown: dict, key: str) -> list[str]:
    """That column's cell text in each row, top to bottom."""
    return [shown["cells"][str(id_)][key] for id_ in shown["rows"]]


@pytest.mark.parametrize("key", ["benefits", "growth"])
def test_a_score_cell_holds_its_number_and_is_blank_without_a_signal(key):
    scores = {1: 3, 2: 1, 3: 0, 4: None}
    jobs = [job(i, **{key: s}) for i, s in scores.items()] + [job(5)]
    shown = run_page(signal_views(jobs))
    assert column(shown, key) == ["3", "1", "", "", ""]


@pytest.mark.parametrize(("key", "label"), [("benefits", "Benefits"), ("growth", "Growth")])
def test_sorting_by_a_score_orders_it_numerically_with_no_signal_last(key, label):
    # Rank order puts the no-signal rows (0, null, missing) among the scored ones.
    scores = {1: None, 2: 2, 3: 0, 4: 4, 5: 1}
    jobs = [job(i, **{key: s}) for i, s in scores.items()] + [job(6)]
    up = run_page(signal_views(jobs), actions=[{"sort": label}])
    assert up["rows"] == [5, 2, 4, 1, 3, 6]
    down = run_page(signal_views(jobs), actions=[{"sort": label}, {"sort": label}])
    assert down["rows"] == [4, 2, 5, 1, 3, 6]


@pytest.mark.parametrize(("key", "label"), [("benefits", "Benefits"), ("growth", "Growth")])
def test_no_signal_rows_sort_where_blank_text_cells_do(key, label):
    # The same rows once with a missing score and once with a blank company name.
    filled = [1, 3, 4]
    scored = [job(i, **({key: i} if i in filled else {})) for i in range(1, 6)]
    named = [job(i, company=f"Co {i}" if i in filled else "") for i in range(1, 6)]
    for clicks in (1, 2):
        by_score = run_page(signal_views(scored), actions=[{"sort": label}] * clicks)
        by_name = run_page(signal_views(named), actions=[{"sort": "Company"}] * clicks)
        assert by_score["rows"] == by_name["rows"]
        assert by_score["rows"][-2:] == [2, 5]


def test_a_culture_cell_shows_its_label_and_is_blank_without_a_signal():
    jobs = [
        job(1, culture="good signs", culture_sort=3),
        job(2, culture="", culture_sort=None),
        job(3, culture="warning signs", culture_sort=1),
        job(4),
    ]
    shown = run_page(signal_views(jobs))
    assert column(shown, "culture") == ["good signs", "", "warning signs", ""]


def test_sorting_by_culture_follows_its_score_not_its_label_with_no_signal_last():
    jobs = [
        job(1, culture="", culture_sort=None),
        job(2, culture="good signs", culture_sort=3),
        job(3, culture="warning signs", culture_sort=1),
        job(4, culture="ordinary", culture_sort=2),
        job(5),
    ]
    up = run_page(signal_views(jobs), actions=[{"sort": "Culture"}])
    assert up["rows"] == [3, 4, 2, 1, 5]  # warning signs, ordinary, good signs: not A to Z
    assert column(up, "culture") == ["warning signs", "ordinary", "good signs", "", ""]
    down = run_page(signal_views(jobs), actions=[{"sort": "Culture"}, {"sort": "Culture"}])
    assert down["rows"] == [2, 4, 3, 1, 5]


# --- the Company size column: the employer's kind of company, sorted in your order ---

SIZE_COLUMNS = [c for c in ui.COLUMNS if c["key"] in ("company", "title", "size")]


def size_views(jobs: list[dict]) -> dict:
    return views(jobs) | {"/api/jobs": jobs_view(jobs, columns=SIZE_COLUMNS)}


def size_jobs() -> list[dict]:
    # size_sort is the kind's place in your company types (Startup, Scale-up, Large here) and
    # a kind you left out (Mid-size) after them; None for an unknown kind.
    return [
        job(1, size="Large", size_sort=3),
        job(2, size="", size_sort=None),
        job(3, size="Startup", size_sort=1),
        job(4, size="Mid-size", size_sort=4),
        job(5, size="Scale-up", size_sort=2),
    ]


def test_a_company_size_cell_shows_its_label_and_is_blank_when_unknown():
    shown = run_page(size_views(size_jobs()))
    assert "Company size" in shown["heads"]
    assert column(shown, "size") == ["Large", "", "Startup", "Mid-size", "Scale-up"]


def test_sorting_by_company_size_follows_your_company_types_with_unknown_last():
    up = run_page(size_views(size_jobs()), actions=[{"sort": "Company size"}])
    assert up["rows"] == [3, 5, 1, 4, 2]  # Startup, Scale-up, Large, Mid-size: not A to Z
    down = run_page(size_views(size_jobs()), actions=[{"sort": "Company size"}] * 2)
    assert down["rows"] == [4, 1, 5, 3, 2]  # unknown stays last either way


def test_the_company_size_column_can_be_hidden_from_its_column_menu():
    shown = run_page(
        size_views(size_jobs()),
        actions=[{"rightClick": "size"}, {"columnItem": "Hide Company size"}],
    )
    assert "Company size" not in shown["heads"]
    assert columns_calls(shown)[-1] == {"order": [], "hidden": ["size"]}


# --- removing a job: the row's Remove button ---


def removes(shown: dict) -> list[dict]:
    return [c["body"] for c in shown["calls"] if c["path"] == "/api/jobs/remove"]


def remove_views(jobs: list[dict], left: list[dict]) -> dict:
    out = views(jobs)
    out["/api/jobs/remove"] = {"ok": True, "id": jobs[0]["id"], "jobs": left}
    return out


def test_every_row_has_a_remove_button():
    shown = run_page(views([job(12), job(14, status="applied", can_apply=False)]))
    assert sum(t.startswith("Remove this job") for t in shown["text"]) == 2


def test_removing_a_job_asks_first_then_takes_its_row_away():
    shown = run_page(
        remove_views([job(12), job(14)], [job(14)]),
        actions=[{"click": "remove-job", "id": 12}],
        confirm=True,
    )
    assert removes(shown) == [{"id": 12}]
    (asked,) = shown["confirms"]
    assert "#12 Acme — ML Engineer 12" in asked and "won't add it again" in asked
    assert_no_cli_details(shown["confirms"])
    assert shown["rows"] == [14]
    assert any(t.startswith("Removed #12") for t in shown["text"])
    assert shown["banner"] == ""


def test_cancelling_the_removal_keeps_the_job():
    shown = run_page(
        remove_views([job(12), job(14)], [job(14)]),
        actions=[{"click": "remove-job", "id": 12}],
    )
    assert removes(shown) == []
    assert shown["rows"] == [12, 14]


def test_removing_a_job_you_started_on_says_its_record_goes_too():
    started = job(12, status="applied", can_apply=False)
    shown = run_page(
        remove_views([started], []), actions=[{"click": "remove-job", "id": 12}], confirm=True
    )
    (asked,) = shown["confirms"]
    assert "You've marked it applied" in asked


def test_removing_a_new_job_with_interviews_says_its_record_goes_too():
    shown = run_page(
        remove_views([job(12, started=True)], []),
        actions=[{"click": "remove-job", "id": 12}],
        confirm=True,
    )
    (asked,) = shown["confirms"]
    assert "You've started on it" in asked and "marked it new" not in asked


def test_a_failed_removal_shows_why_and_keeps_the_row():
    out = views([job(12)])
    shown = run_page(
        out | {},
        failing={"/api/jobs/remove": "No job with id 12"},
        actions=[{"click": "remove-job", "id": 12}],
        confirm=True,
    )
    assert shown["banner"] == "Couldn't remove #12: No job with id 12"
    assert shown["rows"] == [12]


# --- undoing a removal, the Removed jobs list, and removing ticked rows together ---


def restores(shown: dict) -> list[dict]:
    return [c["body"] for c in shown["calls"] if c["path"] == "/api/jobs/restore"]


def test_the_removal_toast_offers_undo_which_puts_the_job_back():
    out = remove_views([job(12), job(14)], [job(14)])
    out["/api/jobs/restore"] = {"ok": True, "ids": [12], "jobs": [job(12), job(14)], "removed": 0}
    shown = run_page(
        out, actions=[{"click": "remove-job", "id": 12}, {"press": "toast-action"}], confirm=True
    )
    assert restores(shown) == [{"ids": [12]}]
    assert shown["rows"] == [12, 14]
    assert any(t.startswith("Put back #12") for t in shown["text"])
    assert shown["banner"] == ""


def test_the_toast_shows_undo_only_after_a_removal():
    shown = run_page(remove_views([job(12)], []), actions=[{"click": "remove-job", "id": 12}],
                     confirm=True)  # fmt: skip
    assert "Undo" in shown["text"]
    applied = views([job(12)]) | {"/api/apply": {"run": {"ids": [12]}}}
    shown = run_page(applied, actions=["apply", "apply-go"])
    assert any(t.startswith("Building the packet for #12") for t in shown["text"])
    assert "Undo" not in shown["text"]


def test_a_failed_undo_says_so():
    shown = run_page(
        remove_views([job(12)], []),
        failing={"/api/jobs/restore": "No job with id 12"},
        actions=[{"click": "remove-job", "id": 12}, {"press": "toast-action"}],
        confirm=True,
    )
    assert shown["banner"] == "Couldn't put back #12: No job with id 12"


def removed_views(jobs: list[dict], gone: list[dict]) -> dict:
    out = views(jobs)
    out["/api/jobs"] = jobs_view(jobs, removed=len(gone))
    out["/api/jobs/removed"] = {"jobs": gone}
    return out


def gone(id_: int, **extra) -> dict:
    return {"id": id_, "company": "Acme", "title": f"ML Engineer {id_}", "status": "new",
            "url": "", "removed": "2026-11-20"} | extra  # fmt: skip


def test_the_removed_jobs_button_says_how_many_and_hides_with_none():
    assert "Removed jobs (2)" in run_page(removed_views([job(14)], [gone(12), gone(13)]))["text"]
    assert not any(t.startswith("Removed jobs") for t in run_page(views([job(14)]))["text"])


def test_the_removed_jobs_list_shows_each_removed_job_and_restores_one():
    out = removed_views([job(14)], [gone(12), gone(13, status="applied")])
    out["/api/jobs/restore"] = {"ok": True, "ids": [12], "jobs": [job(12), job(14)], "removed": 1}
    shown = run_page(out, actions=[{"press": "removed-jobs"}, {"restoreRemoved": 12}])
    assert "removed-dialog" in shown["opened"]
    assert "#13 Acme — ML Engineer 13" in shown["text"]
    assert "applied · removed 2026-11-20" in shown["text"]
    assert "#12 Acme — ML Engineer 12" not in shown["text"]  # back on the table
    assert restores(shown) == [{"ids": [12]}]
    assert shown["rows"] == [12, 14]
    assert "Removed jobs (1)" in shown["text"]
    assert_no_cli_details(shown["text"])


def test_the_removed_jobs_list_says_when_there_are_none_left():
    out = removed_views([job(14)], [gone(12)])
    out["/api/jobs/restore"] = {"ok": True, "ids": [12], "jobs": [job(12), job(14)], "removed": 0}
    shown = run_page(out, actions=[{"press": "removed-jobs"}, {"restoreRemoved": 12}])
    assert any(t.startswith("You haven't removed any jobs") for t in shown["text"])


def test_ticked_removed_jobs_are_restored_in_one_request():
    out = removed_views([job(14)], [gone(11), gone(12), gone(13)])
    out["/api/jobs/restore"] = {
        "ok": True, "ids": [11, 13], "jobs": [job(11), job(13), job(14)], "removed": 1}  # fmt: skip
    ticks = [{"press": "removed-jobs"}, {"tickRemoved": 11}, {"tickRemoved": 13}]
    shown = run_page(out, actions=ticks)
    assert "Restore 2 jobs" in shown["text"] and restores(shown) == []
    shown = run_page(out, actions=[*ticks, {"press": "restore-selected"}])
    assert restores(shown) == [{"ids": [11, 13]}]
    assert shown["rows"] == [11, 13, 14]
    assert "#12 Acme — ML Engineer 12" in shown["text"]  # still removed, and still listed
    assert "#11 Acme — ML Engineer 11" not in shown["text"]
    assert "Restore selected" in shown["text"]  # nothing ticked any more
    assert any(t.startswith("Put back #11, #13") for t in shown["text"])


def test_a_failed_restore_of_several_keeps_them_listed_and_ticked():
    shown = run_page(
        removed_views([job(14)], [gone(12), gone(13)]),
        failing={"/api/jobs/restore": "Database is locked"},
        actions=[{"press": "removed-jobs"}, {"tickRemoved": 12}, {"tickRemoved": 13},
                 {"press": "restore-selected"}],
    )  # fmt: skip
    assert shown["banner"] == "Couldn't put back #12, #13: Database is locked"
    assert shown["bannerIn"] == "removed-dialog"
    assert "#12 Acme — ML Engineer 12" in shown["text"] and "Restore 2 jobs" in shown["text"]


def two_removals() -> dict:
    out = views([job(12), job(13), job(14)])
    out["/api/jobs/remove"] = [
        {"ok": True, "id": 12, "jobs": [job(13), job(14)], "removed": 1},
        {"ok": True, "id": 13, "jobs": [job(14)], "removed": 2},
        {"ok": True, "id": 14, "jobs": [], "removed": 3},
    ]
    return out


def test_a_removal_that_replaces_an_undo_says_where_those_jobs_are():
    removals = [{"click": "remove-job", "id": i} for i in (12, 13, 14)]
    first = run_page(two_removals(), actions=removals[:1], confirm=True)
    assert "Removed #12: a scan won't add it again" in first["text"]
    second = run_page(two_removals(), actions=removals[:2], confirm=True)
    said = "Removed #13: a scan won't add it again. To put back #12, open Removed jobs"
    assert said in second["text"] and "Removed jobs (2)" in second["text"]
    third = run_page(two_removals(), actions=removals, confirm=True)
    assert any(t.endswith("To put back #12, #13, open Removed jobs") for t in third["text"])


def test_an_undo_already_used_is_not_pointed_to():
    out = two_removals()
    out["/api/jobs/restore"] = {
        "ok": True, "ids": [12], "jobs": [job(12), job(13), job(14)], "removed": 0}  # fmt: skip
    actions = [{"click": "remove-job", "id": 12}, {"press": "toast-action"},
               {"click": "remove-job", "id": 13}]  # fmt: skip
    shown = run_page(out, actions=actions, confirm=True)
    assert "Removed #13: a scan won't add it again" in shown["text"]


def test_a_failed_removed_jobs_list_shows_why_in_the_dialog():
    shown = run_page(
        removed_views([job(14)], [gone(12)]),
        failing={"/api/jobs/removed": "Database is locked"},
        actions=[{"press": "removed-jobs"}],
    )
    assert shown["banner"] == "Couldn't load your removed jobs: Database is locked"
    assert shown["bannerIn"] == "removed-dialog"


def dead(id_: int, problem: str = "link opens another page", **extra) -> dict:
    """A job the link check listed, as /api/jobs/links gives it."""
    return {"id": id_, "company": "Acme", "title": f"ML Engineer {id_}",
            "url": f"https://jobs.example.com/{id_}", "problem": problem,
            "dead": problem != "link couldn't be checked"} | extra  # fmt: skip


def checked(*jobs: dict, state: str = "done", total: int = 3, **extra) -> dict:
    return {
        "state": state,
        "total": total,
        "checked": total,
        "error": "",
        "jobs": list(jobs),
    } | extra


def links_calls(shown: dict) -> list[tuple[str, object]]:
    return [(c["method"], c["body"]) for c in shown["calls"] if c["path"] == "/api/jobs/links"]


def test_check_links_shows_dead_links_apart_from_those_it_could_not_check():
    out = views([job(12), job(14), job(16)])
    out["/api/jobs/links"] = checked(
        dead(12), dead(14, "link couldn't be checked"), dead(16, "javascript:x", url="javascript:x")
    )
    shown = run_page(out, actions=[{"press": "check-links"}])
    assert "links-dialog" in shown["opened"]
    text = shown["text"]
    assert "Checked 3 links: 2 dead, 1 couldn't be checked." in text
    assert "Dead links (2)" in text and "Couldn't be checked (1)" in text
    assert text.index("#12 Acme — ML Engineer 12") < text.index("Couldn't be checked (1)")
    assert text.index("#14 Acme — ML Engineer 14") > text.index("Couldn't be checked (1)")
    assert "link opens another page" in text and "link couldn't be checked" in text
    assert "https://jobs.example.com/12" in shown["links"]
    assert not any(link.startswith("javascript:") for link in shown["links"])  # only web links
    assert links_calls(shown) == [("GET", None)]  # opening the dialog checks nothing
    assert removes(shown) == []
    assert_no_cli_details(text)


def test_check_now_starts_a_check_and_shows_how_far_it_got():
    out = views([job(12)])
    out["/api/jobs/links"] = [{"state": "idle"}, checked(state="running", total=5, checked=2)]
    shown = run_page(out, actions=[{"press": "check-links"}, {"press": "links-start"}])
    assert links_calls(shown) == [("GET", None), ("POST", {})]
    assert "Checking links… 2 of 5" in shown["text"]
    assert "Checking…" in shown["text"]


def test_a_check_that_found_nothing_wrong_says_so():
    out = views([job(12)])
    out["/api/jobs/links"] = checked(total=2)
    shown = run_page(out, actions=[{"press": "check-links"}])
    assert "All 2 links open their postings." in shown["text"]
    assert "Check again" in shown["text"]


def test_removing_a_dead_link_asks_first_and_offers_undo():
    out = remove_views([job(12), job(14)], [job(14)])
    out["/api/jobs/links"] = [checked(dead(12), dead(14)), checked(dead(14))]
    shown = run_page(out, actions=[{"press": "check-links"}, {"removeLink": 12}], confirm=True)
    (asked,) = shown["confirms"]
    assert "Remove #12 Acme — ML Engineer 12?" in asked
    assert removes(shown) == [{"id": 12}]
    assert shown["rows"] == [14]
    assert any(t.startswith("Removed #12") for t in shown["text"]) and "Undo" in shown["text"]
    assert "Checked 3 links: 1 dead, 0 couldn't be checked." in shown["text"]  # listed again


def test_a_dead_link_is_kept_when_the_person_cancels():
    out = remove_views([job(12)], [])
    out["/api/jobs/links"] = checked(dead(12))
    shown = run_page(out, actions=[{"press": "check-links"}, {"removeLink": 12}])
    assert len(shown["confirms"]) == 1 and removes(shown) == []
    assert shown["rows"] == [12]


def test_a_failed_link_check_shows_why_in_the_dialog():
    shown = run_page(
        views([job(12)]),
        failing={"/api/jobs/links": "Database is locked"},
        actions=[{"press": "check-links"}],
    )
    assert shown["banner"] == "Couldn't check the links: Database is locked"
    assert shown["bannerIn"] == "links-dialog"


def test_a_check_goes_on_after_one_failed_request():
    out = views([job(12)])
    running = checked(state="running", total=5, checked=2)
    out["/api/jobs/links"] = [running, DOWN, checked(total=5)]
    opened = [{"press": "check-links"}]
    shown = run_page(out, clock=True, actions=[*opened, {"wait": 60_000}])
    assert "All 5 links open their postings." in shown["text"]
    assert "Check again" in shown["text"]
    assert shown["banner"] == ""
    assert len(links_calls(shown)) == 3  # and it stops once the check is done


def test_opening_check_links_recovers_from_one_failed_request():
    out = views([job(12)]) | {"/api/jobs/links": [DOWN, checked(total=5)]}
    shown = run_page(out, clock=True, actions=[{"press": "check-links"}, {"wait": 60_000}])
    assert "All 5 links open their postings." in shown["text"] and shown["banner"] == ""


@pytest.mark.parametrize(("answer", "asked"), [("DOWN", 7), ("SIGNED_OUT", 2)])
def test_a_check_that_keeps_failing_stops_and_can_be_started_again(answer, asked):
    out = views([job(12)])
    failing = {"DOWN": DOWN, "SIGNED_OUT": SIGNED_OUT}[answer]
    out["/api/jobs/links"] = [checked(state="running", total=5, checked=2), failing]
    shown = run_page(out, clock=True, actions=[{"press": "check-links"}, {"wait": 3_600_000}])
    assert len(links_calls(shown)) == asked  # the first, the one that failed, any retries
    assert f"Couldn't finish checking the links: {failing['error']}" in shown["text"]
    assert "Check again" in shown["text"]


@pytest.mark.parametrize("then", [checked(state="running"), {"failsWith": 500, "error": "x"}])
def test_closing_check_links_stops_its_polls(then):
    out = views([job(12)]) | {"/api/jobs/links": [checked(state="running"), then]}
    actions = [{"press": "check-links"}, {"wait": 2_000}, {"press": "links-close"}]
    shown = run_page(out, clock=True, actions=[*actions, {"wait": 60_000}])
    assert len(links_calls(shown)) == 2


def test_a_links_answer_from_before_a_check_started_is_ignored_and_one_loop_runs():
    """Each {release} sends one held answer: the read asked for as the dialog was reopened comes
    back after the check it was asked before has started."""
    path = "/api/jobs/links"
    running = checked(state="running", total=5, checked=2)
    out = views([job(12)]) | {path: [checked(dead(12)), checked(dead(12)), running, running]}
    out |= {"/api/jobs/remove": {"ok": True, "ids": [12], "jobs": []}}
    actions = [{"press": "check-links"}, {"release": path, "n": 1},
               {"removeLink": 12},  # reads the list again
               {"press": "links-start"}, {"release": path, "n": 3},
               {"release": path, "n": 2}]  # fmt: skip
    shown = run_page(
        out, clock=True, confirm=True, held=[path], actions=[*actions, {"wait": 5_000}]
    )
    assert [m for m, _ in links_calls(shown)] == ["GET", "GET", "POST", "GET"]
    assert "Checking links… 2 of 5" in shown["text"]


def test_the_page_has_the_check_links_button_and_dialog():
    page = INDEX.read_text(encoding="utf-8")
    assert 'id="check-links"' in page and 'id="links-dialog"' in page


def test_ticked_rows_are_removed_together_after_one_confirm_that_lists_them():
    out = remove_views([job(12), job(14, status="applied", can_apply=False), job(16)], [job(16)])
    out["/api/jobs/restore"] = {"ok": True, "ids": [12, 14], "jobs": [job(12), job(16)]}
    shown = run_page(
        out,
        actions=[
            {"tick": 12},
            {"tick": 14},
            {"press": "remove-selected"},
            {"press": "toast-action"},
        ],
        confirm=True,
    )
    (asked,) = shown["confirms"]
    assert "Remove 2 jobs?" in asked
    assert "#12 Acme — ML Engineer 12" in asked and "#14 Acme — ML Engineer 14" in asked
    assert "1 of them you've started on" in asked
    assert removes(shown) == [{"ids": [12, 14]}]
    assert restores(shown) == [{"ids": [12, 14]}]
    assert any(t.startswith("Put back #12, #14") for t in shown["text"])


def test_removing_ticked_rows_takes_them_off_the_table():
    shown = run_page(
        remove_views([job(12), job(14), job(16)], [job(16)]),
        actions=[{"tick": 12}, {"tick": 14}, {"press": "remove-selected"}],
        confirm=True,
    )
    assert shown["rows"] == [16]
    assert any(t.startswith("Removed #12, #14") for t in shown["text"])
    assert "Remove selected" in shown["text"]  # nothing ticked any more


def test_cancelling_the_removal_of_ticked_rows_keeps_them():
    shown = run_page(
        remove_views([job(12), job(14)], []),
        actions=[{"tick": 12}, {"tick": 14}, {"press": "remove-selected"}],
    )
    assert len(shown["confirms"]) == 1 and removes(shown) == []
    assert shown["rows"] == [12, 14]
    assert "Remove 2 jobs" in shown["text"]


def test_a_job_you_cant_apply_to_can_still_be_ticked_to_remove_it():
    shown = run_page(
        views([job(14, status="applied", can_apply=False)]),
        actions=[{"tick": 14}, {"press": "apply-selected"}],
    )
    assert "Remove 1 job" in shown["text"]
    assert "Apply to selected" in shown["text"]  # nothing ticked can be built
    assert shown["confirms"] == []


def test_without_ai_rows_can_still_be_ticked_to_remove_them():
    out = views([job(12)])
    out["/api/jobs"] = jobs_view([job(12)], ai=False)
    shown = run_page(out, actions=[{"tick": 12}])
    assert "Remove 1 job" in shown["text"]


def test_the_jobs_toolbar_has_remove_selected_and_removed_jobs():
    html = tab_html("jobs")
    assert 'id="remove-selected"' in html and 'id="removed-jobs"' in html
    page = INDEX.read_text(encoding="utf-8")
    assert 'id="removed-dialog"' in page and 'id="toast-action"' in page
    assert 'id="restore-selected"' in page


# --- touch-friendly move buttons: a phone or tablet has no mouse to drag with, and no Alt key ---


def move_buttons(shown: dict) -> dict[int, dict]:
    return {int(k): v for k, v in shown["moveButtons"].items()}


def test_every_row_has_touch_move_buttons_with_accessible_names():
    buttons = move_buttons(run_page(views(four_jobs())))
    assert buttons[1]["upLabel"] == "Move #1 up"
    assert buttons[1]["downLabel"] == "Move #1 down"
    assert buttons[3]["upLabel"] == "Move #3 up"


def test_the_top_and_bottom_rows_move_buttons_are_disabled():
    buttons = move_buttons(run_page(views(four_jobs())))
    assert buttons[1] == {
        "upLabel": "Move #1 up", "downLabel": "Move #1 down",
        "upDisabled": True, "downDisabled": False,
    }  # fmt: skip
    assert buttons[4] == {
        "upLabel": "Move #4 up", "downLabel": "Move #4 down",
        "upDisabled": False, "downDisabled": True,
    }  # fmt: skip
    assert buttons[2]["upDisabled"] is False
    assert buttons[2]["downDisabled"] is False


def test_pressing_a_rows_move_down_button_swaps_it_with_the_row_below():
    shown = run_page(views(four_jobs()), actions=[{"click": "move-down", "id": 1}])
    assert shown["rows"] == [2, 1, 3, 4]
    assert orders(shown) == [[2, 1, 3, 4]]


def test_pressing_a_rows_move_up_button_swaps_it_with_the_row_above():
    shown = run_page(views(four_jobs()), actions=[{"click": "move-up", "id": 3}])
    assert shown["rows"] == [1, 3, 2, 4]
    assert orders(shown) == [[1, 3, 2, 4]]


def test_the_disabled_move_buttons_at_either_end_do_nothing():
    shown = run_page(
        views(four_jobs()),
        actions=[{"click": "move-up", "id": 1}, {"click": "move-down", "id": 4}],
    )
    assert shown["rows"] == [1, 2, 3, 4]
    assert orders(shown) == []


def test_row_move_buttons_are_hidden_unless_the_pointer_is_coarse():
    css = (Path(ui.__file__).parent / "ui_files" / "app.css").read_text(encoding="utf-8")
    assert "@media (pointer: coarse)" in css
    before, _, after = css.partition("@media (pointer: coarse)")
    assert ".row-move {\n  display: none;\n}" in before
    assert ".row-move {\n    display: flex;" in after


# --- connecting the account's own AI on the Profile ---


def provider(id_, label, connected=False, oauth=False, packets=False, web=False):
    return {"id": id_, "label": label, "connected": connected,
            "methods": ["oauth", "key"] if oauth else ["key"],
            "key_url": f"https://{id_}.example/keys", "placeholder": "", "packets": packets,
            "web": web, "note": f"{label} models."}  # fmt: skip


def cap(usd=None, own=False, default=20):
    return {"monthly_usd": usd, "own": own, "default": default}


def ai_view(*connected, ai=None, agent=None, caps=None):
    providers = [
        provider("anthropic", "Anthropic", packets=True, web=True),
        provider("openrouter", "OpenRouter", oauth=True, packets=True, web=True),
        provider("openai", "OpenAI"),
    ]
    for p in providers:
        p["connected"] = p["id"] in connected
        p["cap"] = (caps or {}).get(p["id"], cap(default=None if p["id"] == "openai" else 20))
    has = bool(connected)
    return {"available": True, "saved": has, "error": "", "providers": providers,
            "ai": has if ai is None else ai,
            "agent": bool(set(connected) & {"anthropic", "openrouter"})
            if agent is None else agent}  # fmt: skip


def no_ai_views(ai_key=None):
    return views([]) | {
        "/api/auth/me": {"user": {"email": "b@example.com"}, "ai": False, "agent": False},
        "/api/ai-key": ai_key or ai_view(),
    }


def test_with_no_ai_the_profile_starts_by_asking_to_connect_one():
    shown = run_page(no_ai_views(), locked=True)
    assert shown["aiKey"]["shown"] and "first" in shown["aiKey"]["className"].split()
    assert shown["aiKey"]["title"] == "Connect your AI to get started"
    cards = {c["id"]: c["buttons"] for c in shown["aiKey"]["cards"]}
    assert cards == {"anthropic": ["Save key"], "openai": ["Save key"],
                     "openrouter": ["Connect with OpenRouter", "Save key"]}  # fmt: skip
    assert "https://openai.example/keys" in shown["links"]
    assert_no_cli_details(shown["text"])


def test_once_connected_the_ai_panel_moves_under_the_questions_and_can_disconnect():
    shown = run_page(no_ai_views(ai_view("openai")) | {"/api/auth/me": {"user": {}, "ai": True}})
    assert shown["aiKey"]["className"] == "ai-key" and shown["aiKey"]["title"] == "Your AI"
    cards = {c["id"]: c["buttons"] for c in shown["aiKey"]["cards"]}
    assert cards["openai"] == ["Disconnect", "Replace key", "Save cap"]
    assert any("Claude, Anthropic, OpenRouter or GitHub Copilot" in t for t in shown["text"])


def test_each_connected_provider_has_a_cap_of_its_own():
    set_ = {"openrouter": cap(7.5, own=True), "openai": cap(None, own=True, default=None)}
    caps = run_page(no_ai_views(ai_view("anthropic", "openrouter", "openai", caps=set_)))["aiKey"][
        "caps"
    ]
    assert caps["anthropic"]["amount"] == "20" and not caps["anthropic"]["none"]
    assert "at $20 spent, this server's default" in caps["anthropic"]["status"]
    assert (
        caps["openrouter"]["amount"] == "7.5" and "at $7.50 spent" in caps["openrouter"]["status"]
    )
    assert caps["openai"]["none"] and caps["openai"]["status"].startswith("No cap:")
    only = run_page(no_ai_views(ai_view("openai")))["aiKey"]["caps"]
    assert list(only) == ["openai"]  # none for a provider that isn't connected
    assert only["openai"]["status"].startswith("No cap is set on your OpenAI key")


def test_a_plan_shows_no_cap():
    view = ai_view("anthropic", caps={"anthropic": None})  # as the server says of a plan
    assert run_page(no_ai_views(view))["aiKey"]["caps"] == {}


@pytest.mark.parametrize(
    ("amount", "sent", "said"),
    [
        ("12.5", 12.5, "Capped OpenRouter at $12.50 a month"),
        (None, None, "Removed the cap on OpenRouter"),
    ],
)
def test_a_cap_is_saved_for_its_provider_alone(amount, sent, said):
    before = ai_view("anthropic", "openrouter")
    after = ai_view("anthropic", "openrouter", caps={"openrouter": cap(sent, own=True)})
    page = no_ai_views(before) | {"/api/ai-key/cap": after}
    shown = run_page(page, actions=[{"aiCap": "openrouter", "amount": amount}])
    (saved,) = [c["body"] for c in shown["calls"] if c["path"] == "/api/ai-key/cap"]
    assert saved == {"monthly_usd": sent, "provider": "openrouter"}
    assert shown["toast"] == said
    assert shown["aiKey"]["caps"]["openrouter"]["none"] is (amount is None)


@pytest.mark.parametrize("amount", ["", "0", "-3", "lots"])
def test_a_cap_that_isnt_an_amount_is_not_sent(amount):
    page = no_ai_views(ai_view("anthropic"))
    shown = run_page(page, actions=[{"aiCap": "anthropic", "amount": amount}])
    assert not [c for c in shown["calls"] if c["path"] == "/api/ai-key/cap"]
    assert "Type a monthly amount in US dollars for Anthropic" in shown["aiKey"]["error"]


PORTAL = "https://portal.example/profile"


def portal_view(*connected, page=PORTAL, **extra):
    """The view on a server whose accounts' AI comes from their AI profile in the portal."""
    view = ai_view(*connected) | {"profile": {"page": page}} | extra
    for p in view["providers"]:
        p["methods"] = []
    return view


@pytest.mark.parametrize("connected", [(), ("openai",)])
def test_where_ai_comes_from_the_portal_the_page_has_no_ai_panel(connected):
    lent = portal_view(*connected, ai=True)  # as by a server that lends its own
    shown = run_page(no_ai_views(lent) | {"/api/auth/me": {"user": {}, "ai": True}})
    assert not shown["aiKey"]["shown"] and shown["aiKey"]["cards"] == []
    assert not shown["aiSetups"]["ai-setup-page"]["shown"]


def test_an_account_with_no_ai_is_sent_to_the_portal_to_set_it_up():
    shown = run_page(no_ai_views(portal_view()), locked=True)
    prompt = shown["aiSetups"]["ai-setup-page"]
    assert prompt["shown"] and prompt["links"] == [PORTAL]
    assert "in your AI profile in the portal" in prompt["text"]
    assert not shown["aiKey"]["shown"]


def test_without_the_portals_address_the_profile_is_named_in_plain_text():
    prompt = run_page(no_ai_views(portal_view(page="")))["aiSetups"]["ai-setup-page"]
    assert prompt["shown"] and prompt["links"] == []


def test_where_ai_comes_from_the_portal_every_setup_prompt_links_there():
    portal = {"/api/ai-key": portal_view(ai=True)}
    shown = run_page(
        views([job(12)]) | portal,
        actions=["apply", "apply-go"],
        statuses={"/api/apply": SETUP_409},
    )
    assert shown["aiSetups"]["ai-setup-page"]["links"] == [PORTAL]
    shown = open_interviews(
        interview_views([interview_job()]) | portal,
        [{"interviewClick": "prep-generate", "id": 7}],
        statuses={"/api/interviews/prep": SETUP_409},
    )
    assert shown["interviewSetupLinks"] == [PORTAL]


def test_a_pasted_key_is_saved_for_its_provider_and_never_kept_on_the_page():
    key = "sk-proj-" + "o" * 40
    saved = no_ai_views() | {"/api/ai-key": [ai_view(), ai_view("openai")]}
    shown = run_page(saved, locked=True, actions=[{"aiKey": "openai", "text": key}])
    (sent,) = [c for c in shown["calls"] if c["path"] == "/api/ai-key" and c["method"] == "POST"]
    assert sent["body"] == {"key": key, "provider": "openai"}
    assert shown["toast"] == "Connected OpenAI"
    assert key not in json.dumps(shown["text"])


def test_connect_with_openrouter_sends_the_browser_to_its_sign_in():
    url = "https://openrouter.ai/auth?callback_url=x&code_challenge=y"
    page = no_ai_views() | {"/api/ai-key/oauth": {"url": url}}
    shown = run_page(
        page, locked=True, actions=[{"aiButton": "openrouter", "text": "Connect with OpenRouter"}]
    )
    assert shown["assigned"] == [url]
    (sent,) = [c for c in shown["calls"] if c["path"] == "/api/ai-key/oauth"]
    assert sent["body"] == {"provider": "openrouter"}


def test_coming_back_from_a_sign_in_finishes_it_and_tidies_the_link():
    page = no_ai_views() | {"/api/ai-key/oauth/finish": ai_view("openrouter")}
    shown = run_page(page, locked=True, search="?ai_connect=openrouter&code=abc&state=s1")
    (sent,) = [c for c in shown["calls"] if c["path"] == "/api/ai-key/oauth/finish"]
    assert sent["body"] == {"code": "abc", "state": "s1"}
    assert shown["replaced"] == ["/"] and shown["toast"] == "Connected OpenRouter"
    assert shown["aiKey"]["title"] == "Your AI"


def test_a_cancelled_or_failed_sign_in_says_so_on_the_profile():
    shown = run_page(no_ai_views(), locked=True, search="?ai_connect=openrouter")
    assert "cancelled" in shown["aiKey"]["error"]
    failing = {"/api/ai-key/oauth/finish": "that sign-in has expired: connect again"}
    shown = run_page(no_ai_views(), failing=failing, locked=True,
                     search="?ai_connect=openrouter&code=abc&state=s1")  # fmt: skip
    assert "connect again" in shown["aiKey"]["error"]


def test_connecting_or_disconnecting_one_provider_keeps_a_key_typed_for_another():
    typing = {"typeKey": "anthropic", "text": "sk-ant-half-typed"}
    save = {"aiKey": "openai", "text": "sk-proj-whole"}
    page = no_ai_views() | {"/api/ai-key": [ai_view(), ai_view("openai")],
                            "/api/ai-key/remove": ai_view()}  # fmt: skip
    remove = {"aiButton": "openai", "text": "Disconnect"}
    for actions in ([save], [save, remove]):
        shown = run_page(page, locked=True, actions=[typing, *actions])
        assert shown["aiKey"]["typed"] == {
            "anthropic": "sk-ant-half-typed", "openrouter": "", "openai": ""}  # fmt: skip
    # typed before the answer came, the field also keeps the focus
    answers = [save, typing, {"release": "/api/ai-key", "n": 2}]
    shown = run_page(page, locked=True, held=["/api/ai-key"],
                     actions=[{"release": "/api/ai-key", "n": 1}, *answers])  # fmt: skip
    assert shown["toast"] == "Connected OpenAI"
    assert shown["aiKey"]["typed"]["anthropic"] == "sk-ant-half-typed"
    assert shown["aiKey"]["focused"] == "anthropic"
    sent = [c["body"] for c in shown["calls"] if c["method"] == "POST"]
    assert sent == [{"key": "sk-proj-whole", "provider": "openai"}]


def test_a_typed_key_is_dropped_once_another_account_is_signed_in():
    before = plan_view() | {"account": "ana@example.com"}
    after = plan_view() | {"account": "ben@example.com"}
    page = no_ai_views(before) | {"/api/ai-key/cap": after, "/api/ai-key/claude": TERMINAL}
    before["providers"][3] = provider("openai", "OpenAI", connected=True) | {"cap": cap()}
    typing = [CLAUDE, {"typeKey": "claude", "text": "a-code"},
              {"typeKey": "anthropic", "text": "sk-ant-anas"}]  # fmt: skip
    kept = run_page(page, locked=True, actions=typing)["aiKey"]["typed"]
    assert kept["anthropic"] == "sk-ant-anas" and kept["claude"] == "a-code"
    shown = run_page(page, locked=True, actions=[*typing, {"aiCap": "openai", "amount": "5"}])
    assert set(shown["aiKey"]["typed"].values()) == {""}


def test_a_cap_being_typed_survives_another_providers_change():
    caps = {"anthropic": cap(20, own=True), "openrouter": cap(20, own=True)}
    both = ai_view("anthropic", "openrouter", caps=caps)
    after = ai_view("anthropic", "openrouter", caps=caps | {"openrouter": cap(7, own=True)})
    page = no_ai_views(both) | {"/api/ai-key/cap": after}
    actions = [{"typeCap": "anthropic", "text": "35"}, {"aiCap": "openrouter", "amount": "7"}]
    shown = run_page(page, actions=actions)["aiKey"]["caps"]
    assert (shown["anthropic"]["amount"], shown["openrouter"]["amount"]) == ("35", "7")


def test_without_claude_the_apply_button_says_what_to_connect():
    page = views([job(1)]) | {"/api/auth/me": {"user": {}, "ai": True, "agent": False},
                              "/api/jobs": jobs_view([job(1)], agent=False),
                              "/api/ai-key": ai_view("openai")}  # fmt: skip
    shown = run_page(page)
    assert any("Claude, Anthropic, OpenRouter or GitHub Copilot" in t for t in shown["text"])


def plan_view(claude_methods=("terminal",), copilot_methods=("device", "key"), unavailable=""):
    view = ai_view()
    claude = provider("claude", "Claude Pro or Max", packets=True, web=True)
    claude |= {"methods": list(claude_methods), "unavailable": unavailable}
    copilot = provider("copilot", "GitHub Copilot", packets=True, web=True)
    copilot["methods"] = list(copilot_methods)
    view["providers"] = [claude, *view["providers"], copilot]
    return view


TERMINAL = {"state": "running", "error": "", "connected": False,
            "lines": ["Browser didn't open? Use the url below to sign in:",
                      "https://claude.ai/oauth/authorize?code=true&state=s",
                      "Paste code here if prompted >"]}  # fmt: skip


def test_claude_signs_in_only_through_claude_codes_own_sign_in():
    shown = run_page(no_ai_views(plan_view()), locked=True)
    cards = {c["id"]: c["buttons"] for c in shown["aiKey"]["cards"]}
    assert cards["claude"] == ["Sign in to Claude"]  # no key field
    assert cards["copilot"] == ["Sign in with GitHub", "Save key"]


def test_sign_in_to_claude_shows_claude_codes_link_and_types_the_code_into_it():
    page = no_ai_views(plan_view()) | {"/api/ai-key/claude": TERMINAL,
                                       "/api/ai-key/claude/type": TERMINAL}  # fmt: skip
    click = {"aiButton": "claude", "text": "Sign in to Claude"}
    shown = run_page(page, locked=True, actions=[click, {"aiKey": "claude", "text": " the-code "}])
    assert "https://claude.ai/oauth/authorize?code=true&state=s" in shown["links"]
    assert "Paste code here if prompted >" in shown["text"]
    (typed,) = [c for c in shown["calls"] if c["path"] == "/api/ai-key/claude/type"]
    assert typed["body"] == {"text": "the-code"}
    cards = {c["id"]: c["buttons"] for c in shown["aiKey"]["cards"]}
    assert cards["claude"] == ["Send", "Cancel"]


def test_claude_signed_in_reloads_the_cards_and_says_so():
    done = TERMINAL | {"state": "signed-in", "connected": True}
    after = plan_view()
    after["providers"][0]["connected"] = True
    page = no_ai_views([plan_view(), after]) | {"/api/ai-key/claude": TERMINAL,
                                                "/api/ai-key/claude/type": done}  # fmt: skip
    page["/api/ai-key"] = [plan_view(), after]
    actions = [{"aiButton": "claude", "text": "Sign in to Claude"},
               {"aiKey": "claude", "text": "the-code"}]  # fmt: skip
    shown = run_page(page, locked=True, actions=actions)
    assert shown["toast"] == "Connected your Claude plan"
    assert {c["id"]: c["buttons"] for c in shown["aiKey"]["cards"]}["claude"] == ["Disconnect"]


def test_a_claude_sign_in_that_timed_out_says_so():
    ended = TERMINAL | {"state": "failed", "error": "The Claude sign-in timed out: start it again"}
    page = no_ai_views(plan_view()) | {"/api/ai-key/claude": TERMINAL,
                                       "/api/ai-key/claude/type": ended}  # fmt: skip
    actions = [{"aiButton": "claude", "text": "Sign in to Claude"},
               {"aiKey": "claude", "text": "the-code"}]  # fmt: skip
    shown = run_page(page, locked=True, actions=actions)
    assert "The Claude sign-in timed out: start it again" in shown["text"]
    cards = {c["id"]: c["buttons"] for c in shown["aiKey"]["cards"]}
    assert cards["claude"] == ["Sign in to Claude"]


def test_a_server_that_cant_sign_in_to_claude_says_why():
    view = plan_view(claude_methods=(), unavailable="Claude Code isn't installed on this server")
    shown = run_page(no_ai_views(view), locked=True)
    assert "Claude Code isn't installed on this server" in shown["text"]
    assert {c["id"]: c["buttons"] for c in shown["aiKey"]["cards"]}["claude"] == []


def test_sign_in_with_github_shows_the_code_to_type_at_github():
    device = {"user_code": "WXYZ-0000", "verification_uri": "https://github.com/login/device",
              "interval": 5}  # fmt: skip
    page = no_ai_views(plan_view()) | {"/api/ai-key/device": device}
    click = {"aiButton": "copilot", "text": "Sign in with GitHub"}
    shown = run_page(page, locked=True, actions=[click])
    (sent,) = [c for c in shown["calls"] if c["path"] == "/api/ai-key/device"]
    assert sent["body"] == {"provider": "copilot"}
    assert "WXYZ-0000" in shown["text"] and "https://github.com/login/device" in shown["links"]


CLAUDE = {"aiButton": "claude", "text": "Sign in to Claude"}
COPILOT = {"aiButton": "copilot", "text": "Sign in with GitHub"}
DEVICE = {"user_code": "WXYZ-0000", "verification_uri": "https://github.com/login/device",
          "interval": 5}  # fmt: skip
HOUR = {"wait": 3_600_000}


def sign_in_page(answers: list[dict], *actions: dict, **kw) -> dict:
    """Sign in to Claude or Copilot, whose polls get answers, on a page whose clock runs."""
    page = no_ai_views(plan_view()) | {"/api/ai-key/claude": [TERMINAL, *answers],
                                       "/api/ai-key/device": DEVICE,
                                       "/api/ai-key/device/poll": answers}  # fmt: skip
    return run_page(page, locked=True, clock=True, actions=list(actions), **kw)


def polls(shown: dict, path: str, method: str) -> int:
    return [(c["path"], c["method"]) for c in shown["calls"]].count((path, method))


def test_a_claude_sign_in_goes_on_after_one_failed_request():
    done = TERMINAL | {"state": "signed-in", "connected": True}
    shown = sign_in_page([DOWN, TERMINAL, done], CLAUDE, {"wait": 6_000})
    assert shown["toast"] == "Connected your Claude plan"
    assert shown["aiKey"]["error"] == ""


def test_a_claude_sign_in_the_server_says_has_ended_stops():
    ended = TERMINAL | {"state": "failed", "error": "The Claude sign-in timed out: start it again"}
    shown = sign_in_page([DOWN, ended], CLAUDE, HOUR)
    assert polls(shown, "/api/ai-key/claude", "GET") == 2
    assert shown["aiKey"]["error"] == "The Claude sign-in timed out: start it again"


@pytest.mark.parametrize(("answer", "asked"), [(DOWN, 6), (SIGNED_OUT, 1)])
def test_a_claude_sign_in_that_keeps_failing_stops_asking(answer, asked):
    shown = sign_in_page([answer], CLAUDE, HOUR)
    assert polls(shown, "/api/ai-key/claude", "GET") == asked
    assert shown["aiKey"]["error"] == answer["error"]


def test_a_code_typed_during_a_claude_poll_leaves_one_loop():
    path = "/api/ai-key/claude"
    page = no_ai_views(plan_view()) | {path: [TERMINAL] * 9, f"{path}/type": TERMINAL}
    actions = [CLAUDE, {"release": path, "n": 1}, {"wait": 1_000},
               {"aiKey": "claude", "text": "the-code"}, {"release": path, "n": 2},
               {"wait": 1_000}, {"wait": 1_000}]  # fmt: skip
    shown = run_page(page, locked=True, clock=True, held=[path], actions=actions)
    assert polls(shown, path, "GET") == 2  # the one held, then the one after the code


def test_a_cancelled_claude_sign_in_ignores_a_late_answer():
    path = "/api/ai-key/claude"
    page = no_ai_views(plan_view()) | {path: [TERMINAL, TERMINAL]}
    actions = [CLAUDE, {"release": path, "n": 1}, {"wait": 1_000},
               {"aiButton": "claude", "text": "Cancel"}, {"release": path, "n": 2},
               HOUR]  # fmt: skip
    shown = run_page(page, locked=True, clock=True, held=[path], actions=actions)
    assert polls(shown, path, "GET") == 1
    cards = {c["id"]: c["buttons"] for c in shown["aiKey"]["cards"]}
    assert cards["claude"] == ["Sign in to Claude"]


def test_a_code_that_couldnt_be_sent_to_claude_stays_to_send_again():
    path = "/api/ai-key/claude/type"
    done = TERMINAL | {"state": "signed-in", "connected": True}
    page = no_ai_views(plan_view()) | {"/api/ai-key/claude": TERMINAL, path: [DOWN, done]}
    actions = [CLAUDE, {"aiKey": "claude", "text": "the-code"}]
    shown = run_page(page, locked=True, actions=actions)
    assert shown["aiKey"]["typed"]["claude"] == "the-code"
    assert shown["aiKey"]["error"] == DOWN["error"]
    # on its way, it is sent only once
    twice = [*actions, {"aiKey": "claude", "text": "the-code"}]
    assert polls(run_page(page, locked=True, held=[path], actions=twice), path, "POST") == 1


def test_a_code_typed_for_claude_survives_another_providers_change():
    page = no_ai_views(plan_view()) | {"/api/ai-key/claude": TERMINAL,
                                       "/api/ai-key/device": DEVICE}  # fmt: skip
    typing = {"typeKey": "claude", "text": "half-a-co"}
    shown = run_page(page, locked=True, actions=[CLAUDE, typing, COPILOT])
    assert "WXYZ-0000" in shown["text"]
    assert shown["aiKey"]["typed"]["claude"] == "half-a-co"
    assert shown["links"].count("https://claude.ai/oauth/authorize?code=true&state=s") == 1


def test_a_copilot_sign_in_keeps_its_code_after_one_failed_request():
    connected = plan_view()
    connected["providers"][-1]["connected"] = True
    shown = sign_in_page([DOWN, connected | {"state": "connected"}], COPILOT, {"wait": 5_000})
    assert "WXYZ-0000" in shown["text"] and shown["aiKey"]["error"] == ""
    shown = sign_in_page([DOWN, connected | {"state": "connected"}], COPILOT, {"wait": 17_000})
    assert shown["toast"] == "Connected GitHub Copilot"


@pytest.mark.parametrize(
    ("answer", "asked"),
    [({"failsWith": 400, "error": "GitHub didn't sign you in"}, 1), (SIGNED_OUT, 1), (DOWN, 6)],
)
def test_a_copilot_sign_in_that_ended_or_keeps_failing_stops(answer, asked):
    shown = sign_in_page([answer], COPILOT, HOUR)
    assert polls(shown, "/api/ai-key/device/poll", "POST") == asked
    assert shown["aiKey"]["error"] == answer["error"]
    cards = {c["id"]: c["buttons"] for c in shown["aiKey"]["cards"]}
    assert cards["copilot"] == ["Sign in with GitHub", "Save key"]


@pytest.mark.parametrize(
    ("path", "start", "over", "busy"),
    [("/api/scan", {"press": "scan-selected"}, "Scan complete", "Scanning 1 company…"),
     ("/api/discover", {"discover": {"queries": "AI"}}, "Online discovery complete",
      "Discovering…")],
)  # fmt: skip
def test_a_status_asked_for_before_a_run_started_is_ignored(path, start, over, busy):
    old = {"state": "done", "companies": [], "queries": []}
    new = {"state": "running", "companies": ["Acme"], "queries": ["AI"]}
    page = views([job(1)]) | {"/api/discover": {"state": "idle"}}
    page[path] = [old, old, new, new]  # as the page opens, Refresh, the run started, asked again
    actions = [{"release": path, "n": 1}, {"press": "refresh"}, start,
               {"release": path, "n": 3}, {"release": path, "n": 2}]  # fmt: skip
    shown = run_page(page, held=[path], actions=actions)
    assert not shown["toast"].startswith(over)
    assert busy in shown["text"]
    asked = [c["method"] for c in shown["calls"] if c["path"] == path]
    assert asked == ["GET", "GET", "POST", "GET"]  # the old answer is asked for again


def test_the_pages_polls_stop_once_signed_out():
    page = views([job(1)]) | {"/api/scan": [{"state": "idle"}, SIGNED_OUT]}
    shown = run_page(page, clock=True, actions=[HOUR])
    assert polls(shown, "/api/scan", "GET") == 2


# --- Interview Prep ---

HOSTILE = '<img src=x onerror="alert(1)">'


def interview_job(id_: int = 7, **extra) -> dict:
    """A tracked job as GET /api/interviews gives it (interview_api.list_interviews)."""
    return {
        "id": id_,
        "company": "Acme",
        "title": "ML Engineer",
        "status": "applied",
        "stage": "interviewing",
        "upcoming": [
            {
                "id": 3,
                "job_id": id_,
                "scheduled_at": "2026-12-20T14:30:00",
                "round": "Onsite",
                "format": "Video",
                "interviewer": "Ada Lovelace",
                "notes": "Bring the demo",
            }
        ],
        "prior": [],
        "prep": None,
    } | extra


def prior(id_: int, when: str, outcome: str, notes: str = "") -> dict:
    return {
        "id": id_,
        "job_id": 7,
        "occurred_at": when,
        "outcome": outcome,
        "notes": notes,
        "round": "",
        "format": "",
        "interviewer": "",
    }


STAGE_NAMES = ["applied", "screening", "interviewing", "offer", "rejected", "withdrawn"]


def interview_views(jobs: list[dict], others: list[dict] | None = None) -> dict:
    return views([job(1)]) | {
        "/api/interviews": {"stages": STAGE_NAMES, "jobs": jobs, "others": others or []}
    }


def open_interviews(page: dict, actions: list | None = None, **kw) -> dict:
    return run_page(page, actions=[{"openTab": "interviews"}, *(actions or [])], **kw)


def test_index_html_has_the_interview_prep_tab_and_section():
    page = INDEX.read_text(encoding="utf-8")
    assert 'id="tab-btn-interviews"' in page and "Interview Prep" in page
    assert 'id="tab-interviews"' in page
    for stage in STAGE_NAMES:
        assert f'value="{stage}"' in page


def test_the_interview_prep_tab_loads_its_jobs_when_opened():
    shown = open_interviews(interview_views([interview_job()]))
    assert "tab-interviews" in shown["views"]
    assert [c["path"] for c in shown["calls"]].count("/api/interviews") == 1
    texts = shown["interviews"]["cards"]["7"]
    assert "Acme — ML Engineer" in texts
    assert "2026-12-20 14:30" in texts and "Onsite · Video" in texts
    assert "Interviewer: Ada Lovelace" in texts and "Bring the demo" in texts
    # The stage selector offers every stage, with this job's picked.
    assert [stage.lower() for stage in texts if stage.lower() in STAGE_NAMES] == STAGE_NAMES
    assert shown["interviews"]["empty"] is False
    assert shown["banner"] == ""


def test_no_tracked_jobs_says_how_to_start_and_lists_jobs_to_track():
    other = {"id": 9, "company": "Globex", "title": "Data Scientist"}
    shown = open_interviews(interview_views([], [other]))
    assert shown["interviews"]["empty"] is True
    assert "#9 Globex — Data Scientist" in shown["interviews"]["trackOptions"]


def test_job_interview_and_ai_text_is_shown_as_plain_text_never_markup():
    prep = {
        "questions": [
            {
                "question": f"<script>steal()</script> {HOSTILE}",
                "category": "<b>technical</b>",
                "why": "<i>why</i>",
                "tips": "<a href=javascript:x>tips</a>",
            }
        ],
        "advice": [f"<u>advice</u> {HOSTILE}"],
        "generated_at": "2026-12-15T10:00:00+00:00",
    }
    hostile = interview_job(
        company=HOSTILE,
        title="<b>Engineer</b>",
        upcoming=[
            {
                "id": 3,
                "job_id": 7,
                "scheduled_at": "2026-12-20",
                "round": "<em>Onsite</em>",
                "format": "",
                "interviewer": HOSTILE,
                "notes": "<script>x()</script>",
            }
        ],
        prior=[prior(1, "2026-12-01", "<b>advanced</b>", "<img src=y>")],
        prep=prep,
    )
    other = {"id": 9, "company": HOSTILE, "title": "<b>Other</b>"}
    shown = open_interviews(interview_views([hostile], [other]))
    texts = shown["interviews"]["cards"]["7"]
    assert f"{HOSTILE} — <b>Engineer</b>" in texts
    assert f"Interviewer: {HOSTILE}" in texts and "<script>x()</script>" in texts
    assert "Outcome: <b>advanced</b>" in texts and "<img src=y>" in texts
    assert f"<script>steal()</script> {HOSTILE}" in texts
    assert "<b>technical</b>" in texts and "Why they may ask: <i>why</i>" in texts
    assert f"<u>advice</u> {HOSTILE}" in texts
    assert f"#9 {HOSTILE} — <b>Other</b>" in shown["interviews"]["trackOptions"]
    assert shown["markup"] == []  # nothing was ever set as innerHTML


def test_the_interview_history_shows_oldest_first_with_outcomes_and_notes():
    rows = [
        prior(2, "2026-12-12", "Offer", "Final round"),
        prior(1, "2026-11-02", "Moved on", "Phone screen"),
        prior(3, "2026-11-20", "", "Take-home"),
    ]
    shown = open_interviews(interview_views([interview_job(prior=rows)]))
    texts = shown["interviews"]["cards"]["7"]
    at = [texts.index(d) for d in ("2026-11-02", "2026-11-20", "2026-12-12")]
    assert at == sorted(at)
    assert "Outcome: Moved on" in texts and "Outcome: Offer" in texts
    assert texts.index("Phone screen") < texts.index("Take-home") < texts.index("Final round")


@pytest.mark.parametrize("zone", ["UTC", "America/Los_Angeles", "Asia/Tokyo"])
def test_interviews_with_utc_offsets_show_in_time_order(monkeypatch, zone):
    monkeypatch.setenv("TZ", zone)  # the browser's own zone must not change the order
    # As the store keeps them, in the store's order (test_interviews.IN_TIME_ORDER).
    in_order = [
        ("midnight", "2026-12-20"),
        ("eastern", "2026-12-20T09:00:00-05:00"),
        ("no offset", "2026-12-20T15:00:00"),
        ("utc", "2026-12-20T16:00:00+00:00"),
        ("pacific", "2026-12-20T13:00:00-08:00"),
        ("india", "2026-12-21T05:00:00+05:30"),
    ]
    mixed = list(enumerate(reversed(in_order), 1))
    blank = {"job_id": 7, "round": "", "format": "", "interviewer": ""}
    coming = [blank | {"id": i, "scheduled_at": at, "notes": f"next {n}"} for i, (n, at) in mixed]
    had = [prior(i, at, "", f"past {n}") for i, (n, at) in mixed]
    shown = open_interviews(interview_views([interview_job(upcoming=coming, prior=had)]))
    texts = shown["interviews"]["cards"]["7"]
    for when in ("next", "past"):
        notes = [t for t in texts if t.startswith(f"{when} ")]
        assert notes == [f"{when} {name}" for name, _ in in_order]


def test_picking_a_stage_and_tracking_a_job_send_the_stage_endpoint():
    page = interview_views([interview_job()], [{"id": 9, "company": "Globex", "title": "DS"}])
    page["/api/interviews/stage"] = {"job_id": 7, "stage": "offer"}
    shown = open_interviews(
        page, [{"interviewStage": 7, "value": "offer"}, {"track": 9, "stage": "screening"}]
    )
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/interviews/stage"]
    assert sent == [{"job_id": 7, "stage": "offer"}, {"job_id": 9, "stage": "screening"}]
    assert shown["banner"] == ""


def test_adding_and_editing_an_upcoming_interview_and_logging_one():
    page = interview_views([interview_job()])
    page["/api/interviews/upcoming"] = {"interview": {"id": 4}}
    page["/api/interviews/upcoming/edit"] = {"interview": {"id": 3}}
    page["/api/interviews/prior"] = {"interview": {"id": 5}}
    new = {
        "scheduled_at": "2026-12-22T09:00",
        "round": "Phone screen",
        "format": "Phone",
        "interviewer": "Grace",
        "notes": "Recruiter call",
    }
    logged = {"occurred_at": "2026-12-10", "outcome": "Moved on", "notes": "Went well"}
    shown = open_interviews(
        page,
        [
            {"interviewForm": "new-upcoming", "id": 7, "values": new},
            {"interviewClick": "edit-upcoming", "id": 7},
            {"interviewForm": "edit-upcoming", "id": 7, "values": {"notes": "Bring the slides"}},
            {"interviewForm": "log-prior", "id": 7, "values": logged},
        ],
    )
    body = {c["path"]: c["body"] for c in shown["calls"] if c["method"] == "POST"}
    assert body["/api/interviews/upcoming"] == {"job_id": 7, **new}
    edit = body["/api/interviews/upcoming/edit"]
    assert edit["id"] == 3 and edit["notes"] == "Bring the slides"
    assert edit["scheduled_at"] == "2026-12-20T14:30" and edit["interviewer"] == "Ada Lovelace"
    assert body["/api/interviews/prior"] == {
        "job_id": 7,
        "round": "",
        "interviewer": "",
        **logged,
    }
    assert shown["banner"] == ""


def test_generate_and_refresh_show_practice_questions_and_advice():
    made = {
        "questions": [{"question": "Why Acme?", "category": "behavioral", "why": "", "tips": ""}],
        "advice": ["Research the team."],
        "generated_at": "2026-12-16T09:00:00+00:00",
    }
    page = interview_views([interview_job()])
    page["/api/interviews/prep"] = {"prep": made}
    page["/api/interviews/prep/refresh"] = {"prep": made | {"advice": ["Sleep well."]}}
    first = open_interviews(page)
    assert first["interviews"]["buttons"]["7"]["primary prep-generate"] is False
    assert first["interviews"]["buttons"]["7"]["prep-refresh"] is True  # nothing to refresh yet
    shown = open_interviews(
        page,
        [{"interviewClick": "prep-generate", "id": 7}, {"interviewClick": "prep-refresh", "id": 7}],
    )
    sent = [c for c in shown["calls"] if c["path"].startswith("/api/interviews/prep")]
    assert [(c["path"], c["body"]) for c in sent] == [
        ("/api/interviews/prep", {"job_id": 7}),
        ("/api/interviews/prep/refresh", {"job_id": 7}),
    ]
    texts = shown["interviews"]["cards"]["7"]
    assert "Why Acme?" in texts and "Sleep well." in texts and "Research the team." not in texts
    assert "Generate" in texts and "Refresh" in texts
    assert shown["interviews"]["aiSetup"]["shown"] is False


def test_no_ai_shows_the_set_up_your_ai_prompt_not_an_error():
    setup_required = {
        "status": 409,
        "body": {"error": "Connect your AI first.", "code": "ai_setup_required"},
    }
    shown = open_interviews(
        interview_views([interview_job()]),
        [{"interviewClick": "prep-generate", "id": 7}],
        statuses={"/api/interviews/prep": setup_required},
    )
    assert shown["interviews"]["aiSetup"] == {"shown": True, "text": "Connect your AI first."}
    # The prompt (in index.html, which the fake page doesn't load) says to set up the AI.
    page = INDEX.read_text(encoding="utf-8")
    assert 'id="interview-ai-setup-open">Set up your AI</button>' in page
    assert "<strong>Set up your AI</strong>" in page
    assert shown["banner"] == ""
    # Its button goes to the Profile, where the AI is connected.
    shown = open_interviews(
        interview_views([interview_job()]),
        [{"interviewClick": "prep-generate", "id": 7}, {"press": "interview-ai-setup-open"}],
        statuses={"/api/interviews/prep": setup_required},
    )
    assert shown["views"] == ["tab-setup"]


def test_a_prep_failure_that_is_not_setup_shows_the_error_banner():
    shown = open_interviews(
        interview_views([interview_job()]),
        [{"interviewClick": "prep-generate", "id": 7}],
        failing={"/api/interviews/prep": "the AI's reply wasn't usable"},
    )
    assert shown["banner"] == "Couldn't get practice questions: the AI's reply wasn't usable"
    assert shown["interviews"]["aiSetup"]["shown"] is False


# --- online discovery and company/job management ---


def test_index_html_exposes_discovery_and_management_controls():
    page = INDEX.read_text(encoding="utf-8")
    assert 'id="discover-jobs"' in page
    assert 'id="discover-dialog"' in page
    assert 'id="discover-status"' in page
    assert 'id="refresh-checked-companies"' in page
    assert 'id="company-add-name" name="name" maxlength="100"' in page
    assert 'id="add-company" name="company" maxlength="200"' in page
    assert 'id="add-title" name="title" maxlength="300"' in page
    assert "innerHTML" not in SCRIPT.read_text(encoding="utf-8")


def test_online_discovery_runs_polls_and_renders_results_as_plain_text():
    running = {"state": "running", "queries": ["AI Engineer", "ML Ops"]}
    done = {
        "state": "done",
        "queries": ["AI Engineer", "ML Ops"],
        "fetched": 5,
        "discovered": 1,
        "added": 1,
        "updated": 0,
        "discarded": 2,
        "errors": [{"aggregator": "Indeed", "error": "<script>alert(1)</script>"}],
        "error": "",
        "jobs": [
            {
                "company": "Acme <img src=x>",
                "title": "AI Engineer",
                "url": "https://acme.example/jobs/99",
                "aggregator": "LinkedIn",
                "resolution": "redirect",
            }
        ],
    }
    page = views([job(1)]) | {
        "/api/discover": [running, running, done],
        "/api/companies": {"companies": [firm("Acme")], "can_rescan": True},
    }
    shown = run_page(
        page,
        actions=[
            {"press": "discover-jobs"},
            {"discover": {"queries": "AI Engineer\nML Ops", "filter_prefs": True}},
            "discover-poll",
        ],
    )
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/discover" and c["body"]]
    assert sent == [{"queries": ["AI Engineer", "ML Ops"], "filter_prefs": True}]
    assert "discover-dialog" not in shown["opened"]
    assert "Online discovery complete: 1 job discovered, 1 job added" == shown["toast"]
    text = "\n".join(shown["text"])
    assert "Indeed: <script>alert(1)</script>" in text
    assert "Acme <img src=x> — AI Engineer" in text
    assert "https://acme.example/jobs/99" in shown["links"]
    assert requested(shown, "/api/jobs") == 2


def test_adding_a_company_by_career_url_only_works():
    after = {
        "companies": [firm("Acme"), firm("Beacon")],
        "added": True,
        "queued": ["Beacon"],
        "company": {"name": "Beacon", "selected": True},
    }
    shown = run_page(
        company_views([firm("Acme")], add=after),
        actions=[{"addCompany": "", "careers": "https://jobs.lever.co/beacon"}],
    )
    assert company_calls(shown, "add") == [{"name": "", "careers": "https://jobs.lever.co/beacon"}]
    assert "Added Beacon: scanning it for jobs now" == shown["toast"]


def test_refreshing_one_or_all_checked_companies_calls_refresh_endpoint():
    after_one = {"companies": [firm("Acme", "scanning")], "queued": ["Acme"]}
    after_all = {
        "companies": [firm("Acme", "scanning"), firm("Zeta", "scanning")],
        "queued": ["Acme", "Zeta"],
    }
    page = company_views([firm("Acme"), firm("Zeta")]) | {
        "/api/companies/refresh": [after_one, after_all],
    }
    shown = run_page(
        page,
        actions=[
            {"company": "Acme", "do": "refresh-company"},
            {"press": "refresh-checked-companies"},
        ],
    )
    assert company_calls(shown, "refresh") == [{"name": "Acme"}, {"all": True}]
    assert shown["toast"] == "Refreshing checked companies in the background"


def test_toggling_a_job_calls_toggle_and_undo_restores_it():
    page = views([job(12), job(14)]) | {
        "/api/jobs/toggle": [
            {"ok": True, "id": 12, "active": False, "jobs": [job(14)], "removed": 1},
            {"ok": True, "id": 12, "active": True, "jobs": [job(12), job(14)], "removed": 0},
        ]
    }
    shown = run_page(
        page,
        actions=[{"click": "toggle-job", "id": 12}, {"press": "toast-action"}],
    )
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/jobs/toggle"]
    assert sent == [{"id": 12, "active": False}, {"id": 12, "active": True}]
    assert shown["rows"] == [12, 14]


def test_adding_a_job_manually_or_by_url_and_aggregator_url_rejection():
    page = views([job(1)]) | {"/api/add": {"added": True, "job": job(20, title="Controls Eng")}}
    shown = run_page(
        page,
        actions=[
            {"press": "add-job"},
            {"addJob": {"company": "Acme", "title": "Controls Eng", "url": ""}},
        ],
    )
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/add"]
    assert sent == [
        {"company": "Acme", "title": "Controls Eng", "url": "", "learned_via": "", "notes": ""}
    ]
    assert shown["toast"] == "Added #20"

    rejected = run_page(
        views([job(1)]),
        actions=[
            {"press": "add-job"},
            {
                "addJob": {
                    "company": "Acme",
                    "title": "Controls Eng",
                    "url": "https://www.linkedin.com/jobs/view/123",
                }
            },
        ],
        statuses={
            "/api/add": {
                "status": 400,
                "body": {"error": "Direct LinkedIn/Indeed links are not allowed"},
            }
        },
    )
    assert "add-job-dialog" in rejected["opened"]
    assert "Couldn't add this job: Direct LinkedIn/Indeed links are not allowed" in rejected["text"]


# --- resume/CV upload, custom questions and the AI setup prompt (#448) ---

SETUP_409 = {
    "status": 409,
    "body": {"error": "Connect your AI first.", "code": "ai_setup_required"},
}
OPEN_REVIEW = {"click": "review", "id": 12}


def test_index_html_has_the_packet_build_controls_and_setup_slots():
    page = INDEX.read_text(encoding="utf-8")
    for needle in (
        'id="packet-upload"',
        'id="packet-source"',
        'id="packet-generate"',
        'id="packet-question-new"',
        'id="packet-answer"',
        'id="packet-ai-setup"',
        'id="discover-ai-setup"',
        'id="ai-setup-page"',
    ):
        assert needle in page


def test_an_uploaded_resume_goes_to_the_upload_route_and_enables_tailoring():
    page = review_views()
    page["/api/review/upload"] = {"upload_id": "a" * 32, "name": "cv.pdf"}
    shown = run_page(page, actions=[OPEN_REVIEW])
    assert shown["packetBuild"]["tailorDisabled"] is True
    shown = run_page(page, actions=[OPEN_REVIEW, {"upload": {"name": "cv.pdf"}}])
    sent = [c for c in shown["calls"] if c["path"] == "/api/review/upload"]
    assert [c["body"] for c in sent] == [{"file": "cv.pdf"}]
    assert sent[0]["headers"]["Content-Type"] == "application/octet-stream"
    assert sent[0]["headers"]["X-File-Name"] == "cv.pdf"
    assert shown["packetBuild"]["upload"] == "Uploaded: cv.pdf"
    assert shown["packetBuild"]["tailorDisabled"] is False


def test_an_unsupported_resume_type_is_refused_before_any_request():
    shown = run_page(review_views(), actions=[OPEN_REVIEW, {"upload": {"name": "cv.exe"}}])
    assert not [c for c in shown["calls"] if c["path"] == "/api/review/upload"]
    assert "isn't a type we take" in shown["packetBuild"]["error"]


def test_generating_from_the_profile_calls_the_generate_route():
    page = review_views()
    page["/api/review/generate"] = packet_preview(False)
    shown = run_page(page, actions=[OPEN_REVIEW, "generate-packet"])
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/review/generate"]
    assert sent == [{"job_id": 12}]
    assert not [c for c in shown["calls"] if c["path"] == "/api/review/tailor"]


def test_tailoring_the_upload_calls_the_tailor_route_with_its_id():
    page = review_views()
    page["/api/review/upload"] = {"upload_id": "b" * 32, "name": "cv.docx"}
    page["/api/review/tailor"] = packet_preview(False)
    shown = run_page(
        page,
        actions=[
            OPEN_REVIEW,
            {"upload": {"name": "cv.docx"}},
            {"source": "upload"},
            "generate-packet",
        ],
    )
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/review/tailor"]
    assert sent == [{"job_id": 12, "upload_id": "b" * 32}]
    assert shown["packetBuild"]["generate"] == "Tailor my uploaded resume"


def test_tailoring_without_an_upload_asks_for_one_first():
    shown = run_page(review_views(), actions=[OPEN_REVIEW, {"source": "upload"}, "generate-packet"])
    assert not [c for c in shown["calls"] if c["path"] == "/api/review/tailor"]
    assert shown["packetBuild"]["generate"] == "Generate from my profile"  # fell back to profile


def test_custom_questions_can_be_added_edited_and_removed_then_answered():
    page = review_views()
    page["/api/review/questions"] = packet_preview(False) | {"questions": [], "unanswered": []}
    shown = run_page(
        page,
        actions=[
            OPEN_REVIEW,
            {"question": "Why Acme?"},
            {"question": "Biggest win?"},
            {"question": "<b>Salary?</b>"},
            {"editQuestion": 1, "text": "Biggest win this year?"},
            {"removeQuestion": 2},
        ],
    )
    assert shown["packetBuild"]["questions"] == ["Why Acme?", "Biggest win this year?"]
    assert shown["packetBuild"]["answerDisabled"] is False
    shown = run_page(
        page,
        actions=[
            OPEN_REVIEW,
            {"question": "Why Acme?"},
            {"question": "Biggest win?"},
            {"editQuestion": 1, "text": "Biggest win this year?"},
            "answer-questions",
        ],
    )
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/review/questions"]
    assert sent == [{"job_id": 12, "questions": ["Why Acme?", "Biggest win this year?"]}]
    assert "Jane <b>Doe</b>" in shown["packetPreview"]  # the existing preview, as plain text
    assert shown["markup"] == []


def test_answering_with_no_questions_sends_nothing():
    shown = run_page(review_views(), actions=[OPEN_REVIEW, "answer-questions"])
    assert not [c for c in shown["calls"] if c["path"] == "/api/review/questions"]
    assert shown["packetBuild"]["answerDisabled"] is True


def test_answers_are_shown_as_text_never_markup():
    page = review_views()
    evil = packet_preview(False)
    evil["answers"] = {"present": True, "file": "answers.md", "text": "<img src=x onerror=1>"}
    page["/api/review/questions"] = evil | {"questions": ["q"], "unanswered": []}
    page["/api/review/preview?job_id=12"] = [packet_preview(False), evil]
    shown = run_page(
        page, actions=[OPEN_REVIEW, {"question": "<script>x</script>"}, "answer-questions"]
    )
    assert "<img src=x onerror=1>" in shown["packetPreview"]
    assert shown["packetBuild"]["questions"] == ["<script>x</script>"]
    assert shown["markup"] == []


@pytest.mark.parametrize(
    "route, actions",
    [
        ("/api/review/generate", ["generate-packet"]),
        ("/api/review/questions", [{"question": "Why?"}, "answer-questions"]),
        ("/api/review/revise", [{"packetRevise": "Shorter"}]),
    ],
)
def test_packet_ai_actions_show_the_setup_prompt_linking_to_the_account(route, actions):
    shown = run_page(review_views(), actions=[OPEN_REVIEW, *actions], statuses={route: SETUP_409})
    prompt = shown["aiSetups"]["packet-ai-setup"]
    assert prompt == {"shown": True, "text": "Connect your AI first.", "links": ["/account"]}
    assert shown["banner"] == ""


@pytest.mark.parametrize(
    "route, actions, shown_in",
    [
        ("/api/review/generate", ["generate-packet"], "packetBuild"),
        ("/api/review/questions", [{"question": "Why?"}, "answer-questions"], "packetBuild"),
        ("/api/review/revise", [{"packetRevise": "Shorter"}], "packetRevise"),
    ],
)
def test_a_packet_action_with_no_posting_to_read_says_so(route, actions, shown_in):
    missing = {"error": "this job's posting couldn't be read", "code": "posting_missing"}
    shown = run_page(
        review_views(),
        actions=[OPEN_REVIEW, *actions],
        statuses={route: {"status": 409, "body": missing}},
    )
    assert "this job's posting couldn't be read" in shown[shown_in]["error"]
    assert shown["aiSetups"]["packet-ai-setup"]["shown"] is False


def test_a_packet_failure_that_is_not_setup_shows_its_error_not_the_prompt():
    shown = run_page(
        review_views(),
        actions=[OPEN_REVIEW, "generate-packet"],
        failing={"/api/review/generate": "the AI's reply wasn't usable"},
    )
    assert shown["aiSetups"]["packet-ai-setup"]["shown"] is False
    assert "the AI's reply wasn't usable" in shown["packetBuild"]["error"]


def test_apply_without_ai_shows_the_setup_prompt():
    shown = run_page(
        views([job(12)]), actions=["apply", "apply-go"], statuses={"/api/apply": SETUP_409}
    )
    prompt = shown["aiSetups"]["ai-setup-page"]
    assert prompt == {"shown": True, "text": "Connect your AI first.", "links": ["/account"]}
    assert shown["banner"] == ""


def test_discovery_without_ai_shows_the_setup_prompt_in_its_dialog():
    shown = run_page(
        views([job(12)]),
        actions=[{"press": "discover-jobs"}, {"discover": {"queries": "AI"}}],
        statuses={"/api/discover": SETUP_409},
    )
    prompt = shown["aiSetups"]["discover-ai-setup"]
    assert prompt == {"shown": True, "text": "Connect your AI first.", "links": ["/account"]}
    assert "discover-dialog" in shown["opened"]


def test_interview_prep_setup_prompt_links_to_the_account_page():
    shown = open_interviews(
        interview_views([interview_job()]),
        [{"interviewClick": "prep-generate", "id": 7}],
        statuses={"/api/interviews/prep": SETUP_409},
    )
    assert shown["interviewSetupLinks"] == ["/account"]


def test_the_setup_prompt_and_error_sit_outside_the_collapsed_build_controls():
    page = INDEX.read_text(encoding="utf-8")
    start = page.index('<details class="packet-build"')
    end = page.index("</details>", start)
    for slot in ('id="packet-ai-setup"', 'id="packet-build-error"', 'id="packet-revise-form"'):
        assert slot in page
        assert not start < page.index(slot) < end, (
            slot + " is hidden while the section is collapsed"
        )


def test_only_the_latest_chosen_resume_can_be_tailored():
    page = review_views()
    page["/api/review/upload"] = [
        {"upload_id": "a" * 32, "name": "a.pdf"},
        {"upload_id": "b" * 32, "name": "b.pdf"},
    ]
    page["/api/review/tailor"] = packet_preview(False)
    base = [OPEN_REVIEW, {"upload": {"name": "a.pdf"}}, {"upload": {"name": "b.pdf"}}]
    # B is still uploading: tailoring is off and says so
    shown = run_page(page, held=["/api/review/upload"], actions=base)
    assert shown["packetBuild"]["upload"] == "Uploading…"
    assert shown["packetBuild"]["tailorDisabled"] is True
    # A answers last: B stays the one that's used
    shown = run_page(
        page,
        held=["/api/review/upload"],
        actions=[
            *base,
            {"release": "/api/review/upload", "n": 2},
            {"release": "/api/review/upload", "n": 1},
            {"source": "upload"},
            "generate-packet",
        ],
    )
    assert shown["packetBuild"]["upload"] == "Uploaded: b.pdf"
    sent = [c["body"] for c in shown["calls"] if c["path"] == "/api/review/tailor"]
    assert sent == [{"job_id": 12, "upload_id": "b" * 32}]


def _two_reviews():
    page = review_views(
        jobs=[
            job(12, status="ready", can_apply=False, can_open=True),
            job(13, status="ready", can_apply=False, can_open=True),
        ]
    )
    page["/api/review/13"] = REVIEW | {"id": 13, "title": "Other", "company": "Beta"}
    page["/api/review/preview?job_id=13"] = packet_preview(False)
    return page


def test_a_pending_answer_for_one_job_does_not_touch_another_jobs_review():
    page = _two_reviews()
    page["/api/review/questions"] = packet_preview(False) | {"questions": [], "unanswered": []}
    shown = run_page(
        page,
        held=["/api/review/questions"],
        actions=[
            OPEN_REVIEW,
            {"question": "Why?"},
            "answer-questions",
            {"click": "review", "id": 13},
        ],
    )
    # job 13 has no questions: its Answer button stays off while job 12's request is out
    assert shown["packetBuild"]["answerDisabled"] is True
    assert shown["packetBuild"]["questions"] == []
    shown = run_page(
        page,
        held=["/api/review/questions"],
        statuses={"/api/review/questions": SETUP_409},
        actions=[
            OPEN_REVIEW,
            {"question": "Why?"},
            "answer-questions",
            {"click": "review", "id": 13},
        ],
    )
    assert shown["aiSetups"]["packet-ai-setup"]["shown"] is False
    assert shown["packetBuild"]["error"] == ""


def test_a_late_setup_prompt_from_another_job_does_not_show_on_this_review():
    page = _two_reviews()
    shown = run_page(
        page,
        held=["/api/review/generate"],
        statuses={"/api/review/generate": SETUP_409},
        actions=[
            OPEN_REVIEW,
            "generate-packet",
            {"click": "review", "id": 13},
            {"release": "/api/review/generate", "n": 1},
        ],
    )
    assert shown["aiSetups"]["packet-ai-setup"]["shown"] is False
    assert shown["packetBuild"]["generateDisabled"] is False


def test_a_refused_replacement_file_leaves_no_resume_to_tailor():
    page = review_views()
    page["/api/review/upload"] = [{"upload_id": "a" * 32, "name": "a.pdf"}]
    page["/api/review/tailor"] = packet_preview(False)
    # A is chosen and answered, then an unsupported file is chosen: A is no longer the resume
    shown = run_page(
        page, actions=[OPEN_REVIEW, {"upload": {"name": "a.pdf"}}, {"upload": {"name": "b.exe"}}]
    )
    assert shown["packetBuild"]["tailorDisabled"] is True
    assert shown["packetBuild"]["upload"] == "No resume uploaded yet."
    # A is still on its way when the unsupported file is chosen: its late answer is ignored
    shown = run_page(
        page,
        held=["/api/review/upload"],
        actions=[
            OPEN_REVIEW,
            {"upload": {"name": "a.pdf"}},
            {"upload": {"name": "b.exe"}},
            {"release": "/api/review/upload", "n": 1},
            {"source": "upload"},
            "generate-packet",
        ],
    )
    assert shown["packetBuild"]["tailorDisabled"] is True
    assert not [c for c in shown["calls"] if c["path"] == "/api/review/tailor"]


def test_unanswered_questions_from_another_job_do_not_show_after_the_reload():
    page = _two_reviews()
    page["/api/review/questions"] = packet_preview(False) | {
        "questions": ["Why Acme?"],
        "unanswered": ["Why Acme?"],
    }
    # the reload after job 12's answers is held, so job 13 opens while it is out
    page["/api/review/12"] = [REVIEW, REVIEW]
    shown = run_page(
        page,
        held=["/api/review/12"],
        actions=[
            OPEN_REVIEW,
            {"release": "/api/review/12", "n": 1},
            {"question": "Why Acme?"},
            "answer-questions",
            {"click": "review", "id": 13},
            {"release": "/api/review/12", "n": 2},
        ],
    )
    assert "Why Acme?" not in shown["packetBuild"]["error"]
    assert shown["packetBuild"]["questions"] == []


# --- answers that come late: one that began before a newer change or question isn't shown ---


def release(path: str, n: int) -> dict:
    return {"release": path, "n": n}


def test_a_jobs_answer_from_before_a_removal_does_not_bring_the_row_back():
    page = remove_views([job(12), job(14)], [job(14)])
    both, left = jobs_view([job(12), job(14)]), jobs_view([job(14)])
    page["/api/jobs"] = [both, both, left]
    steps = [
        release("/api/jobs", 1),
        {"press": "refresh"},
        {"click": "remove-job", "id": 12},
        release("/api/jobs", 2),
    ]
    shown = run_page(page, held=["/api/jobs"], confirm=True, actions=steps)
    assert shown["rows"] == [14]
    assert requested(shown, "/api/jobs") == 3  # asked again, for what else the refresh would show
    page["/api/jobs"] = [both, both, jobs_view([job(14), job(15)])]
    steps.append(release("/api/jobs", 3))
    shown = run_page(page, held=["/api/jobs"], confirm=True, actions=steps)
    assert shown["rows"] == [14, 15]
    assert requested(shown, "/api/jobs") == 3


def test_an_older_jobs_answer_does_not_replace_a_newer_one():
    page = views([])
    page["/api/jobs"] = [jobs_view([job(1)]), jobs_view([job(1)]), jobs_view([job(1), job(2)])]
    shown = run_page(
        page,
        held=["/api/jobs"],
        actions=[
            release("/api/jobs", 1),
            {"press": "refresh"},
            {"press": "refresh"},
            release("/api/jobs", 3),
            release("/api/jobs", 2),
        ],
    )
    assert shown["rows"] == [1, 2]
    assert requested(shown, "/api/jobs") == 3


def test_a_change_answered_after_a_later_one_asks_for_the_jobs_again():
    page = views([])
    page["/api/jobs"] = [jobs_view([job(1), job(2), job(3)]), jobs_view([job(3)])]
    # the server removed 1 before 2, but its answer to the first comes last and still lists 2
    page["/api/jobs/remove"] = [{"jobs": [job(2), job(3)]}, {"jobs": [job(3)]}]
    shown = run_page(
        page,
        held=["/api/jobs/remove"],
        confirm=True,
        actions=[
            {"click": "remove-job", "id": 1},
            {"click": "remove-job", "id": 2},
            release("/api/jobs/remove", 2),
            release("/api/jobs/remove", 1),
        ],
    )
    assert shown["rows"] == [3]
    assert requested(shown, "/api/jobs") == 2


def test_a_jobs_answer_does_not_undo_a_move_still_being_saved():
    page = views(four_jobs())
    placed = [job(i, position=p) for i, p in ((1, 2), (2, 3), (3, 4), (4, 1))]
    page["/api/jobs"] = [jobs_view(four_jobs()), jobs_view(four_jobs()), jobs_view(placed)]
    steps = [
        {"dragRow": 4, "onto": 1, "half": "top"},
        {"press": "refresh"},  # answered before the move is saved
    ]
    shown = run_page(page, held=["/api/order"], actions=steps)
    assert shown["rows"] == [4, 1, 2, 3]
    shown = run_page(page, held=["/api/order"], actions=[*steps, release("/api/order", 1)])
    assert shown["rows"] == [4, 1, 2, 3]
    # the refresh began before the move was saved and is answered after
    page["/api/jobs"] = [jobs_view(four_jobs()), jobs_view(four_jobs()), jobs_view(placed)]
    shown = run_page(
        page,
        held=["/api/jobs"],
        actions=[
            release("/api/jobs", 1),
            {"press": "refresh"},
            steps[0],
            release("/api/jobs", 2),
            release("/api/jobs", 3),
        ],
    )
    assert shown["rows"] == [4, 1, 2, 3]


def test_a_companies_answer_from_before_a_change_does_not_undo_it():
    before = {"companies": [firm("Acme")], "can_rescan": True}
    after = {"companies": [firm("Acme", "unchecked")], "can_rescan": True}
    page = company_views([firm("Acme")], select=after)
    page["/api/companies"] = [before, before, after]
    shown = run_page(
        page,
        held=["/api/companies"],
        actions=[
            release("/api/companies", 1),
            {"press": "companies-refresh"},
            {"company": "Acme", "do": "uncheck"},
            release("/api/companies", 2),
        ],
    )
    assert "1 company · 0 checked" in shown["text"]
    assert requested(shown, "/api/companies") == 3


def test_a_scan_that_ends_as_an_older_companies_answer_is_dropped_still_reloads_the_jobs():
    busy = {"companies": [firm("Acme", "scanning")], "can_rescan": True}
    done = {"companies": [firm("Acme")], "can_rescan": True}
    page = company_views([firm("Acme")]) | {"/api/companies": [busy, busy, done]}
    shown = run_page(
        page,
        held=["/api/companies"],
        actions=[
            release("/api/companies", 1),
            {"press": "companies-refresh"},
            {"press": "companies-refresh"},
            release("/api/companies", 3),
            release("/api/companies", 2),
        ],
    )
    assert "Scanning…" not in shown["text"]
    assert requested(shown, "/api/jobs") == 2


def test_an_older_runs_answer_does_not_replace_a_newer_one_or_end_its_build():
    building = run(1, [12], "running", job=12, step="Tailoring your resume")
    page = views([job(12)])
    page["/api/runs"] = [{"runs": []}, {"runs": []}, {"runs": [building]}]
    steps = [
        release("/api/runs", 1),
        {"press": "refresh"},
        {"press": "refresh"},
        release("/api/runs", 3),
    ]
    before = run_page(page, held=["/api/runs"], actions=steps)
    assert "Tailoring your resume…" in before["text"]
    shown = run_page(page, held=["/api/runs"], actions=[*steps, release("/api/runs", 2)])
    assert "Tailoring your resume…" in shown["text"]
    # a build that ends reloads the jobs: this one hasn't ended
    assert requested(shown, "/api/jobs") == requested(before, "/api/jobs")


def test_an_older_runs_answer_does_not_bring_back_a_build_that_ended():
    building = run(1, [12], "running", job=12, step="Tailoring your resume")
    built = run(1, [12], "done", results={"12": {"state": "built", "message": ""}})
    page = views([job(12)])
    page["/api/runs"] = [{"runs": [building]}, {"runs": [building]}, {"runs": [built]}]
    shown = run_page(
        page,
        held=["/api/runs"],
        actions=[
            release("/api/runs", 1),
            {"press": "refresh"},
            {"press": "refresh"},
            release("/api/runs", 3),
            release("/api/runs", 2),
        ],
    )
    assert any("#12's packet is ready" in s for s in shown["text"])
    assert "Tailoring your resume…" not in shown["text"]


def interview_answers(*jobs: dict) -> dict:
    """The Interview Prep page whose reads answer with each of jobs in turn."""
    page = interview_views([])
    empty = page["/api/interviews"]
    page["/api/interviews"] = [empty | {"jobs": [j]} for j in jobs]
    return page


def test_an_older_interviews_answer_does_not_replace_a_newer_one():
    old, new = interview_job(company="Older"), interview_job(company="Newer")
    shown = open_interviews(
        interview_answers(old, new),
        [
            {"press": "interviews-refresh"},
            release("/api/interviews", 2),
            release("/api/interviews", 1),
        ],
        held=["/api/interviews"],
    )
    assert "Newer — ML Engineer" in shown["interviews"]["cards"]["7"]
    assert requested(shown, "/api/interviews") == 2


PREP = {"questions": [{"question": "Why Acme?"}], "advice": []}


def test_an_interviews_answer_from_before_new_practice_questions_is_asked_again():
    plain, prepared = interview_job(), interview_job(prep=PREP)
    page = interview_answers(plain, plain, prepared) | {"/api/interviews/prep": {"prep": PREP}}
    steps = [
        release("/api/interviews", 1),
        {"press": "interviews-refresh"},
        {"interviewClick": "prep-generate", "id": 7},
        release("/api/interviews", 2),
    ]
    shown = open_interviews(page, steps, held=["/api/interviews"])
    assert "Why Acme?" in shown["interviews"]["cards"]["7"]
    assert requested(shown, "/api/interviews") == 3
    steps.append(release("/api/interviews", 3))
    shown = open_interviews(page, steps, held=["/api/interviews"])
    assert "Why Acme?" in shown["interviews"]["cards"]["7"]
    assert requested(shown, "/api/interviews") == 3


LOGGED = {"occurred_at": "2026-12-01", "outcome": "Moved on"}
ADDED = {"scheduled_at": "2026-12-22T10:00", "round": "Screen"}


@pytest.mark.parametrize(
    "path, change",
    [
        ("stage", {"interviewStage": 7, "value": "offer"}),
        ("upcoming", {"interviewForm": "new-upcoming", "id": 7, "values": ADDED}),
        ("prior", {"interviewForm": "log-prior", "id": 7, "values": LOGGED}),
    ],
)
def test_an_interviews_answer_from_before_a_change_is_not_shown(path, change):
    page = interview_answers(
        interview_job(), interview_job(company="Before"), interview_job(company="After")
    )
    page[f"/api/interviews/{path}"] = {"stage": "offer", "interview": {"id": 4}}
    steps = [
        release("/api/interviews", 1),
        {"press": "interviews-refresh"},
        change,
        release("/api/interviews", 2),
    ]
    shown = open_interviews(page, steps, held=["/api/interviews"])
    assert "Before — ML Engineer" not in shown["interviews"]["cards"]["7"]
    steps.append(release("/api/interviews", 3))
    shown = open_interviews(page, steps, held=["/api/interviews"])
    assert "After — ML Engineer" in shown["interviews"]["cards"]["7"]
    assert requested(shown, "/api/interviews") == 3


@pytest.mark.parametrize(
    "path, steps",
    [
        ("upcoming", [{"interviewForm": "new-upcoming", "id": 7, "values": ADDED}]),
        ("prior", [{"interviewForm": "log-prior", "id": 7, "values": LOGGED}]),
        (
            "upcoming/edit",
            [
                {"interviewClick": "edit-upcoming", "id": 7},
                {"interviewForm": "edit-upcoming", "id": 7, "values": ADDED},
            ],
        ),
    ],
)
def test_pressing_an_interview_forms_button_twice_saves_once(path, steps):
    path = f"/api/interviews/{path}"
    twice = [*steps, steps[-1]]
    page = interview_views([interview_job()]) | {path: {"interview": {"id": 4}}}
    shown = open_interviews(page, twice, held=[path])
    assert requested(shown, path) == 1
    # Once it is saved, the same form saves the next one.
    shown = open_interviews(page, [*twice, release(path, 1), *steps], held=[path])
    assert requested(shown, path) == 2
    # After an error the button works again.
    refused = {path: {"status": 500, "body": {"error": "the disk is full"}}}
    failed = [*twice, release(path, 1)]
    shown = open_interviews(page, failed, held=[path], statuses=refused)
    assert shown["banner"] == "Couldn't {} the interview: the disk is full".format(
        "log" if path.endswith("prior") else "save"
    )
    shown = open_interviews(page, [*failed, steps[-1]], held=[path], statuses=refused)
    assert requested(shown, path) == 2


def test_only_the_latest_review_asked_for_opens_and_the_typed_request_stays():
    shown = run_page(
        _two_reviews(),
        held=["/api/review/12"],
        actions=[
            OPEN_REVIEW,
            {"click": "review", "id": 13},
            {"type": "review-request", "text": "Lead with robots"},
            release("/api/review/12", 1),
        ],
    )
    assert shown["review"]["title"].startswith("#13 ")
    assert shown["review"]["request"] == "Lead with robots"


def test_a_review_whose_packet_preview_comes_late_does_not_replace_the_latest():
    preview = "/api/review/preview?job_id=12"
    shown = run_page(
        _two_reviews(),
        held=[preview],
        actions=[
            OPEN_REVIEW,
            {"click": "review", "id": 13},
            {"type": "review-request", "text": "Lead with robots"},
            release(preview, 1),
        ],
    )
    assert shown["review"]["title"].startswith("#13 ")
    assert shown["review"]["request"] == "Lead with robots"


def test_a_late_failure_to_open_an_earlier_review_says_nothing_over_the_latest():
    shown = run_page(
        _two_reviews(),
        held=["/api/review/12"],
        statuses={"/api/review/12": {"status": 500, "body": {"error": "gone"}}},
        actions=[OPEN_REVIEW, {"click": "review", "id": 13}, release("/api/review/12", 1)],
    )
    assert shown["review"]["title"].startswith("#13 ")
    assert shown["banner"] == ""


def test_an_older_reload_of_the_review_does_not_replace_a_newer_one():
    page = review_views()
    page["/api/review/generate"] = page["/api/review/questions"] = packet_preview(False)
    page["/api/review/12"] = [REVIEW, REVIEW | {"title": "Old"}, REVIEW | {"title": "New"}]
    shown = run_page(
        page,
        held=["/api/review/12"],
        actions=[
            OPEN_REVIEW,
            release("/api/review/12", 1),
            "generate-packet",
            {"question": "Why?"},
            "answer-questions",
            release("/api/review/12", 3),
            release("/api/review/12", 2),
        ],
    )
    assert shown["review"]["title"].endswith("New")


@pytest.mark.parametrize("failed", [False, True])
def test_a_change_answered_after_another_review_opens_leaves_its_text_alone(failed):
    path = "/api/review/revise"
    for ask, box, key in (
        ({"revise": "Shorter"}, "review-request", "request"),
        ({"packetRevise": "Shorter"}, "packet-revise-notes", "notes"),
    ):
        shown = run_page(
            _two_reviews(),
            held=[path],
            statuses={path: {"status": 500, "body": {"error": "busy"}}} if failed else {},
            actions=[
                OPEN_REVIEW,
                ask,
                {"click": "review", "id": 13},
                {"type": box, "text": "Lead with robots"},
                release(path, 1),
            ],
        )
        assert shown["review"]["title"].startswith("#13 ")
        assert shown["review"][key] == "Lead with robots"
        assert shown["review"]["error"] == ""
        # said on the page instead, naming the job it was for
        assert ("#12" in shown["banner"] and "busy" in shown["banner"]) is failed


TYPED_IN_REVIEW = [
    {"type": "review-request", "text": "Lead with robots"},
    {"type": "packet-revise-notes", "text": "Shorter"},
    {"type": "review-add-details", "text": "To Dana Lee"},
]


def _typed_in_review(shown: dict) -> list[str]:
    return [shown["review"][key] for key in ("request", "notes", "details")]


@pytest.mark.parametrize("close", [[], [{"press": "review-done"}]])
def test_another_jobs_review_opens_without_the_text_typed_for_the_last(close):
    steps = [OPEN_REVIEW, *TYPED_IN_REVIEW, *close, {"click": "review", "id": 13}]
    shown = run_page(_two_reviews(), actions=steps)
    assert shown["review"]["title"].startswith("#13 ")
    assert _typed_in_review(shown) == ["", "", ""]


def test_another_jobs_review_opens_without_the_last_ones_errors():
    shown = run_page(
        _two_reviews() | {"/api/review/12": RESUME_ONLY},
        failing={"/api/review/revise": "busy", "/api/review/add": "full"},
        actions=[
            OPEN_REVIEW,
            {"packetRevise": "Shorter"},
            {"add": "letter", "details": "To Dana Lee"},
            {"click": "review", "id": 13},
        ],
    )
    assert shown["packetRevise"]["error"] == ""
    assert "Couldn't ask for that: full" not in shown["text"]


def test_a_reload_of_the_review_keeps_what_is_being_typed():
    page = review_views()
    page["/api/review/generate"] = packet_preview(False)
    page["/api/review/12"] = [REVIEW, REVIEW | {"title": "Reloaded"}]
    shown = run_page(page, actions=[OPEN_REVIEW, *TYPED_IN_REVIEW, "generate-packet"])
    assert shown["review"]["title"].endswith("Reloaded")
    assert _typed_in_review(shown) == ["Lead with robots", "Shorter", "To Dana Lee"]


def test_the_same_jobs_review_opened_again_keeps_its_packet_notes_and_details():
    steps = [OPEN_REVIEW, *TYPED_IN_REVIEW, {"press": "review-done"}, OPEN_REVIEW]
    shown = run_page(_two_reviews(), actions=steps)
    assert _typed_in_review(shown)[1:] == ["Shorter", "To Dana Lee"]


# --- a packet's revision or approval still out: a second press sends nothing ---

REVISE, APPROVE = "/api/review/revise", "/api/review/approve"


def test_the_packet_revision_form_says_first_that_formatting_is_replaced():
    form = INDEX.read_text(encoding="utf-8").partition('id="packet-revise-form"')[2]
    form = form.partition("</form>")[0]
    note, _, submit = form.partition('id="packet-revise-submit"')
    tag, _, words = note.partition('id="packet-revise-note"')[2].partition(">")
    assert "hidden" not in tag
    words = " ".join(words.partition("</p>")[0].split())
    assert "its formatting is replaced" in words
    assert "Revise with AI above, which edits the document itself" in words
    assert 'aria-describedby="packet-revise-note"' in submit


def _packet_buttons_off(shown: dict) -> list[bool]:
    return [shown["packetRevise"]["disabled"], shown["reviewApprove"]["disabled"]]


@pytest.mark.parametrize(
    "path, press", [(REVISE, {"packetRevise": "Shorter"}), (APPROVE, "approve")]
)
def test_a_packet_request_still_out_blocks_a_second_revise_or_approve(path, press):
    page = review_views(approved=False)
    steps = [OPEN_REVIEW, press, {"packetRevise": "Shorter"}, "approve"]
    shown = run_page(page, held=[path], actions=steps)
    assert requested(shown, REVISE) + requested(shown, APPROVE) == 1
    assert _packet_buttons_off(shown) == [True, True]
    shown = run_page(page, held=[path], actions=[*steps, release(path, 1)])
    assert _packet_buttons_off(shown) == [False, False]


@pytest.mark.parametrize("failure", [{"status": 500, "body": {"error": "busy"}}, SETUP_409])
def test_a_failed_packet_revision_keeps_the_notes_and_can_be_sent_again(failure):
    steps = [OPEN_REVIEW, {"packetRevise": "Shorter"}]
    page = review_views(approved=False)
    shown = run_page(page, statuses={REVISE: failure}, actions=steps)
    assert shown["review"]["notes"] == "Shorter"
    assert _packet_buttons_off(shown) == [False, False]
    assert ("busy" in shown["packetRevise"]["error"]) is (failure is not SETUP_409)
    shown = run_page(page, statuses={REVISE: failure}, actions=[*steps, steps[1]])
    assert requested(shown, REVISE) == 2


def test_a_failed_approval_can_be_tried_again():
    shown = run_page(
        review_views(approved=False),
        failing={APPROVE: "busy"},
        actions=[OPEN_REVIEW, "approve"],
    )
    assert "busy" in shown["banner"]
    assert _packet_buttons_off(shown) == [False, False]


NEW = {"digest": "second", "text": "A resume nobody has read"}


def test_approving_a_packet_that_changed_shows_the_new_version_to_read_first():
    page = review_views()
    preview = "/api/review/preview?job_id=12"
    page[preview] = [packet_preview(False), packet_preview(False, **NEW)]
    refused = {"status": 409, "body": {"error": "it changed", "code": "packet_changed"}}
    shown = run_page(page, statuses={APPROVE: refused}, actions=[OPEN_REVIEW, "approve"])
    assert "it changed" in shown["banner"]
    assert NEW["text"] in shown["packetPreview"]
    assert shown["reviewZip"]["disabled"] and _packet_buttons_off(shown) == [False, False]


@pytest.mark.parametrize(
    "route, press",
    [
        ("/api/review/generate", ["generate-packet"]),
        ("/api/review/questions", [{"question": "Why?"}, "answer-questions"]),
    ],
)
def test_a_review_opened_again_shows_the_packet_its_request_then_built(route, press):
    page = _two_reviews()
    preview = "/api/review/preview?job_id=12"
    first, new = packet_preview(False), packet_preview(False, **NEW)
    page[route] = new | {"unanswered": ["Why?"]}
    page[preview] = [first, first, new]
    page["/api/review/12"] = [REVIEW, REVIEW, REVIEW | {"title": "Rebuilt"}]
    back = [OPEN_REVIEW, *press, {"press": "review-done"}, OPEN_REVIEW, release(route, 1)]
    shown = run_page(page, held=[route], actions=[*back, "approve"])
    assert shown["review"]["title"].endswith("Rebuilt")
    assert NEW["text"] in shown["packetPreview"]
    sent = [c["body"] for c in shown["calls"] if c["path"] == APPROVE]
    assert sent == [{"job_id": 12, "digest": "second"}]
    # another job's review open by then is left alone
    away = [OPEN_REVIEW, *press, {"click": "review", "id": 13}, release(route, 1)]
    shown = run_page(page, held=[route], actions=away)
    assert shown["review"]["title"].startswith("#13 ") and requested(shown, "/api/review/12") == 1


def test_a_failed_build_says_why_in_its_review_opened_again():
    route = "/api/review/generate"
    back = [OPEN_REVIEW, "generate-packet", {"press": "review-done"}, OPEN_REVIEW]
    shown = run_page(
        review_views(),
        held=[route],
        statuses={route: {"status": 502, "body": {"error": "the AI's reply wasn't usable"}}},
        actions=[*back, release(route, 1)],
    )
    assert "the AI's reply wasn't usable" in shown["packetBuild"]["error"]


def test_approve_sends_the_version_shown_while_a_newer_one_is_still_loading():
    page = review_views()
    page["/api/review/preview?job_id=12"] = [packet_preview(False), packet_preview(False, **NEW)]
    page["/api/review/generate"] = packet_preview(False, **NEW)
    shown = run_page(
        page,
        held=["/api/review/12"],
        actions=[OPEN_REVIEW, release("/api/review/12", 1), "generate-packet", "approve"],
    )
    assert NEW["text"] not in shown["packetPreview"]
    sent = [c["body"] for c in shown["calls"] if c["path"] == APPROVE]
    assert sent == [{"job_id": 12, "digest": "first"}]


def test_a_packet_revision_still_out_blocks_only_its_own_jobs_review():
    away = [OPEN_REVIEW, {"packetRevise": "Shorter"}, {"click": "review", "id": 13}]
    shown = run_page(_two_reviews(), held=[REVISE], actions=away)
    assert _packet_buttons_off(shown) == [False, False]


def test_a_review_opened_again_waits_for_its_packets_revision_then_shows_it():
    page = _two_reviews()
    page["/api/review/preview?job_id=12"] = packet_preview(False)
    page["/api/review/12"] = [REVIEW, REVIEW, REVIEW | {"title": "Revised"}]
    back = [
        OPEN_REVIEW,
        {"packetRevise": "Shorter"},
        {"press": "review-done"},
        OPEN_REVIEW,
        {"packetRevise": "Shorter"},
        "approve",
    ]
    shown = run_page(page, held=[REVISE], actions=back)
    assert requested(shown, REVISE) == 1 and requested(shown, APPROVE) == 0
    assert _packet_buttons_off(shown) == [True, True]
    shown = run_page(page, held=[REVISE], actions=[*back, release(REVISE, 1)])
    assert shown["review"]["title"].endswith("Revised")  # approving covers what is shown
    assert shown["review"]["notes"] == ""
    assert _packet_buttons_off(shown) == [False, False]


# --- the server restarting: the proxy in front of it answers 502 for a few seconds ---

RESTARTING = {"failsWith": 502}  # the proxy's own page: no error of the server's


def test_a_read_is_asked_again_quietly_while_the_server_restarts():
    back = {"companies": [firm("Acme")], "can_rescan": True}
    page = views([]) | {"/api/companies": [RESTARTING] * 4 + [back]}
    assert run_page(page, clock=True)["companies"] == []
    shown = run_page(page, clock=True, actions=[{"wait": 14_000}])
    assert (shown["companies"], shown["banner"]) == (["acme"], "")


@pytest.mark.parametrize("wait, banner", [(14_000, ""), (16_000, "502 Error")])
def test_a_server_that_stays_down_is_reported_after_the_last_try(wait, banner):
    page = views([]) | {"/api/companies": RESTARTING}
    shown = run_page(page, clock=True, actions=[{"wait": wait}])
    assert shown["banner"] == (banner and f"Couldn't load your companies: {banner}")


def test_the_servers_own_502_is_not_asked_again():
    page = views([]) | {"/api/companies": {"failsWith": 502, "error": "No AI"}}
    shown = run_page(page, clock=True, actions=[{"wait": 16_000}])
    assert requested(shown, "/api/companies") == 2  # the page's own two reads, once each
    assert shown["banner"] == "Couldn't load your companies: No AI"


def test_a_change_during_a_restart_is_never_sent_twice():
    page = views([]) | {"/api/companies/add": RESTARTING}
    shown = run_page(page, clock=True, actions=[{"addCompany": "Acme"}, {"wait": 20_000}])
    assert requested(shown, "/api/companies/add") == 1


# --- a job applied to somewhere other than its posting's page (its apply link) ---

APPLY_LINK = "https://forms.example.com/apply/1"


def apply_calls(shown: dict) -> list[dict]:
    return [c["body"] for c in shown["calls"] if c["path"] == "/api/apply"]


def test_a_link_typed_in_the_apply_dialog_is_sent_and_drafts_its_essays():
    page = views([job(12)]) | {"/api/apply": {"run": {"ids": [12]}, "form": "browser"}}
    typed = {"type": "apply-link", "text": f" {APPLY_LINK} "}
    shown = run_page(page, actions=["apply", typed, "apply-go"])
    assert apply_calls(shown) == [
        {"ids": [12], "optional_letters": False, "essays": True, "apply_url": APPLY_LINK}
    ]
    assert any("reads the form at your link first" in t for t in shown["text"])


def test_a_saved_apply_link_is_shown_and_sent_only_when_changed():
    linked = job(12, apply_url=APPLY_LINK)
    page = views([linked]) | {"/api/apply": {"run": {"ids": [12]}, "form": "unread"}}
    shown = run_page(page, actions=["apply", "apply-go"])
    assert apply_calls(shown) == [{"ids": [12], "optional_letters": False, "essays": True}]
    assert any("can't read the form at your link" in t for t in shown["text"])
    cleared = {"type": "apply-link", "text": ""}
    (sent,) = apply_calls(run_page(page, actions=["apply", cleared, "apply-go"]))
    assert sent["apply_url"] == ""


def test_the_apply_link_column_opens_it():
    page = views([job(12, apply_url=APPLY_LINK, url="https://boards.example.com/1")])
    page["/api/jobs"]["columns"].append({"key": "apply_url", "label": "Apply link"})
    assert APPLY_LINK in run_page(page)["links"]


def test_a_packet_built_without_its_links_form_says_why():
    building = run(1, [12], "running", job=12)
    built = run(1, [12], "done", results={"12": {"state": "built", "message": ""}},
                unread={"12": "the browser agent stopped at a sign-in"})  # fmt: skip
    page = views([job(12, apply_url=APPLY_LINK)]) | {
        "/api/runs": [{"runs": [building]}, {"runs": [built]}]
    }
    shown = run_page(page, actions=["poll"])
    assert "couldn't be read: the browser agent stopped at a sign-in" in shown["banner"]
