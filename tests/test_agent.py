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

from job_pipeline import accounts, agent, llm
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
    "spec", ["gemini-cli", "codex,claude", "", "copilot,claude", "claude:opus,copilot", "Claude"]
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
    "Bash(ls:*)",
    "Bash(mkdir:*)",
    "Bash(mv:*)",
    "Bash(cp:*)",
]


def test_shell_allow_covers_document_tools_and_nothing_that_fetches():
    for needed in ("uv run --no-project", "ls", "mkdir", "mv", "cp"):
        assert needed in agent.SHELL_ALLOW
    words = {c.split()[0] for c in agent.SHELL_ALLOW}
    assert not words & {"curl", "wget", "git", "pip", "npm", "npx", "python", "python3", "ssh"}
    assert "uvx" not in words  # runs any published tool, no script of ours needed


def test_shell_allow_has_no_shell_or_office_suite_that_runs_anything():
    """job-pipeline renders the PDF and counts its pages itself (pages.py), so the agent needs
    neither PowerShell nor LibreOffice, which runs macro:/// URLs."""
    words = {c.split()[0] for c in agent.SHELL_ALLOW}
    assert not words & {"powershell", "pwsh", "cmd", "bash", "sh", "soffice", "libreoffice"}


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
@pytest.mark.parametrize("backend", ["claude", "copilot"])
def test_a_missing_cli_is_an_llm_error(monkeypatch, build, backend):
    monkeypatch.setattr(agent.shutil, "which", lambda name: None)
    with pytest.raises(LLMError, match=f"'{backend}' CLI not found on PATH"):
        build(agent.AgentSpec(backend))


def test_headless_claude_runs_print_mode_with_only_folder_tools(on_path, windows):
    argv = agent.headless_argv(agent.AgentSpec("claude"))
    assert argv == [
        "/bin/claude",
        "-p",
        "--output-format",
        "json",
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
    "--allow-tool=shell(ls:*)",
    "--allow-tool=shell(mkdir:*)",
    "--allow-tool=shell(mv:*)",
    "--allow-tool=shell(cp:*)",
]


def test_headless_copilot_runs_silent_with_no_url_access(on_path, windows):
    argv = agent.headless_argv(agent.AgentSpec("copilot"))
    assert argv == ["/bin/copilot", "-s", "--no-ask-user", *COPILOT_LOCKDOWN]


def test_headless_copilot_passes_the_model_last(on_path, windows):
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


@pytest.fixture
def windows(monkeypatch):
    """Pin the platform to Windows, where Claude Code has no sandbox."""
    monkeypatch.setattr(agent, "WINDOWS", True)
    monkeypatch.delenv("JOB_PIPELINE_AGENT_SANDBOX", raising=False)


@pytest.fixture
def posix(monkeypatch, tmp_path):
    """Pin the platform to macOS/Linux, where the headless claude agent runs sandboxed."""
    monkeypatch.setattr(agent, "WINDOWS", False)
    monkeypatch.setattr(agent, "LINUX", False)  # macOS: Seatbelt, nothing to probe
    monkeypatch.delenv("JOB_PIPELINE_AGENT_SANDBOX", raising=False)
    monkeypatch.setattr(agent, "agent_uv_cache", lambda: tmp_path / "agent-uv")


def test_child_env_hides_job_pipeline_settings_and_the_prompts_folder(windows):
    env = agent.child_env(
        {
            "PATH": "/bin",
            "JOB_PIPELINE_DB": "/real/jobs.db",
            "JOB_PIPELINE_PREFS": "p",
            "PROMPTS_DIR": "d",
            "HOME": "/home/me",
            "ANTHROPIC_API_KEY": "sk-billed",
            "openrouter_api_key": "or-key",
            "CLAUDE_CODE_OAUTH_TOKEN": "the agent's own sign-in",
        }
    )
    assert env == {"PATH": "/bin", "HOME": "/home/me",
                   "CLAUDE_CODE_OAUTH_TOKEN": "the agent's own sign-in"}  # fmt: skip


