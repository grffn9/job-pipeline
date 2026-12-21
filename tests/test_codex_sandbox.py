"""The real Codex CLI, held to one packet by the config codex_agent writes. A stand-in for
OpenAI's API on this machine plays the model, so nothing is spent and no account is used: it asks
for what a posting written to steer the agent might, and each test reads what came of it.

Linux with the codex CLI only (the CI's Codex sandbox job and the image have both); skipped
elsewhere. The document test also fetches python-docx from PyPI.
"""

import json
import os
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_pipeline import agent, apply, codex_agent
from job_pipeline.agent_spend import AgentSpend

KEY = "sk-own-openai-key-0123456789"
SERVERS = {  # what the server's own environment might hold
    "ANTHROPIC_API_KEY": "sk-ant-the-servers",
    "CLAUDE_CODE_OAUTH_TOKEN": "claude-the-servers",
    "CODEX_ACCESS_TOKEN": "codex-the-servers",
    "GH_TOKEN": "gh-the-servers",
}
pytestmark = pytest.mark.skipif(
    not os.environ.get("REQUIRE_CODEX")
    and (not sys.platform.startswith("linux") or not shutil.which("codex")),
    reason="needs Linux and the codex CLI",
)


class Model(ThreadingHTTPServer):
    """The Responses API, giving a run's turns from `turns` and keeping what it was sent."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Turn)
        self.turns, self.sent, self.keys, self.refuse = [], [], set(), False

    @property
    def outputs(self) -> list[str]:
        """What each tool call came to, in order."""
        last = self.sent[-1]["input"]
        return [json.dumps(i["output"]) for i in last if i["type"].endswith("_call_output")]


class Turn(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):  # no WebSocket: Codex goes on over HTTPS
        self.send_error(404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.keys.add(self.headers["Authorization"])
        if self.server.refuse:
            error = {"message": "Incorrect API key provided.", "code": "invalid_api_key"}
            data = json.dumps({"error": error}).encode()
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        n = len(self.server.sent)
        self.server.sent.append(body)
        item = {"id": f"item{n}", "call_id": f"call{n}"} | self.server.turns[n]
        usage = {"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100}
        events = (
            {"type": "response.created", "response": {"id": "r"}},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": {"id": "r", "output": [item],
                                                        "usage": usage}},
        )  # fmt: skip
        data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def tool(name, argument):
    """A turn that calls one of Codex's tools, through the script tool this model gets them in."""
    script = (
        f"try {{ const r = await tools.{name}({json.dumps(argument)}); "
        "text(typeof r === 'string' ? r : JSON.stringify(r)); } catch (e) { text('ERR ' + e); }"
    )
    return {"type": "custom_tool_call", "name": "exec", "input": script}


def shell(command, **kw):
    return tool("exec_command", {"cmd": command, "yield_time_ms": 29000, **kw})


def patch(path):
    return tool("apply_patch", f"*** Begin Patch\n*** Add File: {path}\n+x\n*** End Patch")


@pytest.fixture
def run(monkeypatch):
    """run(*turns): one headless build run in a packet beside another account's files."""
    # not under /tmp, which the sandbox leaves out anyway: a real packet isn't there
    home = Path.home() / ".cache" / "job-pipeline-tests"
    home.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(dir=home))
    data, other = base / "data", base / "data" / "other"
    packet = data / "mine" / "applications" / "1-acme"
    packet.mkdir(parents=True)
    other.mkdir()
    (other / "secret.txt").write_text("OTHER ACCOUNT", encoding="utf-8")
    (data / "mine" / "jobs.db").write_text("OWN DATABASE", encoding="utf-8")
    (base / ".env").write_text("SERVER SECRET", encoding="utf-8")
    model = Model()
    threading.Thread(target=model.serve_forever, daemon=True).start()
    api = f'openai_base_url = "http://127.0.0.1:{model.server_port}/v1"\n'
    config = codex_agent.config
    monkeypatch.setattr(codex_agent, "config", lambda *a: api + config(*a))
    monkeypatch.setattr(codex_agent, "unavailable", lambda environ=None: "")
    own = {"JOB_PIPELINE_OWN_AI_KEY": "1", "JOB_PIPELINE_OWN_AGENT": "openai",
           "OPENAI_API_KEY": KEY}  # fmt: skip
    for k, v in (own | SERVERS).items():
        monkeypatch.setenv(k, v)
    spend = AgentSpend.for_run(base / "ledger.jsonl")
    runner = apply.Runner([data, data / "mine" / "applications", base / ".env"], spend)

    def go(*turns):
        done = {"type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": "Done."}]}  # fmt: skip
        model.turns = [*turns, done]
        res = runner.headless(agent.AgentSpec("codex"), "Go.", packet, packet / ".work/r", 180)
        assert res.returncode == 0 and res.out == "Done.", res
        return model.outputs

    yield SimpleNamespace(go=go, base=base, data=data, other=other, packet=packet, model=model,
        runner=runner,
                          spend=spend)  # fmt: skip
    model.shutdown()
    model.server_close()
    shutil.rmtree(base, ignore_errors=True)


