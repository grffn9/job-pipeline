"""agent: argv for a locked-down Claude Code / Copilot agent, and running it inside one folder."""

import contextlib
import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from job_pipeline import agent, llm
from job_pipeline.llm import LLMError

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
    "Bash(uv run --no-project:*)",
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
    for needed in ("uv run --no-project", "powershell", "pwsh", "soffice", "libreoffice", "ls"):
        assert needed in agent.SHELL_ALLOW
    words = {c.split()[0] for c in agent.SHELL_ALLOW}
    assert not words & {"curl", "wget", "git", "pip", "npm", "npx", "python", "python3", "ssh"}
    assert "uvx" not in words  # runs any published tool, no script of ours needed


def test_shell_allow_runs_uv_only_in_the_form_the_run_note_asks_for():
    """`uv run --no-project --with <pkg> python <script>` is all the agent needs; a bare
    `uv run` would also run a pyproject's scripts and sync its environment."""
    assert "uv run" not in agent.SHELL_ALLOW
    allowed = ("uv run --no-project --with python-docx python .work/build.py",)
    refused = ("uv run python x.py", "uv run --with httpx python x.py", "uvx some-tool")
    for command in allowed:
        assert any(command.startswith(f"{p} ") for p in agent.SHELL_ALLOW), command
    for command in refused:
        assert not any(command.startswith(f"{p} ") for p in agent.SHELL_ALLOW), command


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
    ("exe", "want"),
    [
        (r"C:\npm\claude.cmd", r'cmd.exe /d /s /c "C:\npm\claude.cmd -p "Bash(uv run:*)""'),
        (r"C:\npm\COPILOT.BAT", r'cmd.exe /d /s /c "C:\npm\COPILOT.BAT -p "Bash(uv run:*)""'),
        (
            r"C:\Program Files\nodejs\claude.cmd",
            r'cmd.exe /d /s /c ""C:\Program Files\nodejs\claude.cmd" -p "Bash(uv run:*)""',
        ),
    ],
)
def test_launch_runs_cmd_shims_as_one_quoted_cmd_line(monkeypatch, exe, want):
    """/s makes cmd strip only the outer pair of quotes, so a quoted exe path (a space in it)
    and quoted arguments survive; a list would let cmd strip the wrong ones."""
    monkeypatch.setattr(llm, "WINDOWS", True)
    assert llm.launch_command([exe, "-p", "Bash(uv run:*)"]) == want


@pytest.mark.parametrize(
    ("exe", "prefix"),
    [
        (
            r"C:\npm\copilot.ps1",
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"],
        ),
        (r"C:\bin\claude.exe", []),
    ],
)
def test_launch_runs_other_windows_exes_as_a_list(monkeypatch, exe, prefix):
    monkeypatch.setattr(llm, "WINDOWS", True)
    assert llm.launch_command([exe, "-p"]) == [*prefix, exe, "-p"]


def test_launch_leaves_argv_alone_off_windows(monkeypatch):
    monkeypatch.setattr(llm, "WINDOWS", False)
    assert llm.launch_command(["/usr/bin/claude.cmd", "-p"]) == ["/usr/bin/claude.cmd", "-p"]


def test_child_env_hides_job_pipeline_settings_and_the_prompts_folder():
    env = agent.child_env(
        {
            "PATH": "/bin",
            "JOB_PIPELINE_DB": "/real/jobs.db",
            "JOB_PIPELINE_PREFS": "p",
            "PROMPTS_DIR": "d",
            "MY_JOB_PIPELINE_NOTE": "kept",
            "HOME": "/home/me",
            "ANTHROPIC_API_KEY": "sk-billed",
            "openrouter_api_key": "or-key",
            "CLAUDE_CODE_OAUTH_TOKEN": "the agent's own sign-in",
        }
    )
    assert env == {"PATH": "/bin", "MY_JOB_PIPELINE_NOTE": "kept", "HOME": "/home/me",
                   "CLAUDE_CODE_OAUTH_TOKEN": "the agent's own sign-in"}  # fmt: skip


def test_child_env_copies_os_environ_by_default(monkeypatch):
    monkeypatch.setenv("JOB_PIPELINE_DB", "/real/jobs.db")
    monkeypatch.setenv("AGENT_TEST_KEEP", "yes")
    env = agent.child_env()
    assert env["AGENT_TEST_KEEP"] == "yes"
    assert "JOB_PIPELINE_DB" not in env and "JOB_PIPELINE_PREFS" not in env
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
    print(json.dumps({"cwd": os.getcwd(), "db": os.environ.get("JOB_PIPELINE_DB"),
                      "prompts": os.environ.get("PROMPTS_DIR"), "keep": os.environ.get("KEEP")}))
