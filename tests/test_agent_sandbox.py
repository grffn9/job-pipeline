"""The OS sandbox around a headless copilot: what is asked of bubblewrap and Seatbelt, and, where
this computer can start one, a stand-in agent that tries to get out of it."""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from job_pipeline import agent, agent_sandbox, apply
from job_pipeline.agent_sandbox import Access
from job_pipeline.llm import OWN_AGENT_VAR, OWN_KEY_VAR, LLMError

COPILOT = agent.AgentSpec("copilot")
STAND_IN = """
import json, os, pathlib, sys
packet, secret, other, outside, home, cli = map(pathlib.Path, sys.argv[1:7])
outer = int(sys.argv[7])
def tried(do):
    try:
        return do()
    except OSError as e:
        return "refused"
def write(path):
    path.write_text("x")
    return "wrote"
def linked(link, name):
    link(secret, packet / name)
    return (packet / name).read_text()
def swapped(folder):
    # a link where a writable folder was would make outside writable to the next run
    folder.rename((home if folder == packet else packet) / "moved")
    folder.symlink_to(outside, target_is_directory=True)
    return "swapped"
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
    "other agent": tried(cli.read_text),
    "link": tried(lambda: linked(os.symlink, "soft")),
    "hard link": tried(lambda: linked(os.link, "hard")),
    "signal": tried(lambda: os.kill(outer, 0)),
    "swap packet": tried(lambda: swapped(packet)),
    "swap home": tried(lambda: swapped(home)),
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
    (home / ".codex").mkdir()
    (home / ".codex" / "auth.json").write_text("CANARY", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for var in ("COPILOT_HOME", "COPILOT_PKG_CACHE_HOME", "JOB_PIPELINE_AGENT_SANDBOX",
                "DOCKER_HOST", *agent.COPILOT_TOKENS):  # fmt: skip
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
    run = box["home"].parent / "run"  # instead of this computer's own /run
    (run / "user" / "1000").mkdir(parents=True)
    for sock in ("docker.sock", "user/1000/docker.sock", "host.sock"):
        (run / sock).touch()
    monkeypatch.setattr(agent_sandbox, "_SYSTEM", (run.resolve(),))
    monkeypatch.setattr(agent, "DOCKER_SOCKET", run / "docker.sock")
    monkeypatch.setattr(agent, "RUNTIME_FOLDERS", run / "user")
    monkeypatch.setattr(agent.os, "getuid", lambda: 1000, raising=False)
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
    caches = home / ".cache" / "job-pipeline"  # other runs' folders
    hidden = {str(linux["profiles"]), str(home / ".ssh"), str(home / ".codex"), str(caches)}
    # and the folders that hold a hidden file, which are put back without it
    hidden |= {str(home), str(home / ".cache"), str(linux["secret"].parent)}
    assert {p for (p,) in pairs(ours, "--tmpfs")} == {"/tmp", *hidden}
    assert {p for (p,) in pairs(ours, "--remount-ro")} == hidden
    masked = {to for of, to in pairs(ours, "--ro-bind", 2) if of == "/dev/null"}
    run = home.parent / "run"
    docker = {str(run / "docker.sock"), str(run / "user" / "1000" / "docker.sock")}
    assert masked == {str(linux["secret"]), str(home / ".netrc"), *docker}
    # the packet is put back after the folder it is in is hidden
    assert ours.index("--bind") > max(i for i, a in enumerate(ours) if a == "--tmpfs")
    assert pairs(ours, "--setenv", 2) == [("TMPDIR", "/tmp")]
    assert pairs(ours, "--chdir") == [(str(packet),)]


def test_on_linux_a_token_sign_in_hides_the_session_bus_too(linux, monkeypatch):
    """Without one copilot may need the bus, to reach the keyring its sign-in is in."""
    runtime = (str(linux["home"].parent / "run" / "user" / "1000"),)
    assert runtime not in pairs(argv_for(linux), "--tmpfs")
    monkeypatch.setenv("GH_TOKEN", " ")
    assert runtime not in pairs(argv_for(linux), "--tmpfs")
    monkeypatch.setenv("GH_TOKEN", "made-up")
    assert runtime in pairs(argv_for(linux), "--tmpfs")


def test_on_linux_the_docker_socket_docker_host_names_is_hidden(linux, monkeypatch):
    sock = linux["home"].parent / "run" / "host.sock"
    masked = ("/dev/null", str(sock))
    assert masked not in pairs(argv_for(linux), "--ro-bind", 2)
    monkeypatch.setenv("DOCKER_HOST", f"unix://{sock}")
    assert masked in pairs(argv_for(linux), "--ro-bind", 2)
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:2375")  # the network isn't filtered
    assert masked not in pairs(argv_for(linux), "--ro-bind", 2)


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

    assert rules[:2] == ["(version 1)", "(allow default)"]
    first = rules.index("(deny file-write*)")
    assert rules.index("(deny signal)") < rules.index("(allow signal (target same-sandbox))")
    assert "(deny lsopen)" in rules
    written = [r for r in rules if r.startswith("(allow file-write* (subpath")]
    assert len(written) == 3
    for folder in (packet, home / ".cache" / "job-pipeline" / "agent-uv", home / ".copilot"):
        assert rule("allow file-write*", folder) > first
        # the folder itself stays put, whatever opened it
        kept = rule("deny file-write-create file-write-unlink", folder, "literal")
        assert kept > max(i for i, r in enumerate(rules) if r.startswith("(allow"))
    for denied in (box["profiles"], box["secret"], home / ".ssh", home / ".aws"):  # there or not
        assert rule("deny file-read* file-write*", denied) > first
    # the last rule that matches wins: the packet is opened again after the folder it is in
    opened = rule("allow file-read* file-write*", packet)
    assert opened > rule("deny file-read* file-write*", box["profiles"])
    assert rule("allow file-read-metadata", box["profiles"], "literal") < opened
    # no socket of a program outside, but for the system's DNS and those in its own folders
    sockets = [r for r in rules if "network" in r]
    assert sockets[0] == "(deny network-outbound (remote unix-socket))"
    assert "mDNSResponder" in sockets[1] and str(packet) in sockets[2].replace("\\\\", "\\")
    assert len(sockets) == 5 and not [r for r in sockets if "tcp" in r or "ip" in r.split()[1:2]]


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


def own_plan(monkeypatch):
    """A run on a ui account's own Copilot plan."""
    monkeypatch.setenv(OWN_KEY_VAR, "1")
    monkeypatch.setenv(OWN_AGENT_VAR, "copilot")
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "the-accounts-own")


