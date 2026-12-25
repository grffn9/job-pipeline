"""Tailored interview practice questions and preparation advice for one job.

The prompt (prompt_files/interview-prep.md) is built from the job posting (the packet's saved copy,
else read again), the user's setup survey (its uploaded resume only when it has no experiences),
resume folder and application packet text when present, and the job's stage and logged interviews
(`interviews.InterviewStore`). The call goes through the AI backend's `run`, the llm.py entry point
(`llm.Backend`/`Chain` or `router.Router`), so its ledger, budget and pause rules apply; nothing
here logs prompt text. Posting and resume text is untrusted, so the call is made with tools off
(`web=False`) under a task the router only gives to sandboxed models.

Results are saved in `profiles/<key>/interview_prep.json`, keyed by job and interview entry, so
one user's prep is never read from another's folder.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path

from . import accounts, apply, onboarding, prep_file, prompts, resume_text, survey_background
from .db import JobNotFound
from .interviews import InterviewError, InterviewStore
from .llm import NO_AI, AISetupRequired, LLMError, extract_json, user_backend
from .prep_file import STORE_FILE

__all__ = [
    "InterviewPrep",
    "InterviewPrepError",
    "NoAIConfigured",
    "build_prompt",
    "entry_key",
]

log = logging.getLogger(__name__)

PROMPT = "interview-prep"
# The router's untrusted, no-tools task: pasted posting text is only ever read, never acted on.
TASK = "read_posting"
POSTING_CHARS = 12_000
BACKGROUND_CHARS = 8_000  # of each source: survey, uploaded resume, resume folder, packet
QUESTION_CHARS = 600
MAX_QUESTIONS = 20
MAX_ADVICE = 12
TEXT_SUFFIXES = (".md", ".txt", ".docx")
KINDS = ("upcoming", "prior")
ReadPosting = Callable[[dict], str]  # a DB row -> its posting's text, "" when it can't be read


class InterviewPrepError(RuntimeError):
    """Prep that can't be built or read."""


class NoAIConfigured(InterviewPrepError, AISetupRequired):
    """The user has no AI connected, so no request was made: llm.AISetupRequired, answered
    409 ``{"error": NO_AI, "code": "ai_setup_required"}`` like every web AI action."""


def entry_key(job_id: int, kind: str | None = None, interview_id: int | None = None) -> str:
    """The storage key for a job, or one of its interview entries."""
    if kind is None:
        return f"job-{int(job_id)}"
    if kind not in KINDS or interview_id is None:
        raise InterviewPrepError(f"interview must be one of {KINDS} with an id")
    return f"job-{int(job_id)}/{kind}-{int(interview_id)}"


def _read_text(path: Path) -> str:
    try:
        if path.suffix.lower() == ".docx":
            return apply.docx_text(path)
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except (OSError, ValueError):
        return ""


def _folder_text(paths: Iterable[Path], limit: int) -> str:
    parts: list[str] = []
    for path in sorted(paths):
        if path.suffix.lower() in TEXT_SUFFIXES and (t := _read_text(path)):
            parts.append(f"[{path.name}]\n{t.strip()}")
    return "\n\n".join(parts)[:limit]


def _uploaded_resume(survey: Path) -> str:
    """The survey's uploaded resume, "" when it has experiences: the upload is then only a style
    guide, which may state what the person has since corrected there."""
    try:
        if onboarding.Onboarding(survey).answers().get("experiences"):
            return ""
    except (onboarding.OnboardingError, OSError):
        return ""
    return resume_text.uploaded(survey)[:BACKGROUND_CHARS]


def _own_files(folder: Path, *, deep: bool = False) -> list[Path]:
    """The files in folder (and, with deep, in the folders under it) that really are inside it:
    a link an agent left there (or a linked folder) could lead to another account's files."""
    if not folder.is_dir():
        return []
    root = folder.resolve()
    found = folder.rglob("*") if deep else folder.iterdir()
    return [p for p in found if apply.plain_file(p) and p.resolve().is_relative_to(root)]


def _packet_folder(job: dict, applications: Path) -> Path | None:
    """The job's packet folder, None when it has none. The name stored when it was built comes
    first, whatever the job's status: one made from its title and company is another folder's
    once either is corrected."""
    root = applications.resolve()
    for name in (str(job.get("packet") or ""), apply.packet_for(job)):
        folder = applications / name
        if name and folder.is_dir() and folder.resolve().parent == root:
            return folder
    return None


def _saved_posting(packet: Path) -> str:
    """The posting in the packet's job_description.md, "" when there is none. In the stub a build
    leaves for a posting it couldn't read, only what was pasted below its line."""
    path = packet / apply.DESCRIPTION
    if path not in _own_files(packet):
        return ""
    text = _read_text(path)
    if apply.STUB_MARKER in text:
        text = text.split(apply.STUB_MARKER, 1)[1].partition("\n")[2]
    return text.strip()


