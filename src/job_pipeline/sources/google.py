"""Google's own careers site (Google, YouTube and DeepMind), read from the data its public
search and posting pages carry for their own scripts.

A search shows 20 postings, and the site's robots.txt asks that its further pages (page=) not be
fetched, so they never are: a search with more is asked again by level and by date instead, up
to MAX_REQUESTS a scan. The rest of a very broad search is left unseen.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor

from .. import comp, forms
from ..http import FetchError, get_text, html_to_text
from ..models import Job
from . import Source

RESULTS = "https://www.google.com/about/careers/applications/jobs/results/"
LOCATION = "United States"  # where the postings are, unless sources.yaml gives a location
MAX_REQUESTS = 80  # per scan, about 1.4 MB each once unzipped
AT_ONCE = 3

# How a search with more postings than one page shows is asked again, most useful first. The
# plain search before these is what finds the postings with no level, which no target_level has.
_NARROWER = (
    {"target_level": "MID"},
    {"target_level": "EARLY"},
    {"target_level": "ADVANCED"},
    {"target_level": "MID", "sort_by": "date"},
    {"sort_by": "date"},
    {"target_level": "ADVANCED", "sort_by": "date"},
    {"target_level": "EARLY", "sort_by": "date"},
)

# Where a posting's fields are in its row. Rows end at their last field with a value.
_ID, _TITLE, _DUTIES, _QUALIFICATIONS, _PLACES, _ABOUT = 0, 1, 3, 4, 9, 10
_INTERVIEWS, _PLACE_NOTE, _MINIMUM = 15, 18, 19
_COUNTRY = 5  # in a place: [name, [address], city, postcode, region, ISO2 country]

_SLUG_RE = re.compile(r'href="[^"?]*jobs/results/(\d+)-([A-Za-z0-9_-]+)')
_POSTING_RE = re.compile(r"(\d+)(?:-.*)?")


def _data(html: str, key: str) -> list:
    """The page's data block of that key; FetchError when it has none, as the site has changed
    or this is another page altogether."""
    start = re.search(rf"AF_initDataCallback\(\{{key: '{key}', hash: '[^']*', data:", html)
    try:
        data = json.JSONDecoder().raw_decode(html, start.end())[0] if start else None
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, list):
        raise FetchError(f"A page of {RESULTS} has no postings data where it should be")
    return data


def _at(row: list, i: int) -> object:
    return row[i] if len(row) > i else None


def _text(row: list, i: int) -> str:
    """The text of an HTML field, which the row holds as [null, html]."""
    field = _at(row, i)
    value = _at(field, 1) if isinstance(field, list) else None
    return html_to_text(value) if isinstance(value, str) else ""


def _description(row: list) -> str:
    """The posting's text. The qualifications come last, under the site's own "Minimum
    qualifications:" and "Preferred qualifications:" headings, which qualify.py goes by."""
    asks = _text(row, _QUALIFICATIONS)
    if not asks and (minimum := _text(row, _MINIMUM)):
        asks = f"Minimum qualifications:\n{minimum}"
    duties = _text(row, _DUTIES)
    parts = (
        _text(row, _ABOUT),
        duties and f"Responsibilities:\n{duties}",
        _text(row, _INTERVIEWS),
        _text(row, _PLACE_NOTE),
        asks,
    )
    return "\n".join(p for p in parts if p)


def _job(row: object, slugs: dict[str, str]) -> Job:
    number, title = (_at(row, _ID), _at(row, _TITLE)) if isinstance(row, list) else (None, None)
    if not (isinstance(number, str) and number.isdecimal() and isinstance(title, str) and title):
        raise FetchError(f"A posting of {RESULTS} has no id or title where they should be")
    found = _at(row, _PLACES)
    places = [p for p in (found if isinstance(found, list) else []) if isinstance(p, list) and p]
    names = list(dict.fromkeys(p[0] for p in places if isinstance(p[0], str) and p[0]))
    countries = [c for p in places if isinstance(c := _at(p, _COUNTRY), str) and c]
    text = _description(row)
    return Job(
        company="",
        title=" ".join(title.split()),
        url=RESULTS + (f"{number}-{slugs[number]}" if number in slugs else number),
        location=names[0] if names else "",
        extra_locations=names[1:],
        description=text,
        source="google",
        job_id=f"google:{number}",
        countries=list(dict.fromkeys(countries)),
        pays=comp.parse_pay(text),
    )


