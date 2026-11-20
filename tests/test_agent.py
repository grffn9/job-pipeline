"""agent: argv for a locked-down Claude Code / Copilot agent, and running it inside one folder."""

import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from job_scan import agent
from job_scan.llm import LLMError

# ---------------------------------------------------------------- parse


@pytest.mark.parametrize(
    ("spec", "model", "want"),
    [
        ("claude", None, ("claude", None)),
        ("copilot", None, ("copilot", None)),
        ("claude:opus", None, ("claude", "opus")),
        ("copilot", "gpt-5", ("copilot", "gpt-5")),
        ("claude:opus", "sonnet", ("claude", "opus")),  # the spec's own model wins, as in llm
        (" claude ", None, ("claude", None)),
    ],
)
def test_parse_reads_backend_and_optional_model(spec, model, want):
    assert agent.parse(spec, model) == agent.AgentSpec(*want)


@pytest.mark.parametrize(
    "spec", ["gemini", "codex", "", "copilot,claude", "claude:opus,copilot", "Claude"]
)
def test_parse_rejects_anything_but_one_claude_or_copilot(spec):
    with pytest.raises(LLMError, match="apply runs claude or copilot"):
        agent.parse(spec)


@pytest.mark.parametrize("model", ["opus & calc", "a|b", "--dangerously-skip-permissions", "x y"])
def test_parse_rejects_a_model_that_could_smuggle_in_flags_or_shell_syntax(model):
    with pytest.raises(LLMError, match="model"):
        agent.parse("claude", model)
    with pytest.raises(LLMError, match="model"):
        agent.parse(f"copilot:{model}")


def test_parse_accepts_ordinary_model_names():
    assert agent.parse("claude:claude-opus-4-6[1m]").model == "claude-opus-4-6[1m]"
    assert agent.parse("copilot", "gpt-5.1-codex").model == "gpt-5.1-codex"


# ---------------------------------------------------------------- argv


@pytest.fixture
def on_path(monkeypatch):
    """Every CLI resolves to a fake path, so argv tests never need claude or copilot installed."""
    monkeypatch.setattr(agent.shutil, "which", lambda name: f"/bin/{name}")


CLAUDE_ALLOW = [
    "--tools",
    "Read,Write,Edit,Bash,Glob,Grep",
    "--allowedTools",
    "Read",
    "Write",
    "Edit",
    "Glob",
    "Grep",
    "Bash(uv run:*)",
    "Bash(uvx:*)",
    "Bash(powershell:*)",
    "Bash(pwsh:*)",
    "Bash(soffice:*)",
    "Bash(libreoffice:*)",
    "Bash(ls:*)",
    "Bash(mkdir:*)",
    "Bash(mv:*)",
    "Bash(cp:*)",
]


def test_shell_allow_covers_document_tools_and_nothing_that_fetches():
    for needed in ("uv run", "uvx", "powershell", "pwsh", "soffice", "libreoffice", "ls"):
        assert needed in agent.SHELL_ALLOW
    words = {c.split()[0] for c in agent.SHELL_ALLOW}
    assert not words & {"curl", "wget", "git", "pip", "npm", "npx", "python", "python3", "ssh"}


@pytest.mark.parametrize("build", [agent.headless_argv, lambda s: agent.interactive_argv(s, "Go.")])
@pytest.mark.parametrize("backend", agent.AGENT_BACKENDS)
def test_a_missing_cli_is_an_llm_error(monkeypatch, build, backend):
    monkeypatch.setattr(agent.shutil, "which", lambda name: None)
    with pytest.raises(LLMError, match=f"'{backend}' CLI not found on PATH"):
        build(agent.AgentSpec(backend))


def test_headless_claude_runs_print_mode_with_only_folder_tools(on_path):
    argv = agent.headless_argv(agent.AgentSpec("claude"))
    assert argv == [
        "/bin/claude",
        "-p",
        "--output-format",
        "text",
        "--no-session-persistence",
        "--restricted",
        "--strict-mcp-config",
        "--permission-mode",
        "dontAsk",
        *CLAUDE_ALLOW,
    ]


def test_headless_claude_passes_the_model_last(on_path):
    argv = agent.headless_argv(agent.AgentSpec("claude", "opus"))
    assert argv[-2:] == ["--model", "opus"]
    assert argv.count("--model") == 1


