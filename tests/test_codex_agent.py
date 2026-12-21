"""The Codex packet agent's flags, config, environment and events. No CLI runs here:
test_codex_sandbox.py runs the real one."""

import json
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_pipeline import agent, apply, codex_agent
from job_pipeline.codex_agent import Tokens, read_events
from job_pipeline.llm import LLMError

real_unavailable = codex_agent.unavailable  # before conftest's no_codex
CODEX = agent.AgentSpec("codex")
OWN = {
    "PATH": "/bin",
    "JOB_PIPELINE_OWN_AI_KEY": "1",
    "JOB_PIPELINE_OWN_AGENT": "openai",
    "OPENAI_API_KEY": "sk-own-openai-key-0123456789",
}


@pytest.fixture
def codex(codex_here, monkeypatch, tmp_path):
    """A server with codex and uv, whose sandbox probe is recorded rather than run."""
    monkeypatch.setattr(codex_agent.shutil, "which", lambda name: f"/opt/{name}")
    monkeypatch.setattr(agent, "agent_uv_cache", lambda: tmp_path / "cache" / "agent-uv")
    for k, v in OWN.items():
        monkeypatch.setenv(k, v)
    probe = SimpleNamespace(calls=[], code=0, err="")

    def run(command, **kw):
        probe.calls.append((command, kw["env"]))
        return subprocess.CompletedProcess(command, probe.code, "uv 1", probe.err)

    monkeypatch.setattr(codex_agent.subprocess, "run", run)
    return probe


@pytest.fixture
def packet(tmp_path):
    folder = tmp_path / "data" / "applications" / "12-acme"
    folder.mkdir(parents=True)
    return folder


def config(packet, private=(), **kw):
    cache, temp = packet.parents[2] / "uv", packet.parents[2] / "tmp"
    text = codex_agent.config(packet, private, cache, temp, agent.SANDBOX_DOMAINS)
    return tomllib.loads(text)


def test_an_unattended_run_reads_the_prompt_from_stdin_and_keeps_no_session(codex):
    argv = agent.headless_argv(CODEX)
    assert argv[:3] == ["/opt/codex", "exec", "--json"] and argv[-1] == "-"
    assert {"--ephemeral", "--ignore-rules", "--strict-config"} <= set(argv)
    assert argv[argv.index("--model") + 1] == codex_agent.MODEL
    assert not any("bypass" in a or "danger" in a or a in ("--sandbox", "-s") for a in argv)


def test_its_tools_reach_the_packet_and_the_package_index_alone(codex, packet, tmp_path):
    private = [tmp_path / "data", tmp_path / "data" / "applications", tmp_path / "missing"]
    made = config(packet, private)
    assert made["default_permissions"] == "packet" and made["approval_policy"] == "never"
    assert "sandbox_mode" not in made  # which would replace the profile
    profile = made["permissions"]["packet"]
    files = dict(profile["filesystem"])
    assert files.pop(":workspace_roots")["."] == "write"
    writable = {Path(p).name for p, access in files.items() if access == "write"}
    assert writable == {"uv", "tmp"}  # uv's own cache for agents and the run's temp folder
    # one rule for the outermost private folder: its files can't be denied again inside it
    denied = [p for p, access in files.items() if access == "deny"]
    assert denied == [str((tmp_path / "data").resolve())]
    assert ":root" not in files
    assert profile["network"]["enabled"] is True and made["features"]["network_proxy"] is True
    assert profile["network"]["domains"] == dict.fromkeys(agent.SANDBOX_DOMAINS, "allow")


def test_everything_else_codex_could_reach_is_off(codex, packet):
    made = config(packet)
    assert made["web_search"] == "disabled" and made["agents"]["enabled"] is False
    assert not any(made["features"][f] for f in ("apps", "plugins", "hooks", "browser_use"))
    # what an earlier run may have left in the packet is neither settings nor instructions
    assert made["projects"] == {str(packet.resolve()): {"trust_level": "untrusted"}}
    assert made["project_doc_max_bytes"] == 0
    assert made["shell_environment_policy"]["ignore_default_excludes"] is False
    assert "mcp_servers" not in made


def test_it_signs_in_with_the_accounts_openai_key_alone(codex, monkeypatch):
    env = agent.child_env(
        OWN
        | {
            "GEMINI_API_KEY": "AIza-own",
            "ANTHROPIC_API_KEY": "sk-ant-own",
            "CLAUDE_CODE_OAUTH_TOKEN": "the server's",
            "CODEX_HOME": "/home/server/.codex",
            "CODEX_ACCESS_TOKEN": "the server's",
            "OPENAI_BASE_URL": "https://elsewhere.example",
            "GH_TOKEN": "gh",
            "JOB_PIPELINE_DB": "/data/jobs.db",
        },
        backend="codex",
    )
    env.pop("UV_CACHE_DIR", None)  # set where the claude agent is sandboxed
    assert env == {"PATH": "/bin", "CODEX_API_KEY": OWN["OPENAI_API_KEY"]}
    assert "CODEX_API_KEY" not in agent.child_env({"OPENAI_API_KEY": "sk-server"}, "codex")


