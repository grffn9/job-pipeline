from __future__ import annotations

from ..http import get_json
from ..models import Job
from . import Source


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
        jobs.append(
            Job(
                company="",
                title=j.get("text", "").strip(),
                url=j.get("hostedUrl", ""),
                location=cats.get("location") or ", ".join(cats.get("allLocations") or []),
                description=desc,
                source="lever",
                job_id=f"lever:{site}:{j.get('id')}",
            )
        )
    return jobs


SOURCE = Source("lever", fetch, ("site",))