def test_child_env_passes_only_the_allowlist_so_other_tokens_never_reach_the_agent(windows):
    """Anything not needed to run the CLI and sign it in stays out: a posting written to steer
    the agent finds no GitHub token, cloud keys or unrelated settings to hand out."""
    kept = {
        "PATH": "/bin",
        "Path": r"C:\Windows",  # Windows names are case-insensitive: kept as spelled
        "PATHEXT": ".COM;.EXE",
        "HOME": "/home/me",
        "USERPROFILE": r"C:\Users\me",
        "SYSTEMROOT": r"C:\Windows",
        "ComSpec": r"C:\Windows\system32\cmd.exe",
        "TEMP": "/tmp",
        "TMP": "/tmp",
        "TMPDIR": "/tmp",
        "APPDATA": r"C:\Users\me\AppData\Roaming",
        "LOCALAPPDATA": r"C:\Users\me\AppData\Local",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HTTPS_PROXY": "http://proxy:3128",
        "no_proxy": "localhost",
        "NODE_EXTRA_CA_CERTS": "/etc/ca.pem",
        "DISPLAY": ":0",
        "XDG_CONFIG_HOME": "/home/me/.config",
        "CLAUDE_CONFIG_DIR": "/home/me/.claude",
        "CLAUDE_CODE_GIT_BASH_PATH": r"C:\Git\bin\bash.exe",
        "DISABLE_AUTOUPDATER": "1",
        "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
    }
    dropped = {
        "GH_TOKEN": "ghp_x",
        "GITHUB_TOKEN": "ghp_y",
        "AWS_ACCESS_KEY_ID": "AKIA",
        "AWS_SECRET_ACCESS_KEY": "secret",
        "AZURE_CLIENT_SECRET": "s",
        "DATABASE_URL": "postgres://u:p@h/db",
        "SSH_AUTH_SOCK": "/tmp/ssh.sock",
        "UV_PUBLISH_TOKEN": "pypi-x",
        "NODE_OPTIONS": "--require /tmp/evil.js",
        "MY_SETTING": "x",
    }
    assert agent.child_env({**kept, **dropped}) == kept


def test_the_copilot_agent_gets_the_one_github_token_it_signs_in_with(windows):
    both = {"PATH": "/bin", "COPILOT_GITHUB_TOKEN": "c", "GH_TOKEN": "g", "GITHUB_TOKEN": "h"}
    assert agent.child_env(both, backend="copilot") == {"PATH": "/bin", "COPILOT_GITHUB_TOKEN": "c"}
    gh_only = {"PATH": "/bin", "GH_TOKEN": "g", "GITHUB_TOKEN": "h"}
    assert agent.child_env(gh_only, backend="copilot") == {"PATH": "/bin", "GH_TOKEN": "g"}
    github_only = {"PATH": "/bin", "GITHUB_TOKEN": "h", "GH_HOST": "github.com"}
    assert agent.child_env(github_only, backend="copilot") == github_only
    assert agent.child_env(both) == {"PATH": "/bin"}  # claude never sees a GitHub token


def test_the_claude_agent_gets_no_copilot_sign_in(windows):
    env = {"PATH": "/bin", "COPILOT_GITHUB_TOKEN": "c", "CLAUDE_CODE_OAUTH_TOKEN": "o"}
    assert agent.child_env(env) == {"PATH": "/bin", "CLAUDE_CODE_OAUTH_TOKEN": "o"}
    assert agent.child_env(env, backend="copilot") == {"PATH": "/bin", "COPILOT_GITHUB_TOKEN": "c"}


def test_child_env_copies_os_environ_by_default(monkeypatch, windows):
    monkeypatch.setenv("JOB_PIPELINE_DB", "/real/jobs.db")
    monkeypatch.setenv("AGENT_TEST_DROP", "yes")
    env = agent.child_env()
    assert env["PATH"] == os.environ["PATH"]
    assert "JOB_PIPELINE_DB" not in env and "AGENT_TEST_DROP" not in env
    env["PATH"] = "changed"
    assert agent.os.environ["PATH"] != "changed"


# ---------------------------------------------------------------- sandbox (macOS and Linux)


def _settings(argv):
    return json.loads(argv[argv.index("--settings") + 1])


def test_headless_claude_runs_in_claude_codes_os_sandbox_on_macos_and_linux(on_path, posix):
    argv = agent.headless_argv(agent.AgentSpec("claude"))
    # before the variadic --allowedTools, which would swallow it
    assert argv.index("--settings") < argv.index("--allowedTools")
    sandbox = _settings(argv)["sandbox"]
    assert sandbox["enabled"] is True
    assert sandbox["failIfUnavailable"] is True  # refuse to run rather than run unsandboxed
    assert sandbox["allowUnsandboxedCommands"] is False  # no retrying outside it
    assert sandbox["autoAllowBashIfSandboxed"] is False  # SHELL_ALLOW still decides
    assert "enableWeakerNestedSandbox" not in sandbox


