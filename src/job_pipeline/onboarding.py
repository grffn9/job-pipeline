"""The setup survey `job-pipeline ui` asks, one question per screen: the person's fields and job
titles, the companies an AI suggests from them (each kept or dropped), their resume and cover
letter templates, their links and a few details application forms ask for, and what matters
most to them in a job, as a ranked list. While they rank those, the approved companies' jobs
are pulled in the background.

Every answer is checked here, then saved in the onboarding folder: answers.json plus the
uploaded templates. The rest of the pipeline reads them from there once it is linked up.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path, PurePosixPath

from .prefs import Prefs

# --- the survey ---

KINDS = ("multi", "single", "companies", "file", "fields", "text", "rank")
NAME_LIMIT = 100  # characters in a picked or typed option, a company name or a title
TEXT_LIMIT = 4000  # characters in a free-text answer
FIELD_LIMIT = 200  # characters in a one-line field
COMPANY_LIMIT = 200  # companies on the list, picked or not
UPLOAD_LIMIT = 10 * 1024 * 1024  # bytes in one uploaded template
DOCUMENTS = (".docx", ".pdf", ".doc", ".odt", ".rtf", ".md", ".txt")

FIELDS = (
    "Software Engineering",
    "AI / Machine Learning",
    "Data Science & Analytics",
    "Product Management",
    "Design (UX / UI)",
    "DevOps & Cloud",
    "Cybersecurity",
    "Hardware & Electrical Engineering",
    "Mechanical & Aerospace Engineering",
    "Finance & Banking",
    "Consulting",
    "Marketing",
    "Sales & Business Development",
    "Healthcare",
    "Biotech & Life Sciences",
    "Defense & Government",
    "Operations & Supply Chain",
    "Education",
    "Research",
)

TITLE_SUGGESTIONS = {
    "Software Engineering": [
        "Software Engineer",
        "Backend Engineer",
        "Frontend Engineer",
        "Full Stack Engineer",
        "Mobile Engineer",
    ],
    "AI / Machine Learning": [
        "Machine Learning Engineer",
        "AI Engineer",
        "Applied Scientist",
        "Forward Deployed Engineer",
        "MLOps Engineer",
    ],
    "Data Science & Analytics": [
        "Data Scientist",
        "Data Analyst",
        "Data Engineer",
        "Analytics Engineer",
        "Business Intelligence Analyst",
    ],
    "Product Management": ["Product Manager", "Technical Product Manager", "Product Owner"],
    "Design (UX / UI)": ["Product Designer", "UX Designer", "UX Researcher", "UI Designer"],
    "DevOps & Cloud": [
        "DevOps Engineer",
        "Site Reliability Engineer",
        "Cloud Engineer",
        "Platform Engineer",
    ],
    "Cybersecurity": [
        "Security Engineer",
        "Security Analyst",
        "Penetration Tester",
        "Cloud Security Engineer",
    ],
    "Hardware & Electrical Engineering": [
        "Electrical Engineer",
        "Hardware Engineer",
        "Embedded Software Engineer",
        "FPGA Engineer",
    ],
    "Mechanical & Aerospace Engineering": [
        "Mechanical Engineer",
        "Aerospace Engineer",
        "Systems Engineer",
        "Test Engineer",
    ],
    "Finance & Banking": [
        "Financial Analyst",
        "Quantitative Analyst",
        "Investment Banking Analyst",
        "Risk Analyst",
    ],
    "Consulting": ["Consultant", "Business Analyst", "Technology Consultant", "Strategy Analyst"],
    "Marketing": ["Marketing Manager", "Growth Marketer", "Content Strategist", "SEO Specialist"],
    "Sales & Business Development": [
        "Account Executive",
        "Sales Engineer",
        "Solutions Engineer",
        "Business Development Representative",
    ],
    "Healthcare": ["Clinical Data Analyst", "Health Informatics Specialist", "Nurse", "Physician"],
    "Biotech & Life Sciences": [
        "Research Associate",
        "Bioinformatics Scientist",
        "Computational Biologist",
        "Lab Technician",
    ],
    "Defense & Government": ["Systems Engineer", "Intelligence Analyst", "Program Analyst"],
    "Operations & Supply Chain": [
        "Operations Analyst",
        "Supply Chain Analyst",
        "Project Manager",
        "Program Manager",
    ],
    "Education": ["Teacher", "Instructional Designer", "Curriculum Developer"],
    "Research": ["Research Scientist", "Research Engineer", "Research Assistant"],
}

PRIORITIES = (
    ("pay", "Pay"),
    ("location", "Location and commute"),
    ("benefits", "Benefits"),
    ("growth", "Career growth"),
    ("balance", "Work-life balance"),
    ("mission", "Mission and impact"),
    ("stability", "Job security"),
    ("culture", "Team and culture"),
)


def _options(pairs) -> list[dict]:
    return [{"value": value, "label": label} for value, label in pairs]


def _general_titles() -> list[str]:
    return list(dict.fromkeys(t for titles in TITLE_SUGGESTIONS.values() for t in titles))


# Each step is one screen: an id, its kind (how it's asked and checked), a short label for the
# progress bar and summary, the question, help text, and what its kind needs. Data, so the page
# draws every screen from it and adding a question here adds a screen there.
STEPS: list[dict] = [
    {
        "id": "personal",
        "kind": "fields",
        "label": "About you",
        "question": "Let's start with the basics",
        "help": "This stays in your profile and helps prepare your application materials.",
        "inputs": [
            {
                "key": "name",
                "label": "Full name",
                "type": "text",
                "required": True,
                "placeholder": "Ada Lovelace",
            },
            {
                "key": "email",
                "label": "Contact email",
                "type": "email",
                "required": True,
                "placeholder": "you@example.com",
            },
        ],
    },
    {
        "id": "education",
        "kind": "fields",
        "label": "Education",
        "question": "Tell us about your education",
        "help": "Add your most relevant college education. You can edit this later in Profile.",
        "inputs": [
            {
                "key": "college",
                "label": "College or university",
                "type": "text",
                "required": True,
                "placeholder": "Example University",
            },
            {
                "key": "majors",
                "label": "Major(s)",
                "type": "text",
                "required": True,
                "placeholder": "Computer Science, Mathematics",
            },
            {"key": "degree", "label": "Degree", "type": "text", "placeholder": "B.S."},
            {
                "key": "graduation",
                "label": "Graduation date",
                "type": "text",
                "placeholder": "May 2027",
            },
        ],
    },
    {
        "id": "fields",
        "kind": "multi",
        "label": "Field",
        "question": "What field or industry do you want to work in?",
        "help": "Pick all that apply, or add your own.",
        "options": list(FIELDS),
        "custom": True,
        "min": 1,
    },
    {
        "id": "titles",
        "kind": "multi",
        "label": "Job titles",
        "question": "Which job titles are you looking for?",
        "help": "Suggestions follow the fields you picked. Add any title you like.",
        "options": _general_titles(),
        "suggestions": TITLE_SUGGESTIONS,
        "custom": True,
        "min": 1,
    },
    {
        "id": "companies",
        "kind": "companies",
        "label": "Companies",
        "question": "Which companies should we pull jobs from?",
        "help": "An AI suggested these from your fields and job titles. Untick any you don't "
        "want, tick them again if you change your mind, or add your own.",
        "min": 1,
    },
    {
        "id": "resume",
        "kind": "file",
        "label": "Resume",
        "question": "Upload your resume",
        "help": "Your template: each application gets a copy tailored to the job.",
        "accept": list(DOCUMENTS),
        "max_bytes": UPLOAD_LIMIT,
        "optional": False,
    },
    {
        "id": "cover_letter",
        "kind": "file",
        "label": "Cover letter",
        "question": "Upload a cover letter template",
        "help": "Optional. Skip it and we'll write one for you.",
        "accept": list(DOCUMENTS),
        "max_bytes": UPLOAD_LIMIT,
        "optional": True,
        "skip_label": "Skip: write one for me",
    },
    {
        "id": "links",
        "kind": "fields",
        "label": "Links",
        "question": "Where can employers see your work?",
        "help": "All optional. Forms ask for these, and they help tailor your applications.",
        "inputs": [
            {
                "key": "linkedin",
                "label": "LinkedIn",
                "type": "url",
                "placeholder": "https://www.linkedin.com/in/your-name",
            },
            {
                "key": "portfolio",
                "label": "Portfolio",
                "type": "url",
                "placeholder": "https://your-portfolio.com",
            },
            {
                "key": "github",
                "label": "GitHub",
                "type": "url",
                "placeholder": "https://github.com/your-name",
            },
            {
                "key": "website",
                "label": "Personal website",
                "type": "url",
                "placeholder": "https://your-site.com",
            },
        ],
    },
    {
        "id": "location",
        "kind": "fields",
        "label": "Location",
        "question": "Where are you based?",
        "help": "We rank jobs near you first.",
        "inputs": [
            {
                "key": "home",
                "label": "Where you live",
                "type": "text",
                "placeholder": "Boston, MA",
                "required": True,
            },
            {
                "key": "relocate",
                "label": "Open to relocating?",
                "type": "yesno",
                "unset_label": "Not sure",
            },
        ],
    },
    {
        "id": "workplace",
        "kind": "multi",
        "label": "Workplace",
        "question": "Which ways of working suit you?",
        "help": "Pick all that apply.",
        "options": ["Remote", "Hybrid", "On-site"],
        "custom": False,
        "min": 1,
    },
    {
        "id": "experience",
        "kind": "single",
        "label": "Experience",
        "question": "What's your experience level?",
        "help": "So we look for jobs at your level.",
        "options": _options(
            (
                ("internship", "Internship or co-op"),
                ("entry", "Entry level (0-2 years)"),
                ("mid", "Mid level (2-5 years)"),
                ("senior", "Senior (5+ years)"),
                ("lead", "Lead or manager"),
            )
        ),
    },
    {
        "id": "authorization",
        "kind": "fields",
        "label": "Work authorization",
        "question": "Can you work where these jobs are?",
        "help": "Application forms ask. Leave one unanswered to answer it yourself on each form.",
        "inputs": [
            {
                "key": "authorized",
                "unset_label": "Ask me on each form",
                "label": "Legally authorized to work in the job's country?",
                "type": "yesno",
            },
            {
                "key": "sponsorship",
                "unset_label": "Ask me on each form",
                "label": "Will you need visa sponsorship, now or later?",
                "type": "yesno",
            },
        ],
    },
    {
        "id": "extra",
        "kind": "text",
        "label": "Anything else",
        "question": "Anything else we should know?",
        "help": "Optional: certifications, a security clearance, languages, industries or "
        "companies to avoid, when you can start. Anything that helps match you to jobs.",
        "placeholder": "e.g. Active Secret clearance; fluent in Spanish; can start in June",
        "max": TEXT_LIMIT,
    },
    {
        "id": "priorities",
        "kind": "rank",
        "label": "Priorities",
        "question": "What matters most to you in a job?",
        "help": "Drag to order them, most important first. We rank the jobs we pull from your "
        "companies this way.",
        "options": _options(PRIORITIES),
    },
]
_BY_ID = {s["id"]: s for s in STEPS}


class SurveyError(ValueError):
    """An answer the survey can't take, or a question it doesn't ask; says what's wrong."""


