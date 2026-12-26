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


def test_each_provider_is_capped_on_its_own_card():
    def capped(usd, own):
        view = ai_view("anthropic", "openai", active="anthropic")
        view["providers"][0]["cap"] = {"monthly_usd": None, "own": False, "default": 20}
        view["providers"][1]["cap"] = {"monthly_usd": usd, "own": own, "default": None}
        return view

    body = {"provider": "openai"}
    views = run_account(
        capped(None, False),
        [
            post("/cap", body | {"monthly_usd": 5}, capped(5, True)),
            post("/cap", body | {"monthly_usd": None}, capped(None, True)),
        ],
        [body | {"button": "Save cap", "cap": cap} for cap in ("5", None, "")],
    )
    initial, five, none, refused = views
    said = [" ".join(v["providers"]["openai"]) for v in views]
    assert any("$20 spent, this server's default" in t for t in initial["providers"]["anthropic"])
    assert "No cap is set on your OpenAI key" in said[0] and "at $5 spent" in said[1]
    assert "No cap: " in said[2]
    assert five["text"][2] == "Capped OpenAI at $5 a month"
    assert none["text"][2] == "Removed the cap on OpenAI"
    assert "Type a monthly amount in US dollars for OpenAI" in refused["text"][1]


def test_validating_one_provider_keeps_a_key_typed_for_another():
    before = ai_view("anthropic", active="anthropic")
    body = {"provider": "anthropic"}
    typing = {"provider": "openai", "typing": "sk-proj-half-typed"}
    checked = post("/validate", body, before | {"checked": True})
    *_, shown = run_account(before, [checked], [typing, body | {"button": "Validate"}])
    assert shown["text"][2] == "Validated Anthropic"
    assert shown["typed"] == {"anthropic": "", "openai": "sk-proj-half-typed"}


def test_a_typed_key_is_dropped_once_another_account_is_signed_in():
    before = ai_view("anthropic", active="anthropic", account="ana@example.com")
    body = {"provider": "anthropic"}
    typing = {"provider": "openai", "typing": "sk-proj-anas"}
    checked = post("/validate", body, before | {"checked": True, "account": "ben@example.com"})
    *_, shown = run_account(before, [checked], [typing, body | {"button": "Validate"}])
    assert shown["typed"] == {"anthropic": "", "openai": ""}


def claude_view():
    view = ai_view("anthropic", active="anthropic")
    claude = {"id": "claude", "label": "Claude Pro or Max", "connected": False, "active": False,
              "methods": ["terminal"], "note": ""}  # fmt: skip
    return view | {"providers": [claude, *view["providers"]]}


def test_a_code_pasted_for_claude_stays_until_it_is_sent():
    view, running = claude_view(), {"state": "running", "lines": []}
    anthropic, claude = {"provider": "anthropic"}, {"provider": "claude"}
    views = run_account(
        view,
        [
            post("/claude", {}, running),
            post("/validate", anthropic, view | {"checked": True}),
            post("/claude/type", {"text": "the-code"}, {"error": "Try again"}, status=503),
            post("/claude/type", {"text": "the-code"}, running),
        ],
        [
            claude | {"button": "Sign in to Claude"},
            claude | {"typing": "the-code"},
            anthropic | {"button": "Validate"},
            claude | {"send": True, "button": "Send"},
            claude | {"send": True, "button": "Send"},
        ],
    )
    _, _, validated, failed, sent = views
    assert validated["typed"]["claude"] == failed["typed"]["claude"] == "the-code"
    assert failed["text"][1] == "Try again"
    assert sent["typed"]["claude"] == ""


def test_without_a_way_to_save_the_choice_no_provider_can_be_made_active():
    view = ai_view("anthropic", "openai", active="anthropic", can_save=False)
    (shown,) = run_account(view, [], [])
    assert "Make active" not in shown["providers"]["openai"]


def test_oauth_failure_stays_visible_on_the_account_page():
    (view,) = run_account(
        ai_view(),
        [post("/oauth/finish", {"code": "code", "state": "state"}, {"error": "Try again"}, 400)],
        [],
        search="?ai_connect=openai&code=code&state=state",
    )
    assert view["text"][1] == "Try again"


def sign_out(status, reply):
    refused = {
        "call": ["POST", "/api/auth/signout", {}, "page-token"],
        "status": status,
        "reply": reply,
    }
    return run_account(ai_view(), [refused], [{"press": "sign-out"}])[-1]


def test_sign_out_opens_the_sign_in_page():
    assert sign_out(200, {"signed_out": True}) == {"assigned": ["/signin"], "error": ""}


def test_a_refused_sign_out_stays_on_the_account_page_and_says_so():
    # the server restarted since the page was opened: the session is kept, the token is new
    shown = sign_out(403, {"error": "missing or wrong page token: reload the page"})
    assert shown["assigned"] == []
    assert shown["error"].startswith("Sign out didn't work, so you may still be signed in")


def test_signing_out_when_signed_out_already_opens_the_sign_in_page_once():
    assert sign_out(401, {"error": "Sign in first"}) == {"assigned": ["/signin"], "error": ""}
