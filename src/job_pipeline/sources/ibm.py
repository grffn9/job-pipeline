"""IBM's own careers site, read through the public search API behind its search page.

Its posting pages answer anything but a browser with a robot check, so everything comes from the
API: fetch() lists every posting without its text, describe() reads one posting's.
"""

from __future__ import annotations

import re

from ..http import FetchError, post_json
from ..location import parse
from ..models import Job
from . import Source

API = "https://www-api.ibm.com/search/api/v2"
PAGE = 100  # the most the API gives at once
MAX_ROWS = 10_000  # as far as the API pages; the whole board is about 5,000

_CATEGORY, _COUNTRY, _WORKPLACE = "field_keyword_08", "field_keyword_05", "field_keyword_17"
_LEVEL, _PLACE, _CITIES = "field_keyword_18", "field_keyword_19", "field_keyword_21"
_ID = "field_text_01"
_FIELDS = ["title", "url", _ID, _COUNTRY, _WORKPLACE, _PLACE, _CITIES]
_WORKPLACES = {"remote": "remote", "hybrid": "hybrid", "onsite": "onsite"}
_NO_CITY = {"", "no city", "multiple cities"}


def _search(must: list[dict], fields: list[str], start: int = 0) -> list[dict]:
    """One page of postings, in a fixed order: without one, pages overlap and miss some."""
    body = {
        "appId": "careers",
        "scopes": ["careers2"],
        "query": {"bool": {"must": must}},
        "size": PAGE,
        "from": start,
        "sort": [{"_id": "asc"}],
        "_source": fields,
    }
    reply = post_json(API, body)
    try:
        return [hit["_source"] for hit in reply["hits"]["hits"]]
    except (KeyError, TypeError) as e:  # not an empty result: the API has changed
        raise FetchError(f"Reply from {API} isn't a list of postings") from e


def _text(value: object) -> str:
    return " ".join(str(value or "").split())


def _places(r: dict) -> list[str]:
    """Each city with its country ("Dallas, United States"), else the country alone. A posting in
    several cities says only "Multiple Cities" as its place, and lists them apart."""
    country = _text(r.get(_COUNTRY))
    cities = r.get(_CITIES) or []
    cities = [_text(c) for c in (cities if isinstance(cities, list) else [cities])]
    if not any(c.lower() not in _NO_CITY for c in cities):
        cities = [_text(r.get(_PLACE)).split(",")[0].strip()]
    named = [c.title() if c.isupper() else c for c in cities if c.lower() not in _NO_CITY]
    places = [f"{c}, {country}" if country else c for c in named] or [country]
    return list(dict.fromkeys(p for p in places if p))


def _job(r: dict) -> Job:
    places = _places(r)
    countries = [p.country for p in parse(_text(r.get(_COUNTRY))) if p.country]
    workplace = "".join(c for c in _text(r.get(_WORKPLACE)).lower() if c.isalpha())
    return Job(
        company="",
        title=_text(r.get("title")),
        url=_text(r.get("url")),
        location=places[0] if places else "",
        extra_locations=places[1:],
        source="ibm",
        job_id=f"ibm:{r.get(_ID)}",
        workplace=_WORKPLACES.get(workplace, ""),
        countries=countries,
    )


def fetch(params: dict, queries: list[str]) -> list[Job]:
    """Every posting, whatever the queries: a capped search would fill up with the countries
    IBM hires most in and miss the rest."""
    seen: dict[str, Job] = {}
    for start in range(0, MAX_ROWS, PAGE):
        rows = _search([], _FIELDS, start)
        for r in rows:
            if r.get(_ID) and r.get("title") and r.get("url"):
                job = _job(r)
                seen.setdefault(job.job_id, job)
        if len(rows) < PAGE:
            break
    return list(seen.values())


def _description(r: dict) -> str:
    """The posting's text without what the index adds after it: its fields again, the legal
    entity and skill tags, which would read as things the job asks for."""
    body = _text(r.get("body"))
    fields = (_COUNTRY, _CATEGORY, _WORKPLACE, _LEVEL, _PLACE)
    tail = " ".join(t for f in fields if (t := _text(r.get(f))))
    cut = body.rfind(tail) if tail and r.get(_PLACE) else -1
    return (body[:cut].strip() if cut > 0 else "") or body


def describe(job: Job, params: dict) -> str:
    """The posting's text, "" once IBM no longer lists it; also fills the title and places of
    a job known only by its link."""
    number = job.job_id.rsplit(":", 1)[-1]
    if not number.isdecimal():
        return ""
    fields = [*_FIELDS, "body", _CATEGORY, _LEVEL]
    try:
        rows = _search([{"term": {_ID: int(number)}}], fields)
    except FetchError as e:
        if not e.gone:
            raise
        return ""
    if not rows:
        return ""
    found = _job(rows[0])
    job.title = job.title or found.title
    job.location, job.extra_locations = found.location, found.extra_locations
    job.workplace, job.countries = found.workplace, found.countries
    return _description(rows[0])


def board_link(host: str, path: list[str], query: dict[str, list[str]]) -> dict | None:
    """IBM's careers site: careers.ibm.com, or www.ibm.com/careers."""
    own = host == "careers.ibm.com" or (
        host in ("www.ibm.com", "ibm.com") and "careers" in [p.lower() for p in path[:2]]
    )
    return {} if own else None


def link(host: str, path: list[str], query: dict[str, list[str]]) -> tuple[dict, str] | None:
    """The posting a link names: .../JobDetail?jobId=N, or the older .../JobDetail/<title>/N."""
    if host != "careers.ibm.com" or "JobDetail" not in path:
        return None
    number = (query.get("jobId") or path[-1:])[0]
    return ({}, f"ibm:{number}") if re.fullmatch(r"[0-9]+", number) else None


SOURCE = Source("ibm", fetch, (), describe=describe, link=link, board_link=board_link)