"""


def test_run_headless_works_in_the_folder_with_job_pipeline_settings_hidden(
    monkeypatch, tmp_path, packet
):
    monkeypatch.setenv("JOB_PIPELINE_DB", str(tmp_path / "jobs.db"))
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


@contextlib.contextmanager
def send_once_up(ready: Path, send):
    """Call send() from another thread once `ready` exists (the stand-in agent is up), unless
    the block has already ended; yields the list the send time is appended to."""
    done, sent = threading.Event(), []

    def run():
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline and not done.is_set():
            time.sleep(0.05)
        if not done.is_set():
            sent.append(time.monotonic())
            send()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        yield sent
    finally:
        done.set()
        thread.join(15)


def test_run_headless_ctrl_c_mid_wait_kills_the_tree_promptly(tmp_path, packet, pid_dir):
    """On Windows one long wait can't be interrupted, so Ctrl+C would only land once the agent
    exited (its own process group ignores Ctrl+C, so it never would)."""
    assert threading.current_thread() is threading.main_thread()  # where signals land
    argv = [*script(tmp_path, "tree.py", TREE), str(pid_dir)]
    ctrl_c = lambda: signal.raise_signal(signal.SIGINT)  # noqa: E731
    with send_once_up(pid_dir / "grandchild.pid", ctrl_c) as sent:
        with pytest.raises(KeyboardInterrupt):
            agent.run_headless(argv, "Go.", packet, tmp_path / "logs", timeout=60)
    assert sent and time.monotonic() - sent[0] < 5
    pids = {f.stem: int(f.read_text()) for f in pid_dir.glob("*.pid")}
    assert set(pids) == {"parent", "spawned", "grandchild"}
    assert [role for role, pid in pids.items() if not wait_gone(pid)] == []


# What Claude Code does with each Bash command: run it detached, in a session of its own.
DETACHED = """
    import os, subprocess, sys, time
    from pathlib import Path
    pids = Path(sys.argv[1])
    (pids / "parent.pid").write_text(str(os.getpid()))
    sleeper = ("import os, sys, time; from pathlib import Path; os.setsid(); "
               "Path(sys.argv[1], 'detached.pid').write_text(str(os.getpid())); time.sleep(120)")
    subprocess.Popen([sys.executable, "-c", sleeper, str(pids)])
    time.sleep(120)
"""


@pytest.mark.skipif(os.name == "nt", reason="sessions and process groups are POSIX")
def test_run_headless_timeout_kills_a_descendant_in_a_session_of_its_own(tmp_path, packet, pid_dir):
    argv = [*script(tmp_path, "detached.py", DETACHED), str(pid_dir)]
    with send_once_up(pid_dir / "detached.pid", lambda: None):  # just wait till it's up
        res = agent.run_headless(argv, "Go.", packet, tmp_path / "logs", timeout=3)
    assert res.timed_out
    pids = {f.stem: int(f.read_text()) for f in pid_dir.glob("*.pid")}
    assert set(pids) == {"parent", "detached"}
    assert [role for role, pid in pids.items() if not wait_gone(pid)] == []


@pytest.mark.skipif(os.name == "nt", reason="SIGHUP and SIGTERM handling is POSIX-only")
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_run_headless_hangup_or_terminate_kills_the_tree_like_ctrl_c(
    tmp_path, packet, pid_dir, name
):
    """An SSH drop (SIGHUP) or a kill (SIGTERM) surfaces as KeyboardInterrupt, so the agent's
    tree dies and the caller's finally blocks (lock removal) run; the previous handler is back
    afterwards."""
    signum = getattr(signal, name)
    got = []

    def previous(sig, frame):  # stands in for whatever was there, and keeps pytest alive
        got.append(sig)

    old = signal.signal(signum, previous)
    try:
        argv = [*script(tmp_path, "tree.py", TREE), str(pid_dir)]
        with send_once_up(pid_dir / "grandchild.pid", lambda: os.kill(os.getpid(), signum)):
            with pytest.raises(KeyboardInterrupt):
                agent.run_headless(argv, "Go.", packet, tmp_path / "logs", timeout=20)
        assert signal.getsignal(signum) is previous and got == []
    finally:
        signal.signal(signum, signal.SIG_DFL if old is None else old)
    pids = {f.stem: int(f.read_text()) for f in pid_dir.glob("*.pid")}
    assert set(pids) == {"parent", "spawned", "grandchild"}
    assert [role for role, pid in pids.items() if not wait_gone(pid)] == []


NAP = """
    import os, sys, time
    from pathlib import Path
    Path(sys.argv[1], "agent.pid").write_text(str(os.getpid()))
    time.sleep(2)
