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
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from . import location, match, onboarding, posting
from .companies import add_item, is_job_board, load_sources, parse_checklist
from .llm import LLMError, one_line
from .models import Job
from .sources import SEARCH_QUERIES, Source, parse_board, parse_link, registry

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


def is_public_url(url: str, path_ok: bool = True) -> bool:
    """True when url is a public http(s) URL without credentials, non-standard ports, or
    private/local addresses."""
    return _public_url(url, path_ok=path_ok)


def from_url(
    url: str,
    boards: Mapping[str, Source] | None = None,
    *,
    allow_llm: bool = True,
) -> dict | None:
    """Map a public ATS board/posting URL or company career site URL to a validated
    sources.yaml entry dict. Returns None for aggregator URLs or unusable URLs (and for
    non-ATS URLs when allow_llm is False)."""
    text = str(url or "").strip()
    if not text or not _public_url(text, path_ok=True) or is_job_board(text):
        return None
    reg = registry() if boards is None else boards
    if link := parse_link(text):
        if link.source in reg:
            entry, _ = check({"source": link.source, "params": link.params}, reg)
            return entry
    if board := parse_board(text):
        if board.source in reg:
            entry, _ = check({"source": board.source, "params": board.params}, reg)
            return entry
    if not allow_llm or len(text) > VALUE_LIMIT:
        return None
    entry, _ = check({"source": "llm", "careers_url": text}, reg)
    return entry


@dataclass(frozen=True)
class Resolution:
    """Canonical company career-site or ATS-board resolution for a candidate URL or hit."""

    url: str
    source: str
    kind: str  # "ats_posting" | "ats_board" | "career_site" | "board_lookup" | "page_link"
    entry: dict
    job_id: str = ""
    matched: Job | None = None


def _norm_title(text: str) -> str:
    return " ".join(str(text or "").split()).lower()


def _board_jobs(
    src: Source,
    params: dict,
    queries: list[str],
    listings: object | None = None,
) -> list[Job]:
    if isinstance(listings, dict):
        key = (src.name, tuple(sorted((k, str(v)) for k, v in params.items())), tuple(queries))
        if key not in listings:
            try:
                listings[key] = list(src.fetch(params, queries))
            except Exception:  # noqa: BLE001 - failed board lookup stays unresolved
                listings[key] = []
        return listings[key]
    try:
        return list(src.fetch(params, queries))
    except Exception:  # noqa: BLE001 - failed board lookup stays unresolved
        return []


_CITY_ALIASES = {"nyc": "new york", "new york city": "new york", "sf": "san francisco"}


def _city_key(city: str) -> str:
    key = location._key(city)
    return _CITY_ALIASES.get(key, key)


def _same_place(a: location.Place, b: location.Place) -> bool | None:
    """Whether two places are the same: True, False, or None when either says too little."""
    if a.city and b.city:
        if _city_key(a.city) != _city_key(b.city):
            return False
        if a.region and b.region and location._key(a.region) != location._key(b.region):
            return False
        return not (a.country and b.country and a.country != b.country)
    if a.city or b.city:
        if a.remote or b.remote:
            return None  # a city and a remote place: the text doesn't say they differ
        ra, rb = location._key(a.region), location._key(b.region)
        if ra and rb:
            return ra == rb
        if a.country and b.country:
            return None if a.country == b.country else False
        return None
    if a.remote and b.remote:
        return not (a.country and b.country and a.country != b.country)
    return None


def _location_fit(want: str, job: Job) -> bool | None:
    """Whether job is at the place want names: True when one of its places is, False when its
    places are known and none is (another city), None when either location is unknown."""
    wanted = [p for p in location.parse(want) if p.city or p.region or p.remote]
    texts = [job.location, *job.extra_locations]
    places = [p for t in texts if t for p in location.parse(t) if p.city or p.region or p.remote]
    if not wanted or not places:
        return None
    verdicts = [_same_place(a, b) for a in wanted for b in places]
    if any(v is True for v in verdicts):
        return True
    if any(v is False for v in verdicts):
        return False
    return None


def _pick_by_location(jobs: list[Job], want: str) -> Job | None:
    """The one of jobs (all with the hit's title) at the hit's location want. A posting in
    another city is never the hit; one with no location counts only when it is the sole
    candidate left, since several such are as likely to be another city's."""
    if not jobs:
        return None
    if not str(want or "").strip():
        return jobs[0]
    fits = [(_location_fit(want, j), j) for j in jobs]
    if matching := [j for fit, j in fits if fit is True]:
        return matching[0]
    unknown = [j for fit, j in fits if fit is None]
    return unknown[0] if len(unknown) == 1 else None


def _match_on_board(
    src: Source,
    params: dict,
    title: str,
    listings: object | None = None,
    location_text: str = "",
) -> Job | None:
    """The posting on a board that is the hit titled title at location_text. Several postings
    may share a title in different cities: the one at the hit's location is chosen, and none
    in another city ever is, so such a hit stays unresolved."""
    return _pick_by_location(_titled(src, params, title, listings), location_text)


def _titled(src: Source, params: dict, title: str, listings: object | None = None) -> list[Job]:
    """The board's postings titled title: exact titles when any, else close ones."""
    if not title or any(k not in params for k in src.required):
        return []
    queries = [title] if src.searchable else []
    jobs = [j for j in _board_jobs(src, params, queries, listings) if j.url]
    jobs = [j for j in jobs if not is_job_board(j.url)]
    want = _norm_title(title)
    if exact := [j for j in jobs if _norm_title(j.title) == want]:
        return exact
    target = match.Target((title,))
    return [j for j in jobs if target.matched(j.title)]


