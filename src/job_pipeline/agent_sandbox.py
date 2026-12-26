"""The OS sandbox a headless copilot apply runs in: bubblewrap on Linux, sandbox-exec (Seatbelt)
on macOS, around the whole CLI and everything it starts.

Claude Code sandboxes its own shell (agent.sandbox_settings); Copilot has no such setting. Files
only, and the sockets of programs outside, which could read one for it: copilot itself must reach
GitHub, so the network is left open to its shell too. Paths are
resolved first, since both tools match real paths, not links to them."""

from __future__ import annotations

import os
import tempfile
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

# Folders whose files come and go or that programs can't do without: never emptied by rebuilt.
_SYSTEM = tuple(map(Path, ("/dev", "/etc", "/proc", "/run", "/sys", "/usr")))
_TEMPS = ("/", "/tmp", "/var/tmp")
# Characters rebuilt's entries may take in a command line. Linux takes 131072 in one argument, and
# Claude Code passes the whole of bubblewrap's as one.
_LISTED = 60_000


def _real(path: Path) -> Path:
    """path with its folder made real but its own name kept, which may be a link's."""
    path = Path(path).expanduser().absolute()
    return path.parent.resolve() / path.name


def rebuilt(denied: Iterable[Path], writable: Iterable[Path]) -> tuple[list[Path], list[Path]]:
    """How bubblewrap hides a file for good: the folders to put an empty one over, outermost first,
    and what to put back in them, everything but the denied paths.

    A mount over the file itself goes when the file is replaced by a rename outside the sandbox,
    as Claude Code does with ~/.claude.json, and the new file shows. One over its folder stays,
    and what is made there later doesn't show either. So each folder that holds a denied path which
    isn't a folder (or isn't there yet) is rebuilt, and those between it and another such path.
    Copies of a denied file that carry its name (.claude.json.backup) are left out too.
    The writable folders are the caller's to put back. A few system folders (_SYSTEM, _TEMPS)
    aren't rebuilt: there a denied file has only the mount over it."""
    names = {_real(p) for p in denied}
    denied = names | {p.resolve() for p in names}
    writable = {_real(p).resolve() for p in writable}
    whole = {p for p in denied if os.path.isdir(p)}  # a mount over each of these does hold
    never = {Path(p).resolve() for p in (*_TEMPS, tempfile.gettempdir())}

    def can_rebuild(folder: Path) -> bool:
        fixed = (*_SYSTEM, *whole, *writable)
        return folder not in never and not any(folder.is_relative_to(p) for p in fixed)

    holders = {next(f for f in p.parents if os.path.isdir(f)) for p in denied - whole}
    folders = sorted(f for f in holders if can_rebuild(f) and os.access(f, os.R_OK | os.X_OK))
    inside = denied | writable | set(folders)  # no folder that holds one is put back as it is
    dirs, files, done = [], [], []
    while folders:
        folder = folders.pop(0)
        if folder in done:
            continue
        done.append(folder)
        copies = tuple(f"{p.name}." for p in denied - whole if p.parent == folder)
        try:
            entries = sorted(folder.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry in denied or entry in writable or entry.name.startswith(copies):
                continue
            try:
                if entry.is_symlink():
                    files.append(entry)
                elif entry.is_dir():
                    holds = any(p.is_relative_to(entry) for p in inside)
                    (folders if holds else dirs).append(entry)
                elif entry.exists():
                    files.append(entry)
            except OSError:  # not ours to look into, or gone already
                continue
    # Folders first, where programs are, should there be too many.
    shown, room = [], _LISTED
    for entry in (*dirs, *files):
        room -= (2 * len(str(entry)) + 16) * sum(entry.is_relative_to(f) for f in done)
        if room < 0:
            break
        shown.append(entry)
    return sorted(done), sorted(shown)


@dataclass(frozen=True)
class Access:
    """What the sandboxed agent may touch: it reads everything but deny_read, and writes only
    packet and write (folders that exist), which it can read again inside a denied folder."""

    packet: Path | None
    write: tuple[Path, ...]
    deny_read: tuple[Path, ...]
    names: tuple[Path, ...] = ()  # deny_read by the names it was asked for by, links and all

    @classmethod
    def of(cls, packet: Path | None, write: Iterable[Path], deny_read: Iterable[Path]) -> Access:
        """With every path made real, and the denied ones inside another denied folder left out.
        ValueError when a writable folder holds a denied path (COPILOT_HOME set to the home
        folder, say), which opening the one would open too."""
        names = tuple(map(Path, deny_read))
        real = sorted({p.expanduser().resolve() for p in names})
        kept: list[Path] = []
        for path in real:  # sorted, so a folder comes before what is in it
            if not any(path.is_relative_to(k) for k in kept):
                kept.append(path)
        access = cls(
            packet.resolve() if packet is not None else None,
            tuple(dict.fromkeys(Path(p).expanduser().resolve() for p in write)),
            tuple(kept),
            names,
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
    each denied file, and then the writable folders put back on top. The folder a denied file is in
    is rebuilt without it (rebuilt), so that it stays hidden when it is replaced or first written
    during the run. /tmp is the agent's own, gone when it ends."""
    argv = [bwrap, *_BWRAP, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/tmp", "--setenv", "TMPDIR", "/tmp"]  # fmt: skip
    hidden, shown = rebuilt(access.names, access.writable)
    for path in hidden:
        argv += ["--tmpfs", str(path)]
    for path in shown:
        if path.is_symlink():
            argv += ["--symlink", os.readlink(path), str(path)]
        else:
            argv += ["--ro-bind-try", str(path), str(path)]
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
