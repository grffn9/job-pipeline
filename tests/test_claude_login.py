"""An account's own Claude plan: `claude auth login` in a pseudo-terminal, in the account's own
Claude Code folder. A fake claude stands in for Claude Code: it prints a sign-in link, waits for
the code, and keeps the sign-in in its CLAUDE_CONFIG_DIR, as Claude Code does."""

import os
import sys
import time

import pytest

from job_pipeline import claude_login

needs_pty = pytest.mark.skipif(claude_login.pty is None, reason="needs a POSIX pseudo-terminal")

FAKE = """#!{python}
import json, os, sys
folder = os.environ["CLAUDE_CONFIG_DIR"]
creds = os.path.join(folder, ".credentials.json")
with open(os.path.join(folder, "env.json"), "w") as f:
    json.dump(dict(os.environ), f)
cmd = sys.argv[1:3]
if cmd == ["auth", "status"]:
    print(json.dumps({{"loggedIn": os.path.exists(creds)}}))
elif cmd == ["auth", "logout"]:
    if os.path.exists(creds):
        os.remove(creds)
elif cmd == ["auth", "login"]:
    sys.stdout.write("\\x1b[2K\\x1b[1G\\x1b[32mBrowser didn't open? Use the url below:")
    sys.stdout.write("\\x1b[0m\\r\\n")
    sys.stdout.write("https://claude.ai/oauth/authorize?code=true&state=xyz\\r\\n")
    sys.stdout.write("\\x1b[2K\\x1b[1GPaste code here if prompted > ")
    sys.stdout.flush()
    code = sys.stdin.readline().strip()
    if code != "good-code":
        print("Invalid code")
        sys.exit(1)
    open(creds, "w").write("{{}}")
    print("Login successful.")
"""


@pytest.fixture
def fake_claude(tmp_path):
    exe = tmp_path / "bin" / "claude"
    exe.parent.mkdir()
    exe.write_text(FAKE.format(python=sys.executable), encoding="utf-8")
    exe.chmod(0o755)
    return str(exe)


def login(tmp_path, fake_claude, environ=None):
    return claude_login.ClaudeLogin(
        tmp_path / "acct", exe=lambda: fake_claude, environ=environ or {"PATH": os.defpath}
    )


def wait_for(cl, check, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        shown = cl.snapshot()
        if check(shown):
            return shown
        time.sleep(0.05)
    pytest.fail(f"never got there: {cl.snapshot()}")


@needs_pty
def test_signing_in_shows_claude_codes_link_and_passes_the_typed_code_to_it(tmp_path, fake_claude):
    cl = login(tmp_path, fake_claude)
    assert not cl.connected() and cl.unavailable() == ""
    cl.start()
    shown = wait_for(cl, lambda s: any("Paste code" in line for line in s["lines"]))
    assert "https://claude.ai/oauth/authorize?code=true&state=xyz" in shown["lines"]
    assert not any("\x1b" in line for line in shown["lines"])  # escape codes dropped
    cl.send("good-code")
    shown = wait_for(cl, lambda s: s["state"] != "running")
    assert shown["state"] == "signed-in" and shown["connected"] is True
    assert cl.connected()
    # Claude Code keeps the sign-in in the account's own folder; runs point at it
    assert (cl.folder / ".credentials.json").is_file()
    assert cl.environ() == {"CLAUDE_CONFIG_DIR": str(cl.folder)}


@needs_pty
def test_a_wrong_code_signs_nothing_in(tmp_path, fake_claude):
    cl = login(tmp_path, fake_claude)
    cl.start()
    wait_for(cl, lambda s: any("Paste code" in line for line in s["lines"]))
    cl.send("bad")
    shown = wait_for(cl, lambda s: s["state"] != "running")
    assert shown["state"] == "failed" and "try again" in shown["error"]
    assert not cl.connected()


@needs_pty
def test_the_sign_in_gets_none_of_the_servers_sign_ins_or_secrets(tmp_path, fake_claude):
    server = {"PATH": os.defpath, "HOME": str(tmp_path), "CLAUDE_CODE_OAUTH_TOKEN": "owner's",
              "ANTHROPIC_API_KEY": "owner's", "JOB_PIPELINE_SECRET_KEY": "secret",
              "GH_TOKEN": "owner's", "CLAUDE_CONFIG_DIR": "/owner/.claude"}  # fmt: skip
    cl = login(tmp_path, fake_claude, environ=server)
    cl.start()
    wait_for(cl, lambda s: any("Paste code" in line for line in s["lines"]))
    cl.cancel()
    import json

    env = json.loads((cl.folder / "env.json").read_text())
    assert env["CLAUDE_CONFIG_DIR"] == str(cl.folder) and env["HOME"] == str(tmp_path)
    for var in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "JOB_PIPELINE_SECRET_KEY",
                "GH_TOKEN"):  # fmt: skip
        assert var not in env