def _read_again(job: dict, read_posting: ReadPosting | None) -> str:
    try:
        return read_posting(job) if read_posting else ""
    except Exception:  # noqa: BLE001 - prep without the posting is better than none
        log.warning("couldn't read job %s's posting for its prep", job["id"], exc_info=True)
        return ""


def _line(label: str, value: object) -> str:
    text = str(value or "").strip()
    return f"{label}: {text}" if text else ""


def _job_block(job: dict, stage: str, posting_text: str) -> str:
    locations = job.get("locations")
    lines = [
        _line("Title", job.get("title")),
        _line("Company", job.get("company")),
        _line("Category", job.get("category")),
        _line("Level", job.get("level")),
        _line("Workplace", job.get("workplace")),
        _line("Locations", ", ".join(locations) if isinstance(locations, list) else locations),
        _line("Materials asked for", job.get("materials")),
        _line("Application stage", stage or "not set"),
        _line("User's notes on the job", job.get("notes")),
    ]
    body = "\n".join(x for x in lines if x)
    posting = (posting_text or "").strip()[:POSTING_CHARS]
    return f"{body}\n\nPosting text:\n{posting}" if posting else body


def _entry_lines(kind: str, e: dict, target: bool) -> str:
    when = e.get("scheduled_at") if kind == "upcoming" else e.get("occurred_at")
    head = f"- {'TARGET ' if target else ''}{kind} interview"
    fields = [
        _line("when", when),
        _line("round", e.get("round")),
        _line("format", e.get("format")),
        _line("interviewer", e.get("interviewer")),
        _line("outcome", e.get("outcome")),
        _line("notes", e.get("notes")),
    ]
    return head + ": " + "; ".join(f for f in fields if f)


def build_prompt(
    job: dict,
    *,
    stage: str = "",
    posting_text: str = "",
    background: str = "",
    upcoming: list[dict] | None = None,
    prior: list[dict] | None = None,
    target: tuple[str, int] | None = None,
    folder: Path | None = None,
) -> str:
    """The filled-in prompt. Every untrusted piece goes into the prompt's data tags."""
    entries = [
        _entry_lines(kind, e, target == (kind, e.get("id")))
        for kind, rows in (("prior", prior or []), ("upcoming", upcoming or []))
        for e in rows
    ]
    values = {
        "job": _job_block(job, stage, posting_text),
        "background": background.strip(),
        "interviews": "\n".join(entries) or "No interviews are logged for this job yet.",
    }
    return prompts.render(prompts.find(PROMPT, folder), values)


def _same_job(before: dict, now: dict) -> bool:
    """Whether two reads of one id are the same job, though its link or its title and company
    may have been corrected between them."""
    names = ("company_key", "title_key")
    return (before["url"] != "" and before["url"] == now["url"]) or all(
        before[k] == now[k] for k in names
    )


def _clean(text: object, limit: int = QUESTION_CHARS) -> str:
    return " ".join(str(text or "").split())[:limit]


def parse_reply(reply: str) -> dict:
    """The questions and advice in the model's reply, or InterviewPrepError."""
    try:
        data = extract_json(reply)
    except (LLMError, ValueError) as e:
        raise InterviewPrepError(f"the AI's reply wasn't usable: {e}") from e
    if not isinstance(data, dict):
        raise InterviewPrepError("the AI's reply wasn't a JSON object")
    questions = []
    for q in data.get("questions") or []:
        if isinstance(q, str):
            q = {"question": q}
        if not isinstance(q, dict) or not _clean(q.get("question")):
            continue
        questions.append(
            {
                "question": _clean(q.get("question")),
                "category": _clean(q.get("category"), 40),
                "why": _clean(q.get("why")),
                "tips": _clean(q.get("tips")),
            }
        )
    advice = [a for a in (_clean(x) for x in data.get("advice") or [] if x) if a]
    if not questions:
        raise InterviewPrepError("the AI's reply had no practice questions")
    return {"questions": questions[:MAX_QUESTIONS], "advice": advice[:MAX_ADVICE]}


