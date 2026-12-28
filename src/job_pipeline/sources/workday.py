"""Workday career sites, e.g. https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite.

params: host (nvidia.wd5.myworkdayjobs.com), tenant (nvidia), site (NVIDIAExternalCareerSite).
"""

from __future__ import annotations

import re

from ..http import FetchError, get_json, html_to_text, post_json
from ..location import _COUNTRY_NAMES, _key
from ..models import Job
from . import SLUG_RE, Listing, Source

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
    """The union of the searches, or the whole board when it is small enough to list: far fewer
    requests to a site that refuses many. Partial when the site stopped answering part way."""
    seen: dict[str, Job] = {}
    try:
        if len(queries) > 1 and _search(params, "", seen, whole=True):
            return list(seen.values())
        for q in queries:
            _search(params, q, seen)
    except FetchError as e:
        if not seen:
            raise
        return Listing(seen.values(), f"partial: the site stopped answering its job list: {e}")
    return list(seen.values())


def _search(params: dict, q: str, seen: dict[str, Job], whole: bool = False) -> bool:
    """Add q's postings to seen, at most MAX_PER_QUERY. With whole, only if that is all of them;
    False when it isn't."""
    base = _base(params)
    offset, total = 0, None
    while offset < MAX_PER_QUERY and (total is None or offset < total):
        body = {"appliedFacets": {}, "limit": PAGE, "offset": offset, "searchText": q}
        data = post_json(f"{base}/jobs", body)
        if total is None:
            total = data.get("total", 0)
            if whole and not 0 < total <= MAX_PER_QUERY:
                return False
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
    return True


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
    except FetchError as e:
        if not e.gone:
            raise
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


def _parse_url(host: str, path: list[str]) -> tuple[dict, list[str]] | None:
    m = re.fullmatch(r"([a-z0-9-]+)\.wd\d+\.myworkdayjobs\.com", host)
    if not m or not path:
        return None
    tenant = m.group(1)
    rest = path[1:] if re.fullmatch(r"[a-z]{2}(?:-[a-z]{2})?", path[0], re.I) else path
    if not rest or not SLUG_RE.fullmatch(rest[0]):
        return None
    return {"host": host, "tenant": tenant, "site": rest[0]}, rest[1:]


def board_link(host: str, path: list[str], query: dict[str, list[str]]) -> dict | None:
    """Workday board params from a career site or posting URL."""
    parsed = _parse_url(host, path)
    return parsed[0] if parsed else None


def link(host: str, path: list[str], query: dict[str, list[str]]) -> tuple[dict, str] | None:
    """Workday params and job id from a hosted posting URL."""
    parsed = _parse_url(host, path)
    if not parsed:
        return None
    params, tail = parsed
    if len(tail) < 2 or tail[0] not in ("job", "details"):
        return None
    if any(not SLUG_RE.fullmatch(seg) or ".." in seg for seg in tail[1:]):
        return None
    # The apply page and its steps (/apply/applyManually) sit below the posting's own path, whose
    # first part after "job" is never the apply page.
    if "apply" in tail[2:]:
        tail = tail[: tail.index("apply", 2)]
    ext_path = "/" + "/".join(tail)
    return params, f"wd:{params['tenant']}:{ext_path}"


SOURCE = Source(
    "workday",
    fetch,
    ("host", "tenant", "site"),
    describe=describe,
    searchable=True,
    link=link,
    board_link=board_link,
)
