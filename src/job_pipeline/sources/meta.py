"""Meta's own careers site, read from its job sitemap and its posting pages.

robots.txt allows both, and nothing else here is asked: the search page fills itself through an
API that refuses anything but a browser. The sitemap lists only ids, so every posting's page has
to be read before its title is known. Each is about 1 MB (175 KB compressed), so what a Job needs
of it is kept (posting_cache) and a scan reads only the new ones. The first scan reads them all.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from .. import forms, posting_cache
from ..comp import Pay
from ..http import FetchError, get_text, html_to_text
from ..models import Job
from . import Listing, Source

SITE = "https://www.metacareers.com"
SITEMAP = f"{SITE}/jobsearch/sitemap.xml"
AT_ONCE = 2  # http.AT_ONCE holds every other request to the site to the same
SAVE_EVERY = 20  # pages read between two saves, so a scan that is stopped loses few
# A page is read again after this many days, the oldest first and only so many a scan: pages
# first read on one day would otherwise all come due on one day.
REREAD_DAYS = 14
MAX_REREADS = 100
MAX_FAILED = 10  # pages that may fail before the site counts as down
WAIT = 45 * 60.0  # seconds to wait for another scan's first read of the board

_HOSTS = ("www.metacareers.com", "metacareers.com")
_LISTED_RE = re.compile(r"<loc>\s*https://www\.metacareers\.com/profile/job_details/(\d+)/?\s*<")
_POSTING = '"xcp_requisition_job_description":'  # the page's own data: null once it is closed
_COUNTRY_RE = re.compile(r'"addressCountry"\s*:\s*"([A-Z]{2})"')
_PAY_RE = re.compile(r"\$([\d,]+(?:\.\d+)?)\s*/\s*(year|month|hour)")


class Refused(FetchError):
    """The site won't answer us, or answers with something else: reading on would be wrong."""


def _url(number: str) -> str:
    return f"{SITE}/profile/job_details/{number}/"


def _line(value: object) -> str:
    return " ".join(str(value or "").split())


def _items(value: object) -> list[str]:
    """The lines of a qualifications list, each item's own sub-items after it."""
    out = []
    for entry in value if isinstance(value, list) else []:
        text = entry.get("item") if isinstance(entry, dict) else entry
        if line := _line(html_to_text(str(text or ""))):
            out.append(f"- {line}")
        if isinstance(entry, dict):
            out += _items(entry.get("sub_items"))
    return out


def _text(found: dict) -> str:
    """The posting's text. Each list keeps its heading, which is what tells a minimum from a
    preference (qualify)."""
    intro = found.get("description")
    try:  # {"__html": "..."}, itself written as JSON
        intro = json.loads(intro)["__html"]
    except (ValueError, TypeError, KeyError):
        pass
    parts = [html_to_text(intro) if isinstance(intro, str) else ""]
    for heading, key in (
        ("Responsibilities", "responsibilities"),
        ("Minimum Qualifications", "minimum_qualifications"),
        ("Preferred Qualifications", "preferred_qualifications"),
    ):
        if lines := _items(found.get(key)):
            parts.append("\n".join([heading, *lines]))
    return "\n".join(p for p in parts if p)


def _pays(value: object) -> list[dict]:
    """The US pay ranges: other countries' amounts don't name their currency."""
    out = []
    for r in value if isinstance(value, list) else []:
        if not isinstance(r, dict) or r.get("country_code") != "US":
            continue
        low, high = (
            _PAY_RE.search(str(r.get(f"compensation_amount_{end}") or ""))
            for end in ("minimum", "maximum")
        )
        if low and high and low[2] == high[2]:
            amounts = (float(m[1].replace(",", "")) for m in (low, high))
            pay = Pay(
                *amounts, interval=low[2], basis="structured", has_equity=bool(r.get("has_equity"))
            )
            out.append(pay.to_dict())
    return out


def _read(number: str) -> dict | None:
    """What a Job needs of one posting's page, None once Meta has closed it. Refused when the
    page isn't a posting's at all: a login, a check, or a site that has changed."""
    url = _url(number)
    try:
        page = get_text(url)
    except FetchError as e:
        if e.gone:
            return None
        if e.status is not None and e.status < 500:
            raise Refused(f"Meta's careers site refused a posting's page: {e}", e.status) from e
        raise
    changed = Refused(f"{url} isn't a posting's page: a login or check, or the site has changed")
    start = page.find(_POSTING)
    if start < 0:
        raise changed
    try:
        found, _ = json.JSONDecoder().raw_decode(page[start + len(_POSTING) :].lstrip())
    except (ValueError, RecursionError) as e:
        raise changed from e
    if found is None:
        return None
    if not isinstance(found, dict) or not (title := _line(found.get("title"))):
        raise changed
    places = found.get("locations")
    return {
        "title": title,
        "places": [p for x in (places if isinstance(places, list) else []) if (p := _line(x))],
        "countries": sorted(set(_COUNTRY_RE.findall(page))),
        "pays": _pays(found.get("public_compensation")),
        "text": _text(found),
    }


