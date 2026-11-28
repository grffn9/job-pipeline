"""Finding the job board of a company the setup survey picked when sources.yaml has none.

An AI agent that can browse proposes the board (a supported ATS and its settings, or a careers
site the AI reads, `source: llm`). The proposal is checked: only known settings, each a slug or
a public address, so a page the agent read can't point the server anywhere else. A supported
board is then asked for its postings the way `job-pipeline probe` asks it, and only a board that
answers with postings is saved: appended to sources.yaml (its comments kept) and the company to
companies.md under the survey's heading. Each step's outcome is the company's row on the page.
"""

from __future__ import annotations

import ipaddress
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from . import onboarding
from .companies import add_item, is_job_board, load_sources, parse_checklist
from .llm import LLMError, one_line
from .sources import SEARCH_QUERIES, Source, registry

SURVEY_HEADING = "Added in Setup"  # the companies.md heading survey companies go under
OPTIONAL = {"lever": ("region",)}  # settings a board takes beyond its required ones
VALUE_RE = re.compile(r"[A-Za-z0-9%][A-Za-z0-9._%-]*")  # a slug, tenant or site name
VALUE_LIMIT = 200  # characters in one setting
NOTE_LIMIT = 300  # characters of the agent's note kept in the comment and on the row
HINT_LIMIT = 600  # characters of an llm source's hint
HOST_RE = re.compile(r"(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
PRIVATE_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home", ".corp", ".test")
RETRIES = 5  # tries at a file Windows refuses while another thread opens or replaces it
RETRY_WAIT = 0.05  # seconds before the first try again; each later one waits longer

Propose = Callable[[str, str], object]  # (company, careers link) -> the agent's answer

# One server's accounts may each save at once: the files are written one save at a time.
_SAVING = threading.Lock()


class BoardError(ValueError):
    """The agent's answer can't be used as a sources.yaml entry."""


def board_settings(boards: Mapping[str, Source] | None = None) -> dict[str, tuple[str, ...]]:
    """Each board job-pipeline reads and the settings it requires, for the agent's prompt."""
    return {name: src.required for name, src in (boards or registry()).items()}


def _note(value: object, limit: int = NOTE_LIMIT) -> str:
    text = one_line(str(value or ""))
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _public_host(host: str) -> bool:
    """True for a public DNS name: never an IP address, localhost or an internal name."""
    host = host.lower().rstrip(".")
    try:
        ipaddress.ip_address(host.strip("[]"))
        return False
    except ValueError:
        pass
    return bool(HOST_RE.fullmatch(host)) and not host.endswith(PRIVATE_SUFFIXES)


def _public_url(url: str, path_ok: bool) -> bool:
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" and not (path_ok and parts.scheme == "http"):
        return False
    if parts.username or parts.password or port not in (None, 443, 80):
        return False
    if not path_ok and (parts.path not in ("", "/") or parts.query or parts.fragment):
        return False
    return _public_host(host)


def _setting(key: str, value: object) -> str:
    text = str(value).strip() if isinstance(value, (str, int)) else ""
    if key == "host":
        ok = _public_host(text)
    elif key == "base":
        ok = _public_url(text, path_ok=False)
        text = text.rstrip("/")
    else:
        ok = bool(VALUE_RE.fullmatch(text)) and ".." not in text
    if not ok or len(text) > VALUE_LIMIT:
        raise BoardError(f"{key} {_note(value, 60)!r} isn't one")
    return text


def check(answer: object, boards: Mapping[str, Source]) -> tuple[dict | None, str]:
    """The sources.yaml entry the agent's answer gives, or None for no board, and its note.
    BoardError when the answer can't be used."""
    if not isinstance(answer, dict):
        raise BoardError("its answer wasn't a board")
    source = str(answer.get("source") or "").strip().lower()
    note = _note(answer.get("notes"))
    if source in ("", "none"):
        return None, note
    if source == "llm":
        url = str(answer.get("careers_url") or "").strip()
        if not url or len(url) > VALUE_LIMIT or not _public_url(url, path_ok=True):
            raise BoardError("a careers site read by AI needs a public careers_url")
        if is_job_board(url):
            raise BoardError(f"{url} is a job board, not the company's own site")
        entry = {"source": "llm", "careers_url": url}
        if hint := _note(answer.get("hint"), HINT_LIMIT):
            entry["hint"] = hint
        return entry, note
    src = boards.get(source)
    if src is None:
        raise BoardError(f"{_note(source, 40)} isn't a board job-pipeline reads")
    params = answer.get("params")
    params = params if isinstance(params, dict) else {}
    if missing := [k for k in src.required if params.get(k) in (None, "")]:
        raise BoardError(f"{source} needs {', '.join(missing)}")
    keep = (*src.required, *OPTIONAL.get(source, ()))
    entry = {"source": source}
    entry |= {k: _setting(k, params[k]) for k in keep if params.get(k) not in (None, "")}
    return entry, note


def probe(entry: dict, boards: Mapping[str, Source]) -> int:
    """Ask a supported board for its postings the way `job-pipeline probe` does; how many it
    listed. Raises whatever the board raised."""
    src = boards[entry["source"]]
    params = {k: v for k, v in entry.items() if k != "source"}
    return len(src.fetch(params, SEARCH_QUERIES[:3] if src.searchable else []))


def _retrying[T](step: Callable[[], T]) -> T:
    """step's result, tried again briefly while it raises PermissionError: on Windows, opening a
    file another thread is replacing, or replacing one another thread has open, is refused for
    a moment. POSIX never refuses either. The last refusal is raised."""
    for attempt in range(RETRIES):
        try:
            return step()
        except PermissionError:
            if attempt == RETRIES - 1:
                raise
            time.sleep(RETRY_WAIT * (attempt + 1))
    raise AssertionError("unreachable")


def write_file(path: Path, text: str) -> None:
    """Replace path's text in one step, so a reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        _retrying(lambda: os.replace(tmp, path))
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _read(path: Path) -> str:
    return _retrying(lambda: path.read_text(encoding="utf-8")) if path.exists() else ""


def _with_entry(text: str, name: str, entry: dict, note: str) -> str:
    block = yaml.safe_dump({name: entry}, sort_keys=False, allow_unicode=True, width=1000)
    lead = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
    out = f"{text}{lead}# Found in Setup{': ' + note if note else ''}\n{block}"
    parsed = yaml.safe_load(out) or {}
    if not isinstance(parsed, dict) or parsed.get(name) != entry:  # never save a broken file
        raise BoardError(f"the entry for {name} didn't read back")
    return out


def _with_company(text: str, name: str) -> str:
    """companies.md with name under the survey's heading, unless it is listed already."""
    if any(c.name.lower() == name.lower() for c in parse_checklist(text)):
        return text
    return add_item(text, name, [f"### {SURVEY_HEADING}"])


class Finder:
    """A Pull's first step for a company: its board from sources.yaml, or, when it has none
    and propose is given and can_propose() says the account may use AI now, one the agent
    finds, probed and saved. A board found this way is "done" with "found" saying what was
    found. The files are read on every company, so a board another account saved is seen."""

    def __init__(
        self,
        sources: Path,
        companies: Path,
        propose: Propose | None,
        boards: Mapping[str, Source] | None = None,
        careers: Callable[[str], str] | None = None,
        can_propose: Callable[[], bool] | None = None,
    ):
        self.sources, self.companies, self.propose = Path(sources), Path(companies), propose
        self.boards = boards if boards is not None else registry()
        self.careers = careers or (lambda name: "")
        self.can_propose = can_propose or (lambda: True)

    def _on_file(self) -> dict[str, dict]:
        # Read under the save lock, so no other account's save replaces the file mid-read.
        with _SAVING:
            if not self.sources.exists():
                return {}
            return _retrying(lambda: load_sources(self.sources))

    def __call__(self, company: str) -> dict:
        on_file = self._on_file()
        known = company.lower() in {k.lower() for k in on_file}
        if known or self.propose is None or not self.can_propose():
            return onboarding.board_finder(on_file)(company)
        try:
            answer = self.propose(company, self.careers(company) or "")
        except LLMError as e:
            return _row("failed", f"couldn't look for its job board: {e}")
        try:
            entry, note = check(answer, self.boards)
        except BoardError as e:
            return _row("failed", f"the AI's answer wasn't usable: {e}: not saved")
        if entry is None:
            return _row("skipped", "no job board found" + (f": {note}" if note else ""))
        source = entry["source"]
        if source == "llm":
            found = "found its careers site, which the AI reads"
        else:
            try:
                count = probe(entry, self.boards)
            except Exception as e:  # noqa: BLE001 - any failure means the board didn't answer
                why = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                return _row("failed", f"the {source} job board it found didn't answer ({why}): "
                            "not saved")  # fmt: skip
            if not count:
                return _row("failed", f"the {source} job board it found lists no postings: "
                            "not saved")  # fmt: skip
            found = f"found its {source} job board ({count} postings)"
        try:
            self._save(company, entry, note)
        except (OSError, BoardError, yaml.YAMLError) as e:
            what = "careers site" if source == "llm" else f"{source} job board"
            return _row("failed", f"found its {what} but couldn't save it: {e}")
        return _row("done", f"{found}: ready to scan", source) | {"found": found}

    def _save(self, name: str, entry: dict, note: str) -> None:
        with _SAVING:
            text = _read(self.sources)
            parsed = (yaml.safe_load(text) or {}) if text else {}
            if not isinstance(parsed, dict):
                raise BoardError(f"{self.sources.name} isn't a list of companies")
            if name.lower() not in {str(k).lower() for k in parsed}:  # not saved meanwhile
                write_file(self.sources, _with_entry(text, name, entry, note))
            listed = _read(self.companies)
            if (updated := _with_company(listed, name)) != listed:
                write_file(self.companies, updated)


def _row(state: str, message: str, source: str | None = None) -> dict:
    return {"state": state, "source": source, "jobs": None, "message": message}
