"""The Jobs tab's page script (ui_files/app.js), run in Node against a fake DOM.

The page is user-facing: it never shows a CLI command line or a server file path. Skipped when
Node isn't installed: the harness in tests/js/ stands in for a browser.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from job_pipeline import ui

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node.js")

HARNESS = Path(__file__).parent / "js" / "app_harness.js"
SCRIPT = Path(ui.__file__).parent / "ui_files" / "app.js"
INDEX = Path(ui.__file__).parent / "ui_files" / "index.html"

DB = "/data/profiles/abc123/jobs.db"
LOG = "/data/profiles/abc123/logs/20261126-101500-run1.log"


def run_page(
    views: dict,
    failing: dict | None = None,
    actions: list[str] | None = None,
    *,
    locked: bool = False,
    storage: dict | None = None,
) -> dict:
    """What the page shows and asks for; locked: the profile isn't set up (the page stays locked
    until an "unlock" action), else it is unlocked once started, as onboarding.js does; storage:
    what localStorage holds when the page loads."""
    setup = {
        "script": SCRIPT.read_text(encoding="utf-8"),
        "views": views,
        "failing": failing or {},
        "actions": actions or [],
        "locked": locked,
        "storage": storage or {},
    }
    done = subprocess.run(
        [NODE, str(HARNESS)],
        input=json.dumps(setup),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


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


def test_the_apply_confirm_and_tooltip_have_no_command_line():
    shown = run_page(views([job(12), job(14)]), actions=["apply", "apply-selected"])
    assert len(shown["confirms"]) == 2
    assert "#12 Acme — ML Engineer 12" in shown["confirms"][0]
    assert "#14 Acme" in shown["confirms"][1]
    assert_no_cli_details(shown["confirms"])
    assert "Build this job's application packet" in shown["text"]


def test_an_empty_jobs_table_points_at_the_page_buttons():
    shown = run_page(views([]))
    empty = [s for s in shown["text"] if s.startswith("No jobs yet")]
    assert len(empty) == 1
    assert "Scan selected companies" in empty[0]
    assert "Add job" in empty[0]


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
    assert "Scan selected companies" not in empty[0]


def test_an_empty_jobs_table_points_at_the_buttons_again_once_the_pull_ends():
    shown = run_page(views([]), actions=[pull(3, 100, 0), "pull:null"])
    empty = [s for s in shown["text"] if s.startswith("No jobs yet")]
    assert len(empty) == 1
    assert "Scan selected companies" in empty[0]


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
    out["/api/runs"] = {"seq": [{"runs": [before]}, {"runs": [after]}]}
    out["/api/jobs"] = {"seq": [jobs_view(jobs), jobs_view(jobs_after)]}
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


def review_views(jobs=None, runs=None):
    out = views(jobs or [job(12, status="ready", can_apply=False, can_open=True)], runs)
    out["/api/review/12"] = REVIEW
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


def test_an_empty_change_request_is_not_sent():
    shown = run_page(review_views(), actions=[{"click": "review", "id": 12}, {"revise": "  "}])
    assert not [c for c in shown["calls"] if c["path"] == "/api/review/revise"]


def test_the_review_says_while_the_ai_revises_a_piece():
    revising = run(2, [12], "running", what="revise", job=12, step="Revising your resume")
    shown = run_page(review_views(runs=[revising]), actions=[{"click": "review", "id": 12}])
    assert "Revising your resume…" in shown["text"]


# --- editing status, dates and notes in the table ---

TRACKING = [
    {"key": "company", "label": "Company"},
    {"key": "status", "label": "Status"},
    {"key": "submitted", "label": "Submitted"},
    {"key": "notes", "label": "Notes"},
]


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


def test_only_the_tracking_columns_open_an_editor():
    shown = run_page(
        edit_views([job(12)]), actions=[{"edit": "company", "id": 12, "value": "Evil Corp"}]
    )
    assert shown["noEditor"] == ["#12 company"]
    assert updates(shown) == []


# --- what shows before the profile is set up ---


def test_only_the_profile_tab_shows_until_the_profile_is_set_up():
    shown = run_page(views([job(1)]), actions=["lock"])
    assert shown["tabs"] == {"setup": True, "jobs": False}
    assert shown["download"] is False


def test_jobs_runs_and_the_download_show_once_the_profile_is_set_up():
    shown = run_page(views([job(1)]) | {"/api/jobs": jobs_view([job(1)], has_data=True)},
                     actions=["unlock"])  # fmt: skip
    assert shown["tabs"] == {"setup": True, "jobs": True}
    assert shown["download"] is True


def test_the_download_stays_hidden_while_there_is_no_data_to_download():
    shown = run_page(views([]) | {"/api/jobs": jobs_view([], has_data=False)}, actions=["unlock"])
    assert shown["tabs"]["jobs"] is True and shown["download"] is False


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
    assert shown["tabs"] == {"setup": True, "jobs": False}
    assert shown["download"] is False


# --- moving the Jobs table's columns ---

ORDER_KEY = "job-pipeline.column-order"
HIDDEN_KEY = "job-pipeline.hidden-columns"
FOUR = [
    {"key": "company", "label": "Company"},
    {"key": "title", "label": "Position"},
    {"key": "status", "label": "Status"},
    {"key": "notes", "label": "Notes"},
]


def four_views(jobs: list[dict] | None = None) -> dict:
    return views(jobs or [job(1)]) | {"/api/jobs": jobs_view(jobs or [job(1)], columns=FOUR)}


def test_dropping_a_column_header_on_another_swaps_them():
    shown = run_page(four_views(), actions=[{"drag": "company", "drop": "status"}])
    assert shown["heads"] == ["Status", "Position", "Company", "Notes"]


def test_dropping_a_column_header_on_itself_changes_nothing():
    shown = run_page(four_views(), actions=[{"drag": "title", "drop": "title"}])
    assert shown["heads"] == ["Company", "Position", "Status", "Notes"]
    assert ORDER_KEY not in shown["storage"]


def test_the_columns_menu_lists_the_columns_in_the_tables_order():
    shown = run_page(four_views(), actions=[{"drag": "company", "drop": "notes"}])
    assert shown["toggles"] == ["Notes", "Position", "Status", "Company"]


def test_a_columns_menu_move_button_swaps_a_column_with_its_neighbour():
    shown = run_page(four_views(), actions=[{"move": "title", "dir": "left"}])
    assert shown["heads"] == ["Position", "Company", "Status", "Notes"]
    shown = run_page(four_views(), actions=[{"move": "title", "dir": "right"}])
    assert shown["heads"] == ["Company", "Status", "Position", "Notes"]


def test_the_first_and_last_columns_cant_move_past_the_ends():
    shown = run_page(four_views())
    assert shown["moveOff"] == ["company left", "notes right"]


def test_the_column_order_is_saved_and_used_on_the_next_visit():
    moved = run_page(four_views(), actions=[{"drag": "company", "drop": "notes"}])
    saved = moved["storage"][ORDER_KEY]
    assert json.loads(saved) == ["notes", "title", "status", "company"]
    again = run_page(four_views(), storage={ORDER_KEY: saved})
    assert again["heads"] == ["Notes", "Position", "Status", "Company"]


def test_a_saved_order_skips_gone_columns_and_puts_new_ones_where_the_server_has_them():
    saved = json.dumps(["status", "gone", "company"])  # title and notes are new since it was saved
    shown = run_page(four_views(), storage={ORDER_KEY: saved})
    assert shown["heads"] == ["Status", "Position", "Company", "Notes"]


@pytest.mark.parametrize("saved", ["not json", '{"a": 1}', "[1, null]"])
def test_a_broken_saved_order_falls_back_to_the_servers_order(saved):
    shown = run_page(four_views(), storage={ORDER_KEY: saved})
    assert shown["heads"] == ["Company", "Position", "Status", "Notes"]


def test_hidden_columns_keep_their_place_when_shown_columns_swap():
    shown = run_page(
        four_views(),
        storage={HIDDEN_KEY: json.dumps(["title"])},
        actions=[{"drag": "company", "drop": "status"}],
    )
    assert shown["heads"] == ["Status", "Company", "Notes"]
    assert shown["toggles"] == ["Status", "Position", "Company", "Notes"]


def test_reset_puts_the_columns_back_in_the_servers_order():
    shown = run_page(four_views(), actions=[{"drag": "company", "drop": "notes"}, "columns-reset"])
    assert shown["heads"] == ["Company", "Position", "Status", "Notes"]
    assert shown["toggles"] == ["Company", "Position", "Status", "Notes"]
    assert ORDER_KEY not in shown["storage"]


def test_the_selected_cell_moves_with_its_column():
    shown = run_page(
        four_views(),
        actions=[{"select": "company", "id": 1}, {"drag": "company", "drop": "status"}],
    )
    assert shown["cellRef"] == "C1 · #1 Company"


def test_a_moved_column_keeps_its_cells():
    jobs = [job(1, notes="first"), job(2, notes="second")]
    shown = run_page(four_views(jobs), actions=[{"drag": "notes", "drop": "company"}])
    assert shown["heads"][0] == "Notes"
    assert shown["text"].index("first") < shown["text"].index("second")
