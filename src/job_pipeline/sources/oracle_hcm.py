"""Oracle Recruiting Cloud (e.g. Oracle, JPMorgan Chase).

params: host (eeho.fa.us2.oraclecloud.com), site (CX_45001).
"""

from __future__ import annotations

import urllib.parse

from ..http import FetchError, get_json, html_to_text
from ..models import Job
from . import Source

MAX_PER_QUERY = 200

_WORKPLACE_CODES = {"ORA_ON_SITE": "onsite", "ORA_REMOTE": "remote", "ORA_HYBRID": "hybrid"}
# WorkplaceType is the site's own label for the code (Dell shows ORA_REMOTE as "Field").
_WORKPLACE_LABELS = {"onsite": "onsite", "remote": "remote", "hybrid": "hybrid"}


def _workplace(r: dict) -> str:
    if code := _WORKPLACE_CODES.get(r.get("WorkplaceTypeCode") or ""):
        return code
    label = "".join(c for c in str(r.get("WorkplaceType") or "").lower() if c.isalpha())
    return _WORKPLACE_LABELS.get(label, "")


def _places(r: dict) -> tuple[list[str], list[str]]:
    """(extra locations, ISO2 countries) from the primary and secondary locations."""
    primary = r.get("PrimaryLocation") or ""
    extra: list[str] = []
    countries = [r["PrimaryLocationCountry"]] if r.get("PrimaryLocationCountry") else []
    for s in r.get("secondaryLocations") or []:
        name, code = (s.get("Name") or "").strip(), s.get("CountryCode") or ""
        if name and name != primary and name not in extra:
            extra.append(name)
        if code and code not in countries:
            countries.append(code)
    return extra, countries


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
                extra, countries = _places(r)
                seen[rid] = Job(
                    company="",
                    title=r.get("Title", "").strip(),
                    url=f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{rid}",
                    location=r.get("PrimaryLocation", ""),
                    description=r.get("ShortDescriptionStr") or "",
                    source="oracle_hcm",
                    job_id=f"ohcm:{site}:{rid}",
                    extra_locations=extra,
                    workplace=_workplace(r),
                    countries=countries,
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


def details(job: Job, params: dict) -> None:
    """The list's short description hides pay and clearance text; use the full one."""
    if full := describe(job, params).strip():
        job.description = full


SOURCE = Source(
    "oracle_hcm", fetch, ("host", "site"), describe=describe, searchable=True, details=details
)