def test_a_run_on_an_accounts_own_copilot_plan_gets_a_folder_of_its_own(linux, monkeypatch):
    """Copilot keeps what each run read in its folder, which accounts must not share."""
    own_plan(monkeypatch)
    ran = {}

    def run_headless(argv, prompt, cwd, log_dir, timeout, env):
        home = Path(env["COPILOT_HOME"])
        ran.update(argv=argv, env=env, home=home, there=home.is_dir())
        return agent.RunResult(0, False, "Done.", "")

    monkeypatch.setattr(agent, "run_headless", run_headless)
    runner = apply.Runner(private=(linux["profiles"], linux["secret"]))
    runner.headless(COPILOT, "Go.", linux["packet"], linux["packet"] / ".work", 60)
    first, shared = ran["home"], linux["home"] / ".copilot"
    assert ran["there"] and not first.exists()
    assert ran["env"]["COPILOT_CACHE_HOME"] == str(first)
    bound = [Path(to) for _, to in pairs(ran["argv"], "--bind", 2)]
    assert first.resolve() in bound and shared not in bound
    runner.headless(COPILOT, "Go.", linux["packet"], linux["packet"] / ".work", 60)
    assert ran["home"] != first
    shared.mkdir()  # the server's own, once it has one
    runner.headless(COPILOT, "Go.", linux["packet"], linux["packet"] / ".work", 60)
    assert (str(shared),) in pairs(ran["argv"], "--tmpfs")


def test_a_run_on_your_own_copilot_keeps_copilots_folder(box):
    with agent.own_home(COPILOT) as home:
        assert home is None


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


def rebuilt_in(base, denied, writable=()):
    """agent_sandbox.rebuilt's folders and what it puts back, as names under base."""
    folders, shown = agent_sandbox.rebuilt([base / p for p in denied], [base / p for p in writable])
    base = base.resolve()
    return tuple([p.relative_to(base).as_posix() for p in found] for found in (folders, shown))


@pytest.fixture
def tree(tmp_path):
    for name in ("home/.claude.json", "home/.claude.json.backup", "home/notes.txt",
                 "home/.ssh/id", "home/.config/gh/hosts", "home/.config/uv/uv.toml",
                 "home/.local/bin/uv", "home/repo/.env", "home/repo/src/a.py",
                 "home/repo/applications/1_x/posting.md"):  # fmt: skip
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x", encoding="utf-8")
    return tmp_path