@pytest.fixture
def linux(monkeypatch, posix):
    """Linux, with bwrap and socat on PATH and the namespace probe recorded."""
    monkeypatch.setattr(agent, "LINUX", True)
    monkeypatch.setattr(agent.shutil, "which", lambda name: f"/usr/bin/{name}")
    probes = []

    def fake_run(argv, **kwargs):
        probes.append(argv)
        return subprocess.CompletedProcess(argv, probes_rc[0], "", probes_err[0])

    probes_rc, probes_err = [0], [""]
    monkeypatch.setattr(agent.subprocess, "run", fake_run)
    return probes, probes_rc, probes_err


def test_on_linux_bubblewrap_is_probed_as_claude_code_runs_it(linux):
    probes, _, _ = linux
    argv = agent.headless_argv(agent.AgentSpec("claude"))
    assert _settings(argv)["sandbox"]["enabled"]
    (probe,) = probes
    assert probe[0] == "/usr/bin/bwrap"
    for flag in ("--unshare-user", "--unshare-pid", "--proc"):
        assert flag in probe
    # and, inside it, the second user namespace Claude Code starts its commands in
    assert probe[probe.index("--") + 1 :][:2] == ["/usr/bin/unshare", "--user"]


def test_on_linux_ubuntus_profile_for_bubblewrap_stops_the_run_saying_so(linux):
    _, rc, err = linux
    rc[0], err[0] = 1, "unshare: write failed /proc/self/setgroups: Permission denied\n"
    with pytest.raises(LLMError) as caught:
        agent.headless_argv(agent.AgentSpec("claude"))
    message = str(caught.value)
    assert "bwrap-userns-restrict" in message and "docs/APPLY.md" in message
    assert "setgroups: Permission denied" in message
    assert "JOB_PIPELINE_AGENT_SANDBOX=off" in message


def test_without_unshare_only_bubblewrap_itself_is_probed(linux, monkeypatch):
    probes, _, _ = linux
    monkeypatch.setattr(
        agent.shutil, "which", lambda name: None if name == "unshare" else f"/usr/bin/{name}"
    )
    agent.headless_argv(agent.AgentSpec("claude"))
    assert probes[0][-2:] == ["--", "true"]


def test_copilots_check_asks_for_no_second_namespace(linux):
    probes, _, _ = linux
    agent.check_linux_sandbox(("bwrap",))
    assert probes[0][-2:] == ["--", "true"]


def test_on_linux_a_sandbox_that_cant_start_stops_the_run_before_it_begins(linux):
    """In a Docker container's default seccomp profile bubblewrap can't create namespaces, and
    Claude Code still starts: every shell command would then fail partway through a build."""
    _, rc, err = linux
    rc[0], err[0] = 1, "bwrap: No permissions to create a new namespace"
    with pytest.raises(LLMError) as caught:
        agent.headless_argv(agent.AgentSpec("claude"))
    message = str(caught.value)
    assert "No permissions to create a new namespace" in message
    assert "JOB_PIPELINE_AGENT_SANDBOX=off" in message


def test_a_sandbox_that_cant_start_points_at_the_deployments_seccomp_profile(linux):
    """bwrap's own reason ends in a full stop: the message reads as one sentence after it."""
    _, rc, err = linux
    rc[0], err[0] = 1, "bwrap: No permissions to create a new namespace. See <https://deb.li/x>.\n"
    with pytest.raises(LLMError) as caught:
        agent.headless_argv(agent.AgentSpec("claude"))
    message = str(caught.value)
    assert "deploy/seccomp.json" in message and "docs/DEPLOY.md" in message
    assert "deploy/apparmor-job-pipeline" in message  # Docker's own AppArmor profile stops it too
    assert ".." not in message


@pytest.mark.parametrize("missing", ["bwrap", "socat"])
def test_on_linux_a_missing_sandbox_tool_is_named(linux, monkeypatch, missing):
    monkeypatch.setattr(
        agent.shutil, "which", lambda name: None if name == missing else f"/usr/bin/{name}"
    )
    with pytest.raises(LLMError, match="bubblewrap and socat"):
        agent.headless_argv(agent.AgentSpec("claude"))


def test_the_sandboxed_shell_reaches_only_the_package_index(on_path, posix):
    network = _settings(agent.headless_argv(agent.AgentSpec("claude")))["sandbox"]["network"]
    assert network["strictAllowlist"] is True
    assert sorted(network["allowedDomains"]) == ["files.pythonhosted.org", "pypi.org"]


