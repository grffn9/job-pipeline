"""Whether a job's link opens the posting it is for, checked before the job is saved.

A dead link rarely answers 404: most sites send it to their search page or list of openings
with a 200, and that page may well list the job's title. So a page counts as the posting only
when it names the job as what the page is about: in its <title>, its share title or a main
heading, never just somewhere in its text.

Some pages can't be read that way (they rate-limit a scan, or name the job only once their
scripts run). A job its own board listed a moment ago (listed=True) is then kept, unless its
link was sent somewhere that no longer carries the posting's id. Any other job, such as one an
AI found by browsing, has only its link to show for itself, so it must be confirmed.
"""

from __future__ import annotations

import re
import unicodedata
from html import unescape
from html.parser import HTMLParser
from urllib.parse import unquote

from .boards import is_public_url
from .http import FetchError, Page, get_page, html_to_text
from .models import Job
from .posting import is_gated

# Why a job was left out: fixed texts, since a scan counts its filtered jobs by reason.
MISSING = "link leads nowhere"
OTHER_PAGE = "link opens another page"
CLOSED = "posting has closed"
UNREADABLE = "link couldn't be checked"

_CLOSED_RE = re.compile(
    r"\b(?:job|position|posting|role|requisition|vacancy|opening)\b[^.!?\n]{0,40}"
    r"\b(?:no longer (?:available|open|active|accepting)|(?:has|have) been (?:filled|closed)"
    r"|(?:has|is|was) (?:now )?(?:closed|expired))\b"
    r"|\bno longer accepting applications\b",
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
        if e.status in (404, 410):
            return MISSING
        return "" if listed else UNREADABLE
    except Exception:  # noqa: BLE001 - a link so malformed that it can't be asked for
        return MISSING
    if _names(page, job.title):
        # A board that just listed the job knows better than a phrase on its page.
        closed = not listed and _CLOSED_RE.search(html_to_text(page.html))
        return CLOSED if closed else ""
    if listed and not _lost_id(job, page.url):
        return ""
    return UNREADABLE if is_gated(html_to_text(page.html)) else OTHER_PAGE