"""


@pytest.mark.skipif(os.name == "nt", reason="SIGHUP handling is POSIX-only")
def test_run_headless_leaves_an_ignored_hangup_ignored(tmp_path, packet, pid_dir):
    """Under nohup the person asked for the run to outlive the terminal."""
    old = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        argv = [*script(tmp_path, "nap.py", NAP), str(pid_dir)]
        hangup = lambda: os.kill(os.getpid(), signal.SIGHUP)  # noqa: E731
        with send_once_up(pid_dir / "agent.pid", hangup) as sent:
            res = agent.run_headless(argv, "Go.", packet, tmp_path / "logs", timeout=60)
        assert sent and (res.returncode, res.timed_out) == (0, False)
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, signal.SIG_DFL if old is None else old)


@pytest.mark.skipif(os.name == "nt", reason="SIGHUP and SIGTERM handling is POSIX-only")
def test_hangup_interrupts_nest_and_give_back_the_handlers_they_found():
    """apply wraps its whole run in it, and run_headless wraps each wait in it again: leaving
    the inner block must keep the outer one's interrupt, and an ignored hangup stays ignored."""
    got = []

    def previous(sig, frame):  # stands in for whatever was there, and keeps pytest alive
        got.append(sig)

    old_term = signal.signal(signal.SIGTERM, previous)
    old_hup = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with pytest.raises(KeyboardInterrupt):
            with agent.hangup_interrupts():
                with agent.hangup_interrupts():
                    assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
                signal.raise_signal(signal.SIGTERM)  # after the inner block: still interrupts
        assert signal.getsignal(signal.SIGTERM) is previous and got == []
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL if old_term is None else old_term)
        signal.signal(signal.SIGHUP, signal.SIG_DFL if old_hup is None else old_hup)


def test_hangup_interrupts_do_nothing_off_the_main_thread():
    """Only the main thread may set signal handlers: elsewhere the block just runs."""
    ran = []

    def work():
        with agent.hangup_interrupts():
            ran.append(threading.current_thread().name)

    thread = threading.Thread(target=work, name="worker")
    thread.start()
    thread.join(10)
    assert ran == ["worker"]


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe shims are Windows-only")
def test_run_headless_runs_a_cmd_shim_from_a_folder_with_a_space(tmp_path, packet):
    """npm puts claude.cmd beside node, often under C:\\Program Files."""
    folder = tmp_path / "Program Files" / "nodejs"
    folder.mkdir(parents=True)
    shim = folder / "claude.cmd"
    shim.write_bytes(b"@echo off\r\necho %*\r\n")
    argv = [str(shim), "-p", "Bash(uv run --no-project:*)"]
    res = agent.run_headless(argv, "Go.", packet, tmp_path / "logs", timeout=60)
    assert (res.returncode, res.err) == (0, "")
    assert res.out.strip() == '-p "Bash(uv run --no-project:*)"'


# ---------------------------------------------------------------- _kill_tree off Windows (fakes)

# `ps -A -o pid=,ppid=`: the agent is 600; 601 and 602 are its Bash commands, 700 a converter
# one of them started; 800 and 900 belong to someone else.
PS = """\
    1     0
  500     1
  600   500
  601   600
  602   600
  700   601
  800     1
  900   800
 junk
"""


def test_descendants_walks_ppid_links_parents_first():
    assert agent._descendants(600, PS) == [601, 602, 700]
    assert agent._descendants(601, PS) == [700]
    assert agent._descendants(700, PS) == []
    assert agent._descendants(600, "") == []


class Reaped:
    pid = 600

    def __init__(self):
        self.waits = []

    def wait(self, timeout=None):
        self.waits.append(timeout)
        return -9


@pytest.fixture
def posix_kills(monkeypatch):
    """_kill_tree's POSIX branch with fake os calls (on any OS): every kill is recorded."""
    monkeypatch.setattr(agent, "WINDOWS", False)
    monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)
    # 601 kept the agent's group; 602 and 700 started sessions of their own; 100 is ours.
    groups = {601: 600, 602: 602, 700: 700}
    calls = []

    def getpgid(pid):
        if pid not in groups:
            raise ProcessLookupError(pid)
        return groups[pid]

    def send(kind):
        def kill(target, sig):
            calls.append((kind, target, sig))

        return kill

    monkeypatch.setattr(agent.os, "getpgid", getpgid, raising=False)
    monkeypatch.setattr(agent.os, "getpgrp", lambda: 100, raising=False)
    monkeypatch.setattr(agent.os, "killpg", send("killpg"), raising=False)
    monkeypatch.setattr(agent.os, "kill", send("kill"))
    return groups, calls


def test_kill_tree_on_posix_kills_every_descendant_and_its_group(monkeypatch, posix_kills):
    groups, calls = posix_kills
    groups[700] = 100  # can't happen across sessions, but never our own group
    monkeypatch.setattr(agent, "_process_table", lambda: PS)
    proc = Reaped()
    agent._kill_tree(proc)
    assert calls == [
        ("kill", 601, 9),
        ("killpg", 602, 9),
        ("kill", 602, 9),
        ("kill", 700, 9),
        ("killpg", 600, 9),  # the agent's own group, once, last
    ]
    assert proc.waits == [agent.KILL_WAIT]