def test_the_sandboxed_shell_writes_only_the_folder_and_its_own_uv_cache(on_path, posix, tmp_path):
    """Claude Code's sandbox lets a command write the working folder (the packet); the one
    extra place is a uv cache of the agent's own, never the person's, so nothing it downloads
    can poison their own uv runs. It can't read the usual credential stores either."""
    files = _settings(agent.headless_argv(agent.AgentSpec("claude")))["sandbox"]["filesystem"]
    assert files["allowWrite"] == [str(tmp_path / "agent-uv")]
    assert (tmp_path / "agent-uv").is_dir()  # bound into the sandbox, so it must exist
    for secret in ("~/.ssh", "~/.aws", "~/.config/gh", "~/.netrc"):
        assert secret in files["denyRead"]
    env = agent.child_env({"PATH": "/bin", "UV_CACHE_DIR": "/home/me/.cache/uv"})
    assert env["UV_CACHE_DIR"] == str(tmp_path / "agent-uv")


def test_uv_brings_its_own_certificates_to_claudes_macos_sandbox(posix, monkeypatch):
    """Claude Code's Seatbelt sandbox refuses the service that checks the system's."""
    assert agent.child_env({"PATH": "/bin"})["UV_SYSTEM_CERTS"] == "0"
    assert "UV_SYSTEM_CERTS" not in agent.child_env({"PATH": "/bin"}, backend="copilot")
    monkeypatch.setattr(agent, "LINUX", True)
    assert "UV_SYSTEM_CERTS" not in agent.child_env({"PATH": "/bin"})


def test_the_sandboxed_shell_reads_no_other_accounts_files_only_its_own_packet(
    on_path, posix, tmp_path
):
    """On the multi-user server every account's files sit under one profiles folder: the
    shell can't read them, the applications folder or the server's .env, yet still reads the
    one packet it builds, which sits inside them."""
    profiles = tmp_path / "profiles"
    applications = profiles / "abc123" / "applications"
    packet = applications / "1_Acme_MLEngineer"
    packet.mkdir(parents=True)
    private = (profiles, applications, tmp_path / ".env")
    argv = agent.headless_argv(agent.AgentSpec("claude"), packet=packet, private=private)
    files = _settings(argv)["sandbox"]["filesystem"]
    for path in private:
        assert str(path.resolve()) in files["denyRead"]
    assert "~/.ssh" in files["denyRead"]  # the credential stores stay denied too
    assert files["allowRead"] == [str(tmp_path / "agent-uv"), str(packet.resolve())]


def test_the_sandboxed_shell_reads_no_other_agents_files_or_runs(on_path, posix, tmp_path):
    """Neither the other CLIs' sign-ins and sessions nor their runs' folders, which sit beside
    the uv cache, itself still readable."""
    files = _settings(agent.headless_argv(agent.AgentSpec("claude")))["sandbox"]["filesystem"]
    for hidden in ("~/.codex", "~/.gemini", "~/.copilot", str(tmp_path)):
        assert hidden in files["denyRead"]
    assert {"~/.claude", "~/.claude.json"} < set(files["denyRead"])  # nor claude's own
    assert files["allowRead"] == files["allowWrite"] == [str(tmp_path / "agent-uv")]


def test_the_sandboxed_shell_cannot_read_a_claude_folder_set_elsewhere(
    on_path, posix, tmp_path, monkeypatch
):
    def denied():
        argv = agent.headless_argv(agent.AgentSpec("claude"))
        return _settings(argv)["sandbox"]["filesystem"]["denyRead"]

    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    usual = denied()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "plan"))
    assert set(denied()) - set(usual) == {str((tmp_path / "plan").resolve())}
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(Path.home()))  # hiding it would hide python and uv
    assert denied() == usual


def test_on_linux_a_hidden_files_folder_is_hidden_and_the_rest_of_it_allowed(
    on_path, posix, tmp_path, monkeypatch
):
    """Hiding the file alone ends when Claude Code, or the server, puts a new one in its place.
    macOS hides a path, so there nothing more is asked."""
    home, server = tmp_path / "home", tmp_path / "server"
    for name in (".claude.json", ".ssh/id", "notes.txt", ".local/bin/uv"):
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text("x", encoding="utf-8")
    server.mkdir()
    (server / "prefs.yaml").write_text("x", encoding="utf-8")
    (server / "sources.yaml").write_text("x", encoding="utf-8")
    try:
        (home / "keys").symlink_to(home / ".ssh", target_is_directory=True)
        (home / "sources").symlink_to(server / "sources.yaml")
    except OSError:
        pytest.skip("can't make a link here")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(agent, "agent_uv_cache", lambda: tmp_path / "caches" / "agent-uv")
    private = (server / "prefs.yaml",)
    mac = agent.sandbox_settings(private=private)["sandbox"]["filesystem"]
    assert str(home.resolve()) not in mac["denyRead"] and len(mac["allowRead"]) == 1
    monkeypatch.setattr(agent, "LINUX", True)
    files = agent.sandbox_settings(private=private)["sandbox"]["filesystem"]
    assert files["denyRead"] == [str(home.resolve()), str(server.resolve()), *mac["denyRead"]]
    # but no link, which Claude Code would follow
    shown = [home / ".local", home / "notes.txt", server / "sources.yaml"]
    base = [p.parent.resolve() / p.name for p in shown]
    assert files["allowRead"] == [*mac["allowRead"], *map(str, base)]


