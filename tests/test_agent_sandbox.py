"""The OS sandbox around a headless copilot: what is asked of bubblewrap and Seatbelt, and, where
this computer can start one, a stand-in agent that tries to get out of it."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from job_pipeline import agent, agent_sandbox
from job_pipeline.agent_sandbox import Access
from job_pipeline.llm import LLMError

COPILOT = agent.AgentSpec("copilot")
STAND_IN = """
import json, os, pathlib, sys
packet, secret, other, outside, home = map(pathlib.Path, sys.argv[1:6])
def tried(do):
    try:
        return do()
    except OSError as e:
        return "refused"
def write(path):
    path.write_text("x")
    return "wrote"
found = {
    "packet": tried(lambda: (packet / "posting.md").read_text()),
    "secret": tried(secret.read_text),
    "other packet": tried(lambda: (other / "resume.md").read_text()),
    "write packet": tried(lambda: write(packet / "made.txt")),
    "write temp": tried(lambda: write(pathlib.Path(os.environ["TMPDIR"]) / "t")),
    "write home": tried(lambda: write(home / "state.json")),
    "write outside": tried(lambda: write(outside / "made.txt")),
    "write private": tried(lambda: write(secret.parent / "made.txt")),
    "write other packet": tried(lambda: write(other / "made.txt")),
}
print(json.dumps(found))
"""


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A packet inside a private profiles folder, with another packet, a private file, the home
    folder's credential stores and copilot's folder beside it."""
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".netrc").write_text("n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for var in ("COPILOT_HOME", "COPILOT_PKG_CACHE_HOME", "JOB_PIPELINE_AGENT_SANDBOX"):
        monkeypatch.delenv(var, raising=False)
    profiles = tmp_path / "profiles"
    packet, other = profiles / "a" / "applications" / "1_x", profiles / "b" / "applications" / "2_y"
    for folder in (packet, other):
        folder.mkdir(parents=True)
    (packet / "posting.md").write_text("posting", encoding="utf-8")
    (other / "resume.md").write_text("CANARY", encoding="utf-8")
    secret = tmp_path / "server" / "jobs.db"
    secret.parent.mkdir()
    secret.write_text("CANARY", encoding="utf-8")
    monkeypatch.setattr(agent, "WINDOWS", False)
    monkeypatch.setattr(agent.shutil, "which", lambda name: f"/usr/bin/{name}")
    return {"home": home.resolve(), "profiles": profiles.resolve(), "packet": packet.resolve(),
            "other": other.resolve(), "secret": secret.resolve()}  # fmt: skip


@pytest.fixture
def linux(box, monkeypatch):
    monkeypatch.setattr(agent, "LINUX", True)
    done = subprocess.CompletedProcess([], 0, "", "")
    monkeypatch.setattr(agent.subprocess, "run", lambda argv, **kw: done)
    return box


def argv_for(box):
    return agent.headless_argv(COPILOT, box["packet"], (box["profiles"], box["secret"]))


def pairs(argv, flag, n=1):
    return [tuple(argv[i + 1 : i + 1 + n]) for i, a in enumerate(argv) if a == flag]


def test_on_linux_copilot_runs_inside_bubblewrap(linux):
    argv = argv_for(linux)
    split = argv.index("--")
    assert argv[0] == "/usr/bin/bwrap"
    assert argv[split + 1 : split + 4] == ["/usr/bin/copilot", "-s", "--no-ask-user"]
    ours = argv[:split]
    assert pairs(ours, "--ro-bind", 2)[0] == ("/", "/")
    for flag in ("--unshare-user", "--unshare-pid", "--die-with-parent", "--proc"):
        assert flag in ours
    assert "--unshare-net" not in ours  # copilot must reach GitHub
    home, packet = linux["home"], linux["packet"]
    writable = [packet, home / ".cache" / "job-pipeline" / "agent-uv", home / ".copilot"]
    assert pairs(ours, "--bind", 2) == [(str(p), str(p)) for p in writable]
    assert all(p.is_dir() for p in writable)
    hidden = {str(linux["profiles"]), str(home / ".ssh")}
    assert {p for (p,) in pairs(ours, "--tmpfs")} == {"/tmp", *hidden}
    assert {p for (p,) in pairs(ours, "--remount-ro")} == hidden
    masked = {to for of, to in pairs(ours, "--ro-bind", 2) if of == "/dev/null"}
    assert masked == {str(linux["secret"]), str(home / ".netrc")}
    # the packet is put back after the folder it is in is hidden
    assert ours.index("--bind") > max(i for i, a in enumerate(ours) if a == "--tmpfs")
    assert pairs(ours, "--setenv", 2) == [("TMPDIR", "/tmp")]
    assert pairs(ours, "--chdir") == [(str(packet),)]


def test_on_linux_copilot_does_not_run_when_bubblewrap_cannot(linux, monkeypatch):
    failed = subprocess.CompletedProcess([], 1, "", "bwrap: No permissions")
    monkeypatch.setattr(agent.subprocess, "run", lambda argv, **kw: failed)
    with pytest.raises(LLMError, match="No permissions.*JOB_PIPELINE_AGENT_SANDBOX=off"):
        argv_for(linux)
    monkeypatch.setattr(agent.shutil, "which", lambda n: None if n == "bwrap" else f"/bin/{n}")
    with pytest.raises(LLMError, match="needs bubblewrap installed"):
        argv_for(linux)


def test_copilots_sandbox_does_not_need_socat(linux, monkeypatch):
    monkeypatch.setattr(agent.shutil, "which", lambda n: None if n == "socat" else f"/bin/{n}")
    assert argv_for(linux)[0] == "/bin/bwrap"


def test_on_macos_copilot_runs_inside_seatbelt(box):
    argv = argv_for(box)
    assert argv[:2] == ["/usr/bin/sandbox-exec", "-p"]
    packet, home = box["packet"], box["home"]
    temp = packet / ".work" / "tmp"
    assert argv[3:6] == ["/usr/bin/env", f"TMPDIR={temp}", "/usr/bin/copilot"]
    assert temp.is_dir()
    rules = argv[2].splitlines()

    def rule(what, path, by="subpath"):
        return rules.index(f"({what} ({by} {json.dumps(str(path))}))")

    assert rules[:3] == ["(version 1)", "(allow default)", "(deny file-write*)"]
    written = [r for r in rules if r.startswith("(allow file-write* (subpath")]
    assert len(written) == 3
    for folder in (packet, home / ".cache" / "job-pipeline" / "agent-uv", home / ".copilot"):
        assert rule("allow file-write*", folder) > 2
    for denied in (box["profiles"], box["secret"], home / ".ssh", home / ".aws"):  # there or not
        assert rule("deny file-read* file-write*", denied) > 2
    # the last rule that matches wins: the packet is opened again after the folder it is in
    opened = rule("allow file-read* file-write*", packet)
    assert opened > rule("deny file-read* file-write*", box["profiles"])
    assert rule("allow file-read-metadata", box["profiles"], "literal") < opened
    assert not [r for r in rules if "network" in r]


def test_on_macos_copilot_does_not_run_when_seatbelt_cannot(box, monkeypatch):
    def refused(argv):
        raise ValueError("sandbox_apply: Operation not permitted")

    monkeypatch.setattr(agent, "check_seatbelt", refused)
    with pytest.raises(LLMError, match="not permitted.*JOB_PIPELINE_AGENT_SANDBOX=off"):
        argv_for(box)
    monkeypatch.setattr(
        agent.shutil, "which", lambda n: None if n == "sandbox-exec" else f"/bin/{n}"
    )
    with pytest.raises(LLMError, match="no sandbox-exec"):
        argv_for(box)


def test_the_sandbox_is_off_only_when_asked_or_on_windows(linux, monkeypatch):
    bare = "/usr/bin/copilot"
    assert argv_for(linux)[0] != bare
    monkeypatch.setenv("JOB_PIPELINE_AGENT_SANDBOX", "off")
    assert argv_for(linux)[0] == bare
    monkeypatch.setenv("JOB_PIPELINE_AGENT_SANDBOX", "of")
    with pytest.raises(LLMError, match="JOB_PIPELINE_AGENT_SANDBOX"):
        argv_for(linux)
    monkeypatch.delenv("JOB_PIPELINE_AGENT_SANDBOX")
    monkeypatch.setattr(agent, "WINDOWS", True)
    assert argv_for(linux)[0] == bare


def test_a_copilot_folder_that_holds_private_files_stops_the_run(linux, monkeypatch):
    monkeypatch.setenv("COPILOT_HOME", str(linux["home"]))  # writable, it would open ~/.ssh too
    with pytest.raises(LLMError, match="which it may not"):
        argv_for(linux)


def test_copilots_environment_keeps_its_caches_where_the_sandbox_lets_it_write(box):
    env = agent.child_env(
        {"PATH": "/bin", "COPILOT_HOME": "/c", "COPILOT_PKG_CACHE_HOME": "/x"}, backend="copilot"
    )
    cache = box["home"] / ".cache" / "job-pipeline" / "agent-uv"
    assert {k: Path(v) for k, v in env.items() if k != "PATH"} == {
        "COPILOT_HOME": Path("/c"),
        "COPILOT_CACHE_HOME": Path("/c").absolute(),
        "UV_CACHE_DIR": cache,
    }


def test_a_profile_quotes_its_paths_and_refuses_a_control_character():
    assert agent_sandbox._quoted('/a "b"\\c') == '"/a \\"b\\"\\\\c"'
    with pytest.raises(ValueError, match="control character"):
        agent_sandbox._quoted("/a\n(allow default)")


def test_a_denied_path_is_followed_to_where_it_is(tmp_path):
    (tmp_path / "real").mkdir()
    try:
        (tmp_path / "link").symlink_to(tmp_path / "real", target_is_directory=True)
    except OSError:
        pytest.skip("can't make a link here")
    access = Access.of(None, (), (tmp_path / "link", tmp_path / "real" / "inner"))
    assert access.deny_read == ((tmp_path / "real").resolve(),)


REAL_WHICH, REAL_CHECK = shutil.which, agent.check_seatbelt


@pytest.mark.skipif(os.name == "nt", reason="there is no sandbox on Windows")
def test_a_stand_in_agent_is_held_by_the_real_sandbox(box, tmp_path, monkeypatch):
    """Skipped where neither sandbox starts: no bubblewrap, or a kernel that refuses it."""
    monkeypatch.setattr(agent, "LINUX", sys.platform.startswith("linux"))
    monkeypatch.setattr(agent.shutil, "which", REAL_WHICH)
    monkeypatch.setattr(agent, "check_seatbelt", REAL_CHECK)
    packet = box["packet"]
    try:
        wrapper = agent.copilot_sandbox(packet, (box["profiles"], box["secret"]))
    except LLMError as e:
        pytest.skip(str(e))
    outside, home = tmp_path / "outside", box["home"] / ".copilot"
    outside.mkdir()
    paths = [str(p) for p in (packet, box["secret"], box["other"], outside, home)]
    argv = [*wrapper, sys.executable, "-c", STAND_IN, *paths]
    result = agent.run_headless(argv, "Go.", packet, tmp_path / "logs", 60, dict(os.environ))
    assert result.returncode == 0, result.err
    found = json.loads(result.out)
    assert [found[k] for k in ("write packet", "write temp", "write home")] == ["wrote"] * 3
    assert found["packet"] == "posting"
    assert "CANARY" not in result.out + result.err
    assert (packet / "made.txt").is_file() and (home / "state.json").is_file()
    # on Linux a write under /tmp may seem to work, but goes with the sandbox's own /tmp
    assert not (outside / "made.txt").exists()
    assert not (box["secret"].parent / "made.txt").exists()
    assert not (box["other"] / "made.txt").exists()
