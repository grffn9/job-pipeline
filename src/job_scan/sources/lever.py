from __future__ import annotations

from .. import comp
from ..http import get_json
from ..models import Job
from . import Source

_WORKPLACES = {"onsite": "onsite", "remote": "remote", "hybrid": "hybrid"}  # else "unspecified"


def fetch(params: dict, queries: list[str]) -> list[Job]:
    site = params["site"]
    host = "api.eu.lever.co" if params.get("region") == "eu" else "api.lever.co"
    data = get_json(f"https://{host}/v0/postings/{site}", {"mode": "json"})
    jobs = []
    for j in data:
        cats = j.get("categories") or {}
        lists = "\n".join(
            f"{x.get('text', '')}\n{x.get('content', '')}" for x in j.get("lists") or []
        )
        desc = "\n".join(
            p for p in (j.get("descriptionPlain"), lists, j.get("additionalPlain")) if p
        )
        everywhere = [x for x in cats.get("allLocations") or [] if x]
        loc = cats.get("location") or ", ".join(everywhere)
        extra = []
        if cats.get("location"):
            extra = [x for x in dict.fromkeys(everywhere) if x != loc]
        jobs.append(
            Job(
                company="",
                title=j.get("text", "").strip(),
                url=j.get("hostedUrl", ""),
                location=loc,
                description=desc,
                source="lever",
                job_id=f"lever:{site}:{j.get('id')}",
                extra_locations=extra,
                workplace=_WORKPLACES.get(str(j.get("workplaceType") or "").lower(), ""),
                countries=[j["country"].upper()] if j.get("country") else [],
                pays=comp.from_lever(j.get("salaryRange")),
            )
        )
    return jobs


SOURCE = Source("lever", fetch, ("site",))
