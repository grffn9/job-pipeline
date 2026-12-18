from __future__ import annotations

import json

from .. import comp
from ..http import get_json, html_to_text
from ..location import _ISO3
from ..models import Job
from . import SLUG_RE, Source

MAX_PER_QUERY = 300

# country_code is ISO3; each entry of `locations` also carries countryIso2a.
_WORKPLACES = {"ONSITE": "onsite", "VIRTUAL": "remote"}


def _locations(j: dict) -> list[dict]:
    """`locations` is a list of JSON-encoded objects, one per place the posting lists."""
    out = []
    for raw in j.get("locations") or []:
        try:
            loc = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            continue
        if isinstance(loc, dict):
            out.append(loc)
    return out


def _job(j: dict, jid: str) -> Job:
    desc = "\n".join(
        html_to_text(j.get(k) or "")
        for k in ("description", "basic_qualifications", "preferred_qualifications")
    )
    places = _locations(j)
    seen = {(j.get("location") or "").lower()}
    extra = []
    for p in places:
        name = (p.get("location") or "").strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            extra.append(name)
    countries = []
    for code in [_ISO3.get(j.get("country_code") or "", "")] + [
        str(p.get("countryIso2a") or "").upper() for p in places
    ]:
        if code and code not in countries:
            countries.append(code)
    kinds = {_WORKPLACES.get(p.get("type") or "", "") for p in places}
    return Job(
        company="",
        title=j.get("title", "").strip(),
        url=f"https://www.amazon.jobs{j.get('job_path', '')}",
        location=j.get("normalized_location") or j.get("location", ""),
        description=desc,
        source="amazon",
        job_id=f"amazon:{jid}",
        extra_locations=extra,
        workplace=kinds.pop() if len(kinds) == 1 else "",
        countries=countries,
        # US postings end with lines like "USA, NY, New York - 158,100.00 - 213,800.00 USD
        # annually" inside preferred_qualifications, so no page fetch is needed for pay.
        pays=comp.parse_pay(desc),
    )


def fetch(params: dict, queries: list[str]) -> list[Job]:
    seen: dict[str, Job] = {}
    for q in queries:
        offset = 0
        while offset < MAX_PER_QUERY:
            data = get_json(
                "https://www.amazon.jobs/en/search.json",
                {
                    "base_query": q,
                    "result_limit": 100,
                    "offset": offset,
                    "sort": "relevant",
                },
            )
            batch = data.get("jobs") or []
            for j in batch:
                jid = str(j.get("id_icims") or j.get("id"))
                if jid not in seen:
                    seen[jid] = _job(j, jid)
            if len(batch) < 100:
                break
            offset += 100
    return list(seen.values())


def board_link(host: str, path: list[str], query: dict[str, list[str]]) -> dict | None:
    """Amazon Jobs board match."""
    return {} if host == "www.amazon.jobs" else None


def link(host: str, path: list[str], query: dict[str, list[str]]) -> tuple[dict, str] | None:
    """Amazon Jobs posting link."""
    if (
        host == "www.amazon.jobs"
        and len(path) >= 3
        and path[1] == "jobs"
        and SLUG_RE.fullmatch(path[2])
    ):
        return {}, f"amazon:{path[2]}"
    return None


SOURCE = Source("amazon", fetch, (), searchable=True, link=link, board_link=board_link)
