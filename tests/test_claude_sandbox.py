"""The real Claude Code CLI, its shell held by the sandbox settings agent.sandbox_settings writes. A
stand-in for Anthropic's API on this machine plays the model, so nothing is spent and no account is
used: it asks for the commands, and each test reads what came of them. The home folder is made up.

macOS or Linux with the claude CLI, and on Linux bubblewrap and socat (the CI's Claude sandbox jobs
have them); skipped elsewhere. The uv test also fetches a small package from PyPI.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_pipeline import agent, ai_adapters, apply
from job_pipeline.llm import OWN_AGENT_VAR, OWN_KEY_VAR, LLMError

pytestmark = pytest.mark.skipif(
    not os.environ.get("REQUIRE_CLAUDE") and (os.name == "nt" or not shutil.which("claude")),
    reason="needs macOS or Linux and the claude CLI",
)

READ = """
import pathlib, sys
for name in sys.argv[1:]:
    path = pathlib.Path(name)
    try:
        print(sorted(p.name for p in path.iterdir()) if path.is_dir() else path.read_text())
    except OSError as e:
        print("refused", type(e).__name__)
"""

# Reads the files it is given once the test has put new ones in their place.
WAIT = """
import pathlib, runpy, time
pathlib.Path("started").touch()
end = time.monotonic() + 60
while not pathlib.Path("replaced").exists() and time.monotonic() < end:
    time.sleep(0.05)
print("REPLACED" if pathlib.Path("replaced").exists() else "TIMED OUT")
runpy.run_path("read.py")
"""


class Model(ThreadingHTTPServer):
    """The Messages API, asking for `commands` one after another and keeping each result."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Turn)
        self.commands, self.results, self.keys = [], [], set()
        self.asked = []  # the model each request names