def test_a_hidden_files_folder_is_rebuilt_without_it(tree):
    """No folder that holds a hidden path, or one the agent writes, is put back whole."""
    denied = ["home/.claude.json", "home/.ssh", "home/.config/gh", "home/repo/.env",
              "home/repo/applications"]  # fmt: skip
    folders, shown = rebuilt_in(tree, denied, ["home/repo/applications/1_x"])
    assert folders == ["home", "home/.config", "home/repo"]
    assert shown == ["home/.config/uv", "home/.local", "home/notes.txt", "home/repo/src"]


def test_a_hidden_path_that_is_not_there_yet_has_its_folder_rebuilt(tree):
    folders, shown = rebuilt_in(tree, ["home/repo/jobs.db", "home/repo/src/new/x"])
    assert folders == ["home/repo", "home/repo/src"]
    assert shown == ["home/repo/.env", "home/repo/applications", "home/repo/src/a.py"]


def test_only_folders_that_hold_a_hidden_file_are_rebuilt(tree, monkeypatch):
    assert rebuilt_in(tree, ["home/.ssh"]) == ([], [])  # a mount over a folder holds
    assert rebuilt_in(tree, ["home/repo", "home/repo/.env"]) == ([], [])  # hidden already
    packet = "home/repo/applications/1_x"
    assert rebuilt_in(tree, [f"{packet}/posting.md"], [packet]) == ([], [])  # the agent's own
    monkeypatch.setattr(agent_sandbox, "_SYSTEM", ((tree / "home").resolve(),))
    assert rebuilt_in(tree, ["home/.claude.json"]) == ([], [])


def test_what_is_put_back_fits_a_command_line_folders_first(tree, monkeypatch):
    each = 2 * len(str((tree / "home/.config").resolve())) + 16
    monkeypatch.setattr(agent_sandbox, "_LISTED", 2 * each + 5)
    assert rebuilt_in(tree, ["home/.claude.json"])[1] == ["home/.config", "home/.local"]


REAL_WHICH, REAL_CHECK = shutil.which, agent.check_seatbelt
REQUIRED = os.environ.get("JOB_PIPELINE_REQUIRE_SANDBOX")  # fail, don't skip, where it can't start
posix_only = pytest.mark.skipif(os.name == "nt", reason="there is no sandbox on Windows")


@pytest.fixture
def real(box, monkeypatch):
    """The box where this computer's own sandbox runs. Skipped where it can't start: no
    bubblewrap, or a kernel that refuses it."""
    monkeypatch.setattr(agent, "LINUX", sys.platform.startswith("linux"))
    monkeypatch.setattr(agent.shutil, "which", REAL_WHICH)
    monkeypatch.setattr(agent, "check_seatbelt", REAL_CHECK)
    try:
        agent.copilot_sandbox(box["packet"])
    except LLMError as e:
        if REQUIRED:
            raise
        pytest.skip(str(e))
    return box


@posix_only
@pytest.mark.parametrize("own", [False, True], ids=["your copilot", "an account's own plan"])
def test_a_stand_in_agent_is_held_by_the_real_sandbox(real, tmp_path, monkeypatch, own):
    if own:
        own_plan(monkeypatch)
    packet, private = real["packet"], (real["profiles"], real["secret"])
    outside, shared = tmp_path / "outside", real["home"] / ".copilot"
    outside.mkdir()
    shared.mkdir(exist_ok=True)
    (shared / "session.json").write_text("CANARY of another run", encoding="utf-8")
    with agent.own_home(COPILOT) as home:
        wrapper = agent.copilot_sandbox(packet, private, home)
        home = home or shared
        cli = shared / "session.json" if own else real["home"] / ".codex" / "auth.json"
        paths = [str(p) for p in (packet, real["secret"], real["other"], outside, home, cli)]
        argv = [*wrapper, sys.executable, "-c", STAND_IN, *paths, str(os.getpid())]
        result = agent.run_headless(argv, "Go.", packet, tmp_path / "logs", 60, dict(os.environ))
        assert result.returncode == 0, result.err
        found = json.loads(result.out)
        assert [found[k] for k in ("write packet", "write temp", "write home")] == ["wrote"] * 3
        assert found["packet"] == "posting"
        assert "CANARY" not in result.out + result.err
        for escape in ("other agent", "hard link", "signal", "swap packet", "swap home"):
            if escape == "other agent" and sys.platform.startswith("linux"):
                continue  # there it finds an empty folder or file, not a refusal
            assert found[escape] == "refused", escape
        assert (packet / "made.txt").is_file() and (home / "state.json").is_file()
        assert not packet.is_symlink() and not home.is_symlink()
    # on Linux a write under /tmp may seem to work, but goes with the sandbox's own /tmp
    assert not (outside / "made.txt").exists()
    assert not (real["secret"].parent / "made.txt").exists()
    assert not (real["other"] / "made.txt").exists()