COPILOT_LOCKDOWN = [
    "--no-custom-instructions",
    "--disable-builtin-mcps",
    "--disallow-temp-dir",
    "--deny-tool=url",
    "--allow-tool=write",
    "--allow-tool=shell(uv:*)",
    "--allow-tool=shell(uvx:*)",
    "--allow-tool=shell(powershell:*)",
    "--allow-tool=shell(pwsh:*)",
    "--allow-tool=shell(soffice:*)",
    "--allow-tool=shell(libreoffice:*)",
    "--allow-tool=shell(ls:*)",
    "--allow-tool=shell(mkdir:*)",
    "--allow-tool=shell(mv:*)",
    "--allow-tool=shell(cp:*)",
]


def test_headless_copilot_runs_silent_with_no_url_access(on_path):
    argv = agent.headless_argv(agent.AgentSpec("copilot"))
    assert argv == ["/bin/copilot", "-s", "--no-ask-user", *COPILOT_LOCKDOWN]


def test_headless_copilot_passes_the_model_last(on_path):
    argv = agent.headless_argv(agent.AgentSpec("copilot", "gpt-5"))
    assert argv == ["/bin/copilot", "-s", "--no-ask-user", *COPILOT_LOCKDOWN, "--model", "gpt-5"]


def test_interactive_claude_puts_the_line_before_the_variadic_allow_list(on_path):
    argv = agent.interactive_argv(agent.AgentSpec("claude"), "Read prompt.md and follow it.")
    assert argv == [
        "/bin/claude",
        "Read prompt.md and follow it.",
        "--restricted",
        "--strict-mcp-config",
        *CLAUDE_ALLOW,
    ]


def test_interactive_claude_lets_the_person_approve_other_actions(on_path):
    argv = agent.interactive_argv(agent.AgentSpec("claude", "opus"), "Go.")
    assert argv[-2:] == ["--model", "opus"]
    for headless_only in ("-p", "--output-format", "--no-session-persistence", "--permission-mode"):
        assert headless_only not in argv


def test_interactive_copilot_opens_with_the_line_and_keeps_the_lockdown(on_path):
    argv = agent.interactive_argv(agent.AgentSpec("copilot", "gpt-5"), "Go.")
    assert argv == ["/bin/copilot", "-i", "Go.", *COPILOT_LOCKDOWN, "--model", "gpt-5"]


@pytest.mark.parametrize(
    "line",
    [
        "Read prompt.md\nthen stop.",
        "Read prompt.md\r",
        'Say "hi".',
        "Use 100% effort.",
        "Up^arrow",
        "This & that",
        "a | b",
        "x < y",
        "x > y",
        "-p do something else",
        "x" * 2001,
    ],
)
@pytest.mark.parametrize("backend", agent.AGENT_BACKENDS)
def test_interactive_rejects_a_line_cmd_exe_or_the_cli_would_mangle(on_path, backend, line):
    with pytest.raises(ValueError):
        agent.interactive_argv(agent.AgentSpec(backend), line)


@pytest.mark.parametrize(
    ("exe", "prefix"),
    [
        (r"C:\npm\claude.cmd", ["cmd", "/c"]),
        (r"C:\npm\COPILOT.BAT", ["cmd", "/c"]),
        (
            r"C:\npm\copilot.ps1",
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"],
        ),
        (r"C:\bin\claude.exe", []),
    ],
)
def test_launch_runs_windows_script_shims_through_their_shell(monkeypatch, exe, prefix):
    monkeypatch.setattr(agent, "WINDOWS", True)
    assert agent._launch([exe, "-p"]) == [*prefix, exe, "-p"]


def test_launch_leaves_argv_alone_off_windows(monkeypatch):
    monkeypatch.setattr(agent, "WINDOWS", False)
    assert agent._launch(["/usr/bin/claude.cmd", "-p"]) == ["/usr/bin/claude.cmd", "-p"]


def test_child_env_hides_job_scan_settings_and_the_prompts_folder():
    env = agent.child_env(
        {
            "PATH": "/bin",
            "JOB_SCAN_DB": "/real/jobs.db",
            "JOB_SCAN_PREFS": "p",
            "PROMPTS_DIR": "d",
            "MY_JOB_SCAN_NOTE": "kept",
            "HOME": "/home/me",
        }
    )
    assert env == {"PATH": "/bin", "MY_JOB_SCAN_NOTE": "kept", "HOME": "/home/me"}


