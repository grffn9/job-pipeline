"""Run a tool-enabled LLM CLI (Claude Code or Copilot) as a locked-down agent inside one folder."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .llm import API_KEY_VARS, LLMError, check_model, launch_command, own_keys

WINDOWS = os.name == "nt"
AGENT_BACKENDS = ("claude", "copilot")
# Shell command prefixes the agent may run without asking: its document scripts (only as the
# run note spells them, `uv run --no-project --with <pkg> python <script>`), Word export through
# PowerShell, LibreOffice, and moving files around. Nothing whose job is fetching (curl, wget,
# git, pip), no uvx and no bare python. This narrows accidents, not a determined attacker: uv run
# installs packages and runs any script, and PowerShell runs anything.
SHELL_ALLOW = (
    "uv run --no-project",
    "powershell",
    "pwsh",
    "soffice",
    "libreoffice",
    "ls",
    "mkdir",
    "mv",
    "cp",
)
CLAUDE_TOOLS = "Read,Write,Edit,Bash,Glob,Grep"  # no WebFetch/WebSearch, no subagents
LINE_UNSAFE = '"%^&|<>'
LINE_LIMIT = 2000
KILL_WAIT = 10  # seconds to wait for a killed agent to be reaped
WAIT_SLICE = 0.25  # seconds per wait on the agent, so Ctrl+C lands between them


@dataclass(frozen=True)
class AgentSpec:
    name: str  # claude | copilot
    model: str | None = None


def parse(spec: str, model: str | None = None) -> AgentSpec:
    """'claude', 'copilot' or 'claude:opus' -> AgentSpec; the spec's own model beats --model.

    Unlike scan's --llm there is no fallback chain: an agent that edits files must be one
    whose tool permissions we know how to lock down.
    """
    name, _, m = spec.strip().partition(":")
    if name not in AGENT_BACKENDS or "," in spec:
        raise LLMError(f"apply runs claude or copilot, not '{spec}'")
    model = m or model
    check_model(model)  # a flag or shell syntax here would loosen the lockdown
    return AgentSpec(name, model)


def _exe(name: str) -> str:
    exe = shutil.which(name)
    if not exe:
        raise LLMError(f"'{name}' CLI not found on PATH")
    return exe


def _claude_allow() -> list[str]:
    """Claude Code's tool set and allow rules; anything not allowed is denied or asked."""
    shells = [f"Bash({c}:*)" for c in SHELL_ALLOW]
    return ["--tools", CLAUDE_TOOLS, "--allowedTools", "Read", "Write", "Edit", "Glob", "Grep",
            *shells]  # fmt: skip


def _copilot_allow() -> list[str]:
    """Copilot's lockdown flags. Its shell rules match a command's first word only, so
    'uv run --no-project' becomes shell(uv:*)."""
    shells = dict.fromkeys(c.split()[0] for c in SHELL_ALLOW)
    return ["--no-custom-instructions", "--disable-builtin-mcps", "--disallow-temp-dir",
            "--deny-tool=url", "--allow-tool=write",
            *[f"--allow-tool=shell({c}:*)" for c in shells]]  # fmt: skip


def _model(spec: AgentSpec) -> list[str]:
    return ["--model", spec.model] if spec.model else []


def headless_argv(spec: AgentSpec) -> list[str]:
    """argv for an unattended run; the prompt arrives on stdin.

    Claude: --restricted and --strict-mcp-config keep the user's settings, hooks and MCP
    servers out, and dontAsk denies anything off the allow list instead of waiting for an
    answer. Copilot support is experimental: its flags are less proven than Claude's.
    """
    check_own_key(spec)
    exe = _exe(spec.name)
    if spec.name == "copilot":
        return [exe, "-s", "--no-ask-user", *_copilot_allow(), *_model(spec)]
    return [exe, "-p", "--output-format", "text", "--no-session-persistence", "--restricted",
            "--strict-mcp-config", "--permission-mode", "dontAsk", *_claude_allow(),
            *_model(spec)]  # fmt: skip