class OnboardingError(ValueError):
    """The saved answers can't be read."""


def step(step_id: str) -> dict:
    """The step with this id; SurveyError for one the survey doesn't ask."""
    try:
        return _BY_ID[step_id]
    except (KeyError, TypeError):
        raise SurveyError(f"no such question: {step_id!r}") from None


def _line(value: object, what: str, limit: int = NAME_LIMIT) -> str:
    """value as one line of text with its spacing tidied; SurveyError if it isn't text or is
    too long."""
    if not isinstance(value, str):
        raise SurveyError(f"{what} must be text")
    text = " ".join("".join(ch for ch in value if ch.isprintable() or ch.isspace()).split())
    if len(text) > limit:
        raise SurveyError(f"{what} is too long (at most {limit} characters)")
    return text


def _web_link(value: str, what: str) -> str:
    if value and not re.fullmatch(r"https?://[^\s/?#]+\.[^\s/?#]+(?:[/?#]\S*)?", value, re.I):
        raise SurveyError(f"{what} must be a web link starting with https://")
    return value


def _multi(spec: dict, value) -> list[str]:
    if not isinstance(value, list):
        raise SurveyError(f"{spec['label']}: send a list of picks")
    options = {o.lower(): o for o in spec["options"]}
    out: dict[str, str] = {}
    for item in value:
        text = _line(item, spec["label"])
        if not text:
            raise SurveyError(f"{spec['label']}: a pick is empty")
        if text.lower() in options:
            text = options[text.lower()]  # the option as written
        elif not spec.get("custom"):
            raise SurveyError(f"{spec['label']}: '{text}' isn't one of the choices")
        out.setdefault(text.lower(), text)
    if len(out) < spec.get("min", 0):
        raise SurveyError(f"{spec['label']}: pick at least {spec['min']}")
    return list(out.values())


