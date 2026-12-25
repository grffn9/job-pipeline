from __future__ import annotations

import html
import json
import re

from .. import comp, forms
from ..http import FetchError, get_json, get_text, html_to_text
from ..models import Job
from . import SLUG_RE, UUID_RE, Source

_WORKPLACES = {"onsite": "onsite", "remote": "remote", "hybrid": "hybrid"}  # else "unspecified"


def _api(params: dict) -> str:
    host = "api.eu.lever.co" if params.get("region") == "eu" else "api.lever.co"
    return f"https://{host}/v0/postings/{params['site']}"


def _job(j: dict, site: str) -> Job:
    """A posting as the board lists it (the listing and a posting's own endpoint agree)."""
    cats = j.get("categories") or {}
    # Unlike the *Plain fields around them, each list's content is HTML (<li> items).
    lists = "\n".join(
        f"{x.get('text') or ''}\n{html_to_text(x.get('content'))}" for x in j.get("lists") or []
    )
    desc = "\n".join(p for p in (j.get("descriptionPlain"), lists, j.get("additionalPlain")) if p)
    everywhere = [x for x in cats.get("allLocations") or [] if x]
    loc = cats.get("location") or ", ".join(everywhere)
    extra = []
    if cats.get("location"):
        extra = [x for x in dict.fromkeys(everywhere) if x != loc]
    return Job(
        company="",
        title=j.get("text", "").strip(),
        url=j.get("hostedUrl", ""),
        location=loc,
        description=desc,
        source="lever",
        job_id=f"lever:{site}:{j.get('id')}",
        extra_locations=extra,
        workplace=_WORKPLACES.get(str(j.get("workplaceType") or "").lower(), ""),
        countries=[j["country"].upper()] if j.get("country") else [],
        pays=comp.from_lever(j.get("salaryRange")),
    )


def fetch(params: dict, queries: list[str]) -> list[Job]:
    return [_job(j, params["site"]) for j in get_json(_api(params), {"mode": "json"})]


def read_one(
    job: Job, params: dict, with_form: bool
) -> tuple[Job | None, list[forms.Field] | None]:
    """The posting from its own endpoint, so apply never downloads the whole board, and when
    asked its form from the apply page. (None, None) when the board no longer has it."""
    try:
        data = get_json(f"{_api(params)}/{job.job_id.rsplit(':', 1)[-1]}", {"mode": "json"})
    except FetchError as e:
        if not e.gone:
            raise
        return None, None
    if not isinstance(data, dict) or not data.get("id"):
        return None, None
    return _job(data, params["site"]), (form(job, params) if with_form else None)


# The apply page (about 2 MB, read for matches only) holds each custom question card as JSON in
# a hidden input's value; the standard part of the form asks for a resume upload.
_CARD_RE = re.compile(r'value="([^"]*)"\s+name="cards\[([^\]]*)\]\[baseTemplate\]"')
_RESUME_RE = re.compile(r'<input[^>]*\sname="resume"[^>]*type="file"')
_KINDS = {
    "textarea": "long",
    "text": "short",
    "file-upload": "file",
    "multiple-choice": "choice",
    "multiple-select": "choice",
    "dropdown": "choice",
}


def _fields(page: str) -> list[forms.Field] | None:
    """The form's fields, or None when the page has no application form. A card's field is
    keyed by its input's name on the form, cards[<card>][field<n>]."""
    if not _RESUME_RE.search(page):
        return None
    out = [forms.Field("Resume", "file", True, "resume")]
    for m in _CARD_RE.finditer(page):
        try:
            card = json.loads(html.unescape(m.group(1)))
        except ValueError:
            return None  # a card we can't read: an incomplete form would be stored for good
        items = card.get("fields") or [] if isinstance(card, dict) else []
        for n, f in enumerate(items if isinstance(items, list) else []):
            if isinstance(f, dict):
                kind = _KINDS.get(str(f.get("type") or ""), "other")
                text, help_text = str(f.get("text") or ""), str(f.get("description") or "").strip()
                required, key = f.get("required") is True, f"cards[{m.group(2)}][field{n}]"
                out.append(forms.Field(text, kind, required, key, help_text))
    return out


def form(job: Job, params: dict) -> list[forms.Field] | None:
    """The application form's fields, from the posting's apply page; None when it has none."""
    try:
        return _fields(get_text(apply_page(params, job.job_id)))
    except FetchError:
        return None


def details(job: Job, params: dict) -> None:
    """The application form's custom questions, from the posting's apply page."""
    if fields := form(job, params):
        summary = forms.summarize(fields)
        job.materials, job.essays, job.form_read = summary.materials, summary.essays, True


def _host(params: dict) -> str:
    return "jobs.eu.lever.co" if params.get("region") == "eu" else "jobs.lever.co"


def apply_page(params: dict, job_id: str) -> str:
    return f"https://{_host(params)}/{params['site']}/{job_id.rsplit(':', 1)[-1]}/apply"


def link(host: str, path: list[str], query: dict[str, list[str]]) -> tuple[dict, str] | None:
    """The site and posting from a posting's link or its apply page's."""
    region = {"jobs.lever.co": {}, "jobs.eu.lever.co": {"region": "eu"}}.get(host)
    if region is None or len(path) < 2 or path[2:] not in ([], ["apply"]):
        return None
    site, posting_id = path[0], path[1].lower()
    if not SLUG_RE.fullmatch(site) or not UUID_RE.fullmatch(posting_id):
        return None
    return {"site": site, **region}, f"lever:{site}:{posting_id}"


def board_link(host: str, path: list[str], query: dict[str, list[str]]) -> dict | None:
    """The Lever site params from a hosted board or posting URL."""
    region = {"jobs.lever.co": {}, "jobs.eu.lever.co": {"region": "eu"}}.get(host)
    if region is None or not path or not SLUG_RE.fullmatch(path[0]):
        return None
    if len(path) == 1 or (len(path) >= 2 and UUID_RE.fullmatch(path[1].lower())):
        return {"site": path[0], **region}
    return None


SOURCE = Source(
    "lever",
    fetch,
    ("site",),
    details=details,
    form=form,
    link=link,
    board_link=board_link,
    apply_page=apply_page,
    read_one=read_one,
)
