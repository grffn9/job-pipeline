from __future__ import annotations

from ..http import get_json, html_to_text
from ..models import Job
from . import Source

API = "https://boards-api.greenhouse.io/v1/boards/{board}"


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
            )
        )
    return jobs


def materials(job: Job, params: dict) -> list[str] | None:
    """Read the application form: which uploads and questions are required."""
    job_id = job.job_id.rsplit(":", 1)[-1]
    data = get_json(f"{API.format(board=params['board'])}/jobs/{job_id}", {"questions": "true"})
    found: dict[str, bool] = {}  # name -> required
    for q in data.get("questions", []):
        label = (q.get("label") or "").lower()
        required = bool(q.get("required", False))
        for needle, name in (
            ("resume", "Resume"),
            ("cover letter", "Cover Letter"),
            ("transcript", "Transcript"),
            ("reference", "References"),
            ("portfolio", "Portfolio"),
            ("writing sample", "Writing Sample"),
        ):
            if needle in label:
                found[name] = found.get(name, False) or required
    return [n if req or n == "Resume" else f"{n} (optional)" for n, req in found.items()] or None


SOURCE = Source("greenhouse", fetch, ("board",), materials=materials)
