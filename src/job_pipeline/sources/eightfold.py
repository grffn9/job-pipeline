"""Eightfold career sites (e.g. Microsoft, Qualcomm).

params: base (https://apply.careers.microsoft.com), domain (microsoft.com).
"""

from __future__ import annotations

import re

from ..http import FetchError, get_json, html_to_text
from ..models import Job
from ..prefs import workplace_key
from . import SLUG_RE, Source

MAX_PER_QUERY = 200


def _places(p: dict) -> tuple[str, list[str]]:
    """(primary location, the other ones); without a primary, the first one listed is it."""
    names = [str(x or "").strip() for x in [p.get("location"), *(p.get("locations") or [])]]
    primary, *extra = [x for x in dict.fromkeys(names) if x] or [""]
    return primary, extra


def fetch(params: dict, queries: list[str]) -> list[Job]:
    base, domain = params["base"].rstrip("/"), params["domain"]
    seen: dict[str, Job] = {}
    for q in queries:
        start, count = 0, None
        while start < MAX_PER_QUERY and (count is None or start < count):
            data = get_json(
                f"{base}/api/apply/v2/jobs",
                {"domain": domain, "query": q, "start": start, "num": 10},
            )
            count = data.get("count", 0)
            positions = data.get("positions") or []
            if not positions:
                break
            for p in positions:
                pid = str(p.get("id"))
                if pid in seen:
                    continue
                location, extra = _places(p)
                seen[pid] = Job(
                    company="",
                    title=p.get("name", "").strip(),
                    url=p.get("canonicalPositionUrl")
                    or f"{base}/careers?pid={pid}&domain={domain}",
                    location=location,
                    description=html_to_text(p.get("job_description", "")),
                    source="eightfold",
                    job_id=f"ef:{domain}:{pid}",
                    extra_locations=extra,
                    # A value workplace_key doesn't know stays unknown, which never drops a job.
                    workplace=workplace_key(str(p.get("work_location_option") or "")),
                )
            start += len(positions)
    return list(seen.values())


def describe(job: Job, params: dict) -> str:
    pid = job.job_id.rsplit(":", 1)[-1]
    try:
        data = get_json(
            f"{params['base'].rstrip('/')}/api/apply/v2/jobs/{pid}", {"domain": params["domain"]}
        )
    except FetchError as e:
        if not e.gone:
            raise
        return ""
    return html_to_text(data.get("job_description", ""))


def board_link(host: str, path: list[str], query: dict[str, list[str]]) -> dict | None:
    """Eightfold board params when a URL carries Eightfold's domain parameter."""
    domains = query.get("domain", [])
    if len(domains) != 1 or not SLUG_RE.fullmatch(domains[0]) or not SLUG_RE.fullmatch(host):
        return None
    if path == ["careers"] or (len(path) >= 2 and path[:2] == ["api", "apply"]):
        return {"base": f"https://{host}", "domain": domains[0]}
    return None


def link(host: str, path: list[str], query: dict[str, list[str]]) -> tuple[dict, str] | None:
    """Eightfold params and job id from a careers posting URL."""
    if path != ["careers"] or not SLUG_RE.fullmatch(host):
        return None
    pids, domains = query.get("pid", []), query.get("domain", [])
    if len(pids) != 1 or len(domains) != 1:
        return None
    pid, domain = pids[0], domains[0]
    if not re.fullmatch(r"[0-9]+", pid) or not SLUG_RE.fullmatch(domain):
        return None
    return {"base": f"https://{host}", "domain": domain}, f"ef:{domain}:{pid}"


SOURCE = Source(
    "eightfold",
    fetch,
    ("base", "domain"),
    describe=describe,
    searchable=True,
    link=link,
    board_link=board_link,
)
