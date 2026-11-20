"""Run a tool-enabled LLM CLI (Claude Code or Copilot) as a locked-down agent inside one folder."""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .llm import LLMError

WINDOWS = os.name == "nt"
AGENT_BACKENDS = ("claude", "copilot")
# Shell command prefixes the agent may run without asking: the user's document scripts and
# converters, and moving files around. Nothing whose job is fetching (curl, wget, git, pip) and
# no bare python. uv run/uvx can still install packages: the price of running those scripts.
SHELL_ALLOW = (
    "uv run",
    "uvx",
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
MODEL_RE = re.compile(r"\w[\w.:/\[\]-]*")  # e.g. opus, gpt-5.1-codex, claude-opus-4-6[1m]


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
    # The model lands in argv (through `cmd /c` on Windows), so it must not carry a flag or
    # shell syntax that would loosen the lockdown.
    if model and not MODEL_RE.fullmatch(model):
        raise LLMError(f"bad model name '{model}'")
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
    'uv run' becomes shell(uv:*)."""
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
    exe = _exe(spec.name)
    if spec.name == "copilot":
        return [exe, "-i", line, *_copilot_allow(), *_model(spec)]
    return [exe, line, "--restricted", "--strict-mcp-config", *_claude_allow(), *_model(spec)]


def _launch(argv: list[str]) -> list[str]:
    """npm installs Windows CLIs as .cmd/.ps1 shims, which can't be exec'd directly (mirrors
    llm.Backend.run)."""
    exe = argv[0].lower()
    if not WINDOWS or not exe.endswith((".cmd", ".bat", ".ps1")):
        return list(argv)
    if exe.endswith(".ps1"):
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", *argv]
    return ["cmd", "/c", *argv]


def child_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The agent's environment: ours minus JOB_SCAN_* and PROMPTS_DIR, so nothing points it at
    the real job database, prefs or prompt files outside its folder. (Case-insensitive, since
    Windows variable names are.)"""
    env = os.environ if environ is None else environ
    return {
        k: v
        for k, v in env.items()
        if not k.upper().startswith("JOB_SCAN_") and k.upper() != "PROMPTS_DIR"
    }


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
    process group/session so a timeout or Ctrl+C can kill everything it started.
    """
    log_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = log_dir / "prompt.md"
    out_path, err_path = log_dir / "agent.out.log", log_dir / "agent.err.log"
    prompt_path.write_text(prompt, encoding="utf-8", newline="")
    timed_out = False
    with prompt_path.open("rb") as stdin, out_path.open("wb") as out, err_path.open("wb") as err:
        proc = subprocess.Popen(
            _launch(argv),
            cwd=cwd,
            env=child_env() if env is None else dict(env),
            stdin=stdin,
            stdout=out,
            stderr=err,
            **_own_group(),
        )
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(proc)
        except KeyboardInterrupt:
            _kill_tree(proc)
            raise
    return RunResult(proc.returncode, timed_out, _read(out_path), _read(err_path))


def _own_group() -> dict:
    if WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill the agent and everything it started, then reap it (bounded)."""
    if WINDOWS:
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        except OSError:
            pass
        proc.kill()  # no-op if taskkill got it; covers a missing taskkill
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # start_new_session made its pid the group id
        except ProcessLookupError:
            pass
    try:
        proc.wait(KILL_WAIT)
    except subprocess.TimeoutExpired:
        pass


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def run_interactive(argv: list[str], cwd: Path, env: Mapping[str, str] | None = None) -> int:
    """Hand the terminal to an agent session in `cwd` until the person quits; its exit code.

    No redirection, process group or timeout: the CLI must own the console (on POSIX a
    process outside the foreground group can't read the terminal). That means Ctrl+C reaches
    us as well as the agent, which uses it to interrupt its current turn, so we keep waiting
    instead of dying and leaving the session orphaned.
    """
    proc = subprocess.Popen(_launch(argv), cwd=cwd, env=child_env() if env is None else dict(env))
    while True:
        try:
            return proc.wait()
        except KeyboardInterrupt:
            continue
