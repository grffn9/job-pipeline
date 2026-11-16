from __future__ import annotations

import html
import json
import re

from .. import comp, forms
from ..http import FetchError, get_json, get_text
from ..models import Job
from . import Source

_WORKPLACES = {"onsite": "onsite", "remote": "remote", "hybrid": "hybrid"}  # else "unspecified"


def fetch(params: dict, queries: list[str]) -> list[Job]:
    site = params["site"]
    host = "api.eu.lever.co" if params.get("region") == "eu" else "api.lever.co"
    data = get_json(f"https://{host}/v0/postings/{site}", {"mode": "json"})
    jobs = []
    for j in data:
        cats = j.get("categories") or {}
        lists = "\n".join(
            f"{x.get('text', '')}\n{x.get('content', '')}" for x in j.get("lists") or []
        )
        desc = "\n".join(
            p for p in (j.get("descriptionPlain"), lists, j.get("additionalPlain")) if p
        )
        everywhere = [x for x in cats.get("allLocations") or [] if x]
        loc = cats.get("location") or ", ".join(everywhere)
        extra = []
        if cats.get("location"):
            extra = [x for x in dict.fromkeys(everywhere) if x != loc]
        jobs.append(
            Job(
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
        )
    return jobs


# The apply page (about 2 MB, read for matches only) holds each custom question card as JSON in
# a hidden input's value; the standard part of the form asks for a resume upload.
_CARD_RE = re.compile(r'value="([^"]*)"\s+name="cards\[[^\]]*\]\[baseTemplate\]"')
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
    """The form's fields, or None when the page has no application form."""
    if not _RESUME_RE.search(page):
        return None
    out = [forms.Field("Resume", "file", True, "resume")]
    for m in _CARD_RE.finditer(page):
        try:
            card = json.loads(html.unescape(m.group(1)))
        except ValueError:
            return None  # a card we can't read: an incomplete form would be stored for good
        for f in card.get("fields") or [] if isinstance(card, dict) else []:
            if isinstance(f, dict):
                kind = _KINDS.get(str(f.get("type") or ""), "other")
                text = str(f.get("text") or "")
                out.append(forms.Field(text, kind, f.get("required") is True, str(f.get("id"))))
    return out


def details(job: Job, params: dict) -> None:
    """The application form's custom questions, from the posting's apply page."""
    host = "jobs.eu.lever.co" if params.get("region") == "eu" else "jobs.lever.co"
    posting_id = job.job_id.rsplit(":", 1)[-1]
    try:
        fields = _fields(get_text(f"https://{host}/{params['site']}/{posting_id}/apply"))
    except FetchError:
        return
    if fields:
        form = forms.summarize(fields)
        job.materials, job.essays, job.form_read = form.materials, form.essays, True


SOURCE = Source("lever", fetch, ("site",), details=details)