def _check_line(line: str) -> None:
    """An npm-installed CLI on Windows runs through `cmd /c`, which treats these characters
    as syntax even inside quotes, so the opening line must avoid them (and stay one line, and
    not look like a flag)."""
    bad = sorted(set(line) & set(LINE_UNSAFE))
    if "\n" in line or "\r" in line or bad or line.startswith("-") or len(line) > LINE_LIMIT:
        raise ValueError(
            f"interactive opening line must be one line of at most {LINE_LIMIT} chars, not "
            f"start with '-', and avoid {LINE_UNSAFE}" + (f" (found {''.join(bad)})" if bad else "")
        )


def interactive_argv(spec: AgentSpec, line: str) -> list[str]:
    """argv for a session the person drives, opened with `line` as the first message.

    Same tools and allow list as headless, but no dontAsk, so the person can approve anything
    else. The line goes right after the exe because --allowedTools takes every value after it.
    """
    _check_line(line)
    check_own_key(spec)
    exe = _exe(spec.name)
    if spec.name == "copilot":
        return [exe, "-i", line, *_copilot_allow(), *_model(spec)]
    return [exe, line, "--restricted", "--strict-mcp-config", *_claude_allow(), *_model(spec)]


# The server's own Claude sign-ins, which an agent on a ui account's own key never gets.
SERVER_SIGN_INS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN")


def child_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The agent's environment: ours minus JOB_PIPELINE_* and PROMPTS_DIR, so nothing points it at
    the real job database, prefs or prompt files outside its folder, and minus the AI API keys:
    the agent runs on its own sign-in (CLAUDE_CODE_OAUTH_TOKEN in the container), never billing
    a key, and a posting it reads can't talk it into handing one out. (Case-insensitive, since
    Windows variable names are.)

    A run on a ui account's own key (llm.OWN_KEY_VAR) is the exception: the agent signs in with
    that key, the one thing it can hand out being the account's own, and gets none of the
    server's sign-ins. The key reaches it only here, never as a file in its folder."""
    env = os.environ if environ is None else environ
    own = own_keys(env)
    drop = set(API_KEY_VARS) - set(own or ())
    if own is not None:
        drop |= set(SERVER_SIGN_INS)
    return {
        k: v
        for k, v in env.items()
        if not k.upper().startswith("JOB_PIPELINE_")
        and k.upper() != "PROMPTS_DIR"
        and k.upper() not in drop
        and (own is None or v.strip())
    }


def check_own_key(spec: AgentSpec, environ: Mapping[str, str] | None = None) -> None:
    """On a ui account's own key only Claude Code runs: Copilot would sign in as the server."""
    if own_keys(environ) is not None and spec.name != "claude":
        raise LLMError(f"apply on your own AI key runs claude, not {spec.name}")


@dataclass
class RunResult:
    returncode: int | None  # None if the process couldn't be reaped even after a kill
    timed_out: bool
    out: str
    err: str


def run_headless(
    argv: list[str],
    prompt: str,
    cwd: Path,
    log_dir: Path,
    timeout: float | None,
    env: Mapping[str, str] | None = None,
) -> RunResult:
    """Run an agent in `cwd` with `prompt` on stdin, logging prompt, stdout and stderr to
    files in `log_dir`.

    Every stream is a file, never a pipe: a grandchild the agent leaves running (a stuck
    converter, say) would keep a pipe open and block us forever. The agent gets its own
    process group/session so a timeout or Ctrl+C (or, on POSIX, a hangup or SIGTERM) can kill
    everything it started.
    """
    log_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = log_dir / "prompt.md"
    out_path, err_path = log_dir / "agent.out.log", log_dir / "agent.err.log"
    prompt_path.write_text(prompt, encoding="utf-8", newline="")
    with prompt_path.open("rb") as stdin, out_path.open("wb") as out, err_path.open("wb") as err:
        proc = subprocess.Popen(
            launch_command(argv),
            cwd=cwd,
            env=child_env() if env is None else dict(env),
            stdin=stdin,
            stdout=out,
            stderr=err,
            **_own_group(),
        )
        try:
            with hangup_interrupts():  # also when the caller holds them already
                timed_out = _wait(proc, timeout)
        except KeyboardInterrupt:
            _kill_tree(proc)
            raise
        if timed_out:
            _kill_tree(proc)
    return RunResult(proc.returncode, timed_out, _read(out_path), _read(err_path))