def test_child_env_copies_os_environ_by_default(monkeypatch):
    monkeypatch.setenv("JOB_SCAN_DB", "/real/jobs.db")
    monkeypatch.setenv("AGENT_TEST_KEEP", "yes")
    env = agent.child_env()
    assert env["AGENT_TEST_KEEP"] == "yes"
    assert "JOB_SCAN_DB" not in env and "JOB_SCAN_PREFS" not in env
    env["AGENT_TEST_KEEP"] = "changed"
    assert agent.os.environ["AGENT_TEST_KEEP"] == "yes"


def test_interactive_accepts_a_plain_line_up_to_the_limit(on_path):
    line = "Read prompt.md, then tailor resume.md (it's in ./packet); don't submit. " * 30
    line = line[:2000]
    assert agent.interactive_argv(agent.AgentSpec("claude"), line)[1] == line


# ---------------------------------------------------------------- run_headless (real processes)


def script(tmp_path, name, code):
    """argv that runs `code` as a Python script with this interpreter (stands in for the CLI)."""
    path = tmp_path / name
    path.write_text(textwrap.dedent(code), encoding="utf-8")
    return [sys.executable, str(path)]


@pytest.fixture
def packet(tmp_path):
    folder = tmp_path / "packet"
    folder.mkdir()
    return folder


ECHO = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"


def test_run_headless_feeds_the_prompt_on_stdin_and_logs_everything(tmp_path, packet):
    prompt = "Tailor the résumé for Acme.\nKeep it to one page.\n"
    logs = tmp_path / "logs" / "attempt-1"
    res = agent.run_headless(script(tmp_path, "echo.py", ECHO), prompt, packet, logs, timeout=60)
    assert (res.returncode, res.timed_out, res.out, res.err) == (0, False, prompt, "")
    assert (logs / "prompt.md").read_bytes() == prompt.encode("utf-8")  # exact, no CRLF
    assert (logs / "agent.out.log").read_text(encoding="utf-8") == prompt
    assert (logs / "agent.err.log").exists()


def test_run_headless_captures_a_failing_exit_and_stderr(tmp_path, packet):
    argv = script(tmp_path, "fail.py", "import sys; print('half done'); sys.exit('no resume.md')")
    res = agent.run_headless(argv, "Go.", packet, tmp_path / "logs", timeout=60)
    assert (res.returncode, res.timed_out) == (1, False)
    assert res.out.strip() == "half done"
    assert res.err.strip() == "no resume.md"


REPORT_ENV = """
    import json, os
    print(json.dumps({"cwd": os.getcwd(), "db": os.environ.get("JOB_SCAN_DB"),
                      "prompts": os.environ.get("PROMPTS_DIR"), "keep": os.environ.get("KEEP")}))
"""


def test_run_headless_works_in_the_folder_with_job_scan_settings_hidden(
    monkeypatch, tmp_path, packet
):
    monkeypatch.setenv("JOB_SCAN_DB", str(tmp_path / "jobs.db"))
    monkeypatch.setenv("PROMPTS_DIR", str(tmp_path / "prompts"))
    monkeypatch.setenv("KEEP", "yes")
    res = agent.run_headless(script(tmp_path, "env.py", REPORT_ENV), "", packet, tmp_path, 60)
    seen = json.loads(res.out)
    assert Path(seen["cwd"]).resolve() == packet.resolve()
    assert (seen["db"], seen["prompts"], seen["keep"]) == (None, None, "yes")


def test_run_headless_uses_an_explicit_env_as_given(tmp_path, packet):
    env = {**agent.child_env(), "KEEP": "given"}
    res = agent.run_headless(script(tmp_path, "env.py", REPORT_ENV), "", packet, tmp_path, 60, env)
    assert json.loads(res.out)["keep"] == "given"


# A stand-in agent that starts a long-running grandchild (think: a hung converter), then hangs
# itself. Each process records its own pid; on Windows a venv's python.exe is a launcher that
# starts the real interpreter, so the pid Popen saw is recorded too.
TREE = """
    import os, subprocess, sys, time
    from pathlib import Path
    pids = Path(sys.argv[1])
    (pids / "parent.pid").write_text(str(os.getpid()))
    sleeper = ("import os, sys, time; from pathlib import Path; "
               "Path(sys.argv[1], 'grandchild.pid').write_text(str(os.getpid())); time.sleep(120)")
    child = subprocess.Popen([sys.executable, "-c", sleeper, str(pids)])
    (pids / "spawned.pid").write_text(str(child.pid))
    time.sleep(120)
"""


def alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            k32.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # on Linux a killed orphan may linger as a zombie until init reaps it: that's dead
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


def wait_gone(pid: int, within: float = 10) -> bool:
    deadline = time.monotonic() + within
    while alive(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.1)
    return True


@pytest.fixture
def pid_dir(tmp_path):
    """Folder the stand-in agent writes its pids to; anything still alive is killed after the
    test, so a failure never leaves a two-minute sleeper behind."""
    folder = tmp_path / "pids"
    folder.mkdir()
    yield folder
    for f in folder.glob("*.pid"):
        pid = int(f.read_text())
        if alive(pid):
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
            else:
                os.kill(pid, signal.SIGKILL)


def test_run_headless_timeout_kills_the_whole_process_tree(tmp_path, packet, pid_dir):
    argv = [*script(tmp_path, "tree.py", TREE), str(pid_dir)]
    start = time.monotonic()
    res = agent.run_headless(argv, "Go.", packet, tmp_path / "logs", timeout=2)
    assert res.timed_out
    assert time.monotonic() - start < 20
    pids = {f.stem: int(f.read_text()) for f in pid_dir.glob("*.pid")}
    assert set(pids) == {"parent", "spawned", "grandchild"}  # the tree was up when we killed it
    assert [role for role, pid in pids.items() if not wait_gone(pid)] == []


class FakePopen:
    """Records how it was started; wait() raises the queued exceptions, then returns 0."""

    raises: list = []
    started: list = []

    def __init__(self, argv, **kwargs):
        self.argv, self.kwargs, self.pid, self.returncode = argv, kwargs, 4242, None
        FakePopen.started.append(self)

    def wait(self, timeout=None):
        if FakePopen.raises:
            raise FakePopen.raises.pop(0)
        self.returncode = 0
        return 0


@pytest.fixture
def fake_popen(monkeypatch):
    FakePopen.raises, FakePopen.started = [], []
    monkeypatch.setattr(agent.subprocess, "Popen", FakePopen)
    return FakePopen


def test_run_headless_ctrl_c_kills_the_tree_and_propagates(monkeypatch, tmp_path, fake_popen):
    killed = []
    monkeypatch.setattr(agent, "_kill_tree", killed.append)
    fake_popen.raises = [KeyboardInterrupt()]
    with pytest.raises(KeyboardInterrupt):
        agent.run_headless(["/bin/claude", "-p"], "Go.", tmp_path, tmp_path / "logs", timeout=60)
    (proc,) = fake_popen.started
    assert killed == [proc]
    kw = proc.kwargs
    assert kw["start_new_session"] if os.name != "nt" else kw["creationflags"]
    assert all(hasattr(kw[s], "fileno") for s in ("stdin", "stdout", "stderr"))  # files


# ---------------------------------------------------------------- run_interactive


SESSION = """
    import json, os
    from pathlib import Path
    seen = {"cwd": os.getcwd(), "db": os.environ.get("JOB_SCAN_DB")}
    Path("seen.json").write_text(json.dumps(seen))
    raise SystemExit(3)
"""


def test_run_interactive_returns_the_exit_code_from_the_folder(monkeypatch, tmp_path, packet):
    monkeypatch.setenv("JOB_SCAN_DB", str(tmp_path / "jobs.db"))
    assert agent.run_interactive(script(tmp_path, "session.py", SESSION), packet) == 3
    seen = json.loads((packet / "seen.json").read_text())
    assert Path(seen["cwd"]).resolve() == packet.resolve()
    assert seen["db"] is None


def test_run_interactive_shares_the_console_and_rides_out_ctrl_c(tmp_path, fake_popen):
    """Ctrl+C reaches the agent too (it interrupts its current turn), so we keep waiting."""
    fake_popen.raises = [KeyboardInterrupt(), KeyboardInterrupt()]
    try:
        assert agent.run_interactive(["/bin/claude", "Go."], tmp_path) == 0
    except KeyboardInterrupt:  # escaping would stop the whole pytest run, not just fail
        pytest.fail("Ctrl+C escaped run_interactive")
    (proc,) = fake_popen.started
    for owned in ("stdin", "stdout", "stderr", "start_new_session", "creationflags", "timeout"):
        assert owned not in proc.kwargs