def test_kill_tree_on_posix_skips_what_is_gone_or_not_ours(monkeypatch, posix_kills):
    groups, calls = posix_kills
    del groups[601]  # exited since the snapshot
    monkeypatch.setattr(agent, "_process_table", lambda: PS)

    def refuse(target, sig):
        raise PermissionError(target) if target == 602 else ProcessLookupError(target)

    def kill(target, sig):
        if target == 601:
            raise ProcessLookupError(target)
        calls.append(("kill", target, sig))

    monkeypatch.setattr(agent.os, "killpg", refuse, raising=False)
    monkeypatch.setattr(agent.os, "kill", kill)
    proc = Reaped()
    agent._kill_tree(proc)  # nothing raises
    assert calls == [("kill", 602, 9), ("kill", 700, 9)]
    assert proc.waits == [agent.KILL_WAIT]


def test_kill_tree_on_posix_without_ps_kills_the_agents_group(monkeypatch, posix_kills):
    _, calls = posix_kills
    monkeypatch.setattr(agent, "_process_table", lambda: None)
    agent._kill_tree(Reaped())
    assert calls == [("killpg", 600, 9)]


def test_process_table_is_none_without_a_working_ps(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("ps")

    monkeypatch.setattr(agent.subprocess, "run", missing)
    assert agent._process_table() is None
    failed = subprocess.CompletedProcess(["ps"], 1, stdout="", stderr="ps: bad option")
    monkeypatch.setattr(agent.subprocess, "run", lambda *a, **k: failed)
    assert agent._process_table() is None


class FakePopen:
    """Records how it was started and each wait's timeout; wait() raises the queued
    exceptions, then returns 0."""

    raises: list = []
    started: list = []

    def __init__(self, argv, **kwargs):
        self.argv, self.kwargs, self.pid, self.returncode = argv, kwargs, 4242, None
        self.waits = []
        FakePopen.started.append(self)

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if FakePopen.raises:
            raise FakePopen.raises.pop(0)
        self.returncode = 0
        return 0

    def poll(self):
        return self.returncode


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


@pytest.mark.parametrize("timeout", [None, 60])
def test_run_headless_waits_in_short_slices(monkeypatch, tmp_path, fake_popen, timeout):
    """One long wait on Windows is a single call Ctrl+C can't interrupt."""
    killed = []
    monkeypatch.setattr(agent, "_kill_tree", killed.append)
    fake_popen.raises = [subprocess.TimeoutExpired("claude", 0.25)] * 3
    res = agent.run_headless(["/bin/claude", "-p"], "Go.", tmp_path, tmp_path / "logs", timeout)
    (proc,) = fake_popen.started
    assert (res.returncode, res.timed_out, killed) == (0, False, [])
    assert len(proc.waits) == 4
    assert all(t is not None and 0 < t <= 1 for t in proc.waits)  # a second at most


# ---------------------------------------------------------------- run_interactive


SESSION = """
    import json, os
    from pathlib import Path
    seen = {"cwd": os.getcwd(), "db": os.environ.get("JOB_PIPELINE_DB")}
    Path("seen.json").write_text(json.dumps(seen))
    raise SystemExit(3)
"""


def test_run_interactive_returns_the_exit_code_from_the_folder(monkeypatch, tmp_path, packet):
    monkeypatch.setenv("JOB_PIPELINE_DB", str(tmp_path / "jobs.db"))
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


def test_on_an_accounts_own_key_the_agent_signs_in_with_it_alone():
    env = agent.child_env(
        {
            "PATH": "/bin",
            "JOB_PIPELINE_OWN_AI_KEY": "1",
            "JOB_PIPELINE_SECRET_KEY": "the server's secret",
            "ANTHROPIC_API_KEY": "sk-ant-own",
            "OPENAI_API_KEY": "",
            "CLAUDE_CODE_OAUTH_TOKEN": "the server's sign-in",
            "ANTHROPIC_AUTH_TOKEN": "",
        }
    )
    assert env == {"PATH": "/bin", "ANTHROPIC_API_KEY": "sk-ant-own"}


def test_on_an_accounts_own_key_only_the_claude_agent_runs():
    agent.check_own_key(agent.AgentSpec("claude"), {"JOB_PIPELINE_OWN_AI_KEY": "1"})
    agent.check_own_key(agent.AgentSpec("copilot"), {})
    with pytest.raises(agent.LLMError, match="claude"):
        agent.check_own_key(agent.AgentSpec("copilot"), {"JOB_PIPELINE_OWN_AI_KEY": "1"})