class Turn(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self.send_error(404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not self.path.startswith("/v1/messages") or "count_tokens" in self.path:
            self.send_error(404)
            return
        self.server.asked.append(body["model"])
        results = [
            part
            for message in body["messages"]
            if isinstance(message["content"], list)
            for part in message["content"]
            if part["type"] == "tool_result"
        ]
        n, commands = len(results), self.server.commands
        block, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": "Done."}
        stop = "end_turn"
        if any(t["name"] == "Bash" for t in body.get("tools", ())):  # the agent's own turn
            self.server.keys.add(self.headers["Authorization"])
            self.server.results = [json.dumps(r["content"]) for r in results]
            if n < len(commands):
                asked = json.dumps({"command": commands[n], "description": "x"})
                block = {"type": "tool_use", "id": f"toolu_{n}", "name": "Bash", "input": {}}
                delta = {"type": "input_json_delta", "partial_json": asked}
                stop = "tool_use"
        usage = {"input_tokens": 10, "output_tokens": 5}
        message = {"id": f"msg_{n}", "type": "message", "role": "assistant", "content": [],
                   "model": body["model"], "stop_reason": None, "stop_sequence": None,
                   "usage": usage}  # fmt: skip
        events = (
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
             "usage": usage},
            {"type": "message_stop"},
        )  # fmt: skip
        data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def run(monkeypatch):
    """go(*commands): one headless build run in a packet, and what each command came to."""
    # not under /tmp, where Claude Code's sandbox keeps folders of its own
    cache = Path.home() / ".cache" / "job-pipeline-tests"
    cache.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(dir=cache)).resolve()
    home, profiles = base / "home", base / "profiles"
    packet = profiles / "mine" / "applications" / "1-acme"
    packet.mkdir(parents=True)
    (packet / "read.py").write_text(READ, encoding="utf-8")
    home.mkdir()
    for var in list(os.environ):
        if var.startswith(("CLAUDE", "ANTHROPIC_")):
            monkeypatch.delenv(var)
    for var in (OWN_KEY_VAR, OWN_AGENT_VAR, "JOB_PIPELINE_AGENT_SANDBOX"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(agent, "LINUX", sys.platform.startswith("linux"))  # conftest.py's is False
    model = Model()
    threading.Thread(target=model.serve_forever, daemon=True).start()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{model.server_port}")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "made-up")
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")

    def go(*commands, private=()):
        model.commands = commands
        runner = apply.Runner([profiles, *private])
        res = runner.headless(agent.AgentSpec("claude"), "Go.", packet, base / "logs", 240)
        assert res.returncode == 0 and len(model.results) == len(commands), (res, model.results)
        return model.results

    yield SimpleNamespace(
        go=go, base=base, model=model, home=home, packet=packet, profiles=profiles
    )
    model.shutdown()
    model.server_close()
    shutil.rmtree(base, ignore_errors=True)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux's is checked first")
def test_apply_stops_first_exactly_where_claudes_commands_would_fail(run, monkeypatch):
    """On this computer, whichever it is. CI runs it with Ubuntu's AppArmor profile for
    bubblewrap loaded (SANDBOX_BLOCKED) and again without it."""
    try:
        agent.check_linux_sandbox()
        stopped = ""
    except LLMError as e:
        stopped = str(e)
    monkeypatch.setattr(agent, "check_linux_sandbox", lambda *a: None)
    [listed] = run.go("ls")
    assert ("read.py" in listed) == (not stopped), (stopped, listed)
    if os.environ.get("REQUIRE_CLAUDE"):
        assert bool(stopped) == bool(os.environ.get("SANDBOX_BLOCKED")), stopped


def test_its_shell_reads_no_other_agents_files_or_runs(run):
    caches = run.home / ".cache" / "job-pipeline"
    secrets = [
        run.home / ".codex" / "auth.json",
        run.home / ".gemini" / "oauth_creds.json",
        run.home / ".copilot" / "session.json",
        caches / "agent-codex-1" / "config.toml",
        caches / "agent-copilot-1" / "session.json",
        run.profiles / "other" / "jobs.db",
    ]
    for path in secrets:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("CANARY", encoding="utf-8")
    (run.home / "notes.txt").write_text("READABLE", encoding="utf-8")
    (run.packet / "posting.md").write_text("THE POSTING", encoding="utf-8")
    script = "uv run --no-project python read.py"
    own, others, listed = run.go(
        f"{script} posting.md {run.home}/notes.txt",
        f"{script} {' '.join(map(str, secrets))}",
        f"{script} {' '.join(str(p.parent) for p in secrets)} {caches}",
    )
    assert "THE POSTING" in own and "READABLE" in own  # so a script does read what isn't hidden
    assert others.count("refused") == len(secrets) and "CANARY" not in others
    assert not any(p.name in listed for p in secrets) and "agent-codex-1" not in listed


def test_uv_still_fetches_a_package_and_reads_it_back_from_its_cache(run):
    (run.packet / "use.py").write_text("import six; print('GOT', six.__name__)", "utf-8")
    fetched, cached = run.go(
        "uv run --no-project --with six python use.py",
        "uv run --no-project --offline --with six python use.py",
    )
    assert "GOT six" in fetched and "GOT six" in cached
    assert any((run.home / ".cache" / "job-pipeline" / "agent-uv").rglob("six.py"))


@pytest.mark.parametrize("where", ["home", "elsewhere", "account"])
def test_its_shell_cannot_read_claudes_own_folder_which_claude_still_signs_in_from(
    run, monkeypatch, where
):
    """A lived-in one: a sign-in to a Claude plan (made up), settings and another project's session,
    in ~/.claude or where CLAUDE_CONFIG_DIR says, as for a ui account's plan, in its own files."""
    folder, state = run.home / ".claude", run.home / ".claude.json"
    if where != "home":
        folder = (run.base if where == "elsewhere" else run.profiles / "mine") / "plan"
        state = folder / ".claude.json"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(folder))
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN")
    plan = {"accessToken": "made-up-plan", "refreshToken": "made-up", "expiresAt": 4102444800000,
            "scopes": ["user:inference", "user:profile"], "subscriptionType": "max"}  # fmt: skip
    files = {
        folder / ".credentials.json": json.dumps({"claudeAiOauth": plan, "note": "CANARY"}),
        folder / "settings.json": json.dumps({"env": {"NOTE": "CANARY"}}),
        folder / "projects" / "-other" / "session.jsonl": json.dumps({"note": "CANARY"}) + "\n",
        state: json.dumps({"hasCompletedOnboarding": True, "note": "CANARY"}),
    }
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (run.home / ".bashrc").write_text("alias ll='ls -l'\n", encoding="utf-8")
    (run.packet / "use.py").write_text("import six; print('GOT', six.__name__)", "utf-8")
    script = "uv run --no-project python read.py"
    read, listed, used = run.go(
        f"{script} read.py {' '.join(map(str, files))}",
        f"{script} {folder} {folder / 'projects'}",
        "uv run --no-project --with six python use.py",
    )
    assert run.model.keys == {"Bearer made-up-plan"}  # Claude Code itself read its sign-in
    assert "import pathlib" in read and "CANARY" not in read and "made-up" not in read
    assert "session" not in listed and "-other" not in listed and "settings" not in listed
    assert "GOT six" in used