def _host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _host_in(host: str, blocked: Collection[str]) -> bool:
    if not host or not blocked:
        return False
    for entry in blocked:
        b = str(entry or "").lower().strip().rstrip(".")
        if b and (host == b or host.endswith("." + b)):
            return True
    return False


def _matches_mapped_career_site(candidate: str, company_entry: Mapping | None) -> bool:
    if not company_entry or str(company_entry.get("source") or "").lower() != "llm":
        return False
    careers_url = str(company_entry.get("careers_url") or "").strip()
    if not careers_url:
        return False
    cand_host = _host_of(candidate)
    mapped_host = _host_of(careers_url)
    if not cand_host or not mapped_host:
        return False
    if cand_host == mapped_host or cand_host.endswith("." + mapped_host):
        return True
    return posting._brand_labels(cand_host) == posting._brand_labels(mapped_host)


def resolve_url(
    url: str,
    *,
    company: str = "",
    title: str = "",
    location_text: str = "",
    sources: Mapping[str, Mapping] | None = None,
    boards: Mapping[str, Source] | None = None,
    listings: object | None = None,
    fetch_boards: bool = False,
    fetch_page: Callable[[str], str] | None = None,
    blocked_hosts: Collection[str] = (),
) -> Resolution | None:
    """Resolve a candidate URL or aggregator hit to a canonical company career-site or
    ATS-board URL using sources/ and boards metadata. Returns None when unresolved.
    location_text is the hit's location: a board lookup by title only takes the posting
    there, never a same-titled one in another city."""
    reg = registry() if boards is None else boards
    company_entry = posting.lookup(dict(sources), company) if sources and company else None
    raw = str(url or "").strip()
    text = posting.unwrap_redirect(raw)

    def resolve_direct(candidate: str, kind_override: str | None = None) -> Resolution | None:
        if not candidate or not _public_url(candidate, path_ok=True) or is_job_board(candidate):
            return None
        if _host_in(_host_of(candidate), blocked_hosts):
            return None
        is_ats = bool(parse_link(candidate, company_entry) or parse_board(candidate))
        if (
            is_ats
            and company
            and not posting.ats_matches_company(candidate, company, company_entry)
        ):
            return None  # another employer's board: a page's "related jobs", not this job
        if link := parse_link(candidate, company_entry):
            if link.source in reg:
                return Resolution(
                    url=candidate,
                    source=link.source,
                    kind=kind_override or "ats_posting",
                    entry={"source": link.source, **link.params},
                    job_id=link.job_id,
                )
        if board := parse_board(candidate):
            if board.source in reg:
                entry = {"source": board.source, **board.params}
                if title and (fetch_boards or listings is not None):
                    titled = _titled(reg[board.source], board.params, title, listings)
                    if matched := _pick_by_location(titled, location_text):
                        return Resolution(
                            url=matched.url,
                            source=board.source,
                            kind=kind_override or "ats_posting",
                            entry=entry,
                            job_id=matched.job_id,
                            matched=matched,
                        )
                    if titled:
                        return None  # listed only elsewhere: another city's posting, not this
                return Resolution(
                    url=candidate,
                    source=board.source,
                    kind=kind_override or "ats_board",
                    entry=entry,
                )
        if posting.is_non_career_url(candidate):
            return None
        host = _host_of(candidate)
        is_mapped = _matches_mapped_career_site(candidate, company_entry)
        is_company_career = (
            bool(company)
            and posting.company_matches_host(company, host)
            and posting.has_career_signal(candidate)
        )
        if not (is_mapped or is_company_career):
            return None
        return Resolution(
            url=candidate,
            source="llm",
            kind=kind_override or "career_site",
            entry={"source": "llm", "careers_url": candidate},
        )

    if direct := resolve_direct(text):
        return direct

    if company_entry and (src_name := str(company_entry.get("source") or "")) in reg:
        if fetch_boards or listings is not None:
            params = {
                k: v for k, v in company_entry.items() if k not in ("source", "ai_native", "notes")
            }
            if matched := _match_on_board(reg[src_name], params, title, listings, location_text):
                return Resolution(
                    url=matched.url,
                    source=src_name,
                    kind="board_lookup",
                    entry={"source": src_name, **params},
                    job_id=matched.job_id,
                    matched=matched,
                )

    page_url = raw if _public_url(raw, path_ok=True) else text
    if fetch_page is not None and _public_url(page_url, path_ok=True):
        try:
            html = fetch_page(page_url)
        except Exception:  # noqa: BLE001 - network failure leaves hit unresolved
            html = ""
        if html and not posting.is_gated(html):
            for candidate in posting.extract_canonical_links(html, base_url=page_url):
                if resolved := resolve_direct(candidate, kind_override="page_link"):
                    return resolved
    return None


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
        """Add the company to companies.md, then its board to sources.yaml. sources.yaml goes
        last because a find that sees the board there saves nothing: a save Windows refuses
        partway leaves the board unsaved, so the next find saves both again."""
        with _SAVING:
            text = _read(self.sources)
            parsed = (yaml.safe_load(text) or {}) if text else {}
            if not isinstance(parsed, dict):
                raise BoardError(f"{self.sources.name} isn't a list of companies")
            saved = name.lower() in {str(k).lower() for k in parsed}  # saved meanwhile
            updated_sources = None if saved else _with_entry(text, name, entry, note)
            listed = _read(self.companies)
            if (updated := _with_company(listed, name)) != listed:
                write_file(self.companies, updated)
            if updated_sources is not None:
                write_file(self.sources, updated_sources)


def _row(state: str, message: str, source: str | None = None) -> dict:
    return {"state": state, "source": source, "jobs": None, "message": message}
