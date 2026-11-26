"""What the AI models have cost and which are paused, shared by every job-pipeline run, and
which ui account ran what.

One JSON line per event in the ledger file: a call's spend (account, backend, USD), a pause
(an account or one model, until when, and why), or the start or end of an apply or scan run
the ui started (its signed-in account, jobs and exit code). Never a prompt or a reply. The ui
and the scans it starts append to the same file, so a limit one of them hits pauses the
account for all of them, and a budget counts every run's spend. Without a file it lives in
memory.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path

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


class Ledger:
    def __init__(self, path: Path | None = None, clock=time.time):
        self.path, self.clock = path, clock
        self._memory: list[dict] = []
        self._cache: tuple[tuple[int, int] | None, list[dict]] = (None, [])
        self._lock = threading.Lock()

    # --- reading

    def entries(self) -> list[dict]:
        if self.path is None:
            return list(self._memory)
        try:
            stat = self.path.stat()
        except OSError:
            return []
        stamp = (stat.st_mtime_ns, stat.st_size)
        if self._cache[0] == stamp:
            return self._cache[1]
        entries = []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # a line cut short by a crash
            if isinstance(entry, dict):
                entries.append(entry)
        self._cache = (stamp, entries)
        return entries

    def spent(self, account: str, window_seconds: float) -> float:
        since = self.clock() - window_seconds
        return sum(
            float(e.get("usd") or 0)
            for e in self.entries()
            if e.get("kind") == "spend" and e.get("account") == account and e.get("t", 0) >= since
        )

    def paused(self, key: str) -> dict | None:
        """The pause on an account (or "account/model") still running, or None."""
        now = self.clock()
        latest = None
        for e in self.entries():
            if e.get("kind") == "pause" and e.get("key") == key:
                latest = e
        if latest and float(latest.get("until") or 0) > now:
            return latest
        return None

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

    # --- writing

    def _append(self, entry: dict) -> None:
        with self._lock:
            if self.path is None:
                self._memory.append(entry)
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(entry, separators=(",", ":")) + "\n"
            with self.path.open("ab") as f:
                if f.tell() and not self._ends_with_newline():  # a line a crash cut short
                    line = "\n" + line
                f.write(line.encode("utf-8"))
            if self.path.stat().st_size > PRUNE_BYTES:
                self._prune()

    def _ends_with_newline(self) -> bool:
        with self.path.open("rb") as f:
            f.seek(-1, 2)
            return f.read(1) == b"\n"

    def _prune(self) -> None:
        now = self.clock()
        kept = [
            e
            for e in self.entries()
            if e.get("t", 0) >= now - KEEP_SECONDS or float(e.get("until") or 0) > now
        ]
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(e) + "\n" for e in kept), encoding="utf-8")
        tmp.replace(self.path)

    def spend(self, account: str, backend: str, usd: float) -> None:
        if usd > 0:
            entry = {"t": self.clock(), "kind": "spend", "account": account, "backend": backend}
            self._append(entry | {"usd": round(usd, 6)})

    def pause(self, key: str, seconds: float | None, reason: str) -> float:
        """Pause an account (or "account/model") for seconds, or an hour if the provider gave
        no reset time. Returns when it ends."""
        seconds = DEFAULT_PAUSE if not seconds or seconds <= 0 else min(seconds, MAX_PAUSE)
        until = self.clock() + seconds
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
