"""The Jobs and Runs tabs' page script (ui_files/app.js), run in Node against a fake DOM.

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


def run_page(views: dict, failing: dict | None = None, actions: list[str] | None = None) -> dict:
    setup = {
        "script": SCRIPT.read_text(encoding="utf-8"),
        "views": views,
        "failing": failing or {},
        "actions": actions or [],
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
    return {
        "id": id_,
        "ids": ids,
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


@pytest.mark.parametrize(
    "state, ids, words",
    [
        ("queued", [12], "Waiting to build the packet for #12"),
        ("running", [12, 14], "Building packets for #12, #14"),
        ("done", [12, 14], "Built packets for #12, #14"),
        ("failed", [12], "Couldn't finish the packet for #12"),
    ],
)
def test_run_cards_say_what_the_run_does_in_plain_words(state, ids, words):
    shown = run_page(views([job(12), job(14)], [run(1, ids, state)]))
    assert words in shown["text"]
