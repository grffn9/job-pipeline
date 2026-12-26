"""Run a tool-enabled LLM CLI (Claude Code, Copilot, Codex) as a locked-down agent in one folder.

The agent on the server owner's own plans starts no CLI here: see plans_agent.py. Gemini CLI is
started by gemini_agent.py, with none of its own tools."""

from __future__ import annotations

import json
import math
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Set
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from . import agent_sandbox, codex_agent, redact
from .llm import (
    API_KEY_VARS,
    CLAUDE_VAR_PREFIXES,
    OPENROUTER_ANTHROPIC_URL,
    OWN_AGENT_VAR,
    LLMError,
    check_model,
    launch_command,
    own_keys,
)

WINDOWS = os.name == "nt"
LINUX = sys.platform.startswith("linux")
# codex: only on an account's OpenAI key; gemini: only on its Gemini key (gemini_agent); plans:
# only on the owner's own plans (plans_agent)
AGENT_BACKENDS = ("claude", "copilot", "codex", "gemini", "plans")
# Shell command prefixes the agent may run without asking: its document scripts (only as the
# run note spells them, `uv run --no-project --with <pkg> python <script>`) and moving files
# around. No PowerShell or LibreOffice: job-pipeline renders the PDF for the one-page check
# itself (pages.py). Nothing whose job is fetching (curl, wget, git, pip), no uvx and no bare
# python. This narrows accidents, not a determined attacker: uv run installs packages and runs
# any script. What backs it up is the allowlisted environment (child_env) and, on macOS and
# Linux, the OS sandbox (sandbox_settings, and copilot_sandbox for copilot).
SHELL_ALLOW = (
    "uv run --no-project",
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
    name: str  # claude | copilot | codex | gemini | plans
    model: str | None = None


def parse(spec: str, model: str | None = None) -> AgentSpec:
    """'claude', 'copilot' or 'claude:opus' -> AgentSpec; the spec's own model beats --model.

    Unlike scan's --llm there is no fallback chain: an agent that edits files must be one
    whose tool permissions we know how to lock down.
    """
    name, _, m = spec.strip().partition(":")
    if name not in AGENT_BACKENDS or "," in spec:
        raise LLMError(
            "apply runs claude or copilot, or on an account's own AI codex, gemini or plans, "
            f"not '{spec}'"
        )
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


def headless_argv(
    spec: AgentSpec,
    packet: Path | None = None,
    private: Iterable[Path] = (),
    home: Path | None = None,
) -> list[str]:
    """argv for an unattended run in `packet`; the prompt arrives on stdin.

    Claude: --restricted and --strict-mcp-config keep the user's settings, hooks and MCP
    servers out, and dontAsk denies anything off the allow list instead of waiting for an
    answer; its reply comes as JSON, with what the run cost (read_result). Where its shell is
    sandboxed, it can't read the `private` paths except `packet` (sandbox_settings). Copilot has
    no sandbox of its own, so there it runs whole inside one (copilot_sandbox), keeping its own
    files in `home` when the run has one (own_home). Its support is
    experimental: its flags are less proven than Claude's. Codex: what it may do is in the config
    its run_folder writes (codex_agent).
    """
    check_own_key(spec)
    if spec.name == "plans":
        raise LLMError("your plans' agent isn't a CLI this server starts")  # plans_agent.run
    if spec.name == "gemini":
        raise LLMError("gemini starts only with its run's own settings")  # gemini_agent.run
    if spec.name == "codex":
        return codex_agent.argv(spec.model)
    exe = _exe(spec.name)
    if spec.name == "copilot":
        return [*copilot_sandbox(packet, private, home), exe, "-s", "--no-ask-user",
                *_copilot_allow(), *_model(spec)]  # fmt: skip
    return [exe, "-p", "--output-format", "json", "--no-session-persistence", "--restricted",
            "--strict-mcp-config", "--permission-mode", "dontAsk",
            *_sandbox(spec, packet, private), *_claude_allow(), *_model(spec)]  # fmt: skip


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
    if spec.name in ("codex", "gemini", "plans"):  # confined only in an unattended run
        raise LLMError(f"--interactive runs claude or copilot, not {spec.name}")
    exe = _exe(spec.name)
    if spec.name == "copilot":
        return [exe, "-i", line, *_copilot_allow(), *_model(spec)]
    return [exe, line, "--restricted", "--strict-mcp-config", *_claude_allow(), *_model(spec)]


# The only variables an agent gets (names compared upper-case, as Windows does): what the OS,
# Node, uv and a visible browser need to run, the proxy and CA settings that let
# the CLI reach its API, and below, the CLI's own sign-in. Everything else stays out, such as
# GH_TOKEN, AWS_* or a DATABASE_URL, which a posting written to steer the agent could ask for.
ENV_ALLOW = frozenset(
    {
        # POSIX
        "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TERM", "COLORTERM", "TZ", "LANG",
        "LANGUAGE",
        # Windows
        "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP",
        "USERPROFILE", "USERNAME", "USERDOMAIN", "COMPUTERNAME", "HOMEDRIVE", "HOMEPATH",
        "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "ALLUSERSPROFILE", "PUBLIC", "PROGRAMFILES",
        "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)",
        "COMMONPROGRAMW6432", "PSMODULEPATH", "OS", "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER",
        # Network: a proxy and its certificates, which the CLI needs to reach its API
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS",
        "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
        # A visible browser (--agent-fill) and per-user config folders
        "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "PLAYWRIGHT_BROWSERS_PATH",
        # uv's own settings (not its publish token or index passwords)
        "UV_CACHE_DIR", "UV_PYTHON", "UV_PYTHON_INSTALL_DIR", "UV_LINK_MODE", "UV_NATIVE_TLS",
        "UV_INDEX_URL", "UV_DEFAULT_INDEX", "UV_OFFLINE",
    }
)  # fmt: skip
ENV_ALLOW_PREFIXES = ("LC_",)
# Each CLI's own configuration and sign-in. Claude's API keys are left to child_env's key rules;
# on Bedrock or Vertex the agent can't sign in, since cloud credentials never reach it.
CLAUDE_ENV = frozenset({"CLAUDE_CONFIG_DIR", "DISABLE_AUTOUPDATER", "DISABLE_TELEMETRY",
                        "DISABLE_ERROR_REPORTING"})  # fmt: skip
CLAUDE_ENV_PREFIXES = ("CLAUDE_CODE_", "ANTHROPIC_")
# On a ui account's own AI, all the agent gets of those: the settings that hold no sign-in, address,
# provider or model of the server's (_own_claude_env adds the account's own sign-in). A list of what
# may pass, not of what may not, since Claude Code gains variables with most releases.
OWN_CLAUDE_ENV = CLAUDE_ENV | {
    "CLAUDE_CODE_GIT_BASH_PATH", "CLAUDE_CODE_SHELL", "CLAUDE_CODE_TMPDIR",
    "CLAUDE_CODE_CERT_STORE", "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", "CLAUDE_CODE_EFFORT_LEVEL",
}  # fmt: skip
OWN_CLAUDE_ENV_PREFIXES = ("CLAUDE_CODE_DISABLE_", "CLAUDE_CODE_MAX_")
# What accounts.Credential.environ sets for an agent that signs in through OpenRouter.
OPENROUTER_CLAUDE_ENV = frozenset({"ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                                   "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
                                   "ANTHROPIC_DEFAULT_HAIKU_MODEL"})  # fmt: skip
COPILOT_ENV = frozenset({"GH_HOST"})
COPILOT_ENV_PREFIXES = ("COPILOT_",)
# Copilot signs in with the first of these that is set; the agent gets that one alone.
COPILOT_TOKENS = ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")


def _allowed(name: str, backend: str) -> bool:
    if name in ENV_ALLOW or name.startswith(ENV_ALLOW_PREFIXES):
        return True
    if backend == "copilot":
        return name in COPILOT_ENV or name.startswith(COPILOT_ENV_PREFIXES)
    if backend in ("codex", "gemini"):  # their key and folders are set for each run
        return False
    return name in CLAUDE_ENV or name.startswith(CLAUDE_ENV_PREFIXES)


def _own_claude_env(name: str, sign_in: Set[str]) -> bool:
    """Whether a run on an account's own AI passes this variable to its agent: any but Claude
    Code's own, and of those the harmless ones and what the account signs in with (sign_in)."""
    return (
        not name.startswith(CLAUDE_VAR_PREFIXES)
        or name in OWN_CLAUDE_ENV
        or name.startswith(OWN_CLAUDE_ENV_PREFIXES)
        or name in sign_in
    )


def _copilot_token(env: Mapping[str, str]) -> str | None:
    """The name of the token variable copilot itself would pick, None with none set."""
    return next((t for t in COPILOT_TOKENS if any(k.upper() == t for k in env)), None)


def child_env(environ: Mapping[str, str] | None = None, backend: str = "claude") -> dict[str, str]:
    """The agent's environment, built from an allowlist (ENV_ALLOW and the `backend` CLI's own
    variables): nothing points it at the real job database, prefs or prompt files outside its
    folder, and no token it doesn't sign in with reaches it. Names compare case-insensitively,
    since Windows variable names are, and keep their own spelling.

    It never gets the AI API keys: the agent runs on its CLI's sign-in (CLAUDE_CODE_OAUTH_TOKEN
    in the container), never billing a key, and a posting it reads can't talk it into handing
    one out. A run on a ui account's own keys (llm.OWN_KEY_VAR) is the exception: the agent signs
    in with the account's Anthropic key, or through OpenRouter with its OpenRouter key as
    ANTHROPIC_AUTH_TOKEN (on_openrouter), the one thing it can hand out being the account's
    own, and gets none of the server's Claude settings that sign in, add headers or pick an
    address, provider or model (OWN_CLAUDE_ENV), nor the account's other keys. The key reaches
    it only here, never as a file in its folder. Codex gets the account's OpenAI key alone, as
    CODEX_API_KEY, and Gemini CLI its Gemini key alone; neither gets anything to sign in with off
    the account's own keys.

    Where the agent runs sandboxed (sandbox_mode), uv caches in the agent's own folder
    (agent_uv_cache), the one place outside the packet the sandbox lets it write. Copilot's
    sandbox also lets it write copilot's own folder, so its package cache goes there. On macOS
    claude's uv checks PyPI with the certificates it ships with (or SSL_CERT_FILE's): the
    sandbox keeps the system's from it."""
    env = os.environ if environ is None else environ
    own = own_keys(env)
    drop = set(API_KEY_VARS)
    via_openrouter = own is not None and on_openrouter(env)
    keep_blank = {"ANTHROPIC_API_KEY"} if via_openrouter else set()
    if own is not None:
        drop -= {"ANTHROPIC_API_KEY"}  # the account's own: its other keys never reach the agent
    sign_in = {"ANTHROPIC_API_KEY"} | (OPENROUTER_CLAUDE_ENV if via_openrouter else set())
    if own_agent(env) == "claude":  # its Claude plan, in CLAUDE_CONFIG_DIR: no key wins
        sign_in = set()
    if backend == "copilot":
        token = _copilot_token(env)
        allowed = {token} if token else set()
    else:
        allowed = set()
    out = {
        k: v
        for k, v in env.items()
        if (_allowed(k.upper(), backend) or k.upper() in allowed)
        and k.upper() not in drop
        and (own is None or v.strip() or k.upper() in keep_blank)
        and (own is None or _own_claude_env(k.upper(), sign_in))
    }
    if backend in ("claude", "copilot") and sandbox_mode(env) != "off":
        own_places = {"UV_CACHE_DIR": str(agent_uv_cache())}
        if backend == "copilot":
            out.pop("COPILOT_PKG_CACHE_HOME", None)  # it would win over the one set here
            own_places["COPILOT_CACHE_HOME"] = str(copilot_home(env))
        elif not LINUX:  # Claude Code's sandbox refuses the macOS service that checks certificates
            own_places["UV_SYSTEM_CERTS"] = "0"
        out = {k: v for k, v in out.items() if k.upper() not in own_places} | own_places
    if backend == "codex" and own is not None and own.get("OPENAI_API_KEY"):
        out[codex_agent.KEY_VAR] = own["OPENAI_API_KEY"]
    if backend == "gemini" and own is not None and own.get("GEMINI_API_KEY"):
        out["GEMINI_API_KEY"] = own["GEMINI_API_KEY"]
    return out


@contextmanager
def own_home(spec: AgentSpec) -> Iterator[Path | None]:
    """A copilot folder for one run on a ui account's own Copilot plan, deleted after it; None for
    any other run. Copilot keeps its sessions (the prompt and the files it read), settings and
    hooks there, so accounts sharing the server's could read or steer one another's runs."""
    if spec.name != "copilot" or own_keys() is None:
        yield None
        return
    folder = codex_agent.fresh_folder(agent_uv_cache().parent / "agent-copilot")
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@contextmanager
def run_env(
    spec: AgentSpec, packet: Path, private: Iterable[Path] = (), home: Path | None = None
) -> Iterator[dict[str, str]]:
    """The environment for one headless run in `packet`: child_env, with copilot's folder at
    `home` (own_home) if there is one, and for Codex the run's own folder, whose config confines
    it to the packet (codex_agent.run_folder)."""
    env = child_env(backend=spec.name)
    if home is not None:
        own = {"COPILOT_HOME": str(home), "COPILOT_CACHE_HOME": str(home)}
        env = {k: v for k, v in env.items() if k.upper() not in own} | own
    if spec.name != "codex":
        yield env
        return
    with codex_agent.run_folder(packet, private, env, agent_uv_cache(), SANDBOX_DOMAINS) as env:
        yield env


# ---------------------------------------------------------------- sandbox (macOS and Linux)

SANDBOX_VAR = "JOB_PIPELINE_AGENT_SANDBOX"
SANDBOX_MODES = ("on", "off")
# The sandboxed shell reaches only the package index, for `uv run --with <package>`.
SANDBOX_DOMAINS = ("pypi.org", "files.pythonhosted.org")
# Credential stores a sandboxed command can't read (the file tools are confined to the folder
# by --restricted already).
SANDBOX_DENY_READ = ("~/.ssh", "~/.aws", "~/.azure", "~/.config/gcloud", "~/.config/gh",
                     "~/.netrc", "~/.git-credentials", "~/.gnupg", "~/.docker", "~/.kube",
                     "~/.pypirc", "~/.npmrc")  # fmt: skip


# The agents' sign-ins and sessions: OTHER_AGENTS is hidden from copilot, which needs its own
# folder, and with that one too from claude's shell. Claude Code reads its own outside its sandbox.
OTHER_AGENTS = ("~/.claude", "~/.claude.json", "~/.codex", "~/.gemini")
CLAUDE_DENY_READ = (*OTHER_AGENTS, "~/.copilot")


def sandbox_mode(environ: Mapping[str, str] | None = None) -> str:
    """'on' or 'off': whether the headless claude agent's shell, or the whole headless copilot,
    runs in the OS sandbox.

    Claude Code's sandbox (Seatbelt on macOS, bubblewrap and socat on Linux) has no native
    Windows support, so there it is always 'off'. Elsewhere JOB_PIPELINE_AGENT_SANDBOX picks,
    'on' by default; anything but 'on' or 'off' is an error, so a typo never quietly runs the
    agent unsandboxed."""
    if WINDOWS:
        return "off"
    env = os.environ if environ is None else environ
    mode = (env.get(SANDBOX_VAR) or "on").strip().lower() or "on"
    if mode not in SANDBOX_MODES:
        raise LLMError(f"{SANDBOX_VAR} must be one of {', '.join(SANDBOX_MODES)}, not '{mode}'")
    return mode


def agent_uv_cache() -> Path:
    """uv's cache for sandboxed agents: their own, so a package one downloads (or plants)
    never reaches the person's own uv runs. Its real path: a link on the way (~/.cache kept on
    another disk) may not be there in the sandbox (_rebuilt)."""
    return (Path.home() / ".cache" / "job-pipeline" / "agent-uv").resolve()


def _claude_home() -> list[str]:
    """CLAUDE_CONFIG_DIR, where Claude Code then keeps its sign-in and sessions, if it is set. Not
    one that holds the home folder: without that no command could run."""
    folder = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if not folder or Path.home().resolve().is_relative_to(real := Path(folder).resolve()):
        return []
    return [str(real)]


def _rebuilt(denied: Iterable[str], writable: Iterable[Path]) -> tuple[list[str], list[str]]:
    """agent_sandbox.rebuilt for Claude Code's sandbox on Linux: the folders to deny and what to
    allow again, folders and plain files. It can't put a link back, and allowing one would allow
    what it leads to, so what a link leads to is found there only by its real path."""
    if temp := os.environ.get("CLAUDE_CODE_TMPDIR", "").strip():
        writable = (*writable, Path(temp))
    folders, shown = agent_sandbox.rebuilt(map(Path, denied), writable)
    shown = [p for p in shown if not p.is_symlink() and (p.is_dir() or p.is_file())]
    return [str(p) for p in folders], [str(p) for p in shown]


def sandbox_settings(packet: Path | None = None, private: Iterable[Path] = ()) -> dict:
    """Claude Code settings (passed with --settings) that run every shell command the agent
    starts, and their children, in the OS sandbox: writes only to the working folder (the
    packet), its temp folder and its own uv cache, network only to SANDBOX_DOMAINS, no reads of
    common credential stores, the agents' folders (Claude Code's own too), other runs'
    folders (beside the uv cache) or the `private` paths (apply.private_roots: every account's
    files, the packets, the project's .env and the server's own database, runs, prefs and
    applicant files), and no retrying a command outside it. The uv cache and the run's
    own `packet` are read again with allowRead, which wins inside a denied
    folder. failIfUnavailable makes Claude Code refuse to start where the sandbox can't run,
    rather than run without it.

    On Linux the folders that hold a denied file are denied too and the rest of what is in them
    allowed again (_rebuilt), so that a file replaced during the run stays hidden. Seatbelt goes by
    path, so on macOS it does anyway, and there an allowed folder would show the denied ones in it.

    Paths are made absolute: Claude Code reads a relative one against its settings file."""
    cache = agent_uv_cache()
    cache.mkdir(parents=True, exist_ok=True)  # a write path must exist to be bound in
    files: dict[str, list[str]] = {
        "allowWrite": [str(cache)],
        "denyRead": [*SANDBOX_DENY_READ, *CLAUDE_DENY_READ, *_claude_home(), str(cache.parent),
                     *(str(Path(p).resolve()) for p in private)],
        "allowRead": [str(cache)],
    }  # fmt: skip
    if packet is not None:
        files["allowRead"].append(str(Path(packet).resolve()))
    if LINUX:
        folders, shown = _rebuilt(files["denyRead"], map(Path, files["allowRead"]))
        files["denyRead"] = [*folders, *files["denyRead"]]  # outermost first
        files["allowRead"] += shown
    sandbox = {
        "enabled": True,
        "failIfUnavailable": True,
        "allowUnsandboxedCommands": False,
        "autoAllowBashIfSandboxed": False,  # SHELL_ALLOW still decides what may run
        "network": {"allowedDomains": list(SANDBOX_DOMAINS), "strictAllowlist": True},
        "filesystem": files,
    }
    return {"sandbox": sandbox}


# bubblewrap with the namespaces Claude Code's Linux sandbox asks for, on a command that does
# nothing: it fails the same way the sandbox would.
BWRAP_PROBE = ("--ro-bind", "/", "/", "--dev", "/dev", "--unshare-pid", "--unshare-user",
               "--cap-drop", "ALL", "--proc", "/proc", "--")  # fmt: skip
# Claude Code then starts each command in a second user namespace, inside bubblewrap's, with a /proc
# of its own: Ubuntu's AppArmor profile for bubblewrap refuses the first, and a container's may
# refuse the second. unshare does the same, where it is installed.
NESTED_PROBE = ("--user", "--map-root-user", "--pid", "--fork", "--mount-proc", "true")
PROBE_WAIT = 20  # seconds


def check_linux_sandbox(tools: tuple[str, ...] = ("bwrap", "socat")) -> None:
    """Raise LLMError unless Claude Code's Linux sandbox, or copilot's (which needs only bwrap
    of the tools), can start here.

    Claude Code's own check (failIfUnavailable) only looks for bwrap and socat: where the
    kernel or a container's seccomp profile refuses the namespaces bubblewrap needs (Docker's
    default does), or Ubuntu's AppArmor profile for bubblewrap refuses the second one Claude Code
    makes inside it, it starts anyway and every shell command the agent runs fails, partway
    through a build. Probing bubblewrap first stops the run before it begins, saying why."""
    off = f"or set {SANDBOX_VAR}=off to run the agent's shell without it"
    bwrap = shutil.which("bwrap")
    if not bwrap or not all(shutil.which(tool) for tool in tools):
        needs = "bubblewrap and socat" if "socat" in tools else "bubblewrap"
        raise LLMError(f"the agent sandbox needs {needs} installed, {off}")
    unshare = shutil.which("unshare") if "socat" in tools else None  # copilot needs no second one
    probe = [unshare, *NESTED_PROBE] if unshare else ["true"]
    try:
        done = subprocess.run(
            [bwrap, *BWRAP_PROBE, *probe], capture_output=True, text=True, timeout=PROBE_WAIT
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise LLMError(f"the agent sandbox can't start here ({e}); fix that {off}") from e
    if done.returncode != 0:
        why = (done.stderr or done.stdout or f"bwrap exited {done.returncode}").strip()
        if why.startswith("unshare:"):  # bubblewrap itself started
            raise LLMError(
                f"the agent sandbox can't start here: {why.rstrip('.')}. Something refuses the "
                "second user namespace Claude Code starts inside bubblewrap's, most likely "
                "Ubuntu's AppArmor profile bwrap-userns-restrict: see Ubuntu in docs/APPLY.md "
                "(in Docker, load the repo's current deploy/apparmor-job-pipeline: see "
                "docs/DEPLOY.md), "
                f"{off}"
            )
        raise LLMError(
            f"the agent sandbox can't start here: {why.rstrip('.')}. "
            f"{agent_sandbox.ALLOW_SANDBOX} {off}"
        )


def _sandbox(spec: AgentSpec, packet: Path | None, private: Iterable[Path]) -> list[str]:
    if spec.name != "claude" or sandbox_mode() == "off":
        return []
    if LINUX:
        check_linux_sandbox()
    settings = sandbox_settings(packet, private)
    return ["--settings", json.dumps(settings, separators=(",", ":"))]


def copilot_home(environ: Mapping[str, str] | None = None) -> Path:
    """Copilot's own config and state folder, where it also keeps its sign-in without a keychain
    or token variable: COPILOT_HOME, else ~/.copilot."""
    env = os.environ if environ is None else environ
    value = (env.get("COPILOT_HOME") or "").strip()
    return Path(value).expanduser().absolute() if value else Path.home() / ".copilot"


def check_seatbelt(argv: list[str]) -> None:
    """ValueError or OSError unless sandbox-exec takes argv's profile here, tried on a command
    that does nothing."""
    try:
        done = subprocess.run(
            [*argv, "/usr/bin/true"], capture_output=True, text=True, timeout=PROBE_WAIT
        )
    except subprocess.SubprocessError as e:
        raise ValueError(str(e)) from None
    if done.returncode != 0:
        raise ValueError((done.stderr or f"exit {done.returncode}").strip().rstrip("."))


# On Linux, Docker's socket and the folder of each user's own programs: their session bus, a Docker
# of their own. (macOS's sandbox refuses programs' sockets wherever they are.)
DOCKER_SOCKET = Path("/run/docker.sock")
RUNTIME_FOLDERS = Path("/run/user")


def _outside_sockets() -> list[Path]:
    """What to hide from copilot on Linux so its shell can't ask a program outside the sandbox to
    read or run something for it. The session bus stays without a token variable to sign in with:
    copilot may need it for the keyring that holds its sign-in."""
    runtime = RUNTIME_FOLDERS / str(os.getuid())
    sockets = [DOCKER_SOCKET, runtime / "docker.sock"]
    kind, _, path = os.environ.get("DOCKER_HOST", "").strip().partition("://")
    if kind == "unix" and path:
        sockets.append(Path(path))
    token = _copilot_token(os.environ)
    if token and os.environ.get(token, "").strip():
        sockets.append(runtime)
    return sockets


def copilot_sandbox(
    packet: Path | None = None, private: Iterable[Path] = (), home: Path | None = None
) -> list[str]:
    """The command a headless copilot runs under (agent_sandbox), [] with the sandbox off: it
    reads neither SANDBOX_DENY_READ, OTHER_AGENTS, other runs' folders nor the `private` paths
    except `packet`, and writes only the packet, a temp folder, the agents' uv cache and its own
    folder: `home` (own_home), when copilot_home is hidden too, else copilot_home. Nor can it reach
    Docker's socket or, but for a keyring sign-in on Linux, the session bus. LLMError where it
    can't start, so copilot never runs without it unasked."""
    if sandbox_mode() == "off":
        return []
    cache = agent_uv_cache()
    own = (cache, home or copilot_home())
    hidden = [*map(Path, (*SANDBOX_DENY_READ, *OTHER_AGENTS)), cache.parent, *private]
    if home is not None:
        hidden.append(copilot_home())
    if LINUX:
        hidden += _outside_sockets()
    try:
        for folder in own:
            folder.mkdir(parents=True, exist_ok=True)  # a write path must exist to be bound in
        access = agent_sandbox.Access.of(packet, own, hidden)
        if LINUX:
            check_linux_sandbox(("bwrap",))
            return agent_sandbox.bwrap_argv(_exe("bwrap"), access)
        sandbox_exec = shutil.which("sandbox-exec")
        if not sandbox_exec:
            raise ValueError("there is no sandbox-exec, which macOS has")
        argv = agent_sandbox.seatbelt_argv(sandbox_exec, access)
        check_seatbelt(argv)
        if access.packet is None:
            return argv
        temp = access.packet / ".work" / "tmp"  # goes with the build's other scratch files
        temp.mkdir(parents=True, exist_ok=True)
        return [*argv, "/usr/bin/env", f"TMPDIR={temp}"]
    except (OSError, ValueError) as e:
        raise LLMError(
            f"copilot's sandbox can't start here: {e}. Fix that or set {SANDBOX_VAR}=off to run "
            "copilot without it"
        ) from None


def on_openrouter(environ: Mapping[str, str] | None = None) -> bool:
    """Whether a run on an account's own keys signs Claude Code in through OpenRouter: its base
    URL is OpenRouter's and its auth token is the account's own OpenRouter key, nobody else's
    (accounts.Credential.environ)."""
    env = os.environ if environ is None else environ
    if own_keys(env) is None:
        return False
    token = (env.get("ANTHROPIC_AUTH_TOKEN") or "").strip()
    own = (env.get("OPENROUTER_API_KEY") or "").strip()
    url = (env.get("ANTHROPIC_BASE_URL") or "").strip().rstrip("/")
    return bool(token) and token == own and url == OPENROUTER_ANTHROPIC_URL


def own_agent(environ: Mapping[str, str] | None = None) -> str:
    """What a run on an account's own AI signs its agent in with (llm.OWN_AGENT_VAR): claude
    (its plan), anthropic, openrouter, copilot, openai, gemini or plans (the server
    owner's own); "" when it doesn't say."""
    env = os.environ if environ is None else environ
    return (env.get(OWN_AGENT_VAR) or "").strip()


def check_own_key(spec: AgentSpec, environ: Mapping[str, str] | None = None) -> None:
    """On a ui account's own AI the agent signs in only with what the account connected: its
    Claude plan, Anthropic key or OpenRouter key (Claude Code), its Copilot plan (copilot),
    its OpenAI key (codex) or its Gemini key (gemini), never with the server's sign-ins. Codex
    and Gemini CLI run on nothing else."""
    env = os.environ if environ is None else environ
    own = own_keys(env)
    if own is None:
        if spec.name == "codex":
            raise LLMError("codex builds packets only on an account's own OpenAI key")
        if spec.name == "gemini":
            raise LLMError("gemini builds packets only on an account's own Gemini key")
        if spec.name == "plans":
            raise LLMError("plans builds packets only for an account whose profile has Your plans")
        return
    signed_in = own_agent(env)
    if (signed_in == "plans") != (spec.name == "plans"):
        builds = "Your plans" if signed_in == "plans" else "another provider"
        raise LLMError(f"your own AI builds packets with {builds}, not {spec.name}")
    if signed_in == "plans":
        return
    if signed_in == "copilot":
        if spec.name != "copilot" or not (env.get("COPILOT_GITHUB_TOKEN") or "").strip():
            raise LLMError(f"your own AI builds packets with GitHub Copilot, not {spec.name}")
        return
    if signed_in == "openai":
        if spec.name != "codex" or not own["OPENAI_API_KEY"]:
            raise LLMError(f"your own AI builds packets with Codex on OpenAI, not {spec.name}")
        return
    if signed_in == "gemini":
        if spec.name != "gemini" or not own["GEMINI_API_KEY"]:
            raise LLMError(f"your own AI builds packets with Gemini CLI, not {spec.name}")
        return
    if spec.name != "claude":
        raise LLMError(f"apply on your own AI key runs claude, not {spec.name}")
    if signed_in == "claude":
        return
    if not (env.get("ANTHROPIC_API_KEY") or "").strip() and not on_openrouter(env):
        raise LLMError(
            "building a packet on your own AI needs Claude, Anthropic, OpenRouter, GitHub "
            "Copilot, OpenAI or Gemini connected"
        )


@dataclass
class RunResult:
    returncode: int | None  # None if the process couldn't be reaped even after a kill
    timed_out: bool
    out: str
    err: str
    cost: float | None = None  # USD the agent says the run cost (read_result); None: unknown
    tokens: codex_agent.Tokens | None = None  # what Codex or Gemini CLI used, with no price


def read_result(out: str) -> tuple[str, float | None]:
    """A Claude Code run's reply and what it cost in USD, from its --output-format json result
    ({"type": "result", "result": reply, "total_cost_usd": cost, ...}); out as it is and None
    when it isn't one (a run killed before it answered, or another agent's text)."""
    try:
        data = json.loads(out)
    except ValueError:
        return out, None
    if not isinstance(data, dict) or data.get("type") != "result":
        return out, None
    reply = data.get("result")
    cost = data.get("total_cost_usd")
    usd = float(cost) if isinstance(cost, int | float) and not isinstance(cost, bool) else None
    return (
        reply if isinstance(reply, str) else "",
        usd if usd is not None and math.isfinite(usd) and usd >= 0 else None,
    )


def last_line(text: str) -> str:
    """The last non-blank line, tidied and cut to a readable length."""
    line = next((s.strip() for s in reversed((text or "").splitlines()) if s.strip()), "")
    return line if len(line) <= 200 else line[:197] + "..."


def run_headless(
    argv: list[str],
    prompt: str,
    cwd: Path,
    log_dir: Path,
    timeout: float | None,
    env: Mapping[str, str] | None = None,
    idle: Callable[[], None] | None = None,
) -> RunResult:
    """Run an agent in `cwd` with `prompt` on stdin, logging prompt, stdout and stderr to
    files in `log_dir`.

    Every stream is a file, never a pipe: a grandchild the agent leaves running (a stuck
    converter, say) would keep a pipe open and block us forever. The agent gets its own
    process group/session so a timeout or Ctrl+C (or, on POSIX, a hangup or SIGTERM) can kill
    everything it started. The key or token it signed in with is taken out of its output and
    those files, since a run that fails shows its last line on the page. An interrupted run's
    files are cleaned too; clean_logs does it for one that was killed outright. A run asked
    for JSON (headless_argv) answers with its reply as out and what it cost (read_result).
    idle, when given, is called over and over while the agent runs, for work this process has to
    keep doing meanwhile; each call should take a fraction of a second.
    """
    env = child_env() if env is None else dict(env)
    log_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = log_dir / "prompt.md"
    out_path, err_path = log_dir / "agent.out.log", log_dir / "agent.err.log"
    prompt_path.write_text(prompt, encoding="utf-8", newline="")
    keys = redact.env_keys(env)
    try:
        with (
            prompt_path.open("rb") as stdin,
            out_path.open("wb") as out,
            err_path.open("wb") as err,
        ):
            proc = subprocess.Popen(
                launch_command(argv),
                cwd=cwd,
                env=env,
                stdin=stdin,
                stdout=out,
                stderr=err,
                **_own_group(),
            )
            try:
                with hangup_interrupts():  # also when the caller holds them already
                    timed_out = _wait(proc, timeout, idle)
            except KeyboardInterrupt:
                _kill_tree(proc)
                raise
            if timed_out:
                _kill_tree(proc)
    except BaseException:  # the logs stay behind, whatever ended the run
        for path in (out_path, err_path):
            with suppress(OSError):
                redact.clean_file(path, keys, redact.BIGGEST_FILE)
        raise
    out_text, err_text = (redact.clean_file(path, keys) or "" for path in (out_path, err_path))
    cost = tokens = None
    if _json_output(argv):
        out_text, cost = read_result(out_text)
    elif argv[1:3] == ["exec", "--json"]:  # codex_agent.argv
        out_text, failure, tokens = codex_agent.read_events(out_text)
        err_text = failure or err_text  # its own log lines say less
    return RunResult(proc.returncode, timed_out, out_text, err_text, cost, tokens)


def _json_output(argv: list[str]) -> bool:
    """Whether argv asks Claude Code for its reply as JSON (headless_argv)."""
    return any(a == "--output-format" and b == "json" for a, b in zip(argv, argv[1:], strict=False))


def _wait(
    proc: subprocess.Popen, timeout: float | None, idle: Callable[[], None] | None = None
) -> bool:
    """Wait for the agent to exit (no deadline if `timeout` is None); True if it timed out.

    Waits in short slices: on Windows one long wait is a single call Ctrl+C can't interrupt,
    so it would only land once the agent exited, and the agent's own process group ignores
    Ctrl+C. With idle, its calls take the slices' place.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    while idle is not None and proc.poll() is None:
        if deadline is not None and time.monotonic() >= deadline:
            return True
        idle()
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
    """Kill the agent and everything it started, then reap it (bounded). llm.run_cli_process
    uses it too, for a CLI that shares our own process group."""
    try:
        if WINDOWS:
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                    capture_output=True,
                    timeout=KILL_WAIT,
                )
        else:
            _kill_posix_tree(proc.pid)
    finally:
        # A no-op if it is dead already; covers a missing or interrupted taskkill, and a CLI
        # that leads no group of its own.
        proc.kill()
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


# Where run_headless logs: a packet's .work, and the folder of a form read without one.
_PACKET_LOGS = ("*/.work/agent.*.log", "*/.work/*/agent.*.log")
_FORM_LOGS = ("*/read-form-*/agent_*/agent.*.log",)


def clean_logs(
    applications: Path,
    runs: Path,
    environ: Mapping[str, str] | None = None,
    until: float | None = None,
) -> None:
    """Take keys and tokens out of the logs that killed runs left in one account's packets and
    runs: those environ holds (by default ours), and anything shaped like one. until is when to
    stop, as in redact.clean_files."""
    keys = redact.env_keys(os.environ if environ is None else environ)
    redact.clean_files(applications, _PACKET_LOGS, keys, until)
    redact.clean_files(runs, _FORM_LOGS, keys, until)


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