class InterviewPrep:
    """One user's interview prep, stored under profiles/<key>/."""

    def __init__(
        self,
        profiles_dir: Path | str,
        user: Mapping,
        backend=None,
        *,
        prompts_dir: Path | None = None,
    ):
        self.profiles_dir = Path(profiles_dir)
        self.user = user
        self.paths = accounts.own_paths(self.profiles_dir, user)
        self.backend = backend
        self.prompts_dir = prompts_dir

    @classmethod
    def in_folder(
        cls,
        folder: Path | str,
        backend=None,
        *,
        prompts_dir: Path | None = None,
    ) -> InterviewPrep:
        """The prep kept in one account's own folder (profiles/<key>/), for a caller that holds
        the folder rather than the signed-in identity (`interview_api`)."""
        folder = Path(folder)
        prep = cls.__new__(cls)
        prep.profiles_dir = folder.parent
        prep.user = {}
        prep.paths = accounts.Paths(
            folder=folder,
            db=folder / "jobs.db",
            prefs=folder / "prefs.yaml",
            applications=folder / "applications",
            onboarding=folder / "onboarding",
            resume=folder / "resume",
            applicant=folder / "applicant.yaml",
            browser_profile=folder / "browser-profile",
            runs=folder / "runs",
        )
        prep.backend = backend
        prep.prompts_dir = prompts_dir
        return prep

    @classmethod
    def on_own_ai(
        cls,
        folder: Path | str,
        *,
        credential=None,
        prompts_dir: Path | None = None,
    ) -> InterviewPrep:
        """The prep in one account's own folder, asking the AI that account connected itself
        (llm.user_backend: its encrypted credentials there, never the server's keys or CLI
        logins). llm.AISetupRequired when it has none, before any provider is asked."""
        backend = user_backend(folder, credential=credential)
        return cls.in_folder(folder, backend, prompts_dir=prompts_dir)

    @property
    def path(self) -> Path:
        return self.paths.folder / STORE_FILE

    # --- storage

    def get(self, job_id: int, interview: tuple[str, int] | None = None) -> dict | None:
        """The saved prep for a job (or one of its interviews), or None."""
        key = entry_key(job_id, *(interview or (None, None)))
        try:
            found = prep_file.read(self.path).get(key)
        except OSError:
            return None
        return found if isinstance(found, dict) else None

    # --- generating

    def _require_ai(self) -> None:
        if self.backend is None or not getattr(self.backend, "backends", True):
            raise NoAIConfigured(NO_AI)

    def generate(
        self,
        job_id: int,
        interview: tuple[str, int] | None = None,
        *,
        posting_text: str = "",
        read_posting: ReadPosting | None = None,
    ) -> dict:
        """The saved prep, or new prep when there is none yet."""
        return self.get(job_id, interview) or self.refresh(
            job_id, interview, posting_text=posting_text, read_posting=read_posting
        )

    def refresh(
        self,
        job_id: int,
        interview: tuple[str, int] | None = None,
        *,
        posting_text: str = "",
        read_posting: ReadPosting | None = None,
    ) -> dict:
        """Ask the AI again and replace the saved prep. JobNotFound, and nothing saved, when the
        job was deleted while the AI was answering. Without posting_text, the posting is the one
        saved in the job's packet, else what read_posting reads; prep is made without one when
        neither has it."""
        self._require_ai()
        with InterviewStore(self.paths.db) as store:
            job = store.db.get(job_id)
            stage = store.get_stage(job_id)
            upcoming = store.list_upcoming(job_id)
            prior = store.list_prior(job_id)
        if interview is not None:
            kind, iid = interview
            if kind not in KINDS or not any(
                e.get("id") == iid for e in (upcoming if kind == "upcoming" else prior)
            ):
                raise InterviewError(f"No {kind} interview {iid} for job {job_id}")
        packet = _packet_folder(job, self.paths.applications)
        posting_text = posting_text or (_saved_posting(packet) if packet else "")
        prompt = build_prompt(
            job,
            stage=stage,
            posting_text=posting_text or _read_again(job, read_posting),
            background=self._background_text(packet),
            upcoming=upcoming,
            prior=prior,
            target=interview,
            folder=self.prompts_dir,
        )
        try:
            reply = self.backend.run(prompt, web=False, task=TASK)
        except AISetupRequired:  # its AI was disconnected since: the set-up prompt again
            raise
        except LLMError as e:
            raise InterviewPrepError(f"couldn't generate interview prep: {e}") from e
        result = parse_reply(reply)
        result.update(
            job_id=int(job_id),
            interview=list(interview) if interview else None,
            generated_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        with InterviewStore(self.paths.db) as store:
            if not _same_job(job, store.db.get(job_id)):  # its id is another job's by now
                raise JobNotFound(f"No job with id {job_id}")
        with prep_file.changing(self.path) as data:
            data[entry_key(job_id, *(interview or (None, None)))] = result
        return result

    def _background_text(self, packet: Path | None) -> str:
        """The user's own profile (survey answers and resume sources) and the job's packet
        documents, when present."""
        documents = _own_files(packet) if packet else []
        parts = {
            "Profile": survey_background.read(self.paths.onboarding, BACKGROUND_CHARS),
            "Uploaded resume": _uploaded_resume(self.paths.onboarding),
            "Resume files": _folder_text(
                _own_files(self.paths.resume, deep=True), BACKGROUND_CHARS
            ),
            "Application packet": _folder_text(
                (p for p in documents if p.name != apply.DESCRIPTION), BACKGROUND_CHARS
            ),
        }
        return "\n\n".join(f"{label}:\n{text}" for label, text in parts.items() if text)