def _search(search: dict) -> tuple[list[Job], bool]:
    """The postings on a search's first page, and whether it has more than those."""
    html = get_text(RESULTS, search)
    data = _data(html, "ds:1")  # [postings or null, null, how many in all, page size]
    rows, total = _at(data, 0) or [], _at(data, 2)
    if not isinstance(rows, list) or not isinstance(total, int) or bool(rows) != bool(total):
        raise FetchError(f"A search of {RESULTS} isn't a list of postings")
    slugs = dict(_SLUG_RE.findall(html))
    jobs = [_job(r, slugs) for r in rows]
    if jobs and not (any(j.description for j in jobs) and any(j.location for j in jobs)):
        raise FetchError(f"The postings of {RESULTS} have no text or places where they should be")
    return jobs, total > len(jobs)


def fetch(params: dict, queries: list[str]) -> list[Job]:
    """What the searches find in params' location (a place or a list of them; blank for
    anywhere). Queries go unquoted: in quotes the site matches titles far more loosely."""
    where = params.get("location", LOCATION)
    base = {"location": where} if where else {}
    seen: dict[str, Job] = {}
    left = MAX_REQUESTS

    def ask(searches: list[dict]) -> list[bool]:
        nonlocal left
        searches = searches[:left]
        left -= len(searches)
        with ThreadPoolExecutor(AT_ONCE) as pool:
            pages = list(pool.map(_search, searches))
        for jobs, _ in pages:
            for j in jobs:
                seen.setdefault(j.job_id, j)
        return [more for _, more in pages]

    plain = [{**base, "q": q} for q in queries]
    broad = [s for s, more in zip(plain, ask(plain), strict=False) if more]
    full: dict[str, set[str]] = {}  # the queries whose search at a level had more than a page
    for narrower in _NARROWER:
        level = narrower.get("target_level", "")
        by_date = "sort_by" in narrower
        todo = [s for s in broad if not (by_date and level) or s["q"] in full.get(level, ())]
        more = ask([{**s, **narrower} for s in todo])
        if not by_date:
            full[level] = {s["q"] for s, m in zip(todo, more, strict=False) if m}
    return list(seen.values())


def read_one(job: Job, params: dict, form: bool) -> tuple[Job | None, list[forms.Field] | None]:
    """One posting from its own page. A closed one's page is the search page, with a 200 and
    nothing where the posting would be. The form is behind a sign-in, so it is never read."""
    number = job.job_id.rsplit(":", 1)[-1]
    if not number.isdecimal():
        return None, None
    try:
        rows = _data(get_text(RESULTS + number), "ds:0")
    except FetchError as e:
        if not e.gone:
            raise
        return None, None
    if not rows:
        return None, None
    found = _job(rows[0], {})
    if found.job_id != f"google:{number}" or not found.description:
        raise FetchError(f"The page of posting {number} at {RESULTS} isn't that posting")
    return found, None


def _careers_path(host: str, path: list[str]) -> list[str] | None:
    """The path within Google's careers site, None for a page elsewhere."""
    if host == "careers.google.com":
        return path
    if host in ("www.google.com", "google.com") and path[:2] == ["about", "careers"]:
        return path[3:] if path[2:3] == ["applications"] else path[2:]
    return None


def board_link(host: str, path: list[str], query: dict[str, list[str]]) -> dict | None:
    """Google's careers site: google.com/about/careers, or the older careers.google.com."""
    return None if _careers_path(host, path) is None else {}


def link(host: str, path: list[str], query: dict[str, list[str]]) -> tuple[dict, str] | None:
    """The posting a link names: .../jobs/results/<id>, with or without -<title> after it."""
    path = _careers_path(host, path) or []
    found = _POSTING_RE.fullmatch(path[2]) if path[:2] == ["jobs", "results"] and path[2:] else None
    return ({}, f"google:{found[1]}") if found else None


SOURCE = Source(
    "google", fetch, (), searchable=True, read_one=read_one, link=link, board_link=board_link
)
