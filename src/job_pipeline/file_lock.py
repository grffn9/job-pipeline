"""One lock per file that holds across processes as well as threads.

For a file several processes read, change and replace (sources.yaml and companies.md: the ui
server saves a board Setup found while a process it started merges in what the repo added;
companies.json, where it saves notes while a scan it started saves scores; the survey's
answers.json, prefs.yaml and applicant.yaml, which `job-pipeline prefs from-survey` writes too; and
the AI usage ledger, which every run appends to and may prune).
Each has an empty lock file beside it, `.<name>.lock`, which the operating system locks for
whoever has it open (flock on macOS and Linux, msvcrt on Windows). The lock file itself is left
in place: removing it would let two processes hold "the" lock on two different files.

It can't deadlock: the system lets go of a lock when its process ends, however it ends; several
are always taken in the same order; and one that stays taken is given up on with an error.

This module imports nothing of the package's own, so any module can use it without a cycle.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

# A holder reads, merges and writes a few kilobytes, which takes milliseconds: a lock taken for
# longer than this is stuck, and the save or merge fails with an error instead of waiting on.
WAIT = 10.0  # seconds
POLL = 0.02  # seconds between tries

if sys.platform == "win32":
    import msvcrt

    def _try(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # the first byte, which needn't exist

    def _free(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

    _TAKEN: type[OSError] = PermissionError
else:
    import fcntl

    def _try(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _free(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)

    _TAKEN = BlockingIOError


def lock_path(path: Path) -> Path:
    """The lock file for path: beside the file itself, whichever way it was named."""
    path = Path(path).resolve()
    return path.with_name(f".{path.name}.lock")


@contextmanager
def _held(lock: Path, deadline: float) -> Iterator[None]:
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o666)
    try:
        while True:
            try:
                _try(fd)
                break
            except _TAKEN:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"another job-pipeline process is still changing {lock.name[1:-5]}"
                    ) from None
                time.sleep(POLL)
        try:
            yield
        finally:
            _free(fd)
    finally:
        os.close(fd)


@contextmanager
def locked(*paths: Path, wait: float | None = None) -> Iterator[None]:
    """Hold the lock of each file in paths, waiting up to wait seconds in all (WAIT unless
    given) for whoever has one; TimeoutError (an OSError) when it is still taken then, and
    any other OSError when a lock file can't be made. Not reentrant: don't take a file's lock
    again while holding it."""
    deadline = time.monotonic() + (WAIT if wait is None else wait)
    with _all(sorted({lock_path(p) for p in paths}), deadline):
        yield


@contextmanager
def _all(locks: list[Path], deadline: float) -> Iterator[None]:
    if not locks:
        yield
        return
    with _held(locks[0], deadline), _all(locks[1:], deadline):
        yield