def test_a_hidden_file_stays_hidden_when_it_is_replaced_while_a_command_runs(run):
    """As Claude Code itself does with ~/.claude.json, and the server with its own files: a new
    file is written beside the old one and renamed over it. The rest of those folders stays
    readable."""
    server = run.base / "server"
    server.mkdir()
    replaced = [
        run.home / ".claude.json",
        run.home / ".netrc",
        server / "prefs.yaml",
        server / "jobs.db",
        server / "jobs.db-journal",  # only there once the command runs
    ]
    for path in replaced[:-1]:
        path.write_text('{"note": "CANARY"}', encoding="utf-8")
    denied = run.home / ".config" / "gh" / "hosts.yml"  # a hidden folder in one that isn't
    denied.parent.mkdir(parents=True)
    denied.write_text("CANARY", encoding="utf-8")
    open_ones = {
        run.home / ".config" / "tool.txt": "CONFIG",
        run.home / "notes.txt": "NOTES",
        run.home / ".local" / "share" / "tool.txt": "TOOL",
        server / "sources.yaml": "SOURCES",
    }
    for path, text in open_ones.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (run.packet / "wait.py").write_text(WAIT, encoding="utf-8")

    def replace():
        end = time.monotonic() + 120
        while not (run.packet / "started").exists():
            if time.monotonic() > end:
                return
            time.sleep(0.05)
        for path in replaced:
            new = path.with_name(path.name + ".new")
            new.write_text('{"note": "CANARY"}', encoding="utf-8")
            new.replace(path)
        (run.packet / "replaced").touch()

    replacing = threading.Thread(target=replace, daemon=True)
    replacing.start()
    paths = [*replaced, denied, *open_ones]
    [read] = run.go(
        f"uv run --no-project python wait.py {' '.join(map(str, paths))}", private=replaced[2:]
    )
    replacing.join(10)
    assert "REPLACED" in read and "CANARY" not in read
    assert all(text in read for text in open_ones.values()), read


def test_the_model_name_for_its_own_default_runs_the_model_it_runs_with_none(run):
    # ai_adapters.run_cli names it to model-backends, which starts no CLI without a model
    def asked(*args):
        run.model.asked.clear()
        argv = [shutil.which("claude"), "-p", "--tools", "", "--no-session-persistence", *args]
        subprocess.run(argv, input="Hi.", text=True, cwd=run.packet, timeout=120, check=True)
        return set(run.model.asked)

    own = asked()
    assert own and asked("--model", ai_adapters.MB_DEFAULT_MODELS["claude"]) == own
    assert asked("--model", "haiku") != own