def _single(spec: dict, value) -> str:
    values = [o["value"] for o in spec["options"]]
    if not isinstance(value, str) or value not in values:
        raise SurveyError(f"{spec['label']}: pick one of {', '.join(values)}")
    return value


def _companies(spec: dict, value) -> list[dict]:
    if not isinstance(value, list):
        raise SurveyError("Companies: send a list of companies")
    if len(value) > COMPANY_LIMIT:
        raise SurveyError(f"Companies: at most {COMPANY_LIMIT}")
    out: dict[str, dict] = {}
    for item in value:
        if not isinstance(item, dict):
            raise SurveyError("Companies: each company needs a name")
        name = _line(item.get("name"), "A company's name")
        if not name:
            raise SurveyError("Companies: a company's name is empty")
        selected, custom = item.get("selected", True), item.get("custom", False)
        if not isinstance(selected, bool) or not isinstance(custom, bool):
            raise SurveyError("Companies: selected and custom are true or false")
        why = _line(item.get("why") or "", f"Why {name}", FIELD_LIMIT)
        out.setdefault(
            name.lower(), {"name": name, "why": why, "selected": selected, "custom": custom}
        )
    picked = sum(c["selected"] for c in out.values())
    if picked < spec["min"]:
        raise SurveyError(f"Companies: select at least {spec['min']}")
    return list(out.values())