def _wait(proc: subprocess.Popen, timeout: float | None) -> bool:
    """Wait for the agent to exit (no deadline if `timeout` is None); True if it timed out.

    Waits in short slices: on Windows one long wait is a single call Ctrl+C can't interrupt,
    so it would only land once the agent exited, and the agent's own process group ignores
    Ctrl+C.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        left = WAIT_SLICE if deadline is None else min(WAIT_SLICE, deadline - time.monotonic())
        if left <= 0:
            return proc.poll() is None
        try:
            proc.wait(left)
            return False
        except subprocess.TimeoutExpired:
            pass


def _interrupt(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


@contextmanager
def hangup_interrupts() -> Iterator[None]:
    """On POSIX, make SIGHUP (an SSH drop) and SIGTERM raise KeyboardInterrupt for the block.

    The agent runs in a session of its own, so a hangup never reaches it: dying of the signal
    would leave it running and skip callers' finally blocks (lock removal). apply holds this
    for its whole run, since a signal while a posting is read or between runs would skip them
    too. Blocks nest, each giving back the handlers it found. A signal already ignored (nohup)
    stays ignored, and only the main thread may set handlers (elsewhere this does nothing).
    """
    if WINDOWS or threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {}
    try:
        for sig in (signal.SIGHUP, signal.SIGTERM):
            handler = signal.getsignal(sig)
            if handler != signal.SIG_IGN:
                previous[sig] = handler
                signal.signal(sig, _interrupt)
        yield
    finally:
        for sig, handler in previous.items():  # None: set outside Python, so the default
            signal.signal(sig, signal.SIG_DFL if handler is None else handler)


def _own_group() -> dict:
    if WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill the agent and everything it started, then reap it (bounded)."""
    if WINDOWS:
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=KILL_WAIT,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            proc.kill()  # no-op if taskkill got it; covers a missing or interrupted taskkill
    else:
        _kill_posix_tree(proc.pid)
    try:
        proc.wait(KILL_WAIT)
    except subprocess.TimeoutExpired:
        pass


def _kill_posix_tree(pid: int) -> None:
    """SIGKILL every descendant of the agent and each one's process group, then the agent's.

    Claude Code runs each Bash command detached, in a session of its own, so the agent's group
    alone misses them: descendants are found by parent pid from a ps snapshot taken before
    anything dies. Without ps, only the agent's group.
    """
    ours = os.getpgrp()
    done = {ours, pid}  # pid: start_new_session made it the agent's group id, killed last
    for child in _descendants(pid, _process_table() or ""):
        try:
            group = os.getpgid(child)
        except (ProcessLookupError, PermissionError):
            group = ours
        if group not in done:
            done.add(group)
            _sigkill(os.killpg, group)
        _sigkill(os.kill, child)
    _sigkill(os.killpg, pid)


def _sigkill(send: Callable[[int, int], None], target: int) -> None:
    """send(target, SIGKILL), ignoring a target that is gone or not ours to kill."""
    try:
        send(target, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _process_table() -> str | None:
    """`ps -A -o pid=,ppid=` output (macOS and Linux), or None without a working ps."""
    try:
        done = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=KILL_WAIT
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _descendants(pid: int, table: str) -> list[int]:
    """Pids below `pid` in a `pid ppid` table, parents before their children."""
    children: dict[int, list[int]] = {}
    for line in table.splitlines():
        fields = line.split()
        if len(fields) == 2 and all(f.isdigit() for f in fields):
            children.setdefault(int(fields[1]), []).append(int(fields[0]))
    tree, seen = [pid], {pid}
    for parent in tree:  # grows while we walk it: breadth first
        for child in children.get(parent, ()):
            if child not in seen:
                seen.add(child)
                tree.append(child)
    return tree[1:]


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def run_interactive(argv: list[str], cwd: Path, env: Mapping[str, str] | None = None) -> int:
    """Hand the terminal to an agent session in `cwd` until the person quits; its exit code.

    No redirection, process group or timeout: the CLI must own the console (on POSIX a
    process outside the foreground group can't read the terminal). That means Ctrl+C reaches
    us as well as the agent, which uses it to interrupt its current turn, so we keep waiting
    instead of dying and leaving the session orphaned.
    """
    proc = subprocess.Popen(
        launch_command(argv), cwd=cwd, env=child_env() if env is None else dict(env)
    )
    while True:
        try:
            return proc.wait()
        except KeyboardInterrupt:
            continue