def _job(number: str, kept: dict) -> Job:
    places = kept["places"]
    remote = bool(places) and all(p.lower().startswith("remote") for p in places)
    return Job(
        company="",
        title=kept["title"],
        url=_url(number),
        location=places[0] if places else "",
        extra_locations=list(places[1:]),
        description=kept["text"],
        source="meta",
        job_id=f"meta:{number}",
        # An office beside "Remote, US" is a choice between them, which no one word says.
        workplace="remote" if remote else "",
        countries=list(kept["countries"]),
        pays=[Pay.from_dict(p) for p in kept["pays"]],
    )


def _listed() -> list[str]:
    ids = list(dict.fromkeys(_LISTED_RE.findall(get_text(SITEMAP))))
    if not ids:  # never "no jobs": Meta always has some
        raise Refused(f"{SITEMAP} lists no postings: a login or check, or the site has changed")
    return ids


def _read_into(cache: posting_cache.PostingCache, numbers: list[str], new: set[str]) -> list[str]:
    """Read the pages into cache, saving as it goes; the new ones that couldn't be read. Stops at
    the first Refused, or once too many fail."""
    stop = Event()
    unread: list[str] = []
    failed = 0

    def attempt(number: str) -> tuple[str, dict | None | FetchError]:
        if stop.is_set():
            return number, FetchError("not asked")
        try:
            return number, _read(number)
        except Refused as e:
            stop.set()
            return number, e
        except FetchError as e:
            return number, e

    with ThreadPoolExecutor(AT_ONCE) as pool:
        for i in range(0, len(numbers), SAVE_EVERY):
            results = list(pool.map(attempt, numbers[i : i + SAVE_EVERY]))
            for number, got in results:
                if not isinstance(got, FetchError):
                    cache.put(number, got)
                    continue
                failed += 1
                if number in new:  # one read before still has what it said then
                    unread.append(number)
            cache.save()
            for _, got in results:
                if isinstance(got, Refused):
                    raise got
            if failed > MAX_FAILED:
                last = next(got for _, got in reversed(results) if isinstance(got, FetchError))
                raise FetchError(
                    f"Meta's careers site failed on {failed} pages; the next scan carries "
                    f"on from here: {last}"
                )
    return unread


def fetch(params: dict, queries: list[str]) -> list[Job]:
    """Every posting with its text, whatever the queries; partial when some new pages couldn't
    be read."""
    try:
        with posting_cache.held("meta", WAIT) as cache:
            ids = _listed()
            cache.keep_only(set(ids))
            new = [n for n in ids if n not in cache.postings]
            old = [n for n in ids if n in cache.postings and cache.age(n) >= REREAD_DAYS]
            old.sort(key=cache.age, reverse=True)
            unread = _read_into(cache, [*new, *old[:MAX_REREADS]], set(new))
            cache.save()  # without the postings no longer listed, even when none was read
            kept = [(n, cache.postings[n]["job"]) for n in ids if n in cache.postings]
    except TimeoutError as e:
        raise FetchError("Another scan is still reading Meta's postings: try again later") from e
    jobs = [_job(n, job) for n, job in kept if job is not None]
    if not jobs:
        raise Refused(f"None of the {len(ids)} postings Meta lists is open: the site has changed")
    partial = f"partial: {len(unread)} of {len(ids)} postings couldn't be read" if unread else ""
    return Listing(jobs, partial)


def read_one(job: Job, params: dict, form: bool) -> tuple[Job | None, list[forms.Field] | None]:
    """The posting as its page has it now, None once Meta has closed it. Its application form
    is behind a sign-in, so that is never read."""
    number = job.job_id.rsplit(":", 1)[-1]
    if not re.fullmatch(r"[0-9]+", number):
        return None, None
    kept = _read(number)
    return (_job(number, kept) if kept else None), None


def board_link(host: str, path: list[str], query: dict[str, list[str]]) -> dict | None:
    return {} if host in _HOSTS else None


def link(host: str, path: list[str], query: dict[str, list[str]]) -> tuple[dict, str] | None:
    """The posting a link names: .../profile/job_details/N, or the older .../jobs/N, which the
    site sends there."""
    if host not in _HOSTS or path[:-1] not in (["profile", "job_details"], ["jobs"]):
        return None
    return ({}, f"meta:{path[-1]}") if re.fullmatch(r"[0-9]+", path[-1]) else None


SOURCE = Source("meta", fetch, (), link=link, board_link=board_link, read_one=read_one)
