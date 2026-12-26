"""The Interview Prep section's request handlers, one account at a time.

Each handler takes the signed-in account's own folder (``profiles/<key>/``, the folder
``accounts.own_paths`` gives) and the request's payload (the JSON body of a POST, or the query
of a GET as a dict), and returns ``(status, body)``: an ``HTTPStatus`` and a JSON-safe dict.
They read and write only that folder: its ``jobs.db`` (``interviews.InterviewStore``: stages,
upcoming interviews, the prior-interview log) and its ``interview_prep.json``
(``interview_prep.InterviewPrep``). An error body is ``{"error": text}`` with any server path
cut out (``redact.paths``); the full error is logged.

The prep handlers are given the AI to ask (``ai``, called like ``llm.Backend.run``:
``ai(prompt, web=False, task=...) -> str``) and a check of whether the account has AI at all
(``ai_configured() -> bool``), so this module never decides who may use which AI. Without AI they
answer ``SETUP_REQUIRED`` and ask nothing. ``read_posting(job row) -> str`` reads the posting of
a job whose packet has no copy of it; without one, or when it fails, prep is made without it.

``ENDPOINTS`` maps each path the page calls (``ui_files/app.js``, its Interview Prep section) to
its handler; ``ui.py`` routes them. The paths and payloads:

``GET /api/interviews`` -> ``list_interviews``
    ``{}`` -> 200 ``{"stages": [...], "jobs": [tracked job, ...], "others": [{id, company,
    title}, ...]}``. A tracked job has a stage or an interview: ``{id, company, title, status,
    stage, upcoming: [interview, ...], prior: [interview, ...], prep: prep | null}``, each list
    oldest first. ``others`` are the account's other jobs, to start tracking one.
``POST /api/interviews/stage`` -> ``set_stage``
    ``{"job_id": 12, "stage": "screening"}`` -> 200 ``{"job_id": 12, "stage": "screening"}``.
    The stage is one of ``STAGES`` (``applied``, ``screening``, ``interviewing``, ``offer``,
    ``rejected``, ``withdrawn``); anything else is 400.
``POST /api/interviews/upcoming`` -> ``create_upcoming``
    ``{"job_id": 12, "scheduled_at": "2026-12-20T14:30", "round": "Panel", "format": "video",
    "interviewer": "Ada", "notes": "..."}`` -> 201 ``{"interview": interview}``.
``POST /api/interviews/upcoming/edit`` -> ``edit_upcoming``
    ``{"id": 3, ...any of scheduled_at, round, format, interviewer, notes}`` -> 200
    ``{"interview": interview}``.
``POST /api/interviews/prior`` -> ``log_prior``
    ``{"job_id": 12, "occurred_at": "2026-12-10", "outcome": "advanced", "notes": "...",
    "round": "...", "format": "...", "interviewer": "..."}`` -> 201 ``{"interview": interview}``.
``GET /api/interviews/prior`` -> ``list_prior``
    ``{"job_id": 12}`` (or ``{}`` for every job) -> 200 ``{"interviews": [interview, ...]}``,
    oldest first.
``POST /api/interviews/prep`` -> ``generate_prep``
    ``{"job_id": 12, "interview": {"kind": "upcoming" | "prior", "id": 3}}`` (``interview``
    optional) -> 200 ``{"prep": {"questions": [{question, category, why, tips}, ...], "advice":
    [...], "job_id", "interview", "generated_at"}}``: the saved prep, or new prep if none.
``POST /api/interviews/prep/refresh`` -> ``refresh_prep``
    as ``generate_prep``, always asking the AI again.

Without AI, both prep paths answer 409 ``{"error": NO_AI, "code": "ai_setup_required"}``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from http import HTTPStatus
from pathlib import Path

from . import redact
from .interview_prep import (
    KINDS,
    NO_AI,
    InterviewPrep,
    InterviewPrepError,
    ReadPosting,
)
from .interviews import (
    STAGES,
    InterviewError,
    InterviewNotFound,
    InterviewStore,
    JobNotFound,
)
from .llm import AI_SETUP_REQUIRED, AISetupRequired

__all__ = [
    "ENDPOINTS",
    "SETUP_REQUIRED",
    "STAGES",
    "create_upcoming",
    "edit_upcoming",
    "generate_prep",
    "list_interviews",
    "list_prior",
    "log_prior",
    "refresh_prep",
    "set_stage",
]

log = logging.getLogger(__name__)

# The error code the page answers with its "set up your AI" prompt.
SETUP_REQUIRED = AI_SETUP_REQUIRED  # llm.AISetupRequired: 409 {"error": NO_AI, "code": ...}
UPCOMING_FIELDS = ("scheduled_at", "round", "format", "interviewer", "notes")
PRIOR_FIELDS = ("outcome", "notes", "round", "format", "interviewer")

Result = tuple[HTTPStatus, dict]
AiCaller = Callable[..., str]


class _BadRequest(ValueError):
    """A payload that is missing a field or has one of the wrong type."""


def _error(status: HTTPStatus, err: BaseException | str, **extra) -> Result:
    text = str(err) or type(err).__name__
    if isinstance(err, BaseException):
        log.info("interview request refused (%s): %s", int(status), text)
    return status, {"error": redact.paths(text), **extra}


def _setup_required(e: AISetupRequired | None = None) -> Result:
    """llm.AISetupRequired's answer: 409 {"error": NO_AI, "code": "ai_setup_required"}."""
    e = e or AISetupRequired(NO_AI)
    return HTTPStatus(e.status), {"error": redact.paths(str(e)), "code": e.code}


