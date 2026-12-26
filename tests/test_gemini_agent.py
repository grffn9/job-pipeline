"""The Gemini CLI packet agent on any OS: what a run is given, what its events mean, and the MCP
server its tools come from. test_gemini_sandbox.py runs the real CLI."""

import io
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_pipeline import agent, gemini_agent, llm, packet_tools, plans_agent
from job_pipeline.agent import AgentSpec, RunResult
from job_pipeline.codex_agent import Tokens

KEY = "AIza" + "k" * 35
OWN = {llm.OWN_KEY_VAR: "1", llm.OWN_AGENT_VAR: "gemini", "GEMINI_API_KEY": KEY}
unavailable = gemini_agent.unavailable  # conftest's no_gemini replaces it


def test_it_runs_only_where_its_scripts_sandbox_and_the_cli_do(monkeypatch):
    monkeypatch.setattr(plans_agent, "unavailable", lambda environ=None: "no sandbox")
    assert unavailable({}) == "no sandbox"
    monkeypatch.setattr(plans_agent, "unavailable", lambda environ=None: "")
    monkeypatch.setattr(gemini_agent.shutil, "which", lambda name: None)
    assert "gemini CLI isn't installed" in unavailable({})
    monkeypatch.setattr(gemini_agent.shutil, "which", lambda name: f"/bin/{name}")
    assert unavailable({}) == ""


@pytest.mark.parametrize(
    "env, spec, says",
    [
        ({}, "gemini", "only on an account's own Gemini key"),
        (OWN, "claude", "with Gemini CLI, not claude"),
        (OWN, "codex", "with Gemini CLI, not codex"),
        (OWN | {"GEMINI_API_KEY": ""}, "gemini", "with Gemini CLI"),
        (OWN | {llm.OWN_AGENT_VAR: "openai", "OPENAI_API_KEY": "sk-x"}, "gemini", "with Codex"),
        (OWN | {llm.OWN_AGENT_VAR: "anthropic"}, "gemini", "runs claude, not gemini"),
    ],
)
def test_it_signs_in_only_with_the_accounts_own_gemini_key(env, spec, says):
    with pytest.raises(llm.LLMError, match=says):
        agent.check_own_key(AgentSpec(spec), env)
    agent.check_own_key(AgentSpec("gemini"), OWN)


def test_it_never_starts_without_its_runs_settings(monkeypatch):
    for name, value in OWN.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(llm.LLMError, match="own settings"):
        agent.headless_argv(AgentSpec("gemini"))
    with pytest.raises(llm.LLMError, match="--interactive"):
        agent.interactive_argv(AgentSpec("gemini"), "Go")


def test_its_environment_has_the_accounts_gemini_key_and_no_other_sign_in():
    others = {"OPENAI_API_KEY": "sk-x", "ANTHROPIC_API_KEY": "sk-ant", "GOOGLE_API_KEY": "g",
              "GEMINI_MODEL": "m", "GEMINI_CLI_HOME": "/srv", "GH_TOKEN": "t",
              "CLAUDE_CODE_OAUTH_TOKEN": "c"}  # fmt: skip
    env = agent.child_env(OWN | others | {"PATH": "/bin"}, "gemini")
    assert env == {"PATH": "/bin", "GEMINI_API_KEY": KEY}
    assert "GEMINI_API_KEY" not in agent.child_env({"GEMINI_API_KEY": KEY}, "gemini")


@pytest.fixture
def started(monkeypatch, tmp_path):
    """A run whose gemini process is faked: what it was started with, and what it `says`."""
    seen = SimpleNamespace(says=RunResult(0, False, "", ""))

    def run_headless(argv, prompt, cwd, log_dir, timeout, env):
        home = Path(env["GEMINI_CLI_HOME"])
        settings = json.loads((home / ".gemini" / "settings.json").read_text(encoding="utf-8"))
        assert (cwd / argv[argv.index("--admin-policy") + 1]).is_file()
        vars(seen).update(argv=argv, prompt=prompt, cwd=cwd, env=env, settings=settings,
                          empty=not [p for p in cwd.iterdir() if p.stat().st_size])  # fmt: skip
        return seen.says

    for name, value in OWN.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(gemini_agent, "check", lambda: None)
    monkeypatch.setattr(agent, "run_headless", run_headless)
    monkeypatch.setattr(agent, "agent_uv_cache", lambda: tmp_path / "cache" / "agent-uv")
    seen.packet = tmp_path / "packet"
    seen.packet.mkdir()
    return seen


