"""Microsoft's own careers site (Eightfold's newer kind, whose old API the eightfold source uses
refuses).

Its search API gives ten postings a request and soon answers HTTP 429, so fetch() reads the
site's own sitemap: every posting in one file, with the title and one place in its address.
A posting stays there a while after it closes (scan._link_problem). describe() asks the API for
one posting, and reads the posting's page when the API won't answer.
"""

from __future__ import annotations

import json
import re
from urllib.parse import unquote

from ..http import FetchError, get_json, get_text, html_to_text
from ..location import country_code, parse, state_code
from ..models import Job
from ..prefs import workplace_key
from . import Source

HOST = "apply.careers.microsoft.com"
BASE = f"https://{HOST}"
DOMAIN = "microsoft.com"

_POSTING_RE = re.compile(r"<loc>[^<]*/careers/job/(\d+)-?([^<?/]*)")
_LD_RE = re.compile(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.S | re.I)
_ANYWHERE = "multiple locations"
_REGIONS = {"wales", "scotland"}  # "New South Wales": the site names the country itself
_SITE_DAYS_RE = re.compile(r"\s*(\d)\s*days?\s*/\s*week\s+in-office", re.I)
# How a posting's minimum qualifications open, and how each alternative to them does.
_MINIMUM_RE = re.compile(
    r"(?:Associate|Bachelor|Master|Doctorate|Ph\.?D|High School)\b.*|\d+\+?\s*years?\b.*", re.S
)
_SENTENCE_RE = re.compile(r"(?<=[.;])\s+(?=[A-Z0-9])")
_REST = "Other preferred or required qualifications"


def _text(value: object) -> str:
    return " ".join(str(value or "").split())


def _us_place(words: list[str]) -> str | None:
    """The place after "united-states" in an address, None when those words are no US place."""
    if not words or " ".join(words).startswith(_ANYWHERE):
        return "United States"
    for n in (3, 2, 1):
        state = " ".join(words[:n]).title()
        if state_code(state):
            city = " ".join(words[n:]).title()
            return f"{city}, {state}, United States" if city else f"{state}, United States"
    return None


def _from_address(slug: str) -> tuple[str, str, list[str]]:
    """(title, place, countries) from "ml-engineer-united-states-washington-redmond". A country
    this doesn't know leaves the place empty, which never drops a job."""
    words = [w for w in unquote(slug).replace("\u200b", "").split("-") if w]
    for i in range(len(words) - 1, 0, -1):
        if words[i - 1 : i + 1] == ["united", "states"]:
            if place := _us_place(words[i + 1 :]):
                return " ".join(words[: i - 1]), place, ["US"]
    for i in range(len(words) - 1, 0, -1):
        for n in range(min(3, len(words) - i), 0, -1):
            name = " ".join(words[i : i + n])
            if len(name) > 3 and name not in _REGIONS and (code := country_code(name)):
                while i > n and words[i - n : i] == words[i : i + n]:  # "singapore-singapore"
                    i -= n
                return " ".join(words[:i]), name.title(), [code]
    return " ".join(words), "", []


def fetch(params: dict, queries: list[str]) -> list[Job]:
    """Every posting, whatever the queries. Titles are lower case and without punctuation until
    describe() reads the posting."""
    url = f"{BASE}/careers/sitemap.xml"
    found = dict(_POSTING_RE.findall(get_text(url, {"domain": DOMAIN})))
    if not found:  # never an empty board: the sitemap has moved or changed
        raise FetchError(f"No postings in {url}")
    jobs = []
    for number, slug in found.items():
        title, place, countries = _from_address(slug)
        jobs.append(
            Job(
                company="",
                title=title,
                url=f"{BASE}/careers/job/{number}",
                location=place,
                source="microsoft",
                job_id=f"microsoft:{number}",
                countries=countries,
            )
        )
    return jobs


def _place(name: object) -> str:
    """The API's "United States, Washington, Redmond" as "Redmond, Washington, United States".
    A few name the city first already."""
    parts = [p for x in str(name or "").split(",") if (p := _text(x)) and p.lower() != _ANYWHERE]
    return ", ".join(reversed(parts) if parts and country_code(parts[0]) else parts)


def _workplace(r: dict) -> str:
    """From the days a week in the office, which the plain option calls onsite even when none."""
    site = r.get("efcustomTextWorkSite")
    site = _text(site[0] if isinstance(site, list) and site else site)
    if days := _SITE_DAYS_RE.match(site):
        n = int(days[1])
        return "remote" if n == 0 else "hybrid" if n < 5 else "onsite"
    return workplace_key(site) or workplace_key(_text(r.get("workLocationOption")))


