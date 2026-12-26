"""The OS sandbox a headless copilot apply runs in: bubblewrap on Linux, sandbox-exec (Seatbelt)
on macOS, around the whole CLI and everything it starts.

Claude Code sandboxes its own shell (agent.sandbox_settings); Copilot has no such setting. Files
only, and the sockets of programs outside, which could read one for it: copilot itself must reach
GitHub, so the network is left open to its shell too. Paths are
resolved first, since both tools match real paths, not links to them."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

# How to let a sandbox that can't start do so; agent, plans_agent and codex_agent all say it.
ALLOW_SANDBOX = (
    "Allow unprivileged user namespaces (in Docker, run under the repo's deploy/seccomp.json "
    "profile and, on a host with AppArmor such as Ubuntu, its deploy/apparmor-job-pipeline with "
    "JOB_PIPELINE_SYSTEMPATHS=unconfined: see docs/DEPLOY.md)"
)

# Its own process list, so it can't read the environment of processes outside, and no way to gain
# privileges. It ends with job-pipeline, should that be killed.
_BWRAP = ("--unshare-user", "--unshare-pid", "--unshare-ipc", "--die-with-parent",
          "--cap-drop", "ALL")  # fmt: skip
# Files outside the write folders that programs write to as a matter of course.
_MAC_DEVICES = ("/dev/null", "/dev/zero", "/dev/tty", "/dev/stdout", "/dev/stderr")
# Ways to have a program outside the sandbox act for it: opening a file or app, or a signal.
_MAC_OUTSIDE = ("(deny lsopen)", "(deny signal)", "(allow signal (target same-sandbox))")
# Docker's socket, say. System DNS, though, is a socket too. Nothing here hides other programs'
# environment (kern.procargs2): macOS gives it without asking Seatbelt, even under (deny default).
_MAC_SOCKETS = ("(deny network-outbound (remote unix-socket))",
                '(allow network-outbound (literal "/private/var/run/mDNSResponder"))')  # fmt: skip
_MAC_TERMINALS = '(allow file-write* (regex #"^/dev/(ptmx|ttys[0-9]+)$"))'  # a shell of its own


@dataclass(frozen=True)
class Access:
    """What the sandboxed agent may touch: it reads everything but deny_read, and writes only
    packet and write (folders that exist), which it can read again inside a denied folder."""

    packet: Path | None
    write: tuple[Path, ...]
    deny_read: tuple[Path, ...]

    @classmethod
    def of(cls, packet: Path | None, write: Iterable[Path], deny_read: Iterable[Path]) -> Access:
        """With every path made real, and the denied ones inside another denied folder left out.
        ValueError when a writable folder holds a denied path (COPILOT_HOME set to the home
        folder, say), which opening the one would open too."""
        real = sorted({Path(p).expanduser().resolve() for p in deny_read})
        kept: list[Path] = []
        for path in real:  # sorted, so a folder comes before what is in it
            if not any(path.is_relative_to(k) for k in kept):
                kept.append(path)
        access = cls(
            packet.resolve() if packet is not None else None,
            tuple(dict.fromkeys(Path(p).expanduser().resolve() for p in write)),
            tuple(kept),
        )
        for folder in access.writable:
            if inside := next((p for p in real if p.is_relative_to(folder)), None):
                raise ValueError(f"{folder}, which it may write, holds {inside}, which it may not")
        return access

    @property
    def writable(self) -> tuple[Path, ...]:
        return (*([self.packet] if self.packet is not None else []), *self.write)


def bwrap_argv(bwrap: str, access: Access) -> list[str]:
    """bubblewrap's part of the command line; the agent's own argv goes after it.

    The whole disk is read-only, with an empty folder over each denied one and /dev/null over
    each denied file, and then the writable folders put back on top. It can only hide what
    exists when the run starts. /tmp is the agent's own, gone when it ends."""
    argv = [bwrap, *_BWRAP, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/tmp", "--setenv", "TMPDIR", "/tmp"]  # fmt: skip
    hidden = []
    for path in access.deny_read:
        if path.is_dir():
            argv += ["--tmpfs", str(path)]
            hidden.append(path)
        elif path.exists():
            argv += ["--ro-bind", "/dev/null", str(path)]
    for path in access.writable:
        argv += ["--bind", str(path), str(path)]
    for path in hidden:  # last, once the folders above have their place inside them
        argv += ["--remount-ro", str(path)]
    if access.packet is not None:
        argv += ["--chdir", str(access.packet)]
    return [*argv, "--"]


def _quoted(path: Path | str) -> str:
    """path as a Seatbelt profile string. ValueError for a control character, which no profile
    could be trusted to hold."""
    text = str(path)
    if any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise ValueError(f"can't sandbox a path with a control character: {text!r}")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def seatbelt_profile(access: Access) -> str:
    """The Seatbelt profile for access, in which the last rule that matches wins: no writes but
    to the writable folders, no reads of the denied paths (whether they exist yet or not) but of
    the writable folders inside them. The folders above those may be looked up, not listed. Of
    other programs' sockets it reaches only those in the writable folders, and the system's DNS. A
    writable folder itself can't be moved or deleted: a link left in its place would make
    wherever that leads writable to the next run. (bubblewrap's are mounts, which can't be.)"""
    writable = access.writable
    lines = ["(version 1)", "(allow default)", *_MAC_OUTSIDE, "(deny file-write*)"]
    lines += [f"(allow file-write* (subpath {_quoted(p)}))" for p in writable]
    lines += [f"(allow file-write* (literal {_quoted(p)}))" for p in _MAC_DEVICES]
    lines.append(_MAC_TERMINALS)
    lines += _MAC_SOCKETS
    lines += [
        f"(allow network-outbound (remote unix-socket (subpath {_quoted(p)})))" for p in writable
    ]
    lines += [f"(deny file-read* file-write* (subpath {_quoted(p)}))" for p in access.deny_read]
    for path in writable:
        for denied in access.deny_read:
            if path.is_relative_to(denied):
                above = [p for p in path.parents if p.is_relative_to(denied)]
                lines += [f"(allow file-read-metadata (literal {_quoted(p)}))" for p in above]
                lines.append(f"(allow file-read* file-write* (subpath {_quoted(path)}))")
    kept = "file-write-create file-write-unlink"
    lines += [f"(deny {kept} (literal {_quoted(p)}))" for p in writable]
    return "\n".join(lines) + "\n"


def seatbelt_argv(sandbox_exec: str, access: Access) -> list[str]:
    """sandbox-exec's part of the command line; the agent's own argv goes after it."""
    return [sandbox_exec, "-p", seatbelt_profile(access)]