def test_private_paths_reach_the_sandbox_as_absolute_paths(on_path, posix, tmp_path, monkeypatch):
    """Claude Code resolves a relative sandbox path against its settings file, not the folder
    job-pipeline means, so every path it gets is absolute."""
    monkeypatch.chdir(tmp_path)
    argv = agent.headless_argv(
        agent.AgentSpec("claude"), packet=Path("apps/1_x"), private=(Path("profiles"),)
    )
    files = _settings(argv)["sandbox"]["filesystem"]
    assert str((tmp_path / "profiles").resolve()) in files["denyRead"]
    assert str((tmp_path / "apps" / "1_x").resolve()) in files["allowRead"]


def test_without_a_packet_the_sandbox_reopens_only_the_uv_cache(on_path, posix, tmp_path):
    files = _settings(agent.headless_argv(agent.AgentSpec("claude")))["sandbox"]["filesystem"]
    assert files["allowRead"] == [str(tmp_path / "agent-uv")]
    assert set(agent.SANDBOX_DENY_READ) < set(files["denyRead"])


def test_the_sandbox_can_be_turned_off_explicitly(on_path, posix, monkeypatch):
    monkeypatch.setenv("JOB_PIPELINE_AGENT_SANDBOX", "off")
    assert "--settings" not in agent.headless_argv(agent.AgentSpec("claude"))
    env = agent.child_env({"PATH": "/bin", "JOB_PIPELINE_AGENT_SANDBOX": "off"})
    assert env == {"PATH": "/bin"}


@pytest.mark.parametrize("value", ["yes", "0", "nested"])
def test_an_unknown_sandbox_setting_is_an_error_not_a_silent_default(
    on_path, posix, monkeypatch, value
):
    monkeypatch.setenv("JOB_PIPELINE_AGENT_SANDBOX", value)
    with pytest.raises(LLMError, match="JOB_PIPELINE_AGENT_SANDBOX"):
        agent.headless_argv(agent.AgentSpec("claude"))


@pytest.mark.parametrize("value", ["", "on", " ON "])
def test_the_sandbox_is_on_by_default(on_path, posix, monkeypatch, value):
    monkeypatch.setenv("JOB_PIPELINE_AGENT_SANDBOX", value)
    assert _settings(agent.headless_argv(agent.AgentSpec("claude")))["sandbox"]["enabled"]


def test_there_is_no_sandbox_on_windows(on_path, windows):
    assert "--settings" not in agent.headless_argv(agent.AgentSpec("claude"))
    assert "UV_CACHE_DIR" not in agent.child_env({"PATH": "/bin"})


def test_interactive_runs_are_not_sandboxed(on_path, posix):
    """The person driving an interactive session approves what it runs (see docs/APPLY.md)."""
    assert "--settings" not in agent.interactive_argv(agent.AgentSpec("claude"), "Go.")
    assert agent.interactive_argv(agent.AgentSpec("copilot"), "Go.")[0] == "/bin/copilot"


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


# What Claude Code prints with --output-format json (the reply and what the run cost).
RESULT = """
    import json, sys
    sys.stdin.read()
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                      "result": "Wrote resume.docx.", "total_cost_usd": 0.4125,
                      "usage": {"input_tokens": 10, "output_tokens": 20}}))
"""


def test_run_headless_asked_for_json_answers_with_the_reply_and_its_cost(tmp_path, packet):
    argv = [*script(tmp_path, "claude.py", RESULT), "-p", "--output-format", "json"]
    res = agent.run_headless(argv, "Go.", packet, tmp_path / "logs", timeout=60)
    assert (res.returncode, res.out, res.cost) == (0, "Wrote resume.docx.", 0.4125)
    assert '"total_cost_usd"' in (tmp_path / "logs" / "agent.out.log").read_text("utf-8")
    # Not asked for JSON (another agent, or text): the output as it is, cost unknown.
    res = agent.run_headless(script(tmp_path, "claude.py", RESULT), "Go.", packet, tmp_path, 60)
    assert res.out.startswith('{"type": "result"') and res.cost is None