@needs_pty
def test_signing_out_signs_claude_code_out_and_deletes_the_folder(tmp_path, fake_claude):
    cl = login(tmp_path, fake_claude)
    cl.start()
    wait_for(cl, lambda s: any("Paste code" in line for line in s["lines"]))
    cl.send("good-code")
    wait_for(cl, lambda s: s["state"] == "signed-in")
    cl.sign_out()
    assert not cl.connected() and not cl.folder.exists()


def test_typing_with_no_sign_in_open_is_refused(tmp_path, fake_claude):
    with pytest.raises(RuntimeError, match="start one"):
        login(tmp_path, fake_claude).send("x")


@needs_pty
def test_without_claude_code_it_says_so(tmp_path):
    cl = claude_login.ClaudeLogin(tmp_path, exe=lambda: None)
    assert "isn't installed" in cl.unavailable()
    with pytest.raises(RuntimeError, match="isn't installed"):
        cl.start()


def test_a_terminal_uis_redrawn_lines_show_once_without_escape_codes():
    raw = "\x1b[?25l\x1b[2K\x1b[1GWaiting…\r\x1b[2K\x1b[1GWaiting…\r\n\x1b]0;title\x07Done\r\n"
    assert claude_login.screen_lines(raw) == ["Waiting…", "Done"]


# What stands in for Claude Code on every OS: run as `python auth login --claudeai` in the folder.
PIPED = """import json, os, sys, time
if sys.argv[1] == "status":
    time.sleep(float(os.environ.get("FAKE_STATUS_SECONDS", "0")))
    print(json.dumps({"loggedIn": True}))
elif os.environ.get("FAKE_LOGIN") != "done":
    print("Paste code here if prompted > ", flush=True)
    time.sleep(60)
"""


@pytest.fixture
def piped(tmp_path, monkeypatch):
    """Makes a ClaudeLogin whose terminal is a pipe, so its time limit is checked on Windows too."""
    made = []

    def make(limit, **environ):
        monkeypatch.setattr(claude_login, "pty", object())
        monkeypatch.setattr(claude_login, "_open_terminal", os.pipe)
        monkeypatch.setattr(claude_login, "ENV_ALLOW", (*claude_login.ENV_ALLOW, *environ))
        monkeypatch.setattr(claude_login, "SESSION_SECONDS", limit)
        cl = claude_login.ClaudeLogin(
            tmp_path / "acct", exe=lambda: sys.executable, environ={**os.environ, **environ}
        )
        cl.folder.mkdir(parents=True)
        (cl.folder / "auth").write_text(PIPED, encoding="utf-8")
        made.append(cl)
        return cl

    yield make
    for cl in made:
        cl.cancel()


def assert_timed_out(cl, proc):
    shown = wait_for(cl, lambda s: s["state"] != "running")
    assert shown["state"] == "failed" and "timed out" in shown["error"]
    assert proc.wait(timeout=10) != 0  # stopped, not left to finish
    assert not cl.connected()
    with pytest.raises(RuntimeError, match="start one"):
        cl.send("late-code")


def test_an_idle_sign_in_ends_at_its_time_limit(piped):
    cl = piped(limit=2)
    cl.start()
    assert_timed_out(cl, cl._proc)


@needs_pty
def test_an_idle_sign_in_in_a_real_terminal_ends_at_its_time_limit(
    tmp_path, fake_claude, monkeypatch
):
    monkeypatch.setattr(claude_login, "SESSION_SECONDS", 2)
    cl = login(tmp_path, fake_claude)
    cl.start()
    assert_timed_out(cl, cl._proc)


def test_a_sign_in_finished_just_before_the_limit_still_counts(piped):
    cl = piped(limit=3, FAKE_LOGIN="done", FAKE_STATUS_SECONDS="5")
    cl.start()  # Claude Code is done at once; asking whether it signed in outlasts the limit
    shown = wait_for(cl, lambda s: s["state"] != "running", seconds=30)
    assert shown["state"] == "signed-in" and cl.connected()


def test_an_ended_sign_ins_time_limit_leaves_the_next_one_open(piped, monkeypatch):
    cl = piped(limit=2)
    cl.start()
    first = cl._proc
    monkeypatch.setattr(claude_login, "SESSION_SECONDS", 60)
    cl.start()
    assert first.poll() is not None
    time.sleep(3)
    assert cl.snapshot()["state"] == "running" and cl._proc.poll() is None