def _fields(spec: dict, value) -> dict:
    if not isinstance(value, dict):
        raise SurveyError(f"{spec['label']}: send the fields as an object")
    inputs = {i["key"]: i for i in spec["inputs"]}
    if unknown := [k for k in value if k not in inputs]:
        raise SurveyError(f"{spec['label']}: unknown field {', '.join(map(str, unknown))}")
    out: dict = {}
    for key, field in inputs.items():
        given = value.get(key)
        if field["type"] == "yesno":
            if given is not None and not isinstance(given, bool):
                raise SurveyError(f"{field['label']} is yes, no or unanswered")
            out[key] = given
            continue
        text = _line(given if given is not None else "", field["label"], FIELD_LIMIT)
        if field["type"] == "url":
            text = _web_link(text, field["label"])
        if field["type"] == "email" and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", text):
            raise SurveyError(f"{field['label']} must be an email address")
        if field.get("required") and not text:
            raise SurveyError(f"{field['label']} is needed")
        out[key] = text
    return out


def _text(spec: dict, value) -> str:
    if not isinstance(value, str):
        raise SurveyError(f"{spec['label']} must be text")
    text = value.strip()
    if len(text) > TEXT_LIMIT:
        raise SurveyError(f"{spec['label']} is too long (at most {TEXT_LIMIT} characters)")
    return text


def _rank(spec: dict, value) -> list[str]:
    values = [o["value"] for o in spec["options"]]
    if not isinstance(value, list) or sorted(map(str, value)) != sorted(values):
        raise SurveyError(f"{spec['label']}: put each of {', '.join(values)} in order, once")
    return list(value)


_CHECKS: dict[str, Callable[[dict, object], object]] = {
    "multi": _multi,
    "single": _single,
    "companies": _companies,
    "fields": _fields,
    "text": _text,
    "rank": _rank,
}