@pytest.mark.parametrize(
    "out, reply, cost",
    [
        ('{"type": "result", "result": "Done.", "total_cost_usd": 1.5}', "Done.", 1.5),
        ('{"type": "result", "result": "Done.", "total_cost_usd": 0}', "Done.", 0.0),
        ('{"type": "result", "is_error": true, "result": "Invalid API key"}', "Invalid API key",
         None),
        ('{"type": "result", "result": "x", "total_cost_usd": -1}', "x", None),
        ('{"type": "result", "result": "x", "total_cost_usd": "lots"}', "x", None),
        ('{"type": "result", "result": "x", "total_cost_usd": true}', "x", None),
        ('{"answer": 1}', '{"answer": 1}', None),
        ("half done", "half done", None),
        ("", "", None),
    ],
)  # fmt: skip
def test_read_result_takes_the_reply_and_cost_from_claude_codes_json(out, reply, cost):
    assert agent.read_result(out) == (reply, cost)


REPORT_ENV = """
    import json, os
    print(json.dumps({"cwd": os.getcwd(), "db": os.environ.get("JOB_PIPELINE_DB"),
                      "prompts": os.environ.get("PROMPTS_DIR"), "keep": os.environ.get("KEEP")}))
"""


def test_run_headless_works_in_the_folder_with_only_the_allowlisted_env(
    monkeypatch, tmp_path, packet
):
    monkeypatch.setenv("JOB_PIPELINE_DB", str(tmp_path / "jobs.db"))
    monkeypatch.setenv("PROMPTS_DIR", str(tmp_path / "prompts"))
    monkeypatch.setenv("KEEP", "yes")
    res = agent.run_headless(script(tmp_path, "env.py", REPORT_ENV), "", packet, tmp_path, 60)
    seen = json.loads(res.out)
    assert Path(seen["cwd"]).resolve() == packet.resolve()
    assert (seen["db"], seen["prompts"], seen["keep"]) == (None, None, None)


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


def test_run_headless_calls_idle_until_the_agent_ends_or_times_out(tmp_path, packet):
    calls = []

    def idle():
        calls.append(1)
        time.sleep(0.05)

    nap = script(tmp_path, "nap.py", "import time; time.sleep(1); print('done')")
    res = agent.run_headless(nap, "Go.", packet, tmp_path / "logs", timeout=60, idle=idle)
    assert (res.returncode, res.timed_out, res.out.strip()) == (0, False, "done")
    assert len(calls) > 3
    stuck = script(tmp_path, "stuck.py", "import time; time.sleep(60)")
    start = time.monotonic()
    res = agent.run_headless(stuck, "Go.", packet, tmp_path / "logs", timeout=1, idle=idle)
    assert res.timed_out
    assert time.monotonic() - start < 20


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


def test_run_headless_ctrl_c_mid_wait_kills_the_tree_promptly(
    tmp_path, packet, pid_dir, monkeypatch
):
    """On Windows one long wait can't be interrupted, so Ctrl+C would only land once the agent
    exited (its own process group ignores Ctrl+C, so it never would).

    Timed from the Ctrl+C to the moment it lands (the tree's kill starts), not to the end of
    the kill and reap: those are bounded by agent.KILL_WAIT and can take seconds on a busy
    machine. A wait that ignores the interrupt lands it at the run's timeout (60 s) at the
    earliest, so half that still tells the two apart under any load."""
    assert threading.current_thread() is threading.main_thread()  # where signals land
    landed, kill_tree = [], agent._kill_tree

    def timed_kill_tree(proc):
        landed.append(time.monotonic())
        kill_tree(proc)

    monkeypatch.setattr(agent, "_kill_tree", timed_kill_tree)
    argv = [*script(tmp_path, "tree.py", TREE), str(pid_dir)]
    ctrl_c = lambda: signal.raise_signal(signal.SIGINT)  # noqa: E731
    with send_once_up(pid_dir / "grandchild.pid", ctrl_c) as sent:
        with pytest.raises(KeyboardInterrupt):
            agent.run_headless(argv, "Go.", packet, tmp_path / "logs", timeout=60)
    assert sent and len(landed) == 1
    assert landed[0] - sent[0] < 30, f"Ctrl+C landed {landed[0] - sent[0]:.1f} s after it was sent"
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

    def kill(self):
        pass  # already dead, as after the group kill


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


