"""Whether a job's link opens the posting it is for, checked before the job is saved.

A dead link rarely answers 404: most sites send it to their search page or list of openings
with a 200, and that page may well list the job's title. So a page counts as the posting only
when it names the job as what the page is about: in its <title>, its share title or a main
heading, never just somewhere in its text.

Some pages can't be read that way (they rate-limit a scan, or name the job only once their
scripts run). A job its own board listed a moment ago (listed=True) is then kept, unless its
link was sent somewhere that no longer carries the posting's id. Any other job, such as one an
AI found by browsing, has only its link to show for itself, so it must be confirmed.

A job already saved is checked again on request (check_saved: the Jobs page's Check links and
`job-pipeline check-links`), since a link can die after the scan that found it. Its board is
asked first whether it still lists the posting, which stands in for the scan's listed=True. When
the board couldn't be asked, only a missing page (404 or 410) makes the link dead: anything else
wrong with it is "couldn't be checked".
Requests are spaced per host (Pace), since Workday answers a quick run of them with HTTP 429.
"""

from __future__ import annotations

import math
import re
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

from . import posting
from .addresses import is_public_url
from .db import started
from .http import FetchError, Page, get_page, html_to_text
from .models import Job
from .posting import is_gated

# Why a job was left out: fixed texts, since a scan counts its filtered jobs by reason.
MISSING = "link leads nowhere"
OTHER_PAGE = "link opens another page"
CLOSED = "posting has closed"
UNREADABLE = "link couldn't be checked"
REASONS = (MISSING, OTHER_PAGE, CLOSED, UNREADABLE)

_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
_CLOSED_RE = re.compile(
    r"\b(?:job|position|posting|role|requisition|vacancy|opening)\b[^.!?\n]{0,40}"
    r"\b(?:no longer (?:available|open|active|accepting)|(?:has|have) been (?:filled|closed)"
    r"|(?:has|is|was) (?:now )?(?:closed|expired))\b"
    r"|\bno longer accepting applications\b",
    re.I,
)
# A closing an open posting only looks ahead to: "until the position has been filled", "if the
# job is closed or has been filled". It runs from its first word to the closing itself, within
# one clause (a line break before a small letter is only a wrapped line). "Until filled", a date
# ("until 5 June") and "if you ..." are complete without a closing, so one that follows them is a
# real notice; so is one after "but" or "because", or with "now" in it.
_CLAUSE = (
    r"(?:(?!\b(?:but|because|since|(?<!time )as)\b| - )"
    r"(?:[^.!?,;:|()\n\u2013\u2014]|\([^()\n]*\)|(?-i:\n(?=\s*[a-z]))))"
)
_ENDED = (
    r"\b(?:no longer (?:available|open|active|accepting)|(?:has|have) been (?:filled|closed)"
    r"|(?:has|is|was) (?:closed|expired))\b"
)
_NOT_YET_RE = re.compile(
    r"\b(?:until|till?|unless|if|once|when(?:ever)?|before|whether|as soon as|in case"
    r"|after(?= th))\b"
    rf"(?!\s+(?:you|filled|closed|(?:the )?\d+\S*\s+(?:of )?{_MONTH}|{_MONTH}\s+\d+|\d+[/.-]\d+)\b)"
    rf"{_CLAUSE}{{0,80}}?{_ENDED}(?: or\b{_CLAUSE}{{0,40}}?{_ENDED})*",
    re.I,
)
_BRACKETED = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")
_SHARE_TITLES = {"og:title", "twitter:title"}


class _Names(HTMLParser):
    """What a page says it is about: its <title>, share titles and <h1> headings."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[str] = []
        self._inside = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("title", "h1"):
            self._inside = tag
            self.found.append("")
        elif tag == "meta":
            given = dict(attrs)
            if {given.get("property"), given.get("name")} & _SHARE_TITLES:
                self.found.append(given.get("content") or "")

    def handle_endtag(self, tag: str) -> None:
        if tag == self._inside:
            self._inside = ""

    def handle_data(self, data: str) -> None:
        if self._inside:
            self.found[-1] += data


class _Expired(HTMLParser):
    """Where a page keeps a notice it isn't showing: Phenom's careers sites put their "no longer
    available" view, hidden, in every open posting's page. spans holds each one's (start, end)."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.spans: list[tuple[int, int]] = []
        self._lines = [0]
        for line in html.split("\n"):
            self._lines.append(self._lines[-1] + len(line) + 1)
        self._tag, self._depth, self._start = "", 0, 0
        self.feed(html)

    def _at(self) -> int:
        line, column = self.getpos()
        return self._lines[line - 1] + column

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._depth:
            self._depth += tag == self._tag
            return
        given = dict(attrs)
        hidden = "hide" in (given.get("class") or "").split()
        if hidden and given.get("ph-page-state") == "expired":
            self._tag, self._depth, self._start = tag, 1, self._at()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        pass  # opens nothing

    def handle_endtag(self, tag: str) -> None:
        if self._depth and tag == self._tag:
            self._depth -= 1
            if not self._depth:
                self.spans.append((self._start, self._at()))


def _shown(html: str) -> str:
    """A page's HTML without the closed notice it holds but doesn't show (_Expired)."""
    for start, end in reversed(_Expired(html).spans):
        html = html[:start] + html[end:]
    return html


