from __future__ import annotations

from .. import comp
from ..http import get_json, html_to_text
from ..location import _COUNTRY_NAMES, _key
from ..models import Job
from . import Source

_WORKPLACES = {"Remote": "remote", "Hybrid": "hybrid", "OnSite": "onsite"}


def _country(address: dict | None) -> str:
    """addressCountry is a country name ("United States"); location.py's table maps it."""
    name = ((address or {}).get("postalAddress") or {}).get("addressCountry") or ""
    return _COUNTRY_NAMES.get(_key(str(name)), "")


def fetch(params: dict, queries: list[str]) -> list[Job]:
    org = params["org"]
    data = get_json(
        f"https://api.ashbyhq.com/posting-api/job-board/{org}", {"includeCompensation": "true"}
    )
    jobs = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        loc = j.get("location") or ""
        workplace = _WORKPLACES.get(j.get("workplaceType") or "", "")
        # isRemote is also true for Hybrid postings, so it only speaks when workplaceType is absent.
        if not j.get("workplaceType") and j.get("isRemote") and "remote" not in loc.lower():
            loc = f"{loc} (Remote)".strip()
        secondary = [s for s in j.get("secondaryLocations") or [] if isinstance(s, dict)]
        extra = []
        for s in secondary:
            name = (s.get("location") or "").strip()
            if name and name != loc and name not in extra:
                extra.append(name)
        countries = []
        for address in [j.get("address")] + [s.get("address") for s in secondary]:
            code = _country(address)
            if code and code not in countries:
                countries.append(code)
        jobs.append(
            Job(
                company="",
                title=j.get("title", "").strip(),
                url=j.get("jobUrl") or j.get("applyUrl", ""),
                location=loc,
                description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml", "")),
                source="ashby",
                job_id=f"ashby:{org}:{j.get('id')}",
                extra_locations=extra,
                workplace=workplace,
                countries=countries,
                pays=comp.from_ashby(j.get("compensation")),
            )
        )
    return jobs


SOURCE = Source("ashby", fetch, ("org",))