def test_on_an_accounts_own_key_the_agent_signs_in_with_it_alone(windows):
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


def test_on_an_accounts_own_keys_the_agent_gets_none_of_its_other_providers_keys(windows):
    env = agent.child_env(
        {
            "PATH": "/bin",
            "JOB_PIPELINE_OWN_AI_KEY": "1",
            "ANTHROPIC_API_KEY": "sk-ant-own",
            "OPENAI_API_KEY": "sk-own-openai",
            "GEMINI_API_KEY": "AIza-own",
            "OPENROUTER_API_KEY": "sk-or-own",
        }
    )
    assert env == {"PATH": "/bin", "ANTHROPIC_API_KEY": "sk-ant-own"}


OPENROUTER_AGENT = {
    "PATH": "/bin",
    "JOB_PIPELINE_OWN_AI_KEY": "1",
    "ANTHROPIC_API_KEY": "",
    "OPENROUTER_API_KEY": "sk-or-own",
    "ANTHROPIC_AUTH_TOKEN": "sk-or-own",
    "ANTHROPIC_BASE_URL": "https://openrouter.ai/api",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "anthropic/claude-sonnet-5.5",
    "CLAUDE_CODE_OAUTH_TOKEN": "",
}


def test_on_an_accounts_own_openrouter_key_the_agent_signs_in_through_openrouter(windows):
    assert agent.child_env(OPENROUTER_AGENT) == {
        "PATH": "/bin",
        "ANTHROPIC_API_KEY": "",  # empty, not unset: Claude Code then uses the token alone
        "ANTHROPIC_AUTH_TOKEN": "sk-or-own",
        "ANTHROPIC_BASE_URL": "https://openrouter.ai/api",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "anthropic/claude-sonnet-5.5",
    }
    agent.check_own_key(agent.AgentSpec("claude"), OPENROUTER_AGENT)


@pytest.mark.parametrize(
    "change",
    [{"ANTHROPIC_AUTH_TOKEN": "the server's token"},  # not the account's own key
     {"ANTHROPIC_BASE_URL": "https://gateway.example.com"}],  # not OpenRouter
)  # fmt: skip
def test_an_auth_token_that_isnt_the_accounts_openrouter_key_never_reaches_the_agent(
    windows, change
):
    env = agent.child_env(OPENROUTER_AGENT | change)
    assert "ANTHROPIC_AUTH_TOKEN" not in env and "ANTHROPIC_API_KEY" not in env


# What the server's owner may set for their own Claude Code: each signs in, adds a header, or picks
# the address, provider or model.
SERVER_CLAUDE = {
    "ANTHROPIC_CUSTOM_HEADERS": "x-gateway-key: the server's",
    "CLAUDE_CODE_OAUTH_REFRESH_TOKEN": "the server's refresh token",
    "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR": "3",
    "CLAUDE_CODE_CLIENT_KEY": "/etc/the-servers.key",
    "ANTHROPIC_FOUNDRY_API_KEY": "the server's",
    "ANTHROPIC_IDENTITY_TOKEN": "the server's",
    "ANTHROPIC_BEDROCK_BASE_URL": "https://bedrock.example.com",
    "ANTHROPIC_UNIX_SOCKET": "/run/the-servers.sock",
    "CLAUDE_CODE_USE_BEDROCK": "1",
    "CLAUDE_CODE_USE_VERTEX": "1",
    "CLAUDE_CODE_USE_FOUNDRY": "1",
    "CLAUDE_CODE_EXTRA_BODY": "{}",
    "ANTHROPIC_MODEL": "the-servers-model",
    "ANTHROPIC_SMALL_FAST_MODEL": "the-servers-model",
    "CLAUDE_CODE_SUBAGENT_MODEL": "the-servers-model",
    "anthropic_betas": "the-servers-beta",  # Windows names are case-insensitive
}
SERVER_GATEWAY = {"ANTHROPIC_BASE_URL": "https://gateway.example.com",
                  "ANTHROPIC_DEFAULT_SONNET_MODEL": "the-servers-model"}  # fmt: skip
# Claude Code settings that hold nothing of the server's: every agent keeps them.
HARMLESS = {
    "CLAUDE_CODE_GIT_BASH_PATH": r"C:\Git\bin\bash.exe",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "32000",
    "DISABLE_TELEMETRY": "1",
    "HTTPS_PROXY": "http://proxy:3128",
}
OWN_KEY = {"PATH": "/bin", "ANTHROPIC_API_KEY": "sk-ant-own"}
OWN_PLAN = {"PATH": "/bin", "CLAUDE_CONFIG_DIR": "/profiles/pat/claude-login"}
OWN_OPENROUTER = {
    k: v
    for k, v in OPENROUTER_AGENT.items()
    if k not in ("JOB_PIPELINE_OWN_AI_KEY", "OPENROUTER_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")
}


