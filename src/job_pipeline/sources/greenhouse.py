from __future__ import annotations

import re

from .. import comp, forms
from ..http import FetchError, get_json, html_to_text
from ..models import Job
from . import SLUG_RE, Source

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


def _job(j: dict, board: str) -> Job:
    """A posting as the board lists it (the listing and a posting's own endpoint agree)."""
    return Job(
        company="",
        title=j.get("title", "").strip(),
        url=j.get("absolute_url", ""),
        location=(j.get("location") or {}).get("name", ""),
        description=html_to_text(j.get("content", "")),
        source="greenhouse",
        job_id=f"gh:{board}:{j.get('id')}",
        workplace=_workplace(j.get("metadata")),
    )


def fetch(params: dict, queries: list[str]) -> list[Job]:
    board = params["board"]
    data = get_json(f"{API.format(board=board)}/jobs", {"content": "true"})
    return [_job(j, board) for j in data.get("jobs", [])]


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


def read_one(
    job: Job, params: dict, with_form: bool
) -> tuple[Job | None, list[forms.Field] | None]:
    """The posting and, when asked, its form, from the one request form() makes: its content
    comes with the questions, so apply never downloads the whole board (several MB on big
    ones). (None, None) when the board no longer has it."""
    try:
        data = _posting(job, params)
    except FetchError as e:
        if not e.gone:
            raise
        return None, None
    if not isinstance(data, dict) or not data.get("id"):
        return None, None
    return _job(data, params["board"]), (_form(data) if with_form else None)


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


def link(host: str, path: list[str], query: dict[str, list[str]]) -> tuple[dict, str] | None:
    """The board and job from a hosted posting's link or its embedded form's."""
    if host not in ("boards.greenhouse.io", "job-boards.greenhouse.io"):
        return None
    if path == ["embed", "job_app"]:
        board, job = query.get("for", [""])[0], query.get("token", [""])[0]
    elif len(path) == 3 and path[1] == "jobs" and path[0] != "embed":
        board, job = path[0], path[2]
    else:
        return None
    if not SLUG_RE.fullmatch(board) or not re.fullmatch(r"[0-9]+", job):
        return None
    return {"board": board}, f"gh:{board}:{job}"


def board_link(host: str, path: list[str], query: dict[str, list[str]]) -> dict | None:
    """The Greenhouse board params from a hosted board or posting URL."""
    if host not in ("boards.greenhouse.io", "job-boards.greenhouse.io"):
        return None
    if path == ["embed", "job_board"] or path == ["embed", "job_app"]:
        board = query.get("for", [""])[0]
    elif len(path) >= 1 and path[0] != "embed" and (len(path) == 1 or path[1] == "jobs"):
        board = path[0]
    else:
        return None
    return {"board": board} if SLUG_RE.fullmatch(board) else None


def site_link(query: dict[str, list[str]], entry: dict) -> tuple[dict, str] | None:
    """The job from a company site's link to its Greenhouse posting (?gh_jid=123), on the board
    in the company's sources.yaml entry."""
    ids, board = query.get("gh_jid", []), str(entry.get("board") or "")
    if len(ids) != 1 or not re.fullmatch(r"[0-9]+", ids[0]) or not SLUG_RE.fullmatch(board):
        return None
    return {"board": board}, f"gh:{board}:{ids[0]}"


def apply_page(params: dict, job_id: str) -> str:
    """The posting's embeddable form: it is there even when the board sends its hosted
    page to the company's own site."""
    return (
        f"https://job-boards.greenhouse.io/embed/job_app?for={params['board']}"
        f"&token={job_id.rsplit(':', 1)[-1]}"
    )


SOURCE = Source(
    "greenhouse",
    fetch,
    ("board",),
    details=details,
    form=form,
    link=link,
    board_link=board_link,
    site_link=site_link,
    apply_page=apply_page,
    read_one=read_one,
)
