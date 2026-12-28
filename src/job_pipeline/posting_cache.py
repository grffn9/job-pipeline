"""Postings already read from a board that can only be read one page at a time, kept between
scans: one JSON file per board, in the server's runs folder.

They are public pages, so every account's scans share them (cli.postings_folder). A scan holds
the file for as long as it reads the board, so two scans never read the same pages twice: the
second waits, then finds them here.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from .file_lock import locked
from .file_retry import retrying

VERSION = 1


class PostingCache:
    """One board's postings by id: {"read": when, "job": what the source kept of it, None for a
    posting the board no longer has}."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.postings: dict[str, dict] = {}

    def load(self) -> None:
        """What the file holds; nothing when there is none or it isn't one of ours, as its
        pages can be read again."""
        self.postings = {}
        try:
            data = json.loads(retrying(lambda: self._path.read_text(encoding="utf-8")))
        except (FileNotFoundError, ValueError, RecursionError):
            return
        kept = data.get("postings") if isinstance(data, dict) else None
        if not isinstance(kept, dict) or data.get("version") != VERSION:
            return
        self.postings = {k: e for k, e in kept.items() if _usable(e)}

    def put(self, posting_id: str, job: dict | None) -> None:
        self.postings[posting_id] = {"read": date.today().isoformat(), "job": job}

    def keep_only(self, ids: set[str]) -> None:
        self.postings = {k: e for k, e in self.postings.items() if k in ids}

    def age(self, posting_id: str) -> int:
        """Days since the posting was read."""
        return (date.today() - date.fromisoformat(self.postings[posting_id]["read"])).days

    def save(self) -> None:
        """Replace the file in one step, so a scan stopped midway leaves the last whole one."""
        part = self._path.with_name(self._path.name + ".part")
        data = {"version": VERSION, "postings": self.postings}
        part.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        retrying(lambda: os.replace(part, self._path))


def _usable(entry: object) -> bool:
    if not isinstance(entry, dict) or not isinstance(entry.get("job"), dict | None):
        return False
    try:
        date.fromisoformat(entry["read"])
    except (KeyError, TypeError, ValueError):
        return False
    return True


@contextmanager
def held(name: str, wait: float) -> Iterator[PostingCache]:
    """name's postings, this scan's alone until it is done with them; TimeoutError when another
    scan still has them after wait seconds."""
    from . import cli  # which imports the sources

    folder = cli.postings_folder()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.json"
    with locked(path, wait=wait):
        cache = PostingCache(path)
        cache.load()
        yield cache
