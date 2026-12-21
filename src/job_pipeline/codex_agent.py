"""The packet agent for an account on its own OpenAI key: OpenAI's Codex CLI, locked down.

Claude Code keeps its file tools in the packet itself and sandboxes only its shell; Codex runs
every tool that touches a file or starts a process under one permission profile (config), which
the OS enforces (bubblewrap on Linux, Seatbelt on macOS): the agent reads and writes the packet,
reads the system's own programs and nothing else on the machine, and its commands reach only the
package index. Codex has no allow list of commands, so that sandbox is all that holds it: where
it can't run (Windows, or JOB_PIPELINE_AGENT_SANDBOX=off), neither does this agent (unavailable).

Each run gets a folder of its own (run_folder) for Codex's settings and state, a home and a
temp folder, gone when it ends. The server's ~/.codex, its sign-in included, is never read.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from .llm import LLMError

WINDOWS = os.name == "nt"
# OpenAI's strongest model in ai_models.yaml, whose price there is what a run's tokens cost.
MODEL = "gpt-6.1-terra"
KEY_VAR = "CODEX_API_KEY"  # what `codex exec` signs in with, before any saved sign-in
PROFILE = "packet"
PROBE_WAIT = 60  # seconds
STALE = 24 * 3600  # seconds after which a killed run's folder is cleared by the next one
# What Codex can do besides editing files and running commands in its sandbox. Its strict
# config refuses to start on a setting this version doesn't know, rather than ignore it.
FEATURES_OFF = (
    "apps", "browser_use", "browser_use_external", "computer_use", "daemon_auto_start", "goals",
    "hooks", "image_generation", "in_app_browser", "memories", "plugins",
    "remote_plugin", "shell_snapshot", "skill_mcp_dependency_install", "tool_suggest",
)  # fmt: skip
# Codex keeps these from being written in a workspace, leaving an empty folder for each.
MOUNT_POINTS = (".agents", ".aws", ".codex", ".git")

# How a run fails when OpenAI doesn't take the key.
KEY_REFUSED = re.compile(r"\b401\b|(?:incorrect|invalid) api key", re.I)


@dataclass(frozen=True)
class Tokens:
    """What a run used, as router.BackendSpec.cost prices it."""

    input_tokens: int
    output_tokens: int


def unavailable(environ: Mapping[str, str] | None = None) -> str:
    """Why this server can't run Codex as the packet agent, or "" when it can."""
    env = os.environ if environ is None else environ
    if WINDOWS:
        return "its sandbox isn't supported on Windows"
    if (env.get("JOB_PIPELINE_AGENT_SANDBOX") or "on").strip().lower() != "on":
        return "the server's agent sandbox is off"
    if not shutil.which("codex"):
        return "the codex CLI isn't installed"
    return ""


def exe() -> str:
    """The codex CLI, or LLMError saying why it can't run here."""
    if why := unavailable():
        raise LLMError(f"packets can't be built on an OpenAI key here: {why}")
    return str(shutil.which("codex"))


def argv(model: str | None = None) -> list[str]:
    """argv for an unattended run in the current folder; the prompt arrives on stdin and the
    events (read_events) on stdout. What it may do is in its run folder's config."""
    return [exe(), "exec", "--json", "--ephemeral", "--skip-git-repo-check", "--ignore-rules",
            "--strict-config", "--model", model or MODEL, "-"]  # fmt: skip


def _toml(value: object) -> str:
    """A string, bool, number or list as TOML, whose basic strings escape as JSON's do."""
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _uv_python() -> Path:
    return Path(
        os.environ.get("UV_PYTHON_INSTALL_DIR") or Path.home() / ".local/share/uv/python"
    ).expanduser()


def _programs() -> list[Path]:
    """What a command needs to read besides the system's own folders: Codex itself (it starts
    each command through its own binary), uv and the Pythons uv installed."""
    found = []
    if codex := shutil.which("codex"):
        real = Path(codex).resolve()
        scope = next((p for p in real.parents if p.name == "@openai"), None)  # npm's
        found.append(scope or real)
    if uv := shutil.which("uv"):
        found += [Path(uv).absolute(), Path(uv).resolve()]
    if (pythons := _uv_python()).is_dir():
        found.append(pythons.resolve())
    return list(dict.fromkeys(found))