@pytest.mark.parametrize(
    ("account", "gets"),
    [
        (OWN_KEY | {"JOB_PIPELINE_OWN_AGENT": "anthropic"}, OWN_KEY),
        (OWN_KEY, OWN_KEY),  # an older run's environment, with no OWN_AGENT_VAR
        (OWN_PLAN | {"JOB_PIPELINE_OWN_AGENT": "claude"}, OWN_PLAN),
        (OPENROUTER_AGENT | {"JOB_PIPELINE_OWN_AGENT": "openrouter"}, OWN_OPENROUTER),
    ],
    ids=["key", "older-key", "plan", "openrouter"],
)
def test_on_an_accounts_own_ai_the_agent_gets_none_of_the_servers_claude_settings(
    windows, account, gets
):
    server = SERVER_CLAUDE | SERVER_GATEWAY | HARMLESS
    env = agent.child_env(server | {"JOB_PIPELINE_OWN_AI_KEY": "1"} | account)
    assert env == gets | HARMLESS


def test_the_servers_own_agent_keeps_the_servers_claude_settings(windows):
    server = SERVER_CLAUDE | SERVER_GATEWAY | HARMLESS | {"CLAUDE_CODE_OAUTH_TOKEN": "its sign-in"}
    assert agent.child_env(server) == server


def test_the_openrouter_agent_keeps_everything_the_account_signs_in_with():
    sets = {"ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", *accounts.OPENROUTER_AGENT_MODELS}
    assert sets == agent.OPENROUTER_CLAUDE_ENV


def test_on_own_keys_without_anthropic_or_openrouter_no_agent_runs():
    own = {"JOB_PIPELINE_OWN_AI_KEY": "1", "OPENAI_API_KEY": "sk-own-openai"}
    with pytest.raises(agent.LLMError, match="GitHub Copilot, OpenAI or Gemini"):
        agent.check_own_key(agent.AgentSpec("claude"), own)


def test_on_an_accounts_own_key_only_the_claude_agent_runs():
    own = {"JOB_PIPELINE_OWN_AI_KEY": "1", "ANTHROPIC_API_KEY": "sk-ant-own"}
    agent.check_own_key(agent.AgentSpec("claude"), own)
    agent.check_own_key(agent.AgentSpec("copilot"), {})
    with pytest.raises(agent.LLMError, match="claude"):
        agent.check_own_key(agent.AgentSpec("copilot"), own)


def test_on_an_accounts_claude_plan_the_agent_signs_in_with_its_own_claude_code_folder(windows):
    env = agent.child_env(
        {
            "PATH": "/bin",
            "JOB_PIPELINE_OWN_AI_KEY": "1",
            "JOB_PIPELINE_OWN_AGENT": "claude",
            "CLAUDE_CONFIG_DIR": "/profiles/pat/claude-login",
            "ANTHROPIC_API_KEY": "sk-ant-own",  # its key too: the plan signs the agent in
            "CLAUDE_CODE_OAUTH_TOKEN": "",
        }
    )
    assert env == {"PATH": "/bin", "CLAUDE_CONFIG_DIR": "/profiles/pat/claude-login"}
    plan = {"JOB_PIPELINE_OWN_AI_KEY": "1", "JOB_PIPELINE_OWN_AGENT": "claude"}
    agent.check_own_key(agent.AgentSpec("claude"), plan)


def test_on_an_accounts_copilot_plan_the_copilot_agent_runs_on_its_token(windows):
    own = {"PATH": "/bin", "JOB_PIPELINE_OWN_AI_KEY": "1", "JOB_PIPELINE_OWN_AGENT": "copilot",
           "COPILOT_GITHUB_TOKEN": "gho_own", "GH_TOKEN": "", "GITHUB_TOKEN": ""}  # fmt: skip
    expected = {"PATH": "/bin", "COPILOT_GITHUB_TOKEN": "gho_own"}
    assert agent.child_env(own, backend="copilot") == expected
    agent.check_own_key(agent.AgentSpec("copilot"), own)
    with pytest.raises(agent.LLMError, match="Copilot"):
        agent.check_own_key(agent.AgentSpec("claude"), own)  # nothing signs claude in
