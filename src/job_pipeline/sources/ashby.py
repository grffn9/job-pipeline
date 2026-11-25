from __future__ import annotations

import re
from urllib.parse import quote, unquote

from .. import comp, forms
from ..http import FetchError, get_json, html_to_text, post_json
from ..location import _COUNTRY_NAMES, _key
from ..models import Job
from . import UUID_RE, Source

_WORKPLACES = {"Remote": "remote", "Hybrid": "hybrid", "OnSite": "onsite"}
_ORG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]*")  # a board's name may have spaces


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


# The posting API has no form, so details() asks the GraphQL API behind jobs.ashbyhq.com.
# It is undocumented: any error or unexpected shape leaves the job as it was.
GRAPHQL = "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobPosting"
_FORM_QUERY = (
    "query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) "
    "{ jobPosting(organizationHostedJobsPageName: $organizationHostedJobsPageName, "
    "jobPostingId: $jobPostingId) { id applicationForm { sections { fieldEntries "
    "{ isRequired field } } } } }"
)
# Ashby field types as forms.Field kinds. "String" is any free text, short or long.
_KINDS = {
    "File": "file",
    "LongText": "long",
    "String": "short",
    "Url": "url",
    "ValueSelect": "choice",
    "MultiValueSelect": "choice",
    "Boolean": "choice",
}


def _fields(data: object) -> list[forms.Field] | None:
    """The form's fields, or None when the reply has no form in the expected shape."""
    if not isinstance(data, dict) or data.get("errors"):
        return None
    posting = (data.get("data") or {}).get("jobPosting")
    form = posting.get("applicationForm") if isinstance(posting, dict) else None
    sections = form.get("sections") if isinstance(form, dict) else None
    if not isinstance(sections, list):
        return None
    out = []
    for section in sections:
        for entry in (section.get("fieldEntries") or []) if isinstance(section, dict) else []:
            field = entry.get("field") if isinstance(entry, dict) else None
            if not isinstance(field, dict):
                continue
            kind = _KINDS.get(str(field.get("type") or ""), "other")
            label = str(field.get("title") or "")
            key = str(field.get("path") or "")
            out.append(forms.Field(label, kind, entry.get("isRequired") is True, key))
    return out or None


def form(job: Job, params: dict) -> list[forms.Field] | None:
    """The application form's fields (one request), or None when there is none to read."""
    posting_id = job.job_id.rsplit(":", 1)[-1]
    # org is URL-encoded for fetch() ("Acme%20AI"); this API wants the plain name.
    org = unquote(params["org"])
    body = {
        "operationName": "ApiJobPosting",
        "variables": {"organizationHostedJobsPageName": org, "jobPostingId": posting_id},
        "query": _FORM_QUERY,
    }
    try:
        return _fields(post_json(GRAPHQL, body))
    except FetchError:
        return None


def details(job: Job, params: dict) -> None:
    """The application form's documents and required essays (one request, matches only)."""
    if fields := form(job, params):
        summary = forms.summarize(fields)
        job.materials, job.essays, job.form_read = summary.materials, summary.essays, True


def link(host: str, path: list[str], query: dict[str, list[str]]) -> tuple[dict, str] | None:
    """The org and posting from a posting's link or its application page's. The org is kept
    URL-encoded, as in sources.yaml, so the job id matches what fetch() gives it."""
    if host != "jobs.ashbyhq.com" or len(path) < 2 or path[2:] not in ([], ["application"]):
        return None
    name, posting_id = path[0], path[1].lower()
    if not _ORG_RE.fullmatch(name) or not UUID_RE.fullmatch(posting_id):
        return None
    org = quote(name, safe="")
    return {"org": org}, f"ashby:{org}:{posting_id}"


def apply_page(params: dict, job_id: str) -> str:
    return f"https://jobs.ashbyhq.com/{params['org']}/{job_id.rsplit(':', 1)[-1]}/application"


SOURCE = Source(
    "ashby", fetch, ("org",), details=details, form=form, link=link, apply_page=apply_page
)
