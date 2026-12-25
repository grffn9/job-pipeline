from __future__ import annotations

import re

from .. import forms
from ..http import FetchError, get_json, html_to_text, post_json
from ..models import Job
from . import SLUG_RE, Source

_WORKPLACES = {"remote": "remote", "hybrid": "hybrid", "onsite": "onsite"}  # "on_site" too


def _countries(j: dict) -> list[str]:
    out: list[str] = []
    for loc in [j.get("location") or {}, *(j.get("locations") or [])]:
        code = str(loc.get("countryCode") or "").upper() if isinstance(loc, dict) else ""
        if code and code not in out:
            out.append(code)
    return out


def _name(loc: dict) -> str:
    return ", ".join(x for x in (loc.get("city"), loc.get("country")) if x)


def fetch(params: dict, queries: list[str]) -> list[Job]:
    account = params["account"]
    url = f"https://apply.workable.com/api/v3/accounts/{account}/jobs"
    jobs: list[Job] = []
    body: dict = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
    for _ in range(50):  # pages
        data = post_json(url, body)
        for j in data.get("results", []):
            loc = j.get("location") or {}
            workplace = _WORKPLACES.get(str(j.get("workplace") or "").replace("_", ""), "")
            # The boolean `remote` only speaks when `workplace` is absent.
            remote = bool(not j.get("workplace") and j.get("remote"))
            suffix = " (Remote)" if remote else ""
            primary = _name(loc) + suffix
            extra: list[str] = []  # the secondary locations, under the same remote fallback
            for other in j.get("locations") or []:
                name = _name(other) if isinstance(other, dict) else ""
                if name and name + suffix != primary and name + suffix not in extra:
                    extra.append(name + suffix)
            jobs.append(
                Job(
                    company="",
                    title=j.get("title", "").strip(),
                    url=f"https://apply.workable.com/{account}/j/{j.get('shortcode')}/",
                    location=primary,
                    source="workable",
                    job_id=f"workable:{account}:{j.get('shortcode')}",
                    workplace=workplace,
                    extra_locations=extra,
                    countries=_countries(j),
                )
            )
        if not data.get("nextPage"):
            break
        body["token"] = data["nextPage"]
    return jobs


def describe(job: Job, params: dict) -> str:
    code = job.job_id.rsplit(":", 1)[-1]
    try:
        data = get_json(
            f"https://apply.workable.com/api/v2/accounts/{params['account']}/jobs/{code}"
        )
    except FetchError as e:
        if not e.gone:
            raise
        return ""
    job.title = job.title or str(data.get("title") or "").strip()  # for a job entered by link
    if not job.location and isinstance(data.get("location"), dict):
        job.location = _name(data["location"])
    return "\n".join(
        html_to_text(data.get(k, "")) for k in ("description", "requirements", "benefits")
    )


# Workable field types as forms.Field kinds.
_KINDS = {
    "file": "file",
    "paragraph": "long",
    "text": "short",
    "boolean": "choice",
    "dropdown": "choice",
    "multiple": "choice",
}


def _fields(items: object, required: bool = True) -> list[forms.Field]:
    """The form's fields; a group's own fields count as required only if the group is."""
    out: list[forms.Field] = []
    for f in items if isinstance(items, list) else []:
        if not isinstance(f, dict):
            continue
        req = required and f.get("required") is True
        if f.get("type") == "group":
            out += _fields(f.get("fields"), req)
            continue
        kind = _KINDS.get(str(f.get("type") or ""), "other")
        out.append(forms.Field(str(f.get("label") or ""), kind, req, str(f.get("id") or "")))
    return out


def form(job: Job, params: dict) -> list[forms.Field] | None:
    """The application form's fields (one request), or None when there is none to read."""
    code = job.job_id.rsplit(":", 1)[-1]
    try:
        data = get_json(f"https://apply.workable.com/api/v1/jobs/{code}/form")
    except FetchError:
        return None
    sections = [s for s in data if isinstance(s, dict)] if isinstance(data, list) else []
    return [f for s in sections for f in _fields(s.get("fields"))] or None


def details(job: Job, params: dict) -> None:
    """The application form's documents and required essays (one request, matches only)."""
    if fields := form(job, params):
        summary = forms.summarize(fields)
        job.materials, job.essays, job.form_read = summary.materials, summary.essays, True


def link(host: str, path: list[str], query: dict[str, list[str]]) -> tuple[dict, str] | None:
    """The account and shortcode from apply.workable.com/<account>/j/<code>/, with or without
    /apply, or the older <account>.workable.com/j/<code>."""
    if host == "apply.workable.com" and len(path) >= 3 and path[1] == "j":
        account, code, rest = path[0], path[2], path[3:]
    elif (
        (m := re.fullmatch(r"([^.]+)\.workable\.com", host))
        and m[1] not in ("www", "apply", "jobs")
        and len(path) >= 2
        and path[0] == "j"
    ):
        account, code, rest = m[1], path[1], path[2:]
    else:
        return None
    if rest not in ([], ["apply"]) or not SLUG_RE.fullmatch(account):
        return None
    if not re.fullmatch(r"[A-Za-z0-9]+", code):
        return None
    return {"account": account}, f"workable:{account}:{code}"


def board_link(host: str, path: list[str], query: dict[str, list[str]]) -> dict | None:
    """The Workable account params from a hosted board or posting URL."""
    if host == "apply.workable.com" and path and SLUG_RE.fullmatch(path[0]):
        if len(path) == 1 or (len(path) >= 3 and path[1] == "j"):
            return {"account": path[0]}
        return None
    if (
        (m := re.fullmatch(r"([^.]+)\.workable\.com", host))
        and m[1] not in ("www", "apply", "jobs")
        and SLUG_RE.fullmatch(m[1])
        and (not path or (len(path) >= 2 and path[0] == "j"))
    ):
        return {"account": m[1]}
    return None


def apply_page(params: dict, job_id: str) -> str:
    return f"https://apply.workable.com/{params['account']}/j/{job_id.rsplit(':', 1)[-1]}/apply/"


SOURCE = Source(
    "workable",
    fetch,
    ("account",),
    describe=describe,
    details=details,
    form=form,
    link=link,
    board_link=board_link,
    apply_page=apply_page,
)
