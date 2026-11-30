"""Re-read one stored job's posting at apply time: its full text and its application form.

The database keeps only what ranking needs, so `apply` asks the board again. Every step is
best-effort: one that fails moves on to the next, ending with the posting's own page.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import forms
from .db import ENTERED_MANUAL
from .http import get_text, html_to_text
from .models import Job
from .sources import Link, Source, parse_link, registry

# Board text shorter than this is a stub ("Apply on our careers site"), so the posting's own
# page is read too and kept when it says more.
MIN_TEXT = 300


@dataclass
class Posting:
    text: str = ""
    fields: list[forms.Field] | None = None  # the application form; None when none was read
    via: str = ""  # where text came from: "describe" | "board" | "page" | "" (nowhere)
    # The board's own record of it (title, location), when read: a side result of the read.
    listed: Job | None = field(default=None, compare=False)


class Listings:
    """Board listings already read, so a batch of links downloads each board once. A board
    that failed stays empty for the batch instead of being retried for every link."""

    def __init__(self) -> None:
        self._read: dict[tuple, dict[str, Job]] = {}

    def find(self, src: Source, params: dict, queries: list[str], job_id: str) -> Job | None:
        key = (src.name, tuple(sorted((k, str(v)) for k, v in params.items())), tuple(queries))
        if key not in self._read:
            try:
                listed = src.fetch(params, queries)
            except Exception:  # noqa: BLE001 - a board that failed falls back to the page
                listed = []
            self._read[key] = {j.key(): j for j in reversed(listed)}  # the first of any repeat
        return self._read[key].get(job_id)


def lookup(sources: dict[str, dict], company: str) -> dict | None:
    """company's sources.yaml entry, matched case-insensitively as companies.attach_sources
    does; None when it has none."""
    lowered = {k.lower(): v for k, v in sources.items()}
    return lowered.get(str(company or "").lower()) or None


def _job(row: dict, source: str) -> Job:
    locations = row.get("locations") or []
    return Job(
        company=row.get("company") or "",
        title=row.get("title") or "",
        url=row.get("url") or "",
        location=locations[0] if locations else "",
        source=source,
        job_id=row.get("job_id") or "",
    )


def _board(job: Job, entry: dict, params: dict) -> Source | None:
    """job's registered source, when its row and sources.yaml entry say enough to ask it: not
    for llm/none/unknown sources, a missing entry or params, or a row without a board id."""
    src = registry().get(job.source)
    if src is None or not entry or not job.job_id:
        return None
    return None if any(k not in params for k in src.required) else src


def _form(src: Source, job: Job, params: dict) -> list[forms.Field] | None:
    try:
        return src.form(job, params) if src.form else None
    except Exception:  # noqa: BLE001 - the form is best-effort; apply works without it
        return None


@dataclass(frozen=True)
class Board:
    """The board a stored job is on, with what its source needs to ask about it."""

    source: Source
    job: Job
    params: dict


def board(row: dict, entry: dict | None) -> Board | None:
    """row's board (a decoded DB row): through the link of a job entered by hand, else the
    company's sources.yaml entry. None when they don't say enough to ask it."""
    if link := _entered_link(row, entry):
        row = {**row, "source": link.source, "job_id": link.job_id}
        entry = {"source": link.source, **link.params}
    entry = entry or {}
    params = {k: v for k, v in entry.items() if k not in ("source", "ai_native", "notes")}
    job = _job(row, row.get("source") or entry.get("source") or "")
    src = _board(job, entry, params)
    return Board(src, job, params) if src else None


def form(b: Board) -> list[forms.Field] | None:
    """The board's application form for the job, None when it can't be read."""
    return _form(b.source, b.job, b.params)


def apply_url(row: dict, entry: dict | None) -> str:
    """Where row's application form is (a decoded DB row): its board's hosted form page when
    the board has one, else the job's own link; "" when there is neither."""
    b = board(row, entry)
    if b is not None and b.source.apply_page:
        return b.source.apply_page(b.params, b.job.job_id)
    return str(row.get("url") or "")


def read_form(row: dict, entry: dict | None) -> list[forms.Field] | None:
    """row's application form (a decoded DB row) read again from its board, as read() finds
    the board, and nothing else: no posting text and no page. None when it can't be read."""
    b = board(row, entry)
    if b is None:
        return None
    if b.source.form:
        return form(b)
    return _one(b, True)[0] if b.source.read_one else None


def _board_text(
    src: Source, job: Job, params: dict, listings: Listings | None = None
) -> tuple[str, str, Job | None]:
    """The posting's text, where it came from and the board's record of it: describe() where
    the source has it, else the board's own listing of it (searched by title on boards too
    large to list), reused from listings when given."""
    try:
        if src.describe:
            text, via, found = src.describe(job, params), "describe", job
        else:
            queries = [job.title] if src.searchable else []
            found = (listings or Listings()).find(src, params, queries, job.job_id)
            text, via = (found.description if found else ""), "board"
    except Exception:  # noqa: BLE001 - a board that changed or failed falls back to the page
        return "", "", None
    text = (text or "").strip()
    return text, via if text else "", found if text else None


def _one(b: Board, form: bool) -> tuple[list[forms.Field] | None, str, str, Job | None]:
    """The form (when asked), text, where it came from and the board's record of a posting
    read on its own (read_one), without downloading the board. A read that fails still
    tries the form on its own."""
    try:
        found, fields = b.source.read_one(b.job, b.params, form)
    except Exception:  # noqa: BLE001 - a board that changed or failed falls back to the page
        found, fields = None, _form(b.source, b.job, b.params) if form else None
    text = (found.description if found else "").strip()
    return fields, text, "board" if text else "", found if text else None


def page_text(url: str) -> str:
    """The text of a posting's own page, "" when it can't be read."""
    try:
        return html_to_text(get_text(url))
    except Exception:  # noqa: BLE001 - the page is the last resort
        return ""


def _entered_link(row: dict, entry: dict | None) -> Link | None:
    """The board of a job entered by hand. A link that names its board decides, since the
    company name typed in may match an entry for a different board; entry only fills in the
    board for a link on the company's own site."""
    if row.get("entered") != ENTERED_MANUAL:
        return None
    return parse_link(row.get("url") or "", entry)


def read(
    row: dict, entry: dict | None, *, form: bool = True, listings: Listings | None = None
) -> Posting:
    """row's posting (a decoded DB row) read again: the form (unless form=False) and text from
    its board, through the link of a job entered by hand or else the company's sources.yaml
    entry, then the posting's own page if the text is still short. A board that serves one
    posting (read_one) is asked for just that one, so listings only helps the others."""
    out = Posting()
    if (b := board(row, entry)) and b.source.read_one:
        out.fields, out.text, out.via, out.listed = _one(b, form)
    elif b:
        out.fields = _form(b.source, b.job, b.params) if form else None
        out.text, out.via, out.listed = _board_text(b.source, b.job, b.params, listings)
    url = row.get("url") or ""
    if len(out.text) < MIN_TEXT and url and len(text := page_text(url)) > len(out.text):
        out.text, out.via = text, "page"
    return out


def from_link(url: str, listings: Listings | None = None) -> Posting:
    """The posting at a link being entered: from its board when the link names one (many
    hosted pages need JavaScript), else from its page."""
    row = {"url": url, "entered": ENTERED_MANUAL}
    return read(row, None, form=False, listings=listings)
