from __future__ import annotations

from ..http import get_json, html_to_text
from ..models import Job
from . import Source

MAX_PER_QUERY = 300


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
                if jid in seen:
                    continue
                desc = "\n".join(
                    html_to_text(j.get(k) or "")
                    for k in ("description", "basic_qualifications", "preferred_qualifications")
                )
                seen[jid] = Job(
                    company="",
                    title=j.get("title", "").strip(),
                    url=f"https://www.amazon.jobs{j.get('job_path', '')}",
                    location=j.get("normalized_location") or j.get("location", ""),
                    description=desc,
                    source="amazon",
                    job_id=f"amazon:{jid}",
                )
            if len(batch) < 100:
                break
            offset += 100
    return list(seen.values())


SOURCE = Source("amazon", fetch, (), searchable=True)
