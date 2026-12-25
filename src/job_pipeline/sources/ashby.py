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


def _site_link(params: dict, posting_id: str) -> str:
    """The posting's page on the company's own site, for a board whose hosted pages are off:
    job_link in its sources.yaml entry, with the id in place of {id}. "" without job_link."""
    if "job_link" not in params:
        return ""
    template = params["job_link"]
    if not isinstance(template, str) or "{id}" not in template:
        raise ValueError("job_link must be a link with {id} where the posting's id goes")
    return template.replace("{id}", posting_id)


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
                url=_site_link(params, str(j.get("id")))
                or j.get("jobUrl")
                or j.get("applyUrl", ""),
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
_FORM = "applicationForm { sections { fieldEntries { isRequired field } } }"
# What the same query returns about the posting itself, checked live on the openai and
# snowflake boards (2026-11-27): title, locationName, secondaryLocationNames (a list of names),
# workplaceType (Remote/Hybrid/OnSite, as the listing's) and descriptionHtml. There is no
# descriptionPlain, jobUrl, isRemote, address or secondaryLocations, and a posting the board no
# longer has comes back as jobPosting: null. (It also has isListed, employmentType,
# departmentName and compensationTierSummary, a summary line rather than the listing's tiers.)
_TEXT = "title locationName secondaryLocationNames workplaceType descriptionHtml"


def _query(*parts: str) -> str:
    return (
        "query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) "
        "{ jobPosting(organizationHostedJobsPageName: $organizationHostedJobsPageName, "
        f"jobPostingId: $jobPostingId) {{ id {' '.join(parts)} }} }}"
    )


_FORM_QUERY = _query(_FORM)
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


def _ask(job: Job, params: dict, query: str) -> object:
    """ApiJobPosting's reply for job (one request). Raises FetchError."""
    posting_id = job.job_id.rsplit(":", 1)[-1]
    # org is URL-encoded for fetch() ("Acme%20AI"); this API wants the plain name.
    org = unquote(params["org"])
    body = {
        "operationName": "ApiJobPosting",
        "variables": {"organizationHostedJobsPageName": org, "jobPostingId": posting_id},
        "query": query,
    }
    return post_json(GRAPHQL, body)


def form(job: Job, params: dict) -> list[forms.Field] | None:
    """The application form's fields (one request), or None when there is none to read."""
    try:
        return _fields(_ask(job, params, _FORM_QUERY))
    except FetchError:
        return None


_GONE = object()  # the reply says the board no longer has the posting


def _posting(data: object, params: dict) -> Job | object | None:
    """The posting in a read_one reply as fetch() would list it, _GONE when the board no longer
    has it, or None when the reply isn't in the shape checked live."""
    if not isinstance(data, dict) or data.get("errors") or not isinstance(data.get("data"), dict):
        return None
    p = data["data"].get("jobPosting", _GONE)
    if p is None:
        return _GONE
    if not isinstance(p, dict) or not p.get("id") or not isinstance(p.get("descriptionHtml"), str):
        return None
    org = params["org"]
    loc = str(p.get("locationName") or "").strip()
    names = p.get("secondaryLocationNames")
    extra = []
    for name in names if isinstance(names, list) else []:
        name = str(name or "").strip()
        if name and name != loc and name not in extra:
            extra.append(name)
    return Job(
        company="",
        title=str(p.get("title") or "").strip(),
        url=_site_link(params, str(p["id"])) or f"https://jobs.ashbyhq.com/{org}/{p['id']}",
        location=loc,
        description=html_to_text(p["descriptionHtml"]),
        source="ashby",
        job_id=f"ashby:{org}:{p['id']}",
        extra_locations=extra,
        workplace=_WORKPLACES.get(str(p.get("workplaceType") or ""), ""),
    )


def _listed(job: Job, params: dict) -> Job | None:
    """job as the board's listing has it: the whole board, so only when the query fails.
    None when the board no longer has it; raises FetchError when it can't be asked."""
    try:
        return next((j for j in fetch(params, []) if j.job_id == job.job_id), None)
    except FetchError as e:
        if not e.gone:
            raise
        return None


def read_one(
    job: Job, params: dict, with_form: bool
) -> tuple[Job | None, list[forms.Field] | None]:
    """The posting and, when asked, its form from one ApiJobPosting query, so apply never
    downloads the board's listing (14 MB on openai's). (None, None) when the board no longer
    has it. A reply in any other shape (the API is undocumented) falls back to what apply
    read before: the listing for the posting and form() for its form. The listing leaves out
    unlisted postings, so one missing there after a query that failed isn't known to be gone:
    that raises the query's FetchError."""
    query = _query(_TEXT, _FORM) if with_form else _query(_TEXT)
    failed = None
    try:
        data = _ask(job, params, query)
    except FetchError as e:
        data, failed = None, e
    found = _posting(data, params)
    if found is _GONE:
        return None, None
    if isinstance(found, Job):
        return found, (_fields(data) if with_form else None)
    listed = _listed(job, params)
    if listed is None and failed is not None and not failed.gone:
        raise failed
    return listed, (form(job, params) if with_form else None)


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


def board_link(host: str, path: list[str], query: dict[str, list[str]]) -> dict | None:
    """The Ashby org params from a hosted board or posting URL."""
    if host != "jobs.ashbyhq.com" or not path or not _ORG_RE.fullmatch(path[0]):
        return None
    if len(path) == 1 or (len(path) >= 2 and UUID_RE.fullmatch(path[1].lower())):
        return {"org": quote(path[0], safe="")}
    return None


def site_link(query: dict[str, list[str]], entry: dict) -> tuple[dict, str] | None:
    """The posting from a company site's link to it (?ashby_jid=<uuid>), in the org in the
    company's sources.yaml entry. job_link comes along: apply_page() needs to know that the
    board's hosted pages are off."""
    ids, org = query.get("ashby_jid", []), str(entry.get("org") or "")
    if len(ids) != 1 or not _ORG_RE.fullmatch(unquote(org)):
        return None
    posting_id = ids[0].lower()
    if not UUID_RE.fullmatch(posting_id):
        return None
    params = {k: entry[k] for k in ("org", "job_link") if k in entry}
    return params, f"ashby:{org}:{posting_id}"


def apply_page(params: dict, job_id: str) -> str:
    """The posting's hosted form. With hosted pages off (job_link) that address is a 404, but
    the form the company's own site embeds is still there."""
    page = f"https://jobs.ashbyhq.com/{params['org']}/{job_id.rsplit(':', 1)[-1]}/application"
    return f"{page}?embed=js" if "job_link" in params else page


SOURCE = Source(
    "ashby",
    fetch,
    ("org",),
    details=details,
    form=form,
    link=link,
    board_link=board_link,
    site_link=site_link,
    apply_page=apply_page,
    read_one=read_one,
)
