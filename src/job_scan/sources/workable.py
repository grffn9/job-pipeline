from __future__ import annotations

from ..http import FetchError, get_json, html_to_text, post_json
from ..models import Job
from . import Source


def fetch(params: dict, queries: list[str]) -> list[Job]:
    account = params["account"]
    url = f"https://apply.workable.com/api/v3/accounts/{account}/jobs"
    jobs: list[Job] = []
    body: dict = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
    for _ in range(50):  # pages
        data = post_json(url, body)
        for j in data.get("results", []):
            loc = j.get("location") or {}
            jobs.append(
                Job(
                    company="",
                    title=j.get("title", "").strip(),
                    url=f"https://apply.workable.com/{account}/j/{j.get('shortcode')}/",
                    location=", ".join(x for x in (loc.get("city"), loc.get("country")) if x)
                    + (" (Remote)" if j.get("remote") else ""),
                    source="workable",
                    job_id=f"workable:{account}:{j.get('shortcode')}",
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
    except FetchError:
        return ""
    return "\n".join(
        html_to_text(data.get(k, "")) for k in ("description", "requirements", "benefits")
    )


SOURCE = Source("workable", fetch, ("account",), describe=describe)
