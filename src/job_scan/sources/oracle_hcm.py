"""Oracle Recruiting Cloud (e.g. Oracle, JPMorgan Chase).

params: host (eeho.fa.us2.oraclecloud.com), site (CX_45001).
"""

from __future__ import annotations

import urllib.parse

from ..http import FetchError, get_json, html_to_text
from ..models import Job
from . import Source

MAX_PER_QUERY = 200


def fetch(params: dict, queries: list[str]) -> list[Job]:
    host, site = params["host"], params["site"]
    api = f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
    seen: dict[str, Job] = {}
    for q in queries:
        offset = 0
        while offset < MAX_PER_QUERY:
            finder = (
                f'findReqs;siteNumber={site},facetsList=NONE,limit=50,keyword="{q}",offset={offset}'
            )
            url = (
                f"{api}?onlyData=true&expand=requisitionList.secondaryLocations"
                f"&finder={urllib.parse.quote(finder, safe=';=,')}"
            )
            items = get_json(url).get("items") or [{}]
            reqs = items[0].get("requisitionList") or []
            for r in reqs:
                rid = str(r.get("Id"))
                if rid in seen:
                    continue
                seen[rid] = Job(
                    company="",
                    title=r.get("Title", "").strip(),
                    url=f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{rid}",
                    location=r.get("PrimaryLocation", ""),
                    description=r.get("ShortDescriptionStr") or "",
                    source="oracle_hcm",
                    job_id=f"ohcm:{site}:{rid}",
                )
            if len(reqs) < 50:
                break
            offset += 50
    return list(seen.values())


def describe(job: Job, params: dict) -> str:
    rid = job.job_id.rsplit(":", 1)[-1]
    finder = f'ById;Id="{rid}",siteNumber={params["site"]}'
    url = (
        f"https://{params['host']}/hcmRestApi/resources/latest/"
        f"recruitingCEJobRequisitionDetails?expand=all&onlyData=true"
        f"&finder={urllib.parse.quote(finder, safe=';=,')}"
    )
    try:
        items = get_json(url).get("items") or [{}]
    except FetchError:
        return ""
    it = items[0]
    return "\n".join(
        html_to_text(it.get(k) or "")
        for k in (
            "ExternalDescriptionStr",
            "ExternalQualificationsStr",
            "ExternalResponsibilitiesStr",
        )
    )


SOURCE = Source("oracle_hcm", fetch, ("host", "site"), describe=describe, searchable=True)