def go(started, prompt="Go.", spec=None):
    logs = started.packet / ".work" / "resume"
    return gemini_agent.run(spec or AgentSpec("gemini"), prompt, started.packet, logs, 60)


def test_a_run_starts_outside_the_packet_with_only_the_packets_tools(started):
    go(started, "Mail jane@acme.example")
    assert started.empty and not started.cwd.is_relative_to(started.packet)
    assert not started.cwd.parent.exists()  # deleted after the run
    assert started.settings["tools"]["core"] == [] and list(started.settings["mcpServers"]) == [
        "packet"
    ]
    assert started.settings["mcpServers"]["packet"]["args"][-1] == str(started.packet.resolve())
    assert started.prompt.endswith("\n\nMail jane\\@acme.example")
    assert "stands for" not in gemini_agent.message("/no address")
    assert started.argv[1:3] == ["--model", gemini_agent.MODEL]


def events(*items):
    return "\n".join(["not json", "[]", *map(json.dumps, items)])


def said(text):
    return {"type": "message", "role": "assistant", "content": text, "delta": True}


STATS = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 150}


def test_its_reply_is_what_it_said_after_its_last_tool_call():
    out = events(
        {"type": "message", "role": "user", "content": "Go."},
        said("Reading it."),
        {"type": "tool_use", "tool_name": "x"},
        {"type": "tool_result", "status": "success"},
        said("All "),
        said("done."),
        {"type": "result", "status": "success", "stats": STATS},
    )
    # what isn't input is output: 30 of the total were thinking
    assert gemini_agent.read_events(out) == ("All done.", "", Tokens(100, 50))
    assert gemini_agent.read_events(events(said("Half"))) == ("Half", "", None)


def test_a_reply_it_couldnt_use_fails_the_run_though_the_cli_exits_with_0(started):
    error = {"type": "error", "severity": "error", "message": "The model\nsent nothing"}
    ended = {"type": "result", "status": "error", "stats": STATS}
    started.says = RunResult(0, False, events(error, ended), "")
    res = go(started)
    assert (res.returncode, res.err, res.tokens) == (1, "The model sent nothing", Tokens(100, 50))


@pytest.mark.parametrize(
    "said, refused",
    [
        ("[API Error: API key not valid. Please pass a valid API key.]", True),
        ("API_KEY_INVALID", True),
        ("API key expired. Please renew the API key.", True),
        ("You exceeded your current quota", False),
    ],
)
def test_a_refused_key_is_told_from_other_failures(said, refused):
    assert bool(gemini_agent.KEY_REFUSED.search(said)) is refused


# --- the MCP server ---


def ask(tools, method, id=1, **params):
    return packet_tools.answer(
        tools, {"jsonrpc": "2.0", "id": id, "method": method, "params": params}
    )


def use(tools, name, **arguments):
    result = ask(tools, "tools/call", name=name, arguments=arguments)["result"]
    return result["content"][0]["text"], result["isError"]