def test_codex_runs_only_on_an_accounts_own_openai_key():
    agent.check_own_key(CODEX, OWN)
    with pytest.raises(LLMError, match="own OpenAI key"):
        agent.check_own_key(CODEX, {"OPENAI_API_KEY": "sk-server"})
    with pytest.raises(LLMError, match="not codex"):
        agent.check_own_key(CODEX, OWN | {"JOB_PIPELINE_OWN_AGENT": "anthropic"})
    with pytest.raises(LLMError, match="Codex on OpenAI, not claude"):
        agent.check_own_key(agent.AgentSpec("claude"), OWN)


def test_codex_is_never_handed_the_terminal(codex):
    with pytest.raises(LLMError, match="interactive"):
        agent.interactive_argv(CODEX, "Go.")


@pytest.mark.parametrize(
    "windows, env, which, why",
    [
        (True, {}, "/bin/codex", "Windows"),
        (False, {"JOB_PIPELINE_AGENT_SANDBOX": "off"}, "/bin/codex", "sandbox is off"),
        (False, {"JOB_PIPELINE_AGENT_SANDBOX": "of"}, "/bin/codex", "sandbox is off"),
        (False, {}, None, "isn't installed"),
        (False, {}, "/bin/codex", ""),
    ],
)
def test_it_runs_only_where_its_sandbox_does(monkeypatch, windows, env, which, why):
    monkeypatch.setattr(codex_agent, "WINDOWS", windows)
    monkeypatch.setattr(codex_agent.shutil, "which", lambda name: which)
    said = real_unavailable(env)
    assert why in said and bool(said) == bool(why)


def test_where_it_cant_run_no_argv_is_made():
    with pytest.raises(LLMError, match="can't be built on an OpenAI key here"):
        agent.headless_argv.__globals__["codex_agent"].argv()


def test_each_run_has_a_folder_of_its_own_gone_when_it_ends(codex, packet):
    with agent.run_env(CODEX, packet) as env:
        home = Path(env["CODEX_HOME"])
        assert (home / "config.toml").is_file() and packet not in home.parents
        assert env["HOME"] != str(Path.home()) and Path(env["TMPDIR"]).is_dir()
        assert env["CODEX_API_KEY"] == OWN["OPENAI_API_KEY"]
        assert OWN["OPENAI_API_KEY"] not in (home / "config.toml").read_text(encoding="utf-8")
        (packet / ".git").mkdir()  # as Codex's sandbox leaves behind
        (packet / ".agents").mkdir()
        (packet / ".agents" / "kept").write_text("x", encoding="utf-8")
    assert not home.parent.exists()
    assert not (packet / ".git").exists() and (packet / ".agents" / "kept").exists()
    ((command, probed),) = codex.calls
    assert command[1:4] == ["sandbox", "-P", "packet"] and "CODEX_API_KEY" not in probed


def test_a_sandbox_that_cant_start_stops_the_run_before_openai_is_asked(codex, packet, monkeypatch):
    codex.code, codex.err = 1, "bwrap: No permissions to create new namespace"
    monkeypatch.setattr(agent, "run_headless", lambda *a: pytest.fail("ran without a sandbox"))
    with pytest.raises(LLMError, match="can't start here: bwrap: No permissions"):
        apply.Runner().headless(CODEX, "Go.", packet, packet / ".work", 60)


def events(*rows):
    return "\n".join(json.dumps(r) for r in rows) + "\nnot json\n"


def message(text):
    return {"type": "item.completed", "item": {"type": "agent_message", "text": text}}


USED = {"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 4,
                                            "output_tokens": 3}}  # fmt: skip


@pytest.mark.parametrize(
    "out, expected",
    [
        (events(message("Working."), message("Done."), USED), ("Done.", "", Tokens(10, 3))),
        (events({"type": "error", "message": "Reconnecting"}, message("Done."), USED),
         ("Done.", "", Tokens(10, 3))),
        (events({"type": "error", "message": "x"},
                {"type": "turn.failed", "error": {"message": "401 Unauthorized"}}),
         ("", "401 Unauthorized", None)),
        (events(message("Half")), ("Half", "", None)),  # killed
        (events({"type": "turn.completed", "usage": {"input_tokens": "a"}}), ("", "", None)),
        ("", ("", "", None)),
    ],
)  # fmt: skip
def test_a_runs_events_give_its_reply_its_failure_and_its_tokens(out, expected):
    assert read_events(out) == expected