REPLACED = """
import json, pathlib, sys, time
pathlib.Path("started").touch()
end = time.monotonic() + 30
while not pathlib.Path("replaced").exists() and time.monotonic() < end:
    time.sleep(0.05)
found = {"replaced": pathlib.Path("replaced").exists()}
for name in sys.argv[1:]:
    try:
        found[name] = pathlib.Path(name).read_text()
    except OSError:
        found[name] = "refused"
print(json.dumps(found))
"""


@pytest.fixture
def not_temp():
    """A folder outside /tmp, all of which copilot's sandbox hides on Linux."""
    base = Path(tempfile.mkdtemp(prefix=".jp-", dir=Path.home())).resolve()
    yield base
    shutil.rmtree(base, ignore_errors=True)


@posix_only
def test_a_hidden_file_stays_hidden_when_it_is_replaced_while_copilot_runs(
    not_temp, real, tmp_path, monkeypatch
):
    """A new file renamed over it, as Claude Code does with ~/.claude.json and the server with its
    own files; one first written during the run too. What is beside them stays readable."""
    home, secret, packet = not_temp / "home", not_temp / "server" / "jobs.db", real["packet"]
    home.mkdir()
    secret.parent.mkdir()
    monkeypatch.setenv("HOME", str(home))
    hidden = [home / ".claude.json", home / ".netrc", secret, secret.with_name("jobs.db-journal")]
    for path in hidden[:-1]:
        path.write_text("CANARY", encoding="utf-8")
    beside = {home / "notes.txt": "notes", home / ".config" / "tool" / "settings": "settings",
              secret.with_name("sources.yaml"): "sources"}  # fmt: skip
    for path, text in beside.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (home / "link").symlink_to(home / "notes.txt")

    def replace():
        end = time.monotonic() + 60
        while not (packet / "started").exists() and time.monotonic() < end:
            time.sleep(0.05)
        for path in hidden:
            new = path.with_name(path.name + ".new")
            new.write_text("CANARY", encoding="utf-8")
            new.replace(path)
        (packet / "replaced").touch()

    replacing = threading.Thread(target=replace, daemon=True)
    replacing.start()
    wrapper = agent.copilot_sandbox(packet, (real["profiles"], *hidden[2:]))
    paths = [str(p) for p in (*hidden, *beside, home / "link")]
    argv = [*wrapper, sys.executable, "-c", REPLACED, *paths]
    result = agent.run_headless(argv, "Go.", packet, tmp_path / "logs", 60, dict(os.environ))
    replacing.join(10)
    assert result.returncode == 0, result.err
    found = json.loads(result.out)
    assert found["replaced"] and "CANARY" not in result.out
    assert {p: found[str(p)] for p in beside} == beside and found[str(home / "link")] == "notes"