def validate(step_id: str, value):
    """The answer to step_id as it is saved: tidied, in the step's own shape. SurveyError says
    what's wrong with one it can't take. An upload step takes its file through
    Onboarding.save_file instead."""
    spec = step(step_id)
    if spec["kind"] == "file":
        raise SurveyError(f"{spec['label']}: upload the file instead")
    return _CHECKS[spec["kind"]](spec, value)


def next_step(answers: Mapping[str, object]) -> str | None:
    """The first step not answered yet (a skipped one counts as answered); None when done."""
    return next((s["id"] for s in STEPS if s["id"] not in answers), None)


# --- saving: answers.json and the uploaded templates in the onboarding folder ---

VERSION = 1
ANSWERS_FILE = "answers.json"
# What each kind of document starts with, so a renamed file of another kind is refused.
_MAGIC = {
    ".docx": b"PK\x03\x04",
    ".odt": b"PK\x03\x04",
    ".pdf": b"%PDF",
    ".doc": b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
    ".rtf": b"{\rtf",
}


def folder(root: Path, environ: Mapping[str, str] | None = None) -> Path:
    """JOB_PIPELINE_ONBOARDING (relative to the project unless absolute), else onboarding/ in the
    project."""
    env = os.environ if environ is None else environ
    value = (env.get("JOB_PIPELINE_ONBOARDING") or "").strip()
    return root / Path(value).expanduser() if value else root / "onboarding"


def _is_document(ext: str, data: bytes) -> bool:
    if ext in _MAGIC:
        return data.startswith(_MAGIC[ext])
    try:
        data.decode("utf-8")  # .md and .txt: text
    except UnicodeDecodeError:
        return False
    return True