def test_the_server_does_what_its_tools_say(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(plans_agent, "_sandboxed", lambda *a: ran.append(a) or (0, "made it"))
    tools = plans_agent.Tools(tmp_path)
    assert use(tools, "write_file", path="a/b.md", content="one two") == ("saved", False)
    assert use(tools, "edit_file", path="a/b.md", old="two", new="2") == ("saved", False)
    assert use(tools, "read_file", path="a/b.md", part=1) == ("one 2", False)
    assert use(tools, "list_files") == ("a/b.md (5 bytes)", False)
    assert use(tools, "run_python", path="a/b.md", args=["x"]) == ("made it", False)
    assert ran[0][1] == ["./a/b.md", "x"]


@pytest.mark.parametrize(
    "name, arguments",
    [
        ("read_file", {"path": "../secret.txt"}),
        ("list_files", {"path": ".."}),
        ("write_file", {"path": "../new.txt", "content": "x"}),
        ("write_file", {"path": "a.md"}),  # never empties a file for want of its text
        ("edit_file", {"path": "a.md", "old": "kept"}),
        ("edit_file", {"path": "../secret.txt", "old": "mine", "new": "x"}),
        ("run_python", {"path": "../secret.txt"}),
        ("run_python", {}),
    ],
)
def test_the_server_refuses_what_is_outside_or_incomplete(tmp_path, name, arguments):
    packet = tmp_path / "packet"
    packet.mkdir()
    (packet / "a.md").write_text("kept", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("mine", encoding="utf-8")
    text, failed = use(plans_agent.Tools(packet), name, **arguments)
    assert failed and "mine" not in text
    assert (packet / "a.md").read_text(encoding="utf-8") == "kept"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["packet", "secret.txt"]
    assert (tmp_path / "secret.txt").read_text(encoding="utf-8") == "mine"


def test_the_server_answers_every_request_and_no_notification(tmp_path):
    tools = plans_agent.Tools(tmp_path)
    assert ask(tools, "initialize", protocolVersion="x")["result"]["protocolVersion"] == "x"
    assert [t["name"] for t in ask(tools, "tools/list")["result"]["tools"]] == list(
        packet_tools.TOOLS
    )
    assert ask(tools, "resources/list")["error"]["code"] == packet_tools.METHOD_NOT_FOUND
    assert ask(tools, "tools/call", name="shell")["error"]["code"] == packet_tools.INVALID_PARAMS
    note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert packet_tools.answer(tools, note) is None and packet_tools.answer(tools, []) is None
    replies = io.BytesIO()
    lines = [b"not json", json.dumps(note).encode(), b'{"id": 7, "method": "ping"}']
    packet_tools.serve(tmp_path, io.BytesIO(b"\n".join(lines) + b"\n"), replies)
    assert json.loads(replies.getvalue()) == {"jsonrpc": "2.0", "id": 7, "result": {}}


def test_the_server_answers_on_after_a_call_it_cant_do(tmp_path):
    (tmp_path / "a.md").write_text("kept", encoding="utf-8")
    calls = [
        ("write_file", {"path": "a.md", "content": "half \ud83d"}),
        ("edit_file", {"path": "a.md", "old": "kept", "new": "half \ud83d"}),
        ("read_file", {"path": "a.md", "part": "9" * 5000}),
        ("run_python", {"path": "a.md", "args": ["half \ud83d"]}),
        ("read_file", {"path": "a.md"}),
    ]
    lines = [
        json.dumps({"id": i, "method": "tools/call", "params": {"name": name, "arguments": given}})
        for i, (name, given) in enumerate(calls)
    ]
    replies = io.BytesIO()
    packet_tools.serve(tmp_path, io.BytesIO("\n".join(lines).encode("ascii")), replies)
    results = [json.loads(line)["result"] for line in replies.getvalue().splitlines()]
    assert [r["isError"] for r in results] == [True, True, True, True, False]
    assert results[-1]["content"][0]["text"] == "kept"


def test_the_server_starts_as_the_settings_say(tmp_path):
    (tmp_path / "é.md").write_text("x", encoding="utf-8")
    server = gemini_agent.settings(tmp_path, "m")["mcpServers"]["packet"]
    call = {"id": 1, "method": "tools/call", "params": {"name": "list_files", "arguments": {}}}
    done = subprocess.run([server["command"], *server["args"]], input=json.dumps(call) + "\n",
                          capture_output=True, text=True, timeout=60, cwd=tmp_path)  # fmt: skip
    assert json.loads(done.stdout)["result"]["content"][0]["text"] == "é.md (1 bytes)", done.stderr
    assert server["command"] == sys.executable