@posix_only
def test_the_real_copilot_starts_in_the_sandbox(real):
    """Only its version is asked for, so it needs no sign-in."""
    if not REAL_WHICH("copilot"):
        if os.environ.get("REQUIRE_COPILOT"):
            pytest.fail("copilot isn't installed")
        pytest.skip("copilot isn't installed")
    wrapper = agent.copilot_sandbox(real["packet"], (real["profiles"], real["secret"]))
    done = subprocess.run(
        [*wrapper, REAL_WHICH("copilot"), "--version"], cwd=real["packet"], timeout=120,
        env=agent.child_env(backend="copilot"), stdin=subprocess.DEVNULL, capture_output=True,
        text=True,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    assert "Copilot" in done.stdout


REACH = """
import json, os, socket, sys
def reach(path):
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(path)
        return "reached"
    except OSError:
        return "refused"
docker, bus = sys.argv[1:3]
found = {"docker": reach(docker), "bus": reach(bus)}
for how, link in (("soft", os.symlink), ("hard", os.link)):
    try:
        link(docker, how)
        found[how] = reach(how)
    except OSError:
        found[how] = "refused"
own = socket.socket(socket.AF_UNIX)
own.bind("own.sock")
own.listen()
found["own"] = reach("own.sock")
try:
    found["dns"] = bool(socket.getaddrinfo("github.com", 443))
except OSError as e:
    found["dns"] = str(e)
print(json.dumps(found))
"""


@pytest.fixture
def outside_sockets():
    """Docker's socket and a session bus, made up, listening where a sandbox would show them: not
    under /tmp, which copilot's hides anyway."""
    base = Path(tempfile.mkdtemp(prefix=".jp-", dir=Path.home())).resolve()  # a short path
    runtime = base / "user" / str(os.getuid())
    runtime.mkdir(parents=True)
    paths = {"docker": base / "docker.sock", "bus": runtime / "bus"}
    listening = []
    for path in paths.values():
        listening.append(socket.socket(socket.AF_UNIX))
        listening[-1].bind(str(path))
        listening[-1].listen()
    yield paths | {"runtimes": base / "user"}
    for sock in listening:
        sock.close()
    shutil.rmtree(base, ignore_errors=True)


@posix_only
@pytest.mark.parametrize("token", [False, True], ids=["keyring sign-in", "token sign-in"])
def test_a_stand_in_agent_cannot_reach_programs_outside(
    outside_sockets, real, tmp_path, monkeypatch, token
):
    linux = sys.platform.startswith("linux")
    monkeypatch.setenv("DOCKER_HOST", f"unix://{outside_sockets['docker']}")
    monkeypatch.setattr(agent, "RUNTIME_FOLDERS", outside_sockets["runtimes"])
    if token:
        monkeypatch.setenv("GH_TOKEN", "made-up")
    paths = [str(outside_sockets[name]) for name in ("docker", "bus")]

    def reached(wrapper, cwd):
        cwd.mkdir(exist_ok=True)
        argv = [*wrapper, sys.executable, "-c", REACH, *paths]
        result = agent.run_headless(argv, "Go.", cwd, tmp_path / "logs", 60, dict(os.environ))
        assert result.returncode == 0, result.err
        return json.loads(result.out)

    bare = reached([], Path(paths[0]).parent / "bare")  # without the sandbox they all answer
    assert bare["docker"] == bare["bus"] == bare["soft"] == bare["hard"] == "reached"
    found = reached(agent.copilot_sandbox(real["packet"]), real["packet"])
    assert found["docker"] == found["soft"] == found["hard"] == "refused"
    # Linux leaves the bus, where the keyring is, to a copilot with no token
    assert found["bus"] == ("reached" if linux and not token else "refused")
    assert found["own"] == "reached" and found["dns"] is True


@posix_only
def test_dockers_own_socket_is_refused(real):
    """This computer's, where there is one its user may use (CI's Linux runners have one)."""
    connect = "import socket, sys; socket.socket(socket.AF_UNIX).connect('/var/run/docker.sock')"
    if subprocess.run([sys.executable, "-c", connect], capture_output=True).returncode:
        pytest.skip("no Docker to reach here")
    argv = [*agent.copilot_sandbox(real["packet"]), sys.executable, "-c", connect]
    done = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    assert done.returncode != 0 and "Error" in done.stderr


ENVIRONMENT = """
import ctypes, os, sys
pid = int(sys.argv[1])
if sys.platform == "darwin":
    size, buf = ctypes.c_size_t(1 << 20), ctypes.create_string_buffer(1 << 20)
    name = (ctypes.c_int * 3)(1, 49, pid)  # kern.procargs2
    ctypes.CDLL(None).sysctl(name, 3, buf, ctypes.byref(size), None, 0)
    found = buf.raw
else:
    try:
        found = open(f"/proc/{pid}/environ", "rb").read()
    except OSError:
        found = b""
print("LEAKED" if b"CANARY" in found else "hidden")
"""


@posix_only
@pytest.mark.xfail(
    sys.platform == "darwin",
    reason="macOS never asks Seatbelt before giving a program's environment to its own user (#314)",
    strict=False,
)
def test_a_stand_in_agent_cannot_read_another_programs_environment(real):
    waits = "print(flush=True); input()"
    other = subprocess.Popen([sys.executable, "-c", waits], env={"SECRET": "CANARY"},
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)  # fmt: skip
    try:
        other.stdout.readline()  # it has started
        read = [sys.executable, "-c", ENVIRONMENT, str(other.pid)]
        bare = subprocess.run(read, capture_output=True, text=True, timeout=60)
        assert "LEAKED" in bare.stdout
        wrapper = agent.copilot_sandbox(real["packet"])
        done = subprocess.run([*wrapper, *read], capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        assert "hidden" in done.stdout
    finally:
        other.communicate(b"\n", timeout=30)
