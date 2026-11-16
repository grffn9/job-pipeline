from __future__ import annotations

from .. import comp
from ..http import FetchError, get_json, html_to_text
from ..models import Job
from . import Source

API = "https://boards-api.greenhouse.io/v1/boards/{board}"

_FORM_ITEMS = (
    ("resume", "Resume"),
    ("cover letter", "Cover Letter"),
    ("transcript", "Transcript"),
    ("reference", "References"),
    ("portfolio", "Portfolio"),
    ("writing sample", "Writing Sample"),
)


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


def _materials(questions: list | None) -> list[str] | None:
    """Which uploads and questions the application form requires; None without a form."""
    found: dict[str, bool] = {}  # name -> required
    for q in questions or []:
        label = (q.get("label") or "").lower()
        required = bool(q.get("required", False))
        for needle, name in _FORM_ITEMS:
            if needle in label:
                found[name] = found.get(name, False) or required
    return [n if req or n == "Resume" else f"{n} (optional)" for n, req in found.items()] or None


def details(job: Job, params: dict) -> None:
    """One request for the application form and the posted pay ranges."""
    job_id = job.job_id.rsplit(":", 1)[-1]
    try:
        data = get_json(
            f"{API.format(board=params['board'])}/jobs/{job_id}",
            {"questions": "true", "pay_transparency": "true"},
        )
    except FetchError:
        return
    if form := _materials(data.get("questions")):
        job.materials = form
    if pays := comp.from_greenhouse(data.get("pay_input_ranges")):
        job.pays = pays


SOURCE = Source("greenhouse", fetch, ("board",), details=details)
