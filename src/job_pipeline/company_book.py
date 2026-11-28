"""What the ui's Companies tab keeps about each of the survey's companies beyond the list itself
(which stays the survey's companies answer, onboarding.py): the person's notes and how its last
scan went. One companies.json in the survey's folder, so Download my data takes it too."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from .db import norm
from .onboarding import TEXT_LIMIT, OnboardingError, SurveyError, _patiently, _write_atomic

BOOK_FILE = "companies.json"
VERSION = 1
NOTES_LIMIT = TEXT_LIMIT  # characters in one company's notes
SCAN_KEYS = ("state", "jobs", "source", "message")  # a pull's outcome (onboarding.outcome)


def _blank() -> dict:
    return {"notes": "", "scan": None}


class CompanyBook:
    """Notes and last scan per company, keyed by the company's name ignoring case and spacing
    (db.norm, as a job's company is matched). The file is made on the first write. Safe to
    share between the server's threads."""

    def __init__(self, folder: Path, clock: Callable[[], float] = time.time):
        self.folder = Path(folder)
        self.clock = clock
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self.folder / BOOK_FILE

    def _read(self) -> dict[str, dict]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(_patiently(lambda: self.path.read_text(encoding="utf-8")))
        except ValueError as e:
            raise OnboardingError(f"{BOOK_FILE} can't be read: {e}") from None
        companies = data.get("companies") if isinstance(data, dict) else None
        if not isinstance(companies, dict):
            raise OnboardingError(f"{BOOK_FILE} can't be read: it isn't the companies' notes")
        out = {}
        for key, entry in companies.items():
            if not isinstance(entry, dict):
                continue
            notes, scan = entry.get("notes"), entry.get("scan")
            out[str(key)] = {
                "notes": notes if isinstance(notes, str) else "",
                "scan": scan if isinstance(scan, dict) else None,
            }
        return out

    def _write(self, companies: Mapping[str, dict]) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        kept = {k: v for k, v in companies.items() if v["notes"] or v["scan"]}
        text = json.dumps({"version": VERSION, "companies": kept}, indent=2, ensure_ascii=False)
        _write_atomic(self.path, (text + "\n").encode("utf-8"))

    def _change(self, name: str, change: Callable[[dict], None]) -> None:
        with self._lock:
            companies = self._read()
            entry = companies.setdefault(norm(name), _blank())
            change(entry)
            self._write(companies)

    def entries(self) -> dict[str, dict]:
        """Every company's {"notes", "scan"}, by its matching key (db.norm of its name)."""
        with self._lock:
            return self._read()

    def entry(self, name: str) -> dict:
        """One company's {"notes": text, "scan": its last outcome with "at", or None}."""
        return self.entries().get(norm(name)) or _blank()

    def save_notes(self, name: str, notes) -> None:
        """Keep the person's notes on a company ("" clears them); SurveyError for notes that
        aren't text or are too long, which saves nothing."""
        if not isinstance(notes, str):
            raise SurveyError("Notes must be text")
        text = notes.strip()
        if len(text) > NOTES_LIMIT:
            raise SurveyError(f"Notes are too long (at most {NOTES_LIMIT} characters)")
        self._change(name, lambda entry: entry.update(notes=text))

    def record_scan(self, name: str, outcome: Mapping) -> None:
        """Keep how a company's last scan went (a pull's outcome) and when it ended."""
        scan = {k: outcome.get(k) for k in SCAN_KEYS} | {"at": self.clock()}
        self._change(name, lambda entry: entry.update(scan=scan))

    def forget(self, name: str) -> None:
        """Drop a company's notes and scan, as when it is removed from the list."""
        with self._lock:
            companies = self._read()
            if companies.pop(norm(name), None) is not None:
                self._write(companies)
