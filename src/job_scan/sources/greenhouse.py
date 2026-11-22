from __future__ import annotations

from .. import comp, forms
from ..http import FetchError, get_json, html_to_text
from ..models import Job
from . import Source

API = "https://boards-api.greenhouse.io/v1/boards/{board}"

# Greenhouse field types, as forms.Field kinds. A question with an upload is a document field,
# even though it also offers a paste-in textarea (resume_text, cover_letter_text).
_KINDS = {
    "input_file": "file",
    "textarea": "long",
    "input_text": "short",
    "multi_value_single_select": "choice",
    "multi_value_multi_select": "choice",
}


def _workplace(metadata: list | None) -> str:
    """Boards that add a "Location Type" custom field (e.g. On-Site, Remote, Hybrid (...))."""
    for m in metadata or []:
        if not isinstance(m, dict) or "location type" not in str(m.get("name", "")).lower():
            continue
        value = str(m.get("value") or "").lower()
        for needle, workplace in (("remote", "remote"), ("hybrid", "hybrid"), ("on", "onsite")):
            if value.startswith(needle):
                return workplace
    return ""


def fetch(params: dict, queries: list[str]) -> list[Job]:
    board = params["board"]
    data = get_json(f"{API.format(board=board)}/jobs", {"content": "true"})
    jobs = []
    for j in data.get("jobs", []):
        jobs.append(
            Job(
                company="",
                title=j.get("title", "").strip(),
                url=j.get("absolute_url", ""),
                location=(j.get("location") or {}).get("name", ""),
                description=html_to_text(j.get("content", "")),
                source="greenhouse",
                job_id=f"gh:{board}:{j.get('id')}",
                workplace=_workplace(j.get("metadata")),
            )
        )
    return jobs


def _fields(questions: list) -> list[forms.Field]:
    out = []
    for q in questions:
        if not isinstance(q, dict):
            continue
        parts = [f for f in q.get("fields") or [] if isinstance(f, dict)]
        kinds = [_KINDS.get(str(f.get("type") or ""), "other") for f in parts]
        kind = next((k for k in ("file", "long", "short", "choice") if k in kinds), "other")
        key = str(parts[0].get("name") or "") if parts else ""
        label, help_text = str(q.get("label") or ""), html_to_text(str(q.get("description") or ""))
        out.append(forms.Field(label, kind, bool(q.get("required")), key, help_text))
    return out


def _posting(job: Job, params: dict) -> dict:
    """The posting with its application questions and posted pay ranges, in one request."""
    job_id = job.job_id.rsplit(":", 1)[-1]
    return get_json(
        f"{API.format(board=params['board'])}/jobs/{job_id}",
        {"questions": "true", "pay_transparency": "true"},
    )


def _form(data: dict) -> list[forms.Field] | None:
    questions = data.get("questions")
    return _fields(questions) if isinstance(questions, list) and questions else None


def form(job: Job, params: dict) -> list[forms.Field] | None:
    """The application form's fields, or None when the posting has none."""
    try:
        return _form(_posting(job, params))
    except FetchError:
        return None


def details(job: Job, params: dict) -> None:
    """One request for the application form (its documents and required essays) and the
    posted pay ranges."""
    try:
        data = _posting(job, params)
    except FetchError:
        return
    if (fields := _form(data)) is not None:
        summary = forms.summarize(fields)
        job.materials, job.essays, job.form_read = summary.materials, summary.essays, True
    if pays := comp.from_greenhouse(data.get("pay_input_ranges")):
        job.pays = pays


SOURCE = Source("greenhouse", fetch, ("board",), details=details, form=form)
