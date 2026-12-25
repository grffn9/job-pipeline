"""What the ui's Companies tab keeps about each of the survey's companies beyond the list itself
(which stays the survey's companies answer, onboarding.py): the person's notes and how its last
scan went, and for scans the company's own culture score and the AI's judgement of its job
security, each with when it was read (kept between scans, culture.COMPANY_KEEP_DAYS and
stability.COMPANY_KEEP_DAYS). One companies.json in the survey's folder, so Download my
data takes it too."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from . import boards, culture, redact, stability
from .companies import (
    _check_derived_name,
    _check_entry,
    company_name_from_url,
    is_job_board,
    load_sources,
)
from .companies import map_source as map_company_source
from .db import norm
from .file_lock import locked
from .file_retry import retrying
from .onboarding import (
    TEXT_LIMIT,
    Onboarding,
    OnboardingError,
    SurveyError,
    _check_cleanable,
    _write_atomic,
)
from .onboarding import left_out as onboarding_left_out
from .sources import registry

BOOK_FILE = "companies.json"
SOURCES_FILE = "sources.yaml"  # boards the account's own rescans found, beside it
VERSION = 1
NOTES_LIMIT = TEXT_LIMIT  # characters in one company's notes
SCAN_KEYS = ("state", "jobs", "source", "message")  # a pull's outcome (onboarding.outcome)
DAY = 24 * 60 * 60  # seconds


def _blank() -> dict:
    return {"notes": "", "scan": None}


def _public_entry(entry: Mapping) -> dict:
    return {
        "notes": entry.get("notes") if isinstance(entry.get("notes"), str) else "",
        "scan": entry.get("scan") if isinstance(entry.get("scan"), dict) else None,
    }


def _culture(value: object) -> dict | None:
    """A stored company culture score, {"score": 0-3, "at": when it was read}, or None for
    anything else (an entry from an earlier version, or one edited by hand)."""
    if not isinstance(value, dict):
        return None
    score, at = value.get("score"), value.get("at")
    if isinstance(score, bool) or not isinstance(score, int) or culture.parse(score) is None:
        return None
    if isinstance(at, bool) or not isinstance(at, int | float):
        return None
    return {"score": score, "at": at}


def _stability(value: object) -> dict | None:
    """A stored judgement of a company's job security, {"signal": 1, -1 or 0, "at": when it was
    made}, or None for anything else (an earlier version's entry, or one edited by hand)."""
    if not isinstance(value, dict):
        return None
    signal, at = value.get("signal"), value.get("at")
    if not _is_signal(signal) or isinstance(at, bool) or not isinstance(at, int | float):
        return None
    return {"signal": signal, "at": at}


def _is_signal(value: object) -> bool:
    signals = (stability.STABLE, stability.TEMPORARY, stability.NO_SIGNAL)
    return isinstance(value, int) and not isinstance(value, bool) and value in signals


def _stored_entry(entry: Mapping) -> dict:
    """What companies.json keeps for one company: notes, last scan, the board or careers site
    mapped for it (source), its culture score and its job security, when there are those."""
    out = _public_entry(entry)
    if isinstance(entry.get("source"), dict):
        out["source"] = dict(entry["source"])
    if (kept := _culture(entry.get("culture"))) is not None:
        out["culture"] = kept
    if (judged := _stability(entry.get("stability"))) is not None:
        out["stability"] = judged
    return out


def _without_keys(entry: dict) -> dict:
    """A stored entry whose scan message names no AI key, as one saved by an earlier version may."""
    scan = entry["scan"]
    if not scan or not isinstance(scan.get("message"), str):
        return entry
    return entry | {"scan": scan | {"message": redact.saved(scan["message"])}}


def _clean_name(name: object) -> str:
    return " ".join(str(name or "").split())


class CompanyBook:
    """Notes and last scan per company, keyed by the company's name ignoring case and spacing
    (db.norm, as a job's company is matched). The file is made on the first write. Safe to
    share between the server's threads, and with the scan processes it starts: each change
    holds the file's lock (_changing). A read needs no lock across processes, since the file is
    only ever replaced whole."""

    def __init__(
        self,
        folder: Path,
        clock: Callable[[], float] = time.time,
        *,
        survey: Onboarding | None = None,
        sources: Path | None = None,
    ):
        """folder is the survey's folder; survey its store (shared with the server's, so
        their changes to the list take turns), made for folder when not given; sources the
        sources.yaml a mapped board is also saved to, None to keep it here only."""
        self.folder = Path(folder)
        self.clock = clock
        self._lock = threading.Lock()
        self.survey = survey if survey is not None else Onboarding(self.folder)
        self.sources = Path(sources) if sources is not None else None

    @property
    def path(self) -> Path:
        return self.folder / BOOK_FILE

    @property
    def own_sources(self) -> Path:
        return self.folder / SOURCES_FILE

    def _read(self) -> dict[str, dict]:
        return {k: _without_keys(v) for k, v in self._stored().items()}

    def _stored(self) -> dict[str, dict]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(retrying(lambda: self.path.read_text(encoding="utf-8")))
        except ValueError as e:
            raise OnboardingError(f"{BOOK_FILE} can't be read: {e}") from None
        companies = data.get("companies") if isinstance(data, dict) else None
        if not isinstance(companies, dict):
            raise OnboardingError(f"{BOOK_FILE} can't be read: it isn't the companies' notes")
        return {str(k): _stored_entry(v) for k, v in companies.items() if isinstance(v, dict)}

    def _write(self, companies: Mapping[str, dict]) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        kept = {
            k: _stored_entry(v)
            for k, v in companies.items()
            if any(v.get(k) for k in ("notes", "scan", "source", "culture", "stability"))
        }
        text = json.dumps({"version": VERSION, "companies": kept}, indent=2, ensure_ascii=False)
        _write_atomic(self.path, (text + "\n").encode("utf-8"))

    @contextmanager
    def _changing(self) -> Iterator[None]:
        """Hold the file from the read to the write of one change, against this server's threads
        and other processes; TimeoutError when another process keeps it (file_lock.WAIT).
        Neither lock is reentrant: nothing inside may take them again."""
        with self._lock, locked(self.path):
            yield

    def _change(self, name: str, change: Callable[[dict], None]) -> None:
        with self._changing():
            companies = self._read()
            entry = companies.setdefault(norm(name), _blank())
            change(entry)
            self._write(companies)

    def clean_saved(self) -> None:
        """Take AI keys out of the scan messages the file holds (Download my data takes it as it
        is). Takes the file's lock and writes only when one has a key in it."""
        with self._lock:
            _check_cleanable(self.path)
            if self._read() == self._stored():
                return
        with self._changing():
            self._write(self._read())

    def entries(self) -> dict[str, dict]:
        """Every company's {"notes", "scan"}, by its matching key (db.norm of its name)."""
        with self._lock:
            return {
                k: _public_entry(v)
                for k, v in self._read().items()
                if v.get("notes") or v.get("scan")
            }

    def entry(self, name: str) -> dict:
        """One company's {"notes": text, "scan": its last outcome with "at", or None}."""
        with self._lock:
            found = self._read().get(norm(name))
            return _public_entry(found) if found else _blank()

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
        """Keep how a company's last scan went (a pull's outcome) and when it ended, with the
        jobs it left out for their link (left_out, kept only when there are some). Nothing is
        kept for a company taken off the list while it was scanned."""
        scan = {k: outcome.get(k) for k in SCAN_KEYS} | {"at": self.clock()}
        if left_out := onboarding_left_out(outcome.get("left_out")):
            scan["left_out"] = left_out
        with self._changing():  # a removal forgets the company after this, or was seen here
            if self._taken_off(name):
                return
            companies = self._read()
            companies.setdefault(norm(name), _blank())["scan"] = scan
            self._write(companies)

    @contextmanager
    def saving(self, name: str) -> Iterator[bool]:
        """Hold off forgetting any company while a scan's jobs are saved; False when this one
        was taken off the list, so they shouldn't be. A removal changes the list, forgets the
        company, then deletes its jobs, so it also deletes those saved here just before it.
        Holds the file's lock, as a scan run saves from its own process; TimeoutError when
        another keeps it. Nothing inside may use the book."""
        with self._changing():
            yield not self._taken_off(name)

    def wanted(self, name: str) -> bool:
        """Whether to scan this company: it is ticked on the list, or there is no list yet."""
        found = self._find(name)
        return bool(found.get("selected")) if found is not None else not self._listed()

    def _taken_off(self, name: str) -> bool:
        """Whether there is a company list and this company isn't on it."""
        return bool(self._listed()) and self._find(name) is None

    def culture_score(self, name: str, keep_days: float = culture.COMPANY_KEEP_DAYS) -> int | None:
        """The company's culture score (llm.company_culture) when it was read less than
        keep_days ago, else None: never read, stale, or read at a time still to come."""
        with self._lock:
            kept = self._read().get(norm(name), {}).get("culture")
        if kept is None:
            return None
        age = self.clock() - kept["at"]
        return kept["score"] if 0 <= age < keep_days * DAY else None

    def record_culture(self, name: str, score: int) -> None:
        """Keep the company's culture score as read now; ValueError for one off the scale (a
        failed or unusable answer is never kept, so it is asked again next scan)."""
        if isinstance(score, bool) or not isinstance(score, int) or culture.parse(score) is None:
            raise ValueError(f"not a culture score: {score!r}")
        kept = {"score": score, "at": self.clock()}
        self._change(name, lambda entry: entry.update(culture=kept))

    def stability_signal(
        self, name: str, keep_days: float = stability.COMPANY_KEEP_DAYS
    ) -> int | None:
        """The AI's judgement of the company's job security, 1 or -1, when it was made less
        than keep_days ago, else None: never made, stale, made at a time still to come, or
        "unknown" (0), which is never reused, so the next scan asks again."""
        with self._lock:
            kept = self._read().get(norm(name), {}).get("stability")
        if kept is None or kept["signal"] == stability.NO_SIGNAL:
            return None
        age = self.clock() - kept["at"]
        return kept["signal"] if 0 <= age < keep_days * DAY else None

    def record_stability(self, name: str, signal: int) -> None:
        """Keep the AI's judgement of the company's job security as made now; ValueError for
        one that isn't 1, -1 or 0."""
        if not _is_signal(signal):
            raise ValueError(f"not a stability signal: {signal!r}")
        kept = {"signal": signal, "at": self.clock()}
        self._change(name, lambda entry: entry.update(stability=kept))

    def forget(self, name: str) -> None:
        """Drop everything kept for a company, as when it is removed from the list."""
        self._drop(name)

    def _drop(self, name: str) -> bool:
        """Drop a company's entry; whether it had one."""
        with self._changing():
            companies = self._read()
            had = companies.pop(norm(name), None) is not None
            if had:
                self._write(companies)
            return had

    # The company list itself is the survey's companies answer (Onboarding.update_companies,
    # checked like an answer): the list the Companies tab shows and a --survey-companies scan
    # reads (Onboarding.selected_companies). The book adds to it, ticks and unticks and removes
    # from it there, and keeps only each company's mapping beside its notes; with a sources
    # file, the mapping is also saved to sources.yaml, where the scan finds each board.

    def _resolve_source(self, link: str, source: Mapping | None) -> dict | None:
        reg = registry()
        if source is not None:
            try:
                checked, _ = _check_entry(source, reg)
            except boards.BoardError as e:
                raise SurveyError(str(e)) from None
            return checked or {"source": "none"}
        if not link:
            return None
        if is_job_board(link):
            raise SurveyError(
                f"{link!r} is a job aggregator, not a company career site or ATS board"
            )
        mapped = boards.from_url(link, boards=reg, allow_llm=True)
        if mapped is None:
            raise SurveyError(f"{link!r} must be a public company career site or ATS board URL")
        return mapped

    def _listed(self) -> list[dict]:
        saved = self.survey.answers().get("companies")
        return [dict(c) for c in saved if isinstance(c, dict)] if isinstance(saved, list) else []

    def _find(self, name: str) -> dict | None:
        key = norm(name)
        return next((c for c in self._listed() if norm(str(c.get("name") or "")) == key), None)

    def _sources_map(self) -> dict[str, dict]:
        if self.sources is None or not self.sources.exists():
            return {}
        try:
            return {norm(k): dict(v) for k, v in load_sources(self.sources).items()}
        except (OSError, ValueError):
            return {}

    def _view(self, listed: Mapping, sources_map: Mapping[str, dict] | None = None) -> dict:
        name = str(listed.get("name") or "")
        with self._lock:
            stored = self._read().get(norm(name)) or _blank()
        source = dict(stored["source"]) if isinstance(stored.get("source"), dict) else None
        if source is None and sources_map and (fallback := sources_map.get(norm(name))):
            source = dict(fallback)
        return {
            "name": name,
            "selected": bool(listed.get("selected", True)),
            "careers": str(listed.get("careers") or ""),
            "source": source,
            "notes": stored["notes"],
            "scan": stored["scan"],
        }

    def _keep_mapping(self, name: str, mapped: dict) -> Callable[[], None]:
        """Save a company's mapping to sources.yaml (when there is one) and here, both or
        neither. Returns what puts both back as they were, for a caller whose next step
        fails; a failure of its own undoes the part already saved."""
        key = norm(name)
        with self._lock:
            before_entry = self._read().get(key) or {}  # unreadable: nothing is saved yet
        before_source = before_entry.get("source")
        before_text: str | None = None
        wrote: str | None = None
        if self.sources is not None:
            try:
                before_text = (
                    self.sources.read_text(encoding="utf-8") if self.sources.exists() else None
                )
                map_company_source(self.sources, name, entry=mapped)
                wrote = self.sources.read_text(encoding="utf-8")
            except (OSError, ValueError) as e:
                raise SurveyError(f"{name}'s board couldn't be saved: {e}") from None

        def undo() -> None:
            # Put sources.yaml back only if nobody changed it since, so another account's
            # board saved meanwhile isn't lost.
            if self.sources is not None and wrote is not None:
                try:
                    if self.sources.read_text(encoding="utf-8") == wrote:
                        if before_text is None:
                            self.sources.unlink(missing_ok=True)
                        else:
                            _write_atomic(self.sources, before_text.encode("utf-8"))
                except OSError:
                    pass  # the failure being reported is the one that matters
            try:
                if before_source is None:
                    self._change(name, lambda entry: entry.pop("source", None))
                else:
                    self._change(name, lambda entry: entry.update(source=before_source))
            except (OnboardingError, OSError):
                pass

        try:
            self._change(name, lambda entry: entry.update(source=dict(mapped)))
        except Exception:
            undo()
            raise
        return undo

    def _put_mapped(
        self, name: str, *, selected: bool | None, careers: str, mapped: dict | None
    ) -> None:
        """Save a company's mapping, then put it in the list: when the mapping can't be saved
        (sources.yaml unreadable, ...) or the list refuses the company, nothing is changed,
        so a failed add never leaves a company ticked for scans."""
        if mapped is None:
            self._put(name, selected=selected, careers=careers)
            return
        listed = self._find(name)
        undo = self._keep_mapping(str(listed["name"]) if listed else name, mapped)
        try:
            self._put(name, selected=selected, careers=careers)
        except Exception:
            undo()
            raise

    def _put(self, name: str, *, selected: bool | None, careers: str) -> None:
        """Add name to the survey's list, or update the one listed: its tick when selected is
        given and its careers link when careers is."""

        def change(companies: list[dict]) -> list[dict]:
            for c in companies:
                if norm(str(c.get("name") or "")) == norm(name):
                    if selected is not None:
                        c["selected"] = selected
                    if careers:
                        c["careers"] = careers
                    return companies
            return [
                *companies,
                {
                    "name": name,
                    "selected": True if selected is None else selected,
                    "custom": True,
                    "careers": careers,
                },
            ]

        self.survey.update_companies(change)

    def add(
        self,
        name: str = "",
        *,
        url: str = "",
        careers: str = "",
        selected: bool = True,
        source: Mapping | None = None,
    ) -> dict:
        """Add a company to the list by name or by its careers site or ATS board link (its
        name then read from the link), mapping the board or careers site the link is; one
        already listed is updated. SurveyError for an aggregator link (LinkedIn, Indeed, ...),
        a link that isn't a public careers site or board, or a name read from a link that is
        already listed with a different careers link, which changes nothing."""
        if not isinstance(selected, bool):
            raise SurveyError("selected must be true or false")
        link = str(url or careers or "").strip()
        if link and is_job_board(link):
            raise SurveyError(
                f"{link!r} is a job aggregator, not a company career site or ATS board"
            )
        clean_name = _clean_name(name)
        mapped = self._resolve_source(link, source)
        if not clean_name:
            if not link:
                raise SurveyError("Provide a company name or career URL")
            try:
                clean_name = company_name_from_url(link)
            except ValueError as e:
                raise SurveyError(str(e)) from None
            listed = self._find(clean_name)
            known = str(listed.get("careers") or "") if listed else ""
            if known and known != link:
                raise SurveyError(
                    f"{listed['name']} is already listed with careers site {known}: give this "
                    f"company's name to add {link!r}"
                )
            if listed is not None:
                with self._lock:
                    stored = self._read().get(norm(clean_name)) or {}
                stored_src = stored.get("source")
                if (
                    isinstance(stored_src, dict)
                    and mapped is not None
                    and any(stored_src.get(k) != v for k, v in mapped.items())
                ):
                    raise SurveyError(
                        f"{listed['name']} is already mapped to a different board or careers site: "
                        f"give this company's name to add {link!r}"
                    )
            if self.sources is not None and self.sources.exists() and source is None:
                try:
                    _check_derived_name(self.sources, clean_name, link)
                except ValueError as e:
                    raise SurveyError(str(e)) from None
        existing = self._find(clean_name)
        target_name = str(existing["name"]) if existing else clean_name
        self._put_mapped(target_name, selected=selected, careers=link, mapped=mapped)
        listed = self._find(clean_name)
        assert listed is not None  # update_companies just saved it
        return self._view(listed, self._sources_map())

    def map_source(
        self,
        name: str,
        *,
        url: str = "",
        careers: str = "",
        entry: Mapping | None = None,
    ) -> dict:
        """Map a company's ATS board, or its careers site for the AI to browse (source: llm),
        adding it to the list (ticked) when it isn't there yet."""
        clean_name = _clean_name(name)
        if not clean_name:
            raise SurveyError("Company name is required")
        link = str(url or careers or "").strip()
        if not link and entry is None:
            raise SurveyError("Provide a career URL or source entry to map")
        mapped = self._resolve_source(link, entry)
        self._put_mapped(clean_name, selected=None, careers=link, mapped=mapped)
        found = self._find(clean_name)
        assert found is not None
        return self._view(found, self._sources_map())

    def toggle(self, name: str, selected: bool | None = None) -> dict:
        """Untick a ticked company or tick an unticked one (or set it to selected) in the list;
        SurveyError for one that isn't listed, or for unticking the last ticked company."""
        if selected is not None and not isinstance(selected, bool):
            raise SurveyError("selected must be true or false")
        listed = self._find(name)
        if listed is None:
            raise SurveyError(f"{name!r} isn't in the company list")
        current = bool(listed.get("selected", True))
        self._put(str(listed["name"]), selected=(not current) if selected is None else selected,
                  careers="")  # fmt: skip
        found = self._find(name)
        assert found is not None
        return self._view(found, self._sources_map())

    def remove(self, name: str) -> bool:
        """Remove a company from the list and drop everything kept for it
        here (a shared sources.yaml keeps its board for anyone else). True if it was listed or
        had any."""
        key = norm(name)
        listed = self._find(name) is not None
        if listed:
            self.survey.update_companies(
                lambda companies: [c for c in companies if norm(str(c.get("name") or "")) != key]
            )
        had = self._drop(name)
        return listed or had

    def company(self, name: str) -> dict | None:
        """One listed company: its name, tick, careers link, mapping, notes and last scan; None
        when it isn't listed."""
        listed = self._find(name)
        return self._view(listed, self._sources_map()) if listed is not None else None

    def companies(self, selected_only: bool = False) -> list[dict]:
        """The listed companies in the list's order, only the ticked ones with selected_only."""
        sources_map = self._sources_map()
        return [
            self._view(c, sources_map)
            for c in self._listed()
            if not selected_only or bool(c.get("selected", True))
        ]

    def sources_map(self) -> dict[str, dict]:
        """Each company's own mapped board or career-site entry from companies.json, keyed by
        the listed company name (ignoring case), for per-account scans and discovery."""
        names = {
            norm(str(c.get("name") or "")): str(c.get("name") or "")
            for c in self._listed()
            if str(c.get("name") or "").strip()
        }
        with self._lock:
            stored = self._read()
        out: dict[str, dict] = {}
        for key, entry in stored.items():
            src = entry.get("source")
            if isinstance(src, dict) and src:
                out[names.get(key, key)] = dict(src)
        return out

    def with_boards(self, shared: Mapping[str, Mapping]) -> dict[str, dict]:
        """shared (the server's sources.yaml) plus this account's own boards, which win: those
        its rescans found (own_sources), then those in companies.json. A company in both keeps
        shared's spelling of its name. Only returned: nothing is written, so no other account
        sees them."""
        merged = dict(shared)
        by_lower = {name.lower(): name for name in merged}
        for own in (boards.read_sources(self.own_sources), self.sources_map()):
            for name, entry in own.items():
                merged[by_lower.setdefault(name.lower(), name)] = entry
        return merged