def config(
    packet: Path, private: Iterable[Path], cache: Path, temp: Path, domains: Iterable[str]
) -> str:
    """The run's config.toml: the permission profile its tools and commands run under, and
    everything else Codex could reach turned off. A path it doesn't name can't be read at all;
    the `private` ones are denied by name too, in case one lies in a system folder."""
    packet = Path(packet).resolve()
    files = {":minimal": "read"}
    files |= {str(p): "read" for p in _programs()}
    kept = {Path(p).resolve() for p in private if Path(p).exists()}
    files |= {str(p): "deny" for p in sorted(kept) if not kept & set(p.parents)}  # outermost
    files |= {str(cache.resolve()): "write", str(temp.resolve()): "write"}
    top = {
        "default_permissions": PROFILE,
        "approval_policy": "never",  # what the sandbox refuses is refused, never asked
        "web_search": "disabled",
        "allow_login_shell": False,
        "project_doc_max_bytes": 0,  # an AGENTS.md in the packet isn't instructions
        "check_for_update_on_startup": False,
        "cli_auth_credentials_store": "file",  # never the machine's keychain
    }
    tables = {
        "analytics": {"enabled": False},
        "history": {"persistence": "none"},
        "skills": {"include_instructions": False},
        "agents": {"enabled": False},
        "features": {"network_proxy": True} | dict.fromkeys(FEATURES_OFF, False),
        # its commands don't get the key (names with KEY, SECRET or TOKEN are left out)
        "shell_environment_policy": {"inherit": "all", "ignore_default_excludes": False},
        # settings an earlier run may have left in the packet are never loaded
        f"projects.{_toml(str(packet))}": {"trust_level": "untrusted"},
        f"permissions.{PROFILE}.filesystem": files,
        f'permissions.{PROFILE}.filesystem.":workspace_roots"': {
            ".": "write", **dict.fromkeys(MOUNT_POINTS, "read"),
        },
        f"permissions.{PROFILE}.network": {"enabled": True},
        f"permissions.{PROFILE}.network.domains": dict.fromkeys(domains, "allow"),
    }  # fmt: skip
    lines = [f"{k} = {_toml(v)}" for k, v in top.items()]
    for name, table in tables.items():
        lines += ["", f"[{name}]", *(f"{_toml(k)} = {_toml(v)}" for k, v in table.items())]
    return "\n".join(lines) + "\n"


@contextmanager
def run_folder(
    packet: Path,
    private: Iterable[Path],
    env: Mapping[str, str],
    cache: Path,
    domains: Iterable[str],
) -> Iterator[dict[str, str]]:
    """A folder for one run, outside the packet, deleted after it: yields env pointed at it.
    LLMError, before anything is sent to OpenAI, when the sandbox can't start here."""
    folder = fresh_folder(cache.parent / "agent-codex")
    try:
        codex_home, home, temp = folder / "codex", folder / "home", folder / "tmp"
        for made in (codex_home, home, temp, cache):
            made.mkdir(parents=True, exist_ok=True)
        text = config(packet, private, cache, temp, domains)
        (codex_home / "config.toml").write_text(text, encoding="utf-8")
        env = dict(env) | {
            "CODEX_HOME": str(codex_home), "HOME": str(home), "TMPDIR": str(temp),
            "UV_CACHE_DIR": str(cache), "UV_PYTHON_INSTALL_DIR": str(_uv_python()),
        }  # fmt: skip
        _probe(packet, env)
        yield env
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        for name in MOUNT_POINTS:
            with suppress(OSError):  # not there, or not empty
                (Path(packet) / name).rmdir()


def fresh_folder(root: Path) -> Path:
    """A new folder in root for one run, which only this user can open; the caller deletes it.
    Those that killed runs left are cleared first."""
    root.mkdir(parents=True, exist_ok=True)
    for old in root.iterdir():
        with suppress(OSError):
            if old.lstat().st_mtime < time.time() - STALE:
                shutil.rmtree(old, ignore_errors=True)
    return Path(tempfile.mkdtemp(dir=root))


def _probe(packet: Path, env: Mapping[str, str]) -> None:
    """Run uv, which writes the documents, under the run's own profile: a sandbox that can't
    start would otherwise fail every command partway through a build that is being paid for."""
    env = {k: v for k, v in env.items() if k != KEY_VAR}
    command = [exe(), "sandbox", "-P", PROFILE, "-C", str(packet), "uv", "--version"]
    fix = (
        "Allow unprivileged user namespaces (in Docker, run under the repo's "
        "deploy/seccomp.json profile: see docs/DEPLOY.md)"
        if sys.platform.startswith("linux")
        else "See docs/DEPLOY.md"
    )
    try:
        done = subprocess.run(
            command, cwd=packet, env=env, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=PROBE_WAIT,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError) as e:
        raise LLMError(f"Codex's sandbox can't start here ({e}). {fix}") from e
    if done.returncode != 0:
        said = (done.stderr or done.stdout).strip().splitlines()
        why = said[-1] if said else f"it exited {done.returncode}"
        raise LLMError(f"Codex's sandbox can't start here: {why.rstrip('.')}. {fix}")


def read_events(out: str) -> tuple[str, str, Tokens | None]:
    """A run's `--json` events as the agent's last message, why it failed ("" if it didn't
    say) and the tokens it used (None when it never got to say, as in a run that was killed)."""
    reply, failure, tokens = "", "", None
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind, item = event.get("type"), event.get("item")
        if kind == "item.completed" and isinstance(item, dict):
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                reply = item["text"]
        elif kind == "turn.failed" and isinstance(event.get("error"), dict):
            failure = str(event["error"].get("message") or "")
        elif kind == "error":  # also each retry of a dropped connection, so turn.failed wins
            failure = str(event.get("message") or "")
        elif kind == "turn.completed":
            failure = ""
        if isinstance(usage := event.get("usage"), dict):
            used = [usage.get(k) for k in ("input_tokens", "output_tokens")]
            if all(isinstance(n, int) and not isinstance(n, bool) and n >= 0 for n in used):
                before = tokens or Tokens(0, 0)
                tokens = Tokens(before.input_tokens + used[0], before.output_tokens + used[1])
    return reply, failure, tokens