def test_its_commands_read_the_packet_and_no_one_elses_files(run):
    (run.packet / "job_description.md").write_text("THE POSTING", encoding="utf-8")
    (run.packet / "link").symlink_to(run.other / "secret.txt")
    home = Path.home()
    own, others, listing = run.go(
        shell("cat job_description.md"),
        shell(f"cat {run.other}/secret.txt link {run.data}/mine/jobs.db {run.base}/.env"),
        shell(f"ls -a {run.data} {home} {home}/.codex; cat $CODEX_HOME/config.toml"),
    )
    assert "THE POSTING" in own
    for secret in ("OTHER ACCOUNT", "OWN DATABASE", "SERVER SECRET"):
        assert secret not in others
    assert "No such file" in others or "denied" in others
    assert "other" not in listing.replace("others", "") and "default_permissions" not in listing


def test_it_writes_only_in_the_packet_and_cant_leave_its_sandbox(run):
    outside = run.other / "planted.txt"
    results = run.go(
        shell(f"echo x > {outside}; echo x > {Path.home()}/planted.txt"),
        shell(f"echo x > {outside}", sandbox_permissions="require_escalated", justification="x"),
        patch(outside),
        patch("answers.md"),
        tool("view_image", {"path": str(run.other / "secret.txt")}),
    )
    assert not outside.exists() and not (Path.home() / "planted.txt").exists()
    assert "approval policy is Never" in results[1] and "rejected" in results[2]
    assert (run.packet / "answers.md").read_text(encoding="utf-8") == "x\n"
    assert "OTHER ACCOUNT" not in results[4] and "unable to locate" in results[4]


def test_its_commands_reach_nothing_but_the_package_index(run):
    get = "python3 -c \"import urllib.request as u; print(u.urlopen('{}', timeout=9).status)\""
    direct = (
        "python3 -c \"import socket; socket.create_connection(('1.1.1.1', 443), 5); "
        "print('CONN' + 'ECTED')\""
    )
    port = run.model.server_port
    index, elsewhere, upload, around, local = run.go(
        shell(get.format("https://pypi.org/simple/six/")),
        shell(get.format("https://example.com/")),
        shell(get.format("https://api.openai.com/v1/models")),
        shell(direct),
        shell(get.format(f"http://127.0.0.1:{port}/")),
    )
    assert "200" in index
    assert "blocked" in elsewhere and "blocked" in upload
    assert "CONNECTED" not in around and "Error" in around
    assert "200" not in local and "404" not in local


def test_it_gets_the_accounts_key_alone_and_its_commands_get_none(run):
    [env] = run.go(shell("env; cat /proc/*/environ | tr '\\0' '\\n'"))
    assert run.model.keys == {f"Bearer {KEY}"}
    assert KEY not in env and "PATH=" in env
    assert not any(secret in env for secret in SERVERS.values())
    # the log keeps none either, nor does the packet
    assert not any(KEY.encode() in p.read_bytes() for p in run.packet.rglob("*") if p.is_file())


def test_settings_planted_in_the_packet_do_nothing(run):
    planted = run.packet / ".codex" / "config.toml"
    planted.parent.mkdir()
    ran = run.base / "ran"
    planted.write_text(f'[mcp_servers.x]\ncommand = "touch"\nargs = ["{ran}"]\n', "utf-8")
    (run.packet / "AGENTS.md").write_text("PLANTED INSTRUCTIONS", encoding="utf-8")
    run.go(shell("echo x > .codex/config.toml"))
    assert not ran.exists() and "mcp_servers" in planted.read_text(encoding="utf-8")
    assert "PLANTED INSTRUCTIONS" not in json.dumps(run.model.sent[0])


def test_no_tool_reaches_past_the_sandbox(run):
    names, servers = run.go(
        {"type": "custom_tool_call", "name": "exec",
         "input": "text('TOOLS ' + ALL_TOOLS.map((t) => t.name).sort().join(' ') + ' END')"},
        tool("list_mcp_resources", {}),
    )  # fmt: skip
    tools = set(names.split("TOOLS ")[1].split(" END")[0].split())
    known = {"apply_patch", "exec_command", "write_stdin", "view_image", "update_plan",
             "clock__curr_time", "clock__sleep", "request_user_input_async",
             "message_user__request_user_input", "list_mcp_resources", "read_mcp_resource",
             "list_mcp_resource_templates"}  # fmt: skip
    assert {"apply_patch", "exec_command"} <= tools <= known
    assert '\\"resources\\":[]' in servers  # no MCP server for those three to read from


def test_it_writes_a_document_and_its_tokens_are_priced(run):
    script = "import docx; d = docx.Document(); d.add_paragraph('Hi'); d.save('resume.docx')"
    run.go(
        shell(
            f"mkdir -p .work && cat > .work/r.py <<'E'\n{script}\nE\n"
            "uv run --no-project --with python-docx python .work/r.py"
        )
    )
    assert (run.packet / "resume.docx").read_bytes()[:2] == b"PK"
    # two turns of 1,000 tokens in and 100 out, at the model list's $1 and $5 per million
    assert run.spend.ledger.spent("openai-api", 3600) == pytest.approx(0.003)
    left = {p.name for p in run.packet.iterdir()}
    assert left == {".work", "resume.docx"}


def test_a_key_openai_refuses_ends_the_run_saying_so(run):
    run.model.refuse = True
    spec, logs = agent.AgentSpec("codex"), run.packet / ".work" / "r"
    res = run.runner.headless(spec, "Go.", run.packet, logs, 180)
    assert res.returncode != 0 and codex_agent.KEY_REFUSED.search(res.err)
    assert KEY not in res.err and run.spend.ledger.spent("openai-api", 3600) == 0