def _words(text: str) -> set[str]:
    """The words of a title, whatever its case, accents, punctuation or entity escapes."""
    plain = unicodedata.normalize("NFKD", unescape(text))
    plain = "".join(ch for ch in plain if not unicodedata.combining(ch))
    return set(re.findall(r"\w+", plain.casefold())) - {"and"}  # "R&D and Ops" is "R&D & Ops"


def _names(page: Page, title: str) -> bool:
    """Whether the page is about a job with this title: one of its own names has every word of
    it, or every word outside its brackets ("ML Engineer (Remote)")."""
    parser = _Names()
    parser.feed(page.html)
    wanted = [w for w in (_words(title), _words(_BRACKETED.sub(" ", title))) if w]
    return any(w <= _words(name) for name in parser.found for w in wanted)


def _closed(text: str) -> bool:
    """Whether a page's text says its posting has closed, not only what happens once it does."""
    return bool(_CLOSED_RE.search(_NOT_YET_RE.sub(" ", text)))


def _lost_id(job: Job, final: str) -> bool:
    """Whether following the link dropped the posting's id from the address: it fell back to a
    page about something else, such as the list of openings."""
    posting_id = job.job_id.rsplit(":", 1)[-1].lower()
    return posting_id in unquote(job.url).lower() and posting_id not in unquote(final).lower()


def problem(job: Job, *, listed: bool = False) -> str:
    """Why job's link can't be trusted to open its posting, "" when it can. listed: the job's
    own board listed it just now, so a page that can't be read doesn't count against it."""
    if not is_public_url(job.url):
        return MISSING
    try:
        page = get_page(job.url)
    except FetchError as e:
        if e.gone:
            return MISSING
        return "" if listed else UNREADABLE
    except Exception:  # noqa: BLE001 - a link so malformed that it can't be asked for
        return MISSING
    if _names(page, job.title):
        # A board that just listed the job knows better than a phrase on its page.
        closed = not listed and _closed(html_to_text(_shown(page.html)))
        return CLOSED if closed else ""
    if listed and not _lost_id(job, page.url):
        return ""
    return UNREADABLE if is_gated(html_to_text(page.html)) else OTHER_PAGE


# How long a check waits after one request to a host before the next (seconds): GAP, or longer
# for the hosts ending in a SLOW_HOSTS name, which rate-limit sooner.
GAP = 1.0
SLOW_HOSTS = {"myworkdayjobs.com": 4.0}


class Pace:
    """Spaces requests per host: wait(url) returns once its host's gap since the last request
    there has passed. clock and sleep are seams for tests."""

    def __init__(
        self,
        gap: float = GAP,
        slow: Mapping[str, float] | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], object] | None = None,
    ) -> None:
        self.gap = gap
        self.slow = dict(SLOW_HOSTS if slow is None else slow)
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._last: dict[str, float] = {}

    def _gap(self, host: str) -> float:
        ends = (g for end, g in self.slow.items() if host == end or host.endswith("." + end))
        return next(ends, self.gap)

    def wait(self, url: str) -> None:
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:  # a malformed address asks no host
            return
        now = self._clock()
        due = self._last.get(host, -math.inf) + self._gap(host)
        if now < due:
            self._sleep(due - now)
            now = due
        self._last[host] = now


@dataclass(frozen=True)
class Checked:
    """A saved job's link checked again: problem is "" when it opens the posting."""

    id: int
    company: str
    title: str
    url: str
    problem: str

    @property
    def dead(self) -> bool:
        """Whether the link was found not to open the posting, not merely left unchecked."""
        return bool(self.problem) and self.problem != UNREADABLE


def checkable(row: dict) -> bool:
    """Whether a saved job (a decoded DB row) is one check_saved looks at: one with a link, and
    never one removed or one the person has started on (db.started)."""
    has_link = bool(str(row.get("url") or "").strip())
    return has_link and not row.get("removed") and not started(row)


def check_saved(
    rows: Iterable[dict],
    sources: Mapping[str, dict],
    *,
    pace: Pace | None = None,
    done: Callable[[Checked], object] | None = None,
) -> list[Checked]:
    """Each saved job's link (decoded DB rows, those checkable) checked with problem(): listed
    when its board, found through sources (sources.yaml and the account's own boards), still
    has the posting. A board that couldn't be asked leaves a link unchecked unless its page is
    missing or names the job. done is told of each job as it is checked. Nothing is changed or
    removed: the person decides what goes."""
    pace = pace or Pace()
    listings = posting.Listings()  # a board without read_one or describe is downloaded once
    out = []
    for row in rows:
        if not checkable(row):
            continue
        entry = posting.lookup(dict(sources), str(row.get("company") or ""))
        url = str(row.get("url") or "")
        listed: bool | None = False
        if posting.board(row, entry) is not None:
            pace.wait(url)
            listed = posting.still_listed(row, entry, listings)
        job = Job(
            company=str(row.get("company") or ""),
            title=str(row.get("title") or ""),
            url=url,
            source=str(row.get("source") or ""),
            job_id=str(row.get("job_id") or ""),
        )
        pace.wait(url)
        found = problem(job, listed=bool(listed))
        if listed is None and found in (OTHER_PAGE, CLOSED):
            found = UNREADABLE  # the board might still list it, and knows better than the page
        checked = Checked(row["id"], job.company, job.title, url, found)
        out.append(checked)
        if done is not None:
            done(checked)
    return out
