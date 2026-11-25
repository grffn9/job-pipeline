"""Workday career sites, e.g. https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite.

params: host (nvidia.wd5.myworkdayjobs.com), tenant (nvidia), site (NVIDIAExternalCareerSite).
"""

from __future__ import annotations

import re

from ..http import FetchError, get_json, html_to_text, post_json
from ..location import _COUNTRY_NAMES, _key
from ..models import Job
from . import Source

PAGE = 20
MAX_PER_QUERY = 200

# remoteType is tenant-defined ("Onsite Required", "Hybrid Available", "Office - Flexible",
# "Remote Home-Based", ...); most tenants leave it out. Checked in this order.
_REMOTE_TYPES = (
    ("remote", "remote"),
    ("hybrid", "hybrid"),
    ("flexible", "hybrid"),
    ("onsite", "onsite"),
    ("office", "onsite"),
)
_NOT_REMOTE_RE = re.compile(r"\bno[nt]?\W*remote\b")  # "Non-Remote", "Not Remote"
_N_LOCATIONS_RE = re.compile(r"^\d+ Locations$")


def _base(params: dict) -> str:
    return f"https://{params['host']}/wday/cxs/{params['tenant']}/{params['site']}"


def fetch(params: dict, queries: list[str]) -> list[Job]:
    base = _base(params)
    seen: dict[str, Job] = {}
    for q in queries:
        offset, total = 0, None
        while offset < MAX_PER_QUERY and (total is None or offset < total):
            body = {"appliedFacets": {}, "limit": PAGE, "offset": offset, "searchText": q}
            data = post_json(f"{base}/jobs", body)
            if total is None:
                total = data.get("total", 0)
            postings = data.get("jobPostings") or []
            if not postings:
                break
            for p in postings:
                path = p.get("externalPath", "")
                if not path or path in seen:
                    continue
                seen[path] = Job(
                    company="",
                    title=p.get("title", "").strip(),
                    url=f"https://{params['host']}/{params['site']}{path}",
                    location=p.get("locationsText", ""),
                    source="workday",
                    job_id=f"wd:{params['tenant']}:{path}",
                )
            offset += PAGE
    return list(seen.values())


def _workplace(remote_type: str | None) -> str:
    text = _NOT_REMOTE_RE.sub("", (remote_type or "").lower())
    text = re.sub(r"[\s_-]", "", text)
    return next((w for needle, w in _REMOTE_TYPES if needle in text), "")


def _country(info: dict) -> str:
    """jobPostingInfo.country has only a descriptor; jobRequisitionLocation.country adds
    alpha2Code."""
    req_country = (info.get("jobRequisitionLocation") or {}).get("country") or {}
    country = info.get("country") or {}
    code = req_country.get("alpha2Code") or country.get("alpha2Code")
    if code:
        return code.upper()
    return _COUNTRY_NAMES.get(_key(str(country.get("descriptor") or "")), "")


def describe(job: Job, params: dict) -> str:
    """The description; also replaces the list's "N Locations" with the posting's places."""
    path = job.job_id.split(":", 2)[2]
    try:
        info = get_json(f"{_base(params)}{path}").get("jobPostingInfo", {})
    except FetchError:
        return ""
    if info.get("location"):
        job.location = info["location"]
    places = [*job.extra_locations, *(info.get("additionalLocations") or [])]
    job.extra_locations = [
        p for p in dict.fromkeys(places) if p and p != job.location and not _N_LOCATIONS_RE.match(p)
    ]
    job.workplace = _workplace(info.get("remoteType")) or job.workplace
    if code := _country(info):
        job.countries = [code]
    return html_to_text(info.get("jobDescription", ""))


SOURCE = Source("workday", fetch, ("host", "tenant", "site"), describe=describe, searchable=True)
