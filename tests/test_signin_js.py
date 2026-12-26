"""The sign-in page's script (ui_files/signin.js), run in Node against a fake page: which form an
address opens, also when a link is pasted into a tab already on the page.

Skipped when Node isn't installed: the harness in tests/js/ stands in for a browser.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from job_pipeline import ui

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node.js")

HARNESS = Path(__file__).parent / "js" / "signin_harness.js"
SCRIPT = Path(ui.__file__).parent / "ui_files" / "signin.js"


def open_page(*actions: dict, **setup) -> list[dict]:
    done = subprocess.run(
        [NODE, str(HARNESS)],
        input=json.dumps(
            {"script": SCRIPT.read_text(encoding="utf-8"), "actions": list(actions)} | setup
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize(
    ("link", "mode"), [("#invite=new-code", "signup"), ("#reset=new-code", "reset")]
)
def test_a_link_opens_its_form_whether_loaded_or_pasted_into_the_open_page(link, mode):
    (loaded,) = open_page(hash=link)
    typed = {"type": {"form": "signin", "name": "email", "value": "pat@example.com"}}
    before, pasted = open_page(typed, {"paste": link})
    assert before["mode"] == "signin"
    for shown in (loaded, pasted):
        assert shown["mode"] == mode
        assert shown["fields"][mode]["code"] == "new-code"
        assert shown["went"] == []
    assert pasted["fields"]["signin"]["email"] == "pat@example.com"  # what was typed stays


def test_a_newer_link_pasted_over_an_older_one_replaces_its_code():
    _, shown = open_page({"paste": "#invite=second"}, hash="#invite=first")
    assert shown["fields"]["signup"]["code"] == "second"


@pytest.mark.parametrize("signed_in", [False, True])
def test_a_pasted_verification_link_goes_on_to_the_account_page_once_signed_in(signed_in):
    _, shown = open_page({"paste": "#verify=abc"}, signed_in=signed_in)
    assert shown["mode"] == "signin"
    assert shown["went"] == (["/account#verify=abc"] if signed_in else [])
