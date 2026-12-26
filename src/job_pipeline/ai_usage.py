"""What the AI models have cost and which are paused, shared by every job-pipeline run, and
which ui account ran what.

One JSON line per event in the ledger file: a call's spend (account, backend, USD), a pause
(an account or one model, until when, and why), or the start or end of an apply or scan run
the ui started (its signed-in account, jobs and exit code). Never a prompt or a reply. The ui
and the scans it starts append to the same file, so a limit one of them hits pauses the
account for all of them, and a budget counts every run's spend. Each append, with the pruning
it may lead to, holds the file's lock across those processes (file_lock); a read needs none,
since the file only grows or is replaced whole. Without a file it lives in memory.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .file_lock import locked
from .file_retry import retrying

WINDOWS = {"hour": 3600, "day": 86400, "week": 7 * 86400, "month": 30 * 86400}  # rolling
DEFAULT_PAUSE = 3600  # seconds an account rests after a limit that gives no reset time
MAX_PAUSE = 7 * 86400
PRUNE_BYTES = 2 * 1024 * 1024  # past this size, entries older than the longest window go
KEEP_SECONDS = WINDOWS["month"] + 86400


@dataclass(frozen=True)
class Limit:
    """A spending cap you set on an account: at most usd per rolling window."""

    window: str
    usd: float

    @property
    def seconds(self) -> int:
        return WINDOWS[self.window]


@dataclass(frozen=True)
class Run:
    """One ui apply, revise or scan run from the ledger: its start, and its end once recorded."""

    account: str
    what: str  # "apply", "revise" or "scan"
    started: float
    ended: float | None  # None: no end recorded, so still running or the server stopped
    code: int | None  # its exit code; None when it never got one
    jobs: list = field(default_factory=list)
    companies: list = field(default_factory=list)

    @property
    def unfinished(self) -> bool:
        return self.ended is None

    @property
    def failed(self) -> bool:
        """It ended with a non-zero exit code, or with none (it couldn't start)."""
        return self.ended is not None and self.code != 0


@dataclass
class RunCounts:
    """How many runs of each kind a set of runs holds, and the packets its apply runs built."""

    apply: int = 0
    packets: int = 0
    revise: int = 0
    scan: int = 0
    failed: int = 0
    unfinished: int = 0

    @classmethod
    def of(cls, runs: list[Run]) -> RunCounts:
        counts = cls()
        for run in runs:
            if run.what == "apply":
                counts.apply += 1
                counts.packets += len(run.jobs)
            elif run.what == "revise":
                counts.revise += 1
            elif run.what == "scan":
                counts.scan += 1
            counts.failed += run.failed
            counts.unfinished += run.unfinished
        return counts


class Ledger:
    def __init__(self, path: Path | None = None, clock=time.time):
        self.path, self.clock = path, clock
        self._memory: list[dict] = []
        self._cache: tuple[tuple[int, int] | None, list[dict]] = (None, [])
        self._lock = threading.Lock()

    # --- reading

    def entries(self) -> list[dict]:
        """Every entry, oldest first. A file that can't be read gives what was last read from
        it, so its caps and pauses still hold; that is for reading only, never to write back."""
        if self.path is None:
            return list(self._memory)
        try:
            stat = retrying(self.path.stat)
            stamp = (stat.st_mtime_ns, stat.st_size)
            if self._cache[0] != stamp:
                self._cache = (stamp, self._read())
        except FileNotFoundError:
            return []
        except OSError as e:
            logging.getLogger(__name__).warning("couldn't read the AI usage ledger: %s", e)
        return self._cache[1]

    def _read(self) -> list[dict]:
        """The entries in the file as it is now; OSError when it can't be read."""
        text = retrying(lambda: self.path.read_text(encoding="utf-8", errors="replace"))
        entries = []
        for line in text.splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # a line cut short by a crash
            if isinstance(entry, dict):
                entries.append(entry)
        return entries

    def spent(self, account: str, window_seconds: float) -> float:
        since = self.clock() - window_seconds
        return sum(
            float(e.get("usd") or 0)
            for e in self.entries()
            if e.get("kind") == "spend" and e.get("account") == account and e.get("t", 0) >= since
        )

    def frees(self, account: str, cap: Limit) -> float | None:
        """When account's spend in cap's rolling window drops back under cap.usd, if it spends
        nothing more: the moment its oldest spends that keep it at or over the cap leave the
        window. None when it is under the cap already."""
        since = self.clock() - cap.seconds
        spends = sorted(
            (float(e.get("t", 0)), float(e.get("usd") or 0))
            for e in self.entries()
            if e.get("kind") == "spend" and e.get("account") == account and e.get("t", 0) >= since
        )
        total, freed = sum(usd for _, usd in spends), None
        for t, usd in spends:
            if total < cap.usd:
                break
            total, freed = total - usd, t + cap.seconds
        return freed

    def paused(self, key: str) -> dict | None:
        """The pause on an account (or "account/model") still running, or None. Of several, the
        one that ends last: a shorter limit hit later doesn't lift a longer one."""
        now = self.clock()
        running = [
            e
            for e in self.entries()
            if e.get("kind") == "pause" and e.get("key") == key and float(e.get("until") or 0) > now
        ]
        return max(running, key=lambda e: float(e["until"]), default=None)

    def runs_started(self, account: str, what: str, since: float) -> list[dict]:
        """The start entries of account's runs of what ("apply" or "scan") since an epoch."""
        return [
            e
            for e in self.entries()
            if e.get("kind") == "run"
            and e.get("event") == "start"
            and e.get("account") == account
            and e.get("what") == what
            and float(e.get("t") or 0) >= since
        ]

    def runs(self, since: float) -> list[Run]:
        """The ui runs started since an epoch, oldest first, each start paired with its end."""
        ends = {
            (e.get("account"), e.get("what"), e.get("started")): e
            for e in self.entries()
            if e.get("kind") == "run" and e.get("event") == "end"
        }
        out = []
        for e in self.entries():
            t = float(e.get("t") or 0)
            if e.get("kind") != "run" or e.get("event") != "start" or t < since:
                continue
            end = ends.get((e.get("account"), e.get("what"), e.get("t")))
            out.append(
                Run(
                    account=str(e.get("account") or ""),
                    what=str(e.get("what") or ""),
                    started=t,
                    ended=None if end is None else float(end.get("t") or 0),
                    code=None if end is None else end.get("code"),
                    jobs=list(e.get("jobs") or []),
                    companies=list(e.get("companies") or []),
                )
            )
        return out

    # --- writing

    def _append(self, entry: dict) -> None:
        """Add entry to the file; OSError when it can't be written, or another process keeps the
        file's lock (TimeoutError, file_lock.WAIT). Neither lock is reentrant."""
        if self.path is None:
            with self._lock:
                self._memory.append(entry)
            return
        line = json.dumps(entry, separators=(",", ":")) + "\n"
        with self._lock, locked(self.path):
            with retrying(lambda: self.path.open("a+b")) as f:  # writes always go at the end
                if f.seek(0, os.SEEK_END):
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) != b"\n":  # a line a crash cut short
                        line = "\n" + line
                f.write(line.encode("utf-8"))
                f.flush()
                size = f.tell()
            if size > PRUNE_BYTES:
                try:
                    self._prune()
                except OSError as e:  # entry is kept; a later append prunes
                    logging.getLogger(__name__).warning("couldn't prune the AI usage ledger: %s", e)

    def _prune(self) -> None:
        """Replace the file with its entries still needed, holding its lock; OSError, with the
        file left as it was, when it can't be read or replaced."""
        now = self.clock()
        kept = [
            e
            for e in self._read()
            if e.get("t", 0) >= now - KEEP_SECONDS or float(e.get("until") or 0) > now
        ]
        fd, tmp = tempfile.mkstemp(
            dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "wb") as out:
                out.write("".join(json.dumps(e) + "\n" for e in kept).encode("utf-8"))
            shutil.copymode(self.path, tmp)  # mkstemp makes it owner-only (0600)
            retrying(lambda: os.replace(tmp, self.path))
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def spend(self, account: str, backend: str, usd: float) -> None:
        if usd > 0:
            entry = {"t": self.clock(), "kind": "spend", "account": account, "backend": backend}
            self._append(entry | {"usd": round(usd, 6)})

    def pause(self, key: str, seconds: float | None, reason: str) -> float:
        """Pause an account (or "account/model") for seconds, or an hour if the provider gave
        no reset time (None). A limit that has already reset (0 or less) pauses nothing, and
        none shortens a pause still running. Returns when this one ends."""
        if seconds is not None and seconds <= 0:
            return self.clock()
        until = self.clock() + min(DEFAULT_PAUSE if seconds is None else seconds, MAX_PAUSE)
        self._append({"t": self.clock(), "kind": "pause", "key": key, "until": until,
                      "reason": reason[:200]})  # fmt: skip
        return until

    def run(self, account: str, what: str, event: str, **fields) -> dict:
        """Record a run's start or end ("start" | "end") for account, with fields such as its
        jobs or exit code. Returns the entry, whose "t" is when."""
        entry = {"t": self.clock(), "kind": "run", "account": account, "what": what,
                 "event": event} | fields  # fmt: skip
        self._append(entry)
        return entry


def when(epoch: float) -> str:
    """A pause's end as local time, for messages, with the day when it isn't soon."""
    soon = epoch - time.time() < 20 * 3600
    return time.strftime("%H:%M" if soon else "%a %d %b %H:%M", time.localtime(epoch))
