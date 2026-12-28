"""Phenom career sites on a company's own address (e.g. MITRE, BAE Systems).

params: host (careers.mitre.org), path (us/en: the country and language its pages sit under).

fetch() lists every posting from the site's own search, without its text; describe() reads one
posting's page, which holds the posting as JSON. The apply links (often a Workday or BrassRing
address) and the recruiter's details in that JSON are never kept.
"""

from __future__ import annotations

import json
import re

from ..http import FetchError, get_text, html_to_text, post_json
from ..location import parse
from ..models import Job
from . import SLUG_RE, Source

PAGE = 500  # the most a site gives at once
MAX_ROWS = 10_000
# The order changes between requests, so one pass over the pages repeats some postings and
# misses others (up to a tenth of BAE's); each further pass finds most of the rest.
MAX_PASSES = 6
ENOUGH = 0.95  # of the postings the site counts: fewer means the listing can't be trusted

_PATH_RE = re.compile(r"([a-z]{2}|global)/([a-z]{2})")
_DATA_RE = re.compile(r"phApp\.ddo\s*=\s*(?=\{)")


def _site(params: dict) -> tuple[str, str, str]:
    """(origin, country, language) of the site."""
    host, path = str(params["host"]).lower(), str(params["path"]).strip("/").lower()
    m = _PATH_RE.fullmatch(path)
    if not SLUG_RE.fullmatch(host) or not m:
        raise FetchError(f"Not a Phenom site: host {host!r}, path {path!r} (like us/en)")
    return f"https://{host}", m[1], m[2]


def _page(params: dict, start: int) -> tuple[int, list[dict]]:
    """How many postings the site has, and those of one page."""
    origin, country, language = _site(params)
    url = f"{origin}/widgets"
    body = {
        "ddoKey": "refineSearch",
        "pageName": "search-results",
        "siteType": "external",
        "deviceType": "desktop",
        "lang": f"{language}_{country}",
        "country": country,
        "keywords": "",
        "jobs": True,
        "from": start,
        "size": PAGE,
    }
    reply = post_json(url, body)
    try:
        found = reply["refineSearch"]
        total, rows = found["totalHits"], found["data"]["jobs"]
    except (KeyError, TypeError) as e:  # not an empty result: the site has changed
        raise FetchError(f"Reply from {url} isn't a list of postings") from e
    if type(total) is not int or not isinstance(rows, list):
        raise FetchError(f"Reply from {url} isn't a list of postings")
    return total, [r for r in rows if isinstance(r, dict)]


def _text(value: object) -> str:
    return " ".join(str(value or "").split())


def _places(r: dict) -> list[str]:
    """Every place of a posting: the list gives them as text, the posting's page as records."""
    several = r.get("multi_location")
    several = several if isinstance(several, list) else []
    names = [_text(p.get("location") if isinstance(p, dict) else p) for p in several]
    names = [n for n in names if n] or [_text(r.get("location") or r.get("cityStateCountry"))]
    return list(dict.fromkeys(n for n in names if n))


def _workplace(r: dict) -> str:
    """From the fields sites use for it ("Onsite", "Full-time onsite", "Hybrid"), "" when they
    name none or more than one."""
    text = f"{_text(r.get('workLocationType'))} {_text(r.get('physicalLocation'))}".lower()
    text = re.sub(r"[-_]", "", text).replace("on site", "onsite")
    named = [w for w in ("remote", "hybrid", "onsite") if re.search(rf"\b{w}\b", text)]
    return named[0] if len(named) == 1 else ""


def _job(r: dict, params: dict) -> Job:
    origin, country, language = _site(params)
    places = _places(r)
    # A place whose country isn't known leaves them all unstated: it may be one that suits.
    stated = [[p.country for p in parse(place) if p.country] for place in places]
    countries = [c for found in stated for c in found] if all(stated) else []
    number = _text(r.get("jobId"))
    return Job(
        company="",
        title=_text(r.get("title")),
        url=f"{origin}/{country}/{language}/job/{number}",
        location=places[0] if places else "",
        extra_locations=places[1:],
        source="phenom",
        job_id=f"phenom:{origin.removeprefix('https://')}:{number}",
        workplace=_workplace(r),
        countries=list(dict.fromkeys(countries)),
    )


def fetch(params: dict, queries: list[str]) -> list[Job]:
    """Every posting, whatever the queries: a site has a few thousand at most, and its search
    matches keywords loosely."""
    seen: dict[str, Job] = {}
    ids: set[str] = set()  # with those left out below, so the count compares with the site's
    total = 0
    for _ in range(MAX_PASSES):
        for start in range(0, MAX_ROWS, PAGE):
            total, rows = _page(params, start)
            for r in rows:
                number = _text(r.get("jobId"))
                if not SLUG_RE.fullmatch(number) or number in ids:
                    continue
                ids.add(number)
                if _text(r.get("title")):
                    job = _job(r, params)
                    seen[job.job_id] = job
            if not rows or start + PAGE >= total:
                break
        if len(ids) >= min(total, MAX_ROWS):
            break
    if len(ids) < ENOUGH * min(total, MAX_ROWS):
        raise FetchError(f"{params['host']} listed only {len(ids)} of its {total} postings")
    return list(seen.values())


def describe(job: Job, params: dict) -> str:
    """The posting's text, "" once the site no longer has it (HTTP 410); also fills its places,
    its workplace, and the title of a job known only by its link."""
    number = job.job_id.rsplit(":", 1)[-1]
    if not SLUG_RE.fullmatch(number):
        return ""
    origin, country, language = _site(params)
    url = f"{origin}/{country}/{language}/job/{number}"
    try:
        html = get_text(url)
    except FetchError as e:
        if not e.gone:
            raise
        return ""
    try:
        start = _DATA_RE.search(html).end()
        record = json.JSONDecoder().raw_decode(html, start)[0]["jobDetail"]["data"]["job"]
        text = html_to_text(record["description"])
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        raise FetchError(f"{url} doesn't hold its posting") from e
    if not text.strip():
        raise FetchError(f"{url} doesn't hold its posting's text")
    found = _job(record, params)
    job.title = job.title or found.title
    if found.location:
        job.location, job.extra_locations = found.location, found.extra_locations
        job.countries = found.countries
    job.workplace = found.workplace or job.workplace
    return text


def _params(host: str, path: list[str]) -> dict | None:
    site = "/".join(path[:2]).lower()
    if not SLUG_RE.fullmatch(host) or not _PATH_RE.fullmatch(site):
        return None
    return {"host": host, "path": site}


def board_link(host: str, path: list[str], query: dict[str, list[str]]) -> dict | None:
    """A site's search page, https://<host>/us/en/search-results. Phenom sites are on their
    companies' own hosts, so only the shape of the address tells them."""
    return _params(host, path) if path[2:] == ["search-results"] else None


def link(host: str, path: list[str], query: dict[str, list[str]]) -> tuple[dict, str] | None:
    """The posting a link names: https://<host>/us/en/job/<id>, with or without its title."""
    if len(path) not in (4, 5) or path[2] != "job" or not SLUG_RE.fullmatch(path[3]):
        return None
    params = _params(host, path)
    return (params, f"phenom:{host}:{path[3]}") if params else None


SOURCE = Source(
    "phenom", fetch, ("host", "path"), describe=describe, link=link, board_link=board_link
)