def _fill(job: Job, title: str, places: list[str]) -> None:
    if title and job.title == job.title.lower():  # none, or only the address's
        job.title = title
    if places := list(dict.fromkeys(p for p in places if p)):
        job.location, job.extra_locations = places[0], places[1:]
        countries = [p.country for place in places for p in parse(place) if p.country]
        job.countries = list(dict.fromkeys(countries))


def _from_api(job: Job, number: str) -> str:
    url = f"{BASE}/api/pcsx/position_details"
    reply = get_json(url, {"position_id": number, "domain": DOMAIN, "hl": "en"})
    r = reply.get("data") if isinstance(reply, dict) else None
    text = html_to_text(str(r.get("jobDescription") or "")) if isinstance(r, dict) else ""
    if not text.strip():
        raise FetchError(f"Reply from {url} isn't a posting")
    places = r.get("locations")
    _fill(job, _text(r.get("name")), [_place(p) for p in places] if places else [])
    job.workplace = _workplace(r) or job.workplace
    return text


def _with_heading(text: str) -> str:
    """The page's text, which has lost every heading, with one after the first minimum and its
    "OR ..." alternatives. What follows may be required or only preferred, and must not read as
    required."""
    lines = _SENTENCE_RE.split(text)
    start = next((i for i, x in enumerate(lines) if _MINIMUM_RE.match(x)), None)
    if start is None:
        return text
    end = start + 1
    while end < len(lines) and lines[end].startswith("OR "):
        end += 1
    if end == len(lines):
        return text
    return "\n".join([" ".join(lines[:start]), *lines[start:end], _REST, *lines[end:]]).strip()


def _from_page(job: Job, number: str) -> str:
    url = f"{BASE}/careers/job/{number}"
    m = _LD_RE.search(get_text(url))
    try:
        r = json.loads(m[1]) if m else None
    except ValueError:
        r = None
    text = html_to_text(str(r.get("description") or "")) if isinstance(r, dict) else ""
    if not text.strip():  # a closed posting's page has none either: only the API can say
        raise FetchError(f"No posting in {url}")
    _fill(job, _text(r.get("title")), _page_places(r.get("jobLocation")))
    return _with_heading(text)


def _page_places(found: object) -> list[str]:
    """The page's places when all are in the US. It gives others as bare codes ("BC", "CA"), so
    the place from the posting's address stays."""
    places = []
    for x in found if isinstance(found, list) else [found]:
        address = x.get("address") if isinstance(x, dict) else None
        country = address.get("addressCountry") if isinstance(address, dict) else None
        if (country.get("name") if isinstance(country, dict) else country) != "US":
            return []
        region = _text(address.get("addressRegion")).split(",")[0]
        parts = [_text(address.get("addressLocality")), "" if region == "US" else region]
        places.append(", ".join(p for p in (*parts, "United States") if p))
    return places


def describe(job: Job, params: dict) -> str:
    """The posting's text, "" once Microsoft no longer lists it; also fills its title, places
    and workplace. A busy API falls back to the posting's page, so its text still counts."""
    number = job.job_id.rsplit(":", 1)[-1]
    if not re.fullmatch(r"[0-9]+", number):
        return ""
    try:
        return _from_api(job, number)
    except FetchError as e:
        if e.gone:
            return ""
    return _from_page(job, number)


def board_link(host: str, path: list[str], query: dict[str, list[str]]) -> dict | None:
    """Microsoft's careers site, at its address now or the older one that leads there."""
    own = host in (HOST, "jobs.careers.microsoft.com", "careers.microsoft.com")
    return {} if own else None


def link(host: str, path: list[str], query: dict[str, list[str]]) -> tuple[dict, str] | None:
    """The posting a link names: /careers/job/<id>, with or without its title, or
    /careers?pid=<id>."""
    if host != HOST or path[:1] != ["careers"]:
        return None
    named = path[2] if len(path) == 3 and path[1] == "job" else ""
    if len(path) == 1:
        named = (query.get("pid") or [""])[0]
    m = re.match(r"([0-9]+)(?:-|$)", named)
    return ({}, f"microsoft:{m[1]}") if m else None


SOURCE = Source("microsoft", fetch, (), describe=describe, link=link, board_link=board_link)
