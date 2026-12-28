"""Apple's own careers site (jobs.apple.com), whose pages carry their data as JSON.

params: location (optional), the site's own name for the place to search ("united-states-USA",
its default here; "" searches everywhere).

fetch() searches and leaves each posting's text to describe(), which also has the states and the
full list of places that the search leaves out. The site lists a position once for each of its
places, so a job is known by its position's number.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from .. import comp
from ..http import FetchError, get_text
from ..location import _ISO3
from ..models import Job
from . import SLUG_RE, Source

SITE = "https://jobs.apple.com"
LOCATION = "united-states-USA"
PAGE = 20  # what the site gives at once
MAX_PAGES = 5  # per query: its search is loose, so later pages stray from what was asked

_DATA_RE = re.compile(r"__staticRouterHydrationData\s*=\s*JSON\.parse\(\s*")
_ID_RE = re.compile(r"([0-9]+)(?:-[0-9]+)?")  # a position, with or without one of its places


def _page(url: str, part: str, params: dict | None = None) -> dict:
    """One part of the data a page is drawn from; FetchError when it isn't there, since the
    site has then changed or answered with some other page."""
    html = get_text(url, params)
    found = _DATA_RE.search(html)
    try:
        if not found:
            raise ValueError("no data")
        text, _ = json.JSONDecoder().raw_decode(html, found.end())
        data = json.loads(text)["loaderData"][part]
    except (ValueError, KeyError, TypeError) as e:
        raise FetchError(f"Page {url} doesn't hold the postings data it used to") from e
    if not isinstance(data, dict):
        raise FetchError(f"Page {url} doesn't hold the postings data it used to")
    return data


def _text(value: object) -> str:
    return " ".join(str(value or "").split())


def _place(p: dict) -> str:
    """Such as "Austin, Texas, United States" (the search gives no state); an area by its city."""
    city = _text(p.get("city")) or _text(p.get("name"))
    city = re.sub(r"\s+Metro Area$", "", city)
    country = _text(p.get("countryName")).removesuffix(" of America")
    return ", ".join(dict.fromkeys(x for x in (city, _text(p.get("stateProvince")), country) if x))


def _set_places(job: Job, r: dict) -> None:
    """Add the places of one of the site's records to job, and whether it is done from home."""
    for p in r.get("locations") or []:
        place = _place(p)
        if not job.location:
            job.location = place
        elif place and place != job.location and place not in job.extra_locations:
            job.extra_locations.append(place)
        country = _ISO3.get(str(p.get("countryID") or "").rsplit("-", 1)[-1], "")
        if country and country not in job.countries:
            job.countries.append(country)
    if r.get("homeOffice"):
        job.workplace = "remote"


def _search(query: str, location: str) -> list[dict]:
    rows: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        asked = {"search": query, "sort": "relevance", "page": page}
        if location:
            asked["location"] = location
        found = _page(f"{SITE}/en-us/search", "search", asked).get("searchResults")
        if not isinstance(found, list):
            raise FetchError("Apple's search no longer gives a list of postings")
        rows += found
        if len(found) < PAGE:
            break
    return rows


def fetch(params: dict, queries: list[str]) -> list[Job]:
    location = str(params.get("location", LOCATION) or "")
    with ThreadPoolExecutor(3) as pool:
        found = list(pool.map(lambda q: _search(q, location), queries))
    seen: dict[str, Job] = {}
    listed = 0
    for r in (r for rows in found for r in rows):
        listed += 1
        number, title = _text(r.get("positionId")), _text(r.get("postingTitle"))
        full_id = _text(r.get("id")) or number
        if not number or not title:
            continue
        if number not in seen:
            slug = _text(r.get("transformedPostingTitle"))
            seen[number] = Job(
                company="",
                title=title,
                url=f"{SITE}/en-us/details/{full_id}" + (f"/{slug}" if slug else ""),
                source="apple",
                job_id=f"apple:{number}",
            )
        _set_places(seen[number], r)
    if listed and not seen:
        raise FetchError("Apple's search no longer names its postings as it did")
    return list(seen.values())


def _pay(d: dict) -> tuple[list[str], list[comp.Pay]]:
    """The posting's pay sections, one for each place that states pay, and their ranges."""
    named = {p.get("id"): _place(p) for p in d.get("locations") or []}
    texts: list[str] = []
    pays: list[comp.Pay] = []
    for footer in d.get("postingFooters") or []:
        place = named.get(footer.get("postLocationId"), "")
        for part in (footer.get("localizations") or {}).get("en_US") or []:
            if part.get("name") == "Pay & Benefits" and (text := part.get("content")):
                texts.append(f"Pay & Benefits{f' in {place}' if place else ''}:\n{text}")
                pays += [replace(p, location=place) for p in comp.parse_pay(text)]
    return texts, pays


def describe(job: Job, params: dict) -> str:
    """The posting's text, "" once Apple no longer has it; also fills its places and pay, and
    the title of a job known only by its link."""
    number = job.job_id.rsplit(":", 1)[-1]
    if not number.isdecimal():
        return ""
    # The full link when there is one: without its title the site redirects, a second request.
    own = re.match(rf"{re.escape(SITE)}/en-us/details/{number}(?:-[0-9]+)?(?=[/?#]|$)", job.url)
    try:
        page = _page(job.url if own else f"{SITE}/en-us/details/{number}", "jobDetails")
    except FetchError as e:
        if not e.gone:
            raise
        return ""
    d = page.get("jobsData")
    if not isinstance(d, dict) or _text(d.get("positionId")) != number:
        raise FetchError(f"Apple's page for posting {number} no longer describes it")
    # The headings are ones qualify.py knows, so what is only preferred never counts as asked.
    sections = [
        ("", "jobSummary"),
        ("Description:", "description"),
        ("Responsibilities:", "responsibilities"),
        ("Minimum Qualifications:", "minimumQualifications"),
        ("Preferred Qualifications:", "preferredQualifications"),
    ]
    texts = [f"{h}\n{t}".strip() for h, k in sections if (t := str(d.get(k) or "").strip())]
    if not texts:
        raise FetchError(f"Apple's page for posting {number} no longer gives its text")
    pay_texts, job.pays = _pay(d)
    job.title = job.title or _text(d.get("postingTitle"))
    if d.get("locations"):
        job.location, job.extra_locations, job.countries = "", [], []
    job.workplace = ""
    _set_places(job, d)
    return "\n\n".join(texts + pay_texts)


def board_link(host: str, path: list[str], query: dict[str, list[str]]) -> dict | None:
    """Apple's careers site, with the place a search link asks for."""
    if host != "jobs.apple.com":
        return None
    place = (query.get("location") or [""])[0]
    return {"location": place} if SLUG_RE.fullmatch(place) and place != LOCATION else {}


def link(host: str, path: list[str], query: dict[str, list[str]]) -> tuple[dict, str] | None:
    """The posting a link names: /en-us/details/<position>[-<place>][/<title>]."""
    if host != "jobs.apple.com" or len(path) < 3 or path[1] != "details":
        return None
    found = _ID_RE.fullmatch(path[2])
    return ({}, f"apple:{found[1]}") if found else None


SOURCE = Source(
    "apple", fetch, (), describe=describe, searchable=True, link=link, board_link=board_link
)