def _write_atomic(path: Path, data: bytes) -> None:
    """Write path whole or not at all: a crash mid-write never leaves half a file."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class Onboarding:
    """The survey's saved answers in one folder: answers.json, plus one file per upload step
    named after the step (resume.docx), never after what the person called it. The folder is
    made on the first answer. Safe to share between the server's threads."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self.folder / ANSWERS_FILE

    def _read(self) -> dict:
        if not self.path.exists():
            return {"answers": {}, "suggested": None}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except ValueError as e:
            raise OnboardingError(f"{self.path} can't be read: {e}") from None
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("answers"), dict)
            or not isinstance(data.get("suggested"), dict | None)
        ):
            raise OnboardingError(f"{self.path} can't be read: it isn't the survey's answers")
        return {"answers": data["answers"], "suggested": data.get("suggested")}

    def _write(self, data: dict) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        record = {
            "version": VERSION,
            "updated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "answers": data["answers"],
            "suggested": data["suggested"],
        }
        text = json.dumps(record, indent=2, ensure_ascii=False) + "\n"
        _write_atomic(self.path, text.encode("utf-8"))

    @staticmethod
    def _view(data: dict) -> dict:
        upcoming = next_step(data["answers"])
        return {
            "steps": STEPS,
            "answers": data["answers"],
            "suggested": data["suggested"],
            "next": upcoming,
            "complete": upcoming is None,
        }

    def _shown(self, data: dict) -> dict:
        return self._view(data) | {"folder": str(self.folder)}

    def view(self) -> dict:
        """The survey, every answer so far, the last company suggestions, and the next step."""
        with self._lock:
            return self._shown(self._read())

    def answers(self) -> dict:
        with self._lock:
            return self._read()["answers"]

    def answer(self, step_id: str, value) -> dict:
        """Check and save one answer; the view after it. SurveyError leaves everything as it was."""
        checked = validate(step_id, value)
        with self._lock:
            data = self._read()
            data["answers"][step_id] = checked
            self._write(data)
            return self._shown(data)

    def save_file(self, step_id: str, name: str, data: bytes) -> dict:
        """Save an upload step's file as <step><ext> and record it; the view after it. The name
        is only shown back: the folder never gets a path or name the person sent."""
        spec = step(step_id)
        if spec["kind"] != "file":
            raise SurveyError(f"{spec['label']} doesn't take a file")
        shown = _line(
            PurePosixPath(str(name).replace("\\", "/")).name, "The file name", FIELD_LIMIT
        )
        ext = PurePosixPath(shown).suffix.lower()
        if ext not in spec["accept"]:
            kinds = ", ".join(spec["accept"])
            raise SurveyError(f"'{shown or 'That file'}' isn't a document: upload one of {kinds}")
        if not data:
            raise SurveyError(f"'{shown}' is empty")
        if len(data) > UPLOAD_LIMIT:
            raise SurveyError(f"'{shown}' is too big (at most {UPLOAD_LIMIT // 1024 // 1024} MB)")
        if not _is_document(ext, data):
            raise SurveyError(f"'{shown}' isn't a {ext} file")
        stored = f"{step_id}{ext}"
        with self._lock:
            answers = self._read()
            self.folder.mkdir(parents=True, exist_ok=True)
            _write_atomic(self.folder / stored, data)
            self._drop_files(step_id, keep=stored)
            answers["answers"][step_id] = {"name": shown, "file": stored, "size": len(data)}
            self._write(answers)
            return self._shown(answers)

    def skip(self, step_id: str) -> dict:
        """Skip an optional upload (None: write one for them), dropping any file it had."""
        spec = step(step_id)
        if not (spec["kind"] == "file" and spec.get("optional")):
            raise SurveyError(f"{spec['label']} is needed: it can't be skipped")
        with self._lock:
            data = self._read()
            self._drop_files(step_id)
            data["answers"][step_id] = None
            self._write(data)
            return self._shown(data)

    def _drop_files(self, step_id: str, keep: str = "") -> None:
        for ext in step(step_id)["accept"]:
            if f"{step_id}{ext}" != keep:
                (self.folder / f"{step_id}{ext}").unlink(missing_ok=True)

    def save_suggestions(self, basis: dict, companies: list[dict]) -> dict:
        """Keep the AI's last company suggestions and the fields and titles they came from, so
        a reload shows them without asking again."""
        with self._lock:
            data = self._read()
            data["suggested"] = {"basis": basis, "companies": companies}
            self._write(data)
            return self._shown(data)

    def selected_companies(self) -> list[str]:
        """The companies the person kept ticked, in their list's order."""
        companies = self.answers().get("companies") or []
        return [c["name"] for c in companies if isinstance(c, dict) and c.get("selected")]

    def resume_dir(self) -> Path:
        """Make the uploaded application templates available to an Apply run.

        The application builder works from a directory of source files.  Keeping this small
        working directory beside the survey avoids changing a user's existing ``resume/``
        folder while ensuring the template they uploaded is the one the UI uses.
        """
        with self._lock:
            answers = self._read()["answers"]
            saved = answers.get("resume")
            if not isinstance(saved, dict) or not isinstance(saved.get("file"), str):
                raise OnboardingError("upload a resume in Setup before building an application")
            source = self.folder / saved["file"]
            if not source.is_file():
                raise OnboardingError(f"the uploaded resume is missing: {source}")
            target = self.folder / "resume"
            target.mkdir(parents=True, exist_ok=True)
            for child in target.iterdir():
                if child.is_file() or child.is_symlink():
                    child.unlink()
                elif child.is_dir():
                    shutil.rmtree(child)
            shutil.copyfile(source, target / source.name)
            letter = answers.get("cover_letter")
            if isinstance(letter, dict) and isinstance(letter.get("file"), str):
                letter_source = self.folder / letter["file"]
                if letter_source.is_file():
                    shutil.copyfile(letter_source, target / letter_source.name)
            context = {
                key: answers[key]
                for key in (
                    "fields",
                    "titles",
                    "links",
                    "location",
                    "workplace",
                    "experience",
                    "authorization",
                    "extra",
                    "priorities",
                )
                if key in answers
            }
            (target / "setup-answers.json").write_text(
                json.dumps(context, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            return target


def prefs_for_answers(base: Prefs, answers: Mapping[str, object]) -> Prefs:
    """Overlay survey choices that the current ranker can represent on ``base``.

    The survey has broader priorities than the current data model.  Pay and location map to
    the ranker's compensation and location keys; the established preferences remain as stable
    fallbacks for priorities the scraper does not yet measure.
    """
    priority_to_rank = {"pay": "comp", "location": "location"}
    requested = answers.get("priorities")
    ranked = (
        [priority_to_rank[p] for p in requested if p in priority_to_rank]
        if isinstance(requested, list)
        else []
    )
    rank = tuple(dict.fromkeys([*ranked, *base.rank]))
    location = answers.get("location")
    home = location.get("home", "").strip() if isinstance(location, dict) else ""
    return replace(base, home=home or base.home, rank=rank)


# --- pulling jobs from the approved companies while the person ranks their priorities ---

Fetch = Callable[[str], dict]  # company -> {"state", "jobs", "source", "message"}
PULL_STATES = ("done", "skipped", "failed")


def board_finder(sources: Mapping[str, Mapping]) -> Fetch:
    """The first step of pulling a company's jobs: find its job board in sources.yaml. Reading
    the board's postings comes when the pull is linked to `job-pipeline scan`."""
    boards = {str(name).lower(): (entry or {}).get("source") for name, entry in sources.items()}

    def find(company: str) -> dict:
        source = boards.get(company.lower())
        if not source or source == "none":
            return {"state": "skipped", "source": None, "jobs": None,
                    "message": "no job board on file yet"}  # fmt: skip
        return {"state": "done", "source": str(source), "jobs": None,
                "message": f"{source} job board found: ready to scan"}  # fmt: skip

    return find


def _outcome(result: object) -> dict:
    """A fetch's answer in the shape the page shows; anything else is the fetch failing."""
    if not isinstance(result, dict):
        return {"state": "failed", "message": "the pull returned nothing usable"}
    state = result.get("state", "done")
    jobs = result.get("jobs")
    return {
        "state": state if state in PULL_STATES else "done",
        "jobs": jobs if isinstance(jobs, int) and not isinstance(jobs, bool) else None,
        "source": str(result["source"]) if result.get("source") else None,
        "message": str(result.get("message") or ""),
    }


class Pull:
    """Pulls the approved companies' jobs in the background, one company at a time, so the
    page can show each one's progress. Asking again for the same companies carries on; a new
    list starts over, and the old pull stops after the company it is on."""

    def __init__(self, fetch: Fetch):
        self._fetch = fetch
        self._lock = threading.Condition()
        self._run: dict | None = None
        self._generation = 0

    def start(self, companies: list[str]) -> dict:
        with self._lock:
            names = list(dict.fromkeys(companies))
            if self._run is not None and self._run["key"] == names:
                return self._view()
            self._generation += 1
            self._run = {
                "key": names,
                "state": "running",
                "started": time.time(),
                "ended": None,
                "companies": [
                    {"name": n, "state": "queued", "jobs": None, "source": None, "message": ""}
                    for n in names
                ],
            }
            worker = threading.Thread(
                target=self._work, args=(self._generation, self._run), name="ui-pull", daemon=True
            )
            worker.start()
            return self._view()

    def _work(self, generation: int, run: dict) -> None:
        for company in run["companies"]:
            with self._lock:
                if generation != self._generation:
                    return  # a newer pull replaced this one
                company["state"] = "running"
            try:
                outcome = _outcome(self._fetch(company["name"]))
            except Exception as e:  # noqa: BLE001 - shown on the page; the rest still run
                outcome = {"state": "failed", "message": str(e) or type(e).__name__}
            with self._lock:
                company.update(outcome)
        with self._lock:
            if generation == self._generation:
                run |= {"state": "done", "ended": time.time()}
                self._lock.notify_all()

    def _view(self) -> dict:
        if self._run is None:
            return {"state": "idle", "companies": []}
        view = {k: v for k, v in self._run.items() if k not in ("key", "companies")}
        view["companies"] = [dict(c) for c in self._run["companies"]]
        return view

    def snapshot(self) -> dict:
        with self._lock:
            return self._view()

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Wait until no pull is running; False if timeout passed first."""
        with self._lock:
            return self._lock.wait_for(
                lambda: self._run is None or self._run["state"] != "running", timeout
            )
