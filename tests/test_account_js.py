"""Run account.js against the account page controls and stubbed API responses."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from job_pipeline import ui

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node.js")
HARNESS = Path(__file__).parent / "js" / "account_harness.js"
UI_FILES = Path(ui.__file__).parent / "ui_files"


def ai_view(*connected, active=None, **extra):
    return {
        "available": True,
        "saved": bool(connected),
        "ai": True,
        "active_provider": active,
        "providers": [
            {
                "id": p,
                "label": label,
                "connected": p in connected,
                "active": p == active,
                "methods": ["key"],
                "note": "",
            }
            for p, label in (("anthropic", "Anthropic"), ("openai", "OpenAI"))
        ],
    } | extra


def post(path, body, reply, status=200):
    return {
        "call": ["POST", "/api/ai-key" + path, body, "page-token"],
        "reply": reply,
        "status": status,
    }


def run_account(initial, posts, actions, search=""):
    result = subprocess.run(
        [NODE, str(HARNESS)],
        input=json.dumps(
            {
                "html": (UI_FILES / "account.html").read_text(encoding="utf-8"),
                "script": (UI_FILES / "account.js").read_text(encoding="utf-8"),
                "search": search,
                "requests": [
                    {"call": ["GET", "/api/auth/me"], "reply": {"user": {}}},
                    {"call": ["GET", "/api/ai-key"], "reply": initial},
                    *posts,
                ],
                "actions": actions,
            }
        ),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_connect_validate_make_active_and_remove_from_the_account_page():
    key = "test-key-that-must-not-appear-on-the-page"
    openai = {"provider": "openai"}
    before = ai_view("anthropic", active="anthropic")
    connected = ai_view("anthropic", "openai", active="anthropic")
    switched = ai_view("anthropic", "openai", active="openai")
    removed = ai_view("anthropic")
    refusal = "<b>OpenAI refused that key</b>"
    views = run_account(
        before,
        [
            post("", openai | {"key": key}, connected),
            post("/validate", openai, connected | {"checked": True}),
            post("/validate", openai, connected | {"checked": False}),
            post("/validate", openai, {"error": refusal}, status=400),
            post("/switch", openai, switched),
            post("/remove", openai, removed),
        ],
        [
            openai | {"button": "Connect", "key": key},
            *(openai | {"button": "Validate"} for _ in range(3)),
            openai | {"button": "Make active"},
            openai | {"button": "Remove"},
        ],
    )
    initial, added, validated, offline, refused, active, deleted = views
    assert "Active" in initial["providers"]["anthropic"]
    assert "Connected" in added["providers"]["openai"]
    assert added["text"][2] == "Connected OpenAI"
    assert validated["text"][2] == "Validated OpenAI"
    assert offline["text"][2] == "Couldn't reach OpenAI to validate the credential. Try again."
    assert refused["text"][1:] == [refusal, ""]
    assert "Active" in active["providers"]["openai"]
    assert "Active" not in active["providers"]["anthropic"]
    assert active["text"] == ["Active provider: OpenAI.", "", "OpenAI is now active"]
    assert "Connect" in deleted["providers"]["openai"]
    assert "Make active" in deleted["providers"]["anthropic"]
    assert deleted["text"] == ["No active provider.", "", "Removed OpenAI"]
    assert key not in json.dumps(views)


def test_ai_from_the_profile_can_be_made_active_but_not_removed_here():
    page = "https://portal.example/profile"
    before = ai_view("anthropic", "openai", active="anthropic", profile={"page": page})
    before["providers"][1]["from_profile"] = True
    (view,) = run_account(before, [], [])
    openai, anthropic = view["providers"]["openai"], view["providers"]["anthropic"]
    assert "Make active" in openai and "Save key" in openai and "Remove" not in openai
    assert "From your AI profile. Save a key here to use it in this app instead." in openai
    assert "Remove" in anthropic
    assert "From your AI profile in the portal: OpenAI." in view["profile"]
    assert view["links"] == [page]


def test_without_a_way_to_save_the_choice_no_provider_can_be_made_active():
    view = ai_view("anthropic", "openai", active="anthropic", can_save=False)
    (shown,) = run_account(view, [], [])
    assert "Make active" not in shown["providers"]["openai"]


def test_the_profile_is_shown_beside_an_error_about_the_keys_saved_here():
    why = "can't read your saved AI keys (the server's secret changed): connect them again"
    before = ai_view("openai", error=why, profile={"page": ""})
    before["providers"][1]["from_profile"] = True
    (view,) = run_account(before, [], [])
    assert view["text"][1] == why and "OpenAI" in view["profile"]


def test_a_profile_that_cant_be_read_doesnt_ask_to_connect_an_ai():
    why = "your AI profile can't be reached right now: try again in a few minutes"
    (view,) = run_account(ai_view(error=why, profile={"page": ""}), [], [])
    assert view["text"] == ["", why, ""] and view["profile"] is None


def test_oauth_failure_stays_visible_on_the_account_page():
    (view,) = run_account(
        ai_view(),
        [post("/oauth/finish", {"code": "code", "state": "state"}, {"error": "Try again"}, 400)],
        [],
        search="?ai_connect=openai&code=code&state=state",
    )
    assert view["text"][1] == "Try again"