def _payload(payload: object) -> Mapping:
    if payload is None:
        return {}
    if not isinstance(payload, Mapping):
        raise _BadRequest("send a JSON object")
    return payload


def _id(payload: Mapping, name: str) -> int:
    value = payload.get(name)
    if isinstance(value, bool):
        raise _BadRequest(f"{name} must be a whole number")
    if isinstance(value, str) and len(digits := value.strip()) <= 18 and digits.isdecimal():
        value = int(digits)  # isdecimal, as int refuses the "²" that isdigit takes
    if isinstance(value, int) and abs(value) < 2**63:  # the most SQLite can hold
        return value
    if value is None:
        raise _BadRequest(f"{name} is missing")
    raise _BadRequest(f"{name} must be a whole number")


def _text(payload: Mapping, name: str) -> str:
    value = payload.get(name, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _BadRequest(f"{name} must be text")
    return value


def _store(folder: Path | str) -> InterviewStore:
    return InterviewStore(Path(folder))


def _handle(work: Callable[[], Result]) -> Result:
    """Run work, turning what it raises into an error status with a path-free message."""
    try:
        return work()
    except (_BadRequest, InterviewError) as e:
        return _error(HTTPStatus.BAD_REQUEST, e)
    except (JobNotFound, InterviewNotFound) as e:
        return _error(HTTPStatus.NOT_FOUND, e)
    except AISetupRequired as e:  # NoAIConfigured, or its AI was disconnected since
        return _setup_required(e)
    except InterviewPrepError as e:
        return _error(HTTPStatus.BAD_GATEWAY, e)
    except Exception as e:  # the store or the AI failed: say what, never where
        log.exception("interview request failed")
        return _error(HTTPStatus.INTERNAL_SERVER_ERROR, e)


# --- stages ---


def set_stage(folder: Path | str, payload: object) -> Result:
    """``POST /api/interviews/stage``: set one job's application stage."""

    def work() -> Result:
        body = _payload(payload)
        job_id = _id(body, "job_id")
        stage = body.get("stage")
        if not isinstance(stage, str) or stage.strip().lower() not in STAGES:
            raise _BadRequest(f"Stage must be one of: {', '.join(STAGES)}")
        with _store(folder) as store:
            return HTTPStatus.OK, {"job_id": job_id, "stage": store.set_stage(job_id, stage)}

    return _handle(work)


# --- upcoming interviews ---


def create_upcoming(folder: Path | str, payload: object) -> Result:
    """``POST /api/interviews/upcoming``: add an upcoming interview to a job."""

    def work() -> Result:
        body = _payload(payload)
        job_id = _id(body, "job_id")
        if not _text(body, "scheduled_at").strip():
            raise _BadRequest("Give the interview's date and time")
        fields = {k: _text(body, k) for k in UPCOMING_FIELDS if k != "scheduled_at"}
        with _store(folder) as store:
            row = store.create_upcoming(job_id, body["scheduled_at"], **fields)
        return HTTPStatus.CREATED, {"interview": row}

    return _handle(work)


def edit_upcoming(folder: Path | str, payload: object) -> Result:
    """``POST /api/interviews/upcoming/edit``: change the fields sent on an upcoming interview."""

    def work() -> Result:
        body = _payload(payload)
        interview_id = _id(body, "id")
        fields = {k: _text(body, k) for k in UPCOMING_FIELDS if k in body}
        if "scheduled_at" in fields and not fields["scheduled_at"].strip():
            raise _BadRequest("Give the interview's date and time")
        with _store(folder) as store:
            row = store.edit_upcoming(interview_id, **fields)
        return HTTPStatus.OK, {"interview": row}

    return _handle(work)


# --- prior interviews ---


def log_prior(folder: Path | str, payload: object) -> Result:
    """``POST /api/interviews/prior``: log an interview that has happened, with its outcome."""

    def work() -> Result:
        body = _payload(payload)
        job_id = _id(body, "job_id")
        if not _text(body, "occurred_at").strip():
            raise _BadRequest("Give the date the interview happened")
        fields = {k: _text(body, k) for k in PRIOR_FIELDS}
        with _store(folder) as store:
            row = store.log_prior(job_id, body["occurred_at"], **fields)
        return HTTPStatus.CREATED, {"interview": row}

    return _handle(work)


def list_prior(folder: Path | str, payload: object = None) -> Result:
    """``GET /api/interviews/prior``: the prior-interview log, oldest first (one job's with
    ``job_id``)."""

    def work() -> Result:
        body = _payload(payload)
        job_id = _id(body, "job_id") if body.get("job_id") not in (None, "") else None
        with _store(folder) as store:
            return HTTPStatus.OK, {"interviews": store.list_prior(job_id)}

    return _handle(work)


# --- the section's view ---


def _summary(job: dict) -> dict:
    return {"id": job["id"], "company": job.get("company") or "", "title": job.get("title") or ""}


def list_interviews(folder: Path | str, payload: object = None) -> Result:
    """``GET /api/interviews``: every tracked job (one with a stage or an interview) with its
    interviews and saved prep, and the account's other jobs to start tracking."""

    def work() -> Result:
        _payload(payload)
        with _store(folder) as store:
            jobs = store.db.list()
            upcoming = store.list_upcoming()
            prior = store.list_prior()
        by_job: dict[int, dict[str, list[dict]]] = {}
        for kind, rows in (("upcoming", upcoming), ("prior", prior)):
            for row in rows:
                by_job.setdefault(row["job_id"], {"upcoming": [], "prior": []})[kind].append(row)
        prep = InterviewPrep.in_folder(folder)
        tracked, others = [], []
        for job in jobs:
            entries = by_job.get(job["id"])
            if not job.get("stage") and not entries:
                others.append(_summary(job))
                continue
            entries = entries or {"upcoming": [], "prior": []}
            tracked.append(
                _summary(job)
                | {
                    "status": job.get("status") or "",
                    "stage": job.get("stage") or "",
                    "upcoming": entries["upcoming"],
                    "prior": entries["prior"],
                    "prep": prep.get(job["id"]),
                }
            )
        return HTTPStatus.OK, {"stages": list(STAGES), "jobs": tracked, "others": others}

    return _handle(work)


# --- practice questions and advice ---


class _Backend:
    """The injected AI caller, in the shape `InterviewPrep` asks (``run``)."""

    def __init__(self, ai: AiCaller):
        self._ai = ai

    def run(self, prompt: str, web: bool = False, task: str | None = None) -> str:
        try:
            return self._ai(prompt, web=web, task=task)
        except InterviewPrepError:
            raise
        except Exception as e:  # whatever the AI raised (LLMError and the rest): a 502
            raise InterviewPrepError(f"couldn't generate interview prep: {e}") from e


def _target(body: Mapping) -> tuple[str, int] | None:
    target = body.get("interview")
    if target in (None, "", {}):
        return None
    if not isinstance(target, Mapping) or target.get("kind") not in KINDS:
        raise _BadRequest(f"interview must be {{kind: {' or '.join(KINDS)}, id}}")
    return str(target["kind"]), _id(target, "id")


def _prep(
    folder: Path | str,
    payload: object,
    *,
    ai: AiCaller | None,
    ai_configured: Callable[[], bool],
    refresh: bool,
    read_posting: ReadPosting | None,
    prompts_dir: Path | None,
) -> Result:
    def work() -> Result:
        body = _payload(payload)
        job_id = _id(body, "job_id")
        target = _target(body)
        if ai is None or not ai_configured():
            return _setup_required()
        prep = InterviewPrep.in_folder(folder, _Backend(ai), prompts_dir=prompts_dir)
        make = prep.refresh if refresh else prep.generate
        return HTTPStatus.OK, {"prep": make(job_id, target, read_posting=read_posting)}

    return _handle(work)


def generate_prep(
    folder: Path | str,
    payload: object,
    *,
    ai: AiCaller | None,
    ai_configured: Callable[[], bool],
    read_posting: ReadPosting | None = None,
    prompts_dir: Path | None = None,
) -> Result:
    """``POST /api/interviews/prep``: a job's saved practice questions and advice, or new ones
    from the AI when there are none yet. Without AI: 409 ``SETUP_REQUIRED``, and no AI call."""
    return _prep(
        folder,
        payload,
        ai=ai,
        ai_configured=ai_configured,
        refresh=False,
        read_posting=read_posting,
        prompts_dir=prompts_dir,
    )


def refresh_prep(
    folder: Path | str,
    payload: object,
    *,
    ai: AiCaller | None,
    ai_configured: Callable[[], bool],
    read_posting: ReadPosting | None = None,
    prompts_dir: Path | None = None,
) -> Result:
    """``POST /api/interviews/prep/refresh``: ask the AI again and replace the saved prep.
    Without AI: 409 ``SETUP_REQUIRED``, and no AI call."""
    return _prep(
        folder,
        payload,
        ai=ai,
        ai_configured=ai_configured,
        refresh=True,
        read_posting=read_posting,
        prompts_dir=prompts_dir,
    )


# (method, path) -> handler. The prep handlers also need ai= and ai_configured= from the caller,
# and take read_posting=.
ENDPOINTS: dict[tuple[str, str], Callable[..., Result]] = {
    ("GET", "/api/interviews"): list_interviews,
    ("POST", "/api/interviews/stage"): set_stage,
    ("POST", "/api/interviews/upcoming"): create_upcoming,
    ("POST", "/api/interviews/upcoming/edit"): edit_upcoming,
    ("POST", "/api/interviews/prior"): log_prior,
    ("GET", "/api/interviews/prior"): list_prior,
    ("POST", "/api/interviews/prep"): generate_prep,
    ("POST", "/api/interviews/prep/refresh"): refresh_prep,
}
