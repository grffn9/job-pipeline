"""The setup survey `job-pipeline ui` asks, one question per screen: the person's basics
(where they live included), their fields and job titles (titles suggested from the fields: built
in, or drafted by an AI for a field they added), the kinds of company they want as a ranked list,
the companies an AI suggests from all of that (each kept or dropped), their experiences (each a
title, a description, and links and files that show it), a resume and cover letter whose style
to copy, their links and a few details application forms ask for, and what matters most to
them in a job, as a ranked list. While they rank those, the approved companies' jobs are pulled
in the background.

Every answer is checked here, then saved in the onboarding folder: answers.json plus the
uploaded style guides and the files attached to experiences. from_survey.py turns them into
prefs.yaml and the applicant profile.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from dataclasses import replace
from pathlib import Path, PurePosixPath

from . import redact, references
from .addresses import is_public_url
from .companies import attach_sources, is_job_board
from .file_lock import locked
from .file_retry import retrying
from .location import state_code
from .match import LEVELS, Target, is_variant
from .models import Company, Job
from .prefs import COMPANY_TYPES as COMPANY_KINDS
from .prefs import Prefs, _place_key, workplace_key

# --- the survey ---

KINDS = ("multi", "single", "companies", "file", "fields", "text", "rank", "experiences",
         "references")  # fmt: skip
NAME_LIMIT = 100  # characters in a picked or typed option, a company name or a title
TEXT_LIMIT = 4000  # characters in a free-text answer
FIELD_LIMIT = 200  # characters in a one-line field
COMPANY_LIMIT = 200  # companies on the list, picked or not
UPLOAD_LIMIT = 10 * 1024 * 1024  # bytes in one uploaded template
LETTER_DRAFT = "cover_letter.docx"  # a style guide an earlier build drafted for a skipped upload
LETTER_TEMPLATE = "cover_letter_template"  # + its extension: its name in a packet's resume/
# The folder older builds staged a packet's sources in, inside the survey's own folder:
# nothing reads it any more, so a save removes it when it holds only what they wrote there.
OLD_STAGING = "resume"
# Why a packet can't be built from the survey: apply prints it, and the ui's Runs show it.
NO_SOURCES = (
    "nothing to write your resume from: add your experiences in Profile (or upload a resume there)"
)
# The answers copied beside the resume as setup-answers.json, for the prompts to draw on.
CONTEXT_KEYS = ("fields", "titles", "links", "location", "workplace", "experience",
                "authorization", "extra", "causes", "priorities")  # fmt: skip
# With no resume upload, the answers that give a resume its header and education lines too.
HEADER_KEYS = ("personal", "education")
DOCUMENTS = (".docx", ".pdf", ".doc", ".odt", ".rtf", ".md", ".txt")
# Experiences: each a title, a description, and links and files that show it, with the company
# and dates when given ("start" and "end", each EXPERIENCE_DATE; a current one's end is PRESENT).
EXPERIENCE_LIMIT = 25  # experiences in one answer
EXPERIENCE_DATE = re.compile(r"((?:19|20)\d\d)(?:-(0[1-9]|1[0-2]))?")  # 2024-06, or just 2024
PRESENT = "present"
EMAIL_RE = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
LINKS_PER_EXPERIENCE = 10
FILES_PER_EXPERIENCE = 10
ATTACHMENT_LIMIT = 50  # files attached across an account's experiences, kept on disk at once
ATTACHMENTS = (*DOCUMENTS, ".pptx", ".png", ".jpg", ".jpeg")  # what an experience can attach
ATTACHMENT_PREFIX = "attachment-"  # + a random hex name + its extension, in the folder
_ATTACHED = re.compile(rf"{ATTACHMENT_PREFIX}[0-9a-f]{{32}}(\.[a-z]+)")
REFERENCE_LIMIT = 25  # references in one answer
REFERENCE_NOTES = 1000  # characters about one reference: a pick's prompt carries them all
# What a one-word full name is told, on the page and from validate.
LAST_NAME_HINT = "Add your last name too, like Ada Lovelace. Applications ask for both."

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
    "Creative, Arts & Media",
    "Skilled Trades & Construction",
    "Manufacturing & Production",
    "Transportation & Logistics",
    "Hospitality & Culinary",
    "Legal & Compliance",
    "Nonprofit & Social Services",
)

# Inputs tagged "for" a group show only to people whose chosen fields match one of its words
# (everyone sees them until fields are chosen); work history and skills are asked of all.
OCCUPATION_GROUPS = {
    "creative": ["art", "creative", "design", "media", "music", "film", "photo", "writ"],
    "trades": ["trade", "construction", "electric", "hvac", "plumb", "carpent", "weld",
               "manufactur", "apprentice"],
}  # fmt: skip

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
    "Creative, Arts & Media": [
        "Graphic Designer",
        "Illustrator",
        "Fine Artist",
        "Art Director",
        "Photographer",
        "Muralist",
        "Video Editor",
        "Gallery Assistant",
    ],
    "Skilled Trades & Construction": [
        "Electrician",
        "Journeyman Electrician",
        "HVAC Technician",
        "Plumber",
        "Carpenter",
        "Welder",
        "Construction Superintendent",
        "Maintenance Technician",
    ],
    "Manufacturing & Production": [
        "CNC Machinist",
        "Quality Control Inspector",
        "Production Supervisor",
        "Assembly Technician",
        "Plant Operator",
    ],
    "Transportation & Logistics": [
        "Commercial Driver",
        "Logistics Coordinator",
        "Fleet Manager",
        "Warehouse Supervisor",
        "Dispatcher",
    ],
    "Hospitality & Culinary": [
        "Chef",
        "Sous Chef",
        "Hotel Manager",
        "Event Coordinator",
        "Pastry Chef",
    ],
    "Legal & Compliance": [
        "Paralegal",
        "Legal Assistant",
        "Compliance Officer",
        "Contracts Manager",
    ],
    "Nonprofit & Social Services": [
        "Program Coordinator",
        "Case Manager",
        "Grant Writer",
        "Community Organizer",
    ],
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
    ("size", "Company size"),
    ("fit", "Fit with your experience"),
)
# The survey priorities a prefs rank key measures (prefs.RANK_KEYS). The rest need data per job
# before they can rank anything.
PRIORITY_RANK = {
    "pay": "comp",
    "location": "location",
    "benefits": "benefits",
    "growth": "growth",
    "balance": "balance",
    "culture": "culture",
    "mission": "mission",
    "stability": "stability",
    "size": "size",
    "fit": "fit",
}
# Priorities asked since the survey first shipped: a priorities answer saved before one was
# asked ranks it after the ones it ordered, where the survey now shows it.
NEWER_PRIORITIES = ("size", "fit")
# Priorities the survey no longer asks (job title fit, which fit now covers): one in an answer
# saved before is left out as the answers are read.
RETIRED_PRIORITIES = ("titles",)


# The kinds of company the person ranks before the AI drafts their company list (the values
# are prefs.COMPANY_TYPES, which the size rank key ranks jobs by).
COMPANY_TYPES = (
    ("large", "Large enterprises (10,000+ employees)"),
    ("midsize", "Mid-size companies (500 to 10,000)"),
    ("growth", "Scale-ups (fast-growing, late-stage)"),
    ("startup", "Startups (early-stage)"),
    ("small", "Small businesses (under 500)"),
    ("public", "Government, nonprofits and universities"),
)
SUGGEST_TOTAL = 100  # the most companies the AI is asked to draft, and the default
# How many companies the person asks the AI to draft, chosen on the Companies screen and saved
# with the answers under this key (an answer, not a screen of its own).
COUNT_KEY = "company_count"
ZIP_RE = re.compile(r"\d{5}(?:-\d{4})?")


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
        "help": "This stays in your profile and helps prepare your application materials. "
        "Where you live sets how far each job's commute is, so jobs near you rank first.",
        "inputs": [
            {
                "key": "name",
                "label": "Full name",
                "type": "name",  # a first and a last name: applications ask for both
                "required": True,
                "placeholder": "Ada Lovelace",
                "problem": LAST_NAME_HINT,
            },
            {
                "key": "email",
                "label": "Contact email",
                "type": "email",
                "required": True,
                "placeholder": "you@example.com",
            },
            {
                "key": "city",
                "label": "City",
                "type": "text",
                "required": True,
                "placeholder": "Boston",
            },
            {
                "key": "state",
                "label": "State",
                "type": "state",
                "required": True,
                "placeholder": "MA",
            },
            {"key": "zip", "label": "ZIP code", "type": "zip", "placeholder": "02108"},
        ],
    },
    {
        "id": "education",
        "kind": "fields",
        "label": "Education",
        "question": "Tell us about your education or training",
        "help": "Optional: add college, trade school, apprenticeship, or certification details. "
        "You can edit this later in Profile.",
        "needed": False,
        "groups": OCCUPATION_GROUPS,
        "inputs": [
            {
                "key": "college",
                "label": "School, trade program, or apprenticeship",
                "type": "text",
                "placeholder": "State University, Trade School, or IBEW Apprenticeship",
            },
            {
                "key": "majors",
                "label": "Field of study, trade, or focus",
                "type": "text",
                "placeholder": "Electrical Trades, Fine Arts, or Computer Science",
            },
            {
                "key": "degree",
                "label": "Degree, license, or certificate",
                "type": "text",
                "placeholder": "B.S., Journeyman License, or Certificate",
            },
            {
                "key": "graduation",
                "label": "Completion or graduation date",
                "type": "text",
                "placeholder": "May 2027 or 2020",
            },
            {
                "key": "licenses",
                "label": "Trade licenses or certifications",
                "type": "text",
                "for": "trades",
                "placeholder": "e.g. Journeyman Electrician #4821, OSHA-30",
            },
            {
                "key": "apprenticeships",
                "label": "Apprenticeships",
                "type": "text",
                "for": "trades",
                "placeholder": "e.g. 5-year IBEW inside wireman apprenticeship",
            },
            {
                "key": "skills",
                "label": "Skills, tools, or mediums (comma-separated)",
                "type": "text",
                "placeholder": "e.g. conduit bending, oil painting, Python",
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
        "help": "Suggestions follow the fields you picked; an AI drafts them for a field you "
        "added yourself. Add any title you like, then put the ones you picked in order, the one "
        "you want most first.",
        "options": _general_titles(),
        "suggestions": TITLE_SUGGESTIONS,
        "custom": True,
        "min": 1,
        "ordered": True,  # the picks are saved in the person's order, most wanted first
    },
    {
        "id": "company_types",
        "kind": "rank",
        "label": "Company types",
        "question": "What kinds of companies do you want to work for?",
        "help": "Drag to order them, the kind you want most first. Your company list leans "
        "toward the ones at the top. Switch off any you're not interested in and your list "
        "leaves them out.",
        "options": _options(COMPANY_TYPES),
        "min": 1,  # the answer lists only the kinds left on; a full list means all on
    },
    {
        "id": "companies",
        "kind": "companies",
        "label": "Companies",
        "question": "Which companies should we pull jobs from?",
        "help": f"An AI suggests up to {SUGGEST_TOTAL}, as many as you choose, from your "
        "fields, job titles, the kinds of company you ranked and where you live. Slide to "
        "choose how many of the best matches to search, untick any you don't want, tick them again "
        "if you change your mind, or add your own. Jobs are always read from each company's "
        "own careers site, never a job board like LinkedIn or Indeed.",
        "min": 1,
        "search_max": SUGGEST_TOTAL,  # the slider ticks at most this many suggestions
        "suggest_max": SUGGEST_TOTAL,  # the most companies the person can ask the AI for
    },
    {
        "id": "experiences",
        "kind": "experiences",
        "label": "Experiences",
        "question": "Tell us about your experiences",
        "help": "Work history, apprenticeships, exhibitions, freelance projects, trade licenses, "
        "or volunteering: anything you'd put on a resume or portfolio. Give each a title, "
        "say where and when it was, describe what you did and what came of it, and link or "
        "attach anything that shows it, such as a portfolio, license, repo, or paper. Start with "
        "one and add as many as you like.",
        "title_placeholder": "e.g. Journeyman Electrician, Mural Artist, or Software Engineer",
        "company_placeholder": "e.g. Acme Robotics, City Arts Council, or Self-employed",
        "description_placeholder": "What you did, tools/licenses/mediums used, and what came of it",
        "accept": list(ATTACHMENTS),
        "max_bytes": UPLOAD_LIMIT,
        "max": TEXT_LIMIT,
        "min": 0,  # work history is optional: a first job search has none to list
        "limit": EXPERIENCE_LIMIT,
        "links_limit": LINKS_PER_EXPERIENCE,
        "files_limit": FILES_PER_EXPERIENCE,
        # Asked in turn, but the survey is complete without it: added after people had
        # finished the survey, it never locks their Jobs and Runs tabs again.
        "needed": False,
    },
    {
        "id": "resume",
        "kind": "file",
        "label": "Resume style",
        "question": "Upload a resume whose style we should copy",
        "help": "Optional, and a style guide only: its layout, fonts, section order and tone. "
        "What each tailored resume says comes from your experiences. Skip it and we'll use a "
        "standard layout.",
        "accept": list(DOCUMENTS),
        "max_bytes": UPLOAD_LIMIT,
        "optional": True,
        "skip_label": "Skip: use a standard style",
    },
    {
        "id": "cover_letter",
        "kind": "file",
        "label": "Cover letter style",
        "question": "Upload a cover letter whose style we should copy",
        "help": "Optional, and a style guide only: its layout, tone and length. What each "
        "letter says comes from your experiences and the job. Skip it and we'll use a "
        "standard style.",
        "accept": list(DOCUMENTS),
        "max_bytes": UPLOAD_LIMIT,
        "optional": True,
        "skip_label": "Skip: use a standard style",
    },
    {
        "id": "references",
        "kind": "references",
        "label": "References",
        "question": "Who can vouch for your work?",
        "help": "Optional. Add as many people as you like: when an application asks for "
        "references, the AI picks the ones who best fit that job. It chooses by who they are and "
        "how you know them; their email and phone only go in the packet you review.",
        "closeness": [{"value": v, "label": label} for v, label in references.CLOSENESS],
        "max": REFERENCE_NOTES,
        "min": 0,
        "limit": REFERENCE_LIMIT,
        # Added after people had finished the survey: it never locks their tabs again.
        "needed": False,
    },
    {
        "id": "links",
        "kind": "fields",
        "groups": OCCUPATION_GROUPS,
        "label": "Links",
        "question": "Where can employers see your work?",
        "help": "All optional. Add a portfolio, exhibition site, GitHub, LinkedIn, "
        "or personal site.",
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
                "for": "creative",
                "placeholder": "https://your-portfolio.com",
            },
            {
                "key": "exhibitions",
                "label": "Exhibitions or shows",
                "type": "url",
                "for": "creative",
                "placeholder": "https://gallery.com/your-exhibition",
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
        "label": "Relocation",
        "question": "Would you move for the right job?",
        "help": "Application forms ask. Jobs near the home in your basics still rank first.",
        "inputs": [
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
                ("internship", "Internship, co-op, or apprenticeship"),
                ("entry", "Entry level (0-2 years)"),
                ("mid", "Mid level (2-5 years)"),
                ("senior", "Senior (5+ years)"),
                ("lead", "Lead or manager"),
                ("any", "Any experience level"),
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
        "help": "Optional: skills, trade licenses, certifications, a security clearance, "
        "languages, portfolios/exhibitions, industries or companies to avoid, when you can start. "
        "Anything that helps match you to jobs.",
        "placeholder": "e.g. Journeyman Electrician license; OSHA-30; fluent in Spanish; "
        "can start in June",
        "max": TEXT_LIMIT,
    },
    {
        "id": "causes",
        "kind": "text",
        "label": "Causes",
        "question": "Which causes do you want your work to serve?",
        "help": "Optional: the missions you care about, in your own words. When you rank "
        "Mission and impact, AI judges how well each company fits them.",
        "placeholder": "e.g. climate and clean energy; public health; education",
        "max": TEXT_LIMIT,
        # Asked in turn, but the survey is complete without it: added after people had
        # finished the survey, it never locks their Jobs and Runs tabs again.
        "needed": False,
    },
    {
        "id": "priorities",
        "kind": "rank",
        "label": "Priorities",
        "question": "What matters most to you in a job?",
        "help": "Drag to order them, most important first. We rank the jobs we pull from your "
        "companies this way.",
        "options": _options(PRIORITIES),
        "pull": True,  # the approved companies' jobs are pulled while this is answered
    },
]
_BY_ID = {s["id"]: s for s in STEPS}


class SurveyError(ValueError):
    """An answer the survey can't take, or a question it doesn't ask; says what's wrong."""


class StaleAnswer(SurveyError):
    """A save that would undo changes made since the page sending it read the answer."""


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
    out = _company_list(value)
    if sum(c["selected"] for c in out) < spec["min"]:
        raise SurveyError(f"Companies: select at least {spec['min']}")
    return out


def _company_list(value) -> list[dict]:
    """A list of companies checked and tidied, however many of them are ticked."""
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
        kind = _line(item.get("type") or "", f"{name}'s type")
        careers = _web_link(
            _line(item.get("careers") or "", f"{name}'s careers site", FIELD_LIMIT),
            f"{name}'s careers site",
        )
        if careers and is_job_board(careers):
            raise SurveyError(f"{name}: give the company's own careers site, not a job board")
        if careers and not is_public_url(careers):
            raise SurveyError(f"{name}'s careers site must be a public one")
        out.setdefault(
            name.lower(),
            {"name": name, "why": why, "selected": selected, "custom": custom,
             "type": kind, "careers": careers},
        )  # fmt: skip
    return list(out.values())


def tidy_found(companies: list[dict]) -> list[dict]:
    """Companies an AI found, as the list would save them ticked. A reason, kind or careers link
    the list would refuse is left blank, so one bad answer never keeps the company, or others
    added with it, off the list; one whose name it would refuse is left out."""
    out = []
    for c in companies:
        kept = {"name": c.get("name")}
        try:
            _company_list([kept])
        except SurveyError:
            continue
        for key in ("why", "type", "careers"):
            try:
                _company_list([kept | {key: c.get(key)}])
            except SurveyError:
                continue
            kept[key] = c.get(key)
        out += _company_list([kept])
    return out


def _merge_companies(base: list[dict], mine: list[dict], now: list[dict]) -> list[dict]:
    """now, the saved list, with the changes that turned base (the list a page showed) into
    mine: only what the person changed there is changed, so what was added, removed, ticked or
    given a kind elsewhere since stays so. One changed there but removed since stays removed;
    one mine dropped (an AI list drafted again) but changed since is kept. All three as
    _company_list gives them."""
    shown = {c["name"].lower(): c for c in base}
    saved = {c["name"].lower(): c for c in now}
    out = []
    for c in mine:
        was, kept = shown.get(c["name"].lower()), saved.pop(c["name"].lower(), None)
        if kept is None:
            if was is None:
                out.append(c)
            continue
        if was is None:  # added in both places: what this one leaves blank keeps the other's
            was = c | {"why": "", "type": "", "careers": "", "selected": None}
        out.append(kept | {k: v for k, v in c.items() if k != "name" and v != was[k]})
    return out + [c for key, c in saved.items() if c != shown.get(key)]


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
        if field["type"] == "email" and not EMAIL_RE.fullmatch(text):
            raise SurveyError(f"{field['label']} must be an email address")
        if field["type"] == "state":
            text = state_code(text) or text  # "texas" -> TX; another country's region as typed
        if field["type"] == "zip" and text and not ZIP_RE.fullmatch(text):
            raise SurveyError(f"{field['label']} must be a 5-digit ZIP like 02108 or 02108-1234")
        if field.get("required") and not text:
            raise SurveyError(f"{field['label']} is needed")
        if field["type"] == "name" and text and len(text.split()) < 2:
            raise SurveyError(f"{field['label']}: {LAST_NAME_HINT}")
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
    """The options in the person's order. A step with a "min" lets them leave options out (the
    answer lists only the ones they want, at least min); one without needs every option."""
    values = [o["value"] for o in spec["options"]]
    shape = (
        isinstance(value, list)
        and all(isinstance(v, str) and v in values for v in value)
        and len(set(value)) == len(value)
    )
    if "min" not in spec:
        if not shape or len(value) != len(values):
            raise SurveyError(f"{spec['label']}: put each of {', '.join(values)} in order, once")
    elif not shape or len(value) < spec["min"]:
        raise SurveyError(
            f"{spec['label']}: order the ones you want, each once, keeping at least "
            f"{spec['min']} of {', '.join(values)}"
        )
    return list(value)


def _attached(item, where: str) -> dict:
    """One file an experience lists: the name it was attached under (save_attachment's
    attachment-<hex>.<ext>, never a path) and what the person called it."""
    if not isinstance(item, dict):
        raise SurveyError(f"{where}: attach each file before saving")
    stored = item.get("file")
    named = isinstance(stored, str) and _ATTACHED.fullmatch(stored)
    if not named or named.group(1) not in ATTACHMENTS:
        raise SurveyError(f"{where}: attach each file before saving")
    shown = _line(item.get("name") or stored, "A file's name", FIELD_LIMIT) or stored
    return {"name": shown, "file": stored, "size": item.get("size")}


def _place_and_dates(item: dict, where: str) -> dict[str, str]:
    """An experience's "company", "start" and "end", only those given."""
    out = {"company": _line(item.get("company") or "", f"{where}'s company", FIELD_LIMIT)}
    for key in ("start", "end"):
        text = _line(item.get(key) or "", f"{where}'s {key} date")
        current = key == "end" and text == PRESENT
        if text and not current and not EXPERIENCE_DATE.fullmatch(text):
            raise SurveyError(
                f"{where}'s {key} date needs a year like 2024, and a month only with its year"
            )
        out[key] = text
    start, end = out["start"], out["end"]
    if start and end and end != PRESENT:
        known = min(len(start), len(end))  # a bare year is compared by its year alone
        if end[:known] < start[:known]:
            raise SurveyError(f"{where} ends before it starts")
    return {k: v for k, v in out.items() if v}


def experience_dates(item: Mapping[str, object]) -> str:
    """When an experience was, as "Jun 2024 to Present"; "" with no dates. A date in another
    form (typed into applicant.yaml by hand) is shown as written."""

    def shown(value: object) -> str:
        text = str(value).strip() if isinstance(value, str | int) else ""
        if text.lower() == PRESENT:
            return "Present"
        found = EXPERIENCE_DATE.fullmatch(text)
        return f"{MONTHS[int(found[2]) - 1]} {found[1]}" if found and found[2] else text

    start, end = shown(item.get("start")), shown(item.get("end"))
    if start and end:
        return start if start == end else f"{start} to {end}"
    return f"From {start}" if start else f"Until {end}" if end else ""


def _experiences(spec: dict, value) -> list[dict]:
    if not isinstance(value, list):
        raise SurveyError(f"{spec['label']}: send a list of experiences")
    if len(value) < spec["min"]:
        raise SurveyError(f"{spec['label']}: add at least {spec['min']}")
    if len(value) > EXPERIENCE_LIMIT:
        raise SurveyError(f"{spec['label']}: at most {EXPERIENCE_LIMIT}")
    out = []
    for n, item in enumerate(value, 1):
        where = f"Experience {n}"
        if not isinstance(item, dict):
            raise SurveyError(f"{where}: give it a title and a description")
        known = ("title", "company", "start", "end", "description", "links", "files", "skills")
        if unknown := [k for k in item if k not in known]:
            raise SurveyError(f"{where}: unknown field {', '.join(map(str, unknown))}")
        title = _line(item.get("title") or "", f"{where}'s title", FIELD_LIMIT)
        if not title:
            raise SurveyError(f"{where}: give it a title")
        about = item.get("description") or ""
        if not isinstance(about, str):
            raise SurveyError(f"{where}'s description must be text")
        about = about.strip()
        if not about:
            raise SurveyError(f"{where}: give it a description")
        if len(about) > TEXT_LIMIT:
            raise SurveyError(
                f"{where}'s description is too long (at most {TEXT_LIMIT} characters)"
            )
        links, files = item.get("links") or [], item.get("files") or []
        if not isinstance(links, list) or not isinstance(files, list):
            raise SurveyError(f"{where}: send its links and files as lists")
        kept: dict[str, str] = {}
        for link in links:
            text = _web_link(_line(link, f"{where}'s link", FIELD_LIMIT), f"{where}'s link")
            if text:
                kept.setdefault(text.lower(), text)
        if len(kept) > LINKS_PER_EXPERIENCE:
            raise SurveyError(f"{where}: at most {LINKS_PER_EXPERIENCE} links")
        if len(files) > FILES_PER_EXPERIENCE:
            raise SurveyError(f"{where}: at most {FILES_PER_EXPERIENCE} files")
        attached = {f["file"]: f for f in (_attached(f, where) for f in files)}
        entry = {"title": title, "description": about, "links": list(kept.values()),
                 "files": list(attached.values())} | _place_and_dates(item, where)  # fmt: skip
        raw_skills = item.get("skills")
        if raw_skills is not None:
            if isinstance(raw_skills, str):
                raw_skills = [s.strip() for s in raw_skills.split(",") if s.strip()]
            elif not isinstance(raw_skills, list):
                raise SurveyError(f"{where}: skills must be a list or comma-separated text")
            if not all(isinstance(s, str) for s in raw_skills):
                raise SurveyError(f"{where}: each skill must be text")
            skills = list(
                dict.fromkeys(text for s in raw_skills if (text := _line(s, f"{where}'s skill")))
            )
            if skills:
                entry["skills"] = skills
        out.append(entry)
    return out


def _references(spec: dict, value) -> list[dict]:
    """People who can vouch for the person, each {"name", "relation"} and an "email" or a
    "phone", with the "role", "company", "closeness" and "notes" given."""
    if not isinstance(value, list):
        raise SurveyError(f"{spec['label']}: send a list of references")
    if len(value) > REFERENCE_LIMIT:
        raise SurveyError(f"{spec['label']}: at most {REFERENCE_LIMIT}")
    known = ("name", "relation", "email", "phone", "role", "company", "closeness", "notes")
    out = []
    for n, item in enumerate(value, 1):
        where = f"Reference {n}"
        if not isinstance(item, dict):
            raise SurveyError(f"{where}: give their name, how you know them and how to reach them")
        if unknown := [k for k in item if k not in known]:
            raise SurveyError(f"{where}: unknown field {', '.join(map(str, unknown))}")
        entry = {
            key: _line(item.get(key) or "", f"{where}'s {key}", FIELD_LIMIT) for key in known[:-1]
        }
        notes = item.get("notes") or ""
        if not isinstance(notes, str):
            raise SurveyError(f"{where}'s notes must be text")
        entry["notes"] = notes.strip()
        if len(entry["notes"]) > REFERENCE_NOTES:
            raise SurveyError(
                f"{where}'s notes are too long (at most {REFERENCE_NOTES} characters)"
            )
        if not entry["name"]:
            raise SurveyError(f"{where}: give their name")
        if not entry["relation"]:
            raise SurveyError(f"{where}: say how you know them")
        if not entry["email"] and not entry["phone"]:
            raise SurveyError(f"{where}: give an email or a phone number")
        if entry["email"] and not EMAIL_RE.fullmatch(entry["email"]):
            raise SurveyError(f"{where}'s email must be an email address")
        if entry["closeness"] and entry["closeness"] not in dict(references.CLOSENESS):
            raise SurveyError(f"{where}: pick how well you know them from the list")
        out.append({k: v for k, v in entry.items() if v})
    return out


_CHECKS: dict[str, Callable[[dict, object], object]] = {
    "multi": _multi,
    "single": _single,
    "companies": _companies,
    "fields": _fields,
    "text": _text,
    "rank": _rank,
    "experiences": _experiences,
    "references": _references,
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
    """The first step not answered yet (a skipped one counts as answered); None when done. A
    step marked needed False never holds the survey open, but is asked in turn until it's done."""
    if all(s["id"] in answers for s in STEPS if s.get("needed", True)):
        return None
    return next(s["id"] for s in STEPS if s["id"] not in answers)


def _asks_for_something(spec: Mapping[str, object]) -> bool:
    """Whether a step holds an account's jobs and companies closed until it is answered: every
    step the survey needs except a fields step none of whose inputs is required, which a blank
    answer would complete anyway (Links, Relocation, Work authorization)."""
    if not spec.get("needed", True):
        return False
    if spec["kind"] == "fields":
        return any(field.get("required") for field in spec["inputs"])
    return True


def set_up(answers: Mapping[str, object]) -> bool:
    """Whether the survey has what the account's jobs, companies and runs need: every step that
    asks for something is answered (a skipped upload counts). True whenever the survey is
    complete, and also for one sent through the API that left only all-optional steps blank."""
    return all(s["id"] in answers for s in STEPS if _asks_for_something(s))


# --- what the answers mean for the rest of the pipeline ---


def home(answers: Mapping[str, object], with_zip: bool = False) -> str:
    """Where the person lives as "City, ST" (plus the ZIP when asked), from the basics; an
    older survey's "Where you live" answer; else ""."""
    basics = answers.get("personal")
    if isinstance(basics, dict) and basics.get("city") and basics.get("state"):
        place = f"{basics['city']}, {basics['state']}"
        return f"{place} {basics['zip']}" if with_zip and basics.get("zip") else place
    older = answers.get("location")
    return str(older.get("home") or "").strip() if isinstance(older, dict) else ""


def needs_last_name(answers: Mapping[str, object]) -> bool:
    """Whether the saved basics give a name with no last name: one saved before the survey
    asked for both, which can't fill the applicant profile. False before the basics are
    answered (the survey asks for both then)."""
    basics = answers.get("personal")
    name = basics.get("name") if isinstance(basics, dict) else None
    return bool(str(name or "").strip()) and len(str(name).split()) < 2


def company_mix(order: list[str], total: int = SUGGEST_TOTAL) -> list[tuple[str, int]]:
    """How many of total companies each ranked company type gets: the first of n types weighs
    n, the last 1, rounded so the counts add up to total. order holds only the types the person
    left on, so a type they switched off gets none."""
    n = len(order)
    if not n:
        return []
    weight = n * (n + 1) // 2
    shares = [total * (n - i) / weight for i in range(n)]
    counts = [int(x) for x in shares]
    by_remainder = sorted(range(n), key=lambda i: (-(shares[i] - counts[i]), i))
    for i in by_remainder[: total - sum(counts)]:
        counts[i] += 1
    return list(zip(order, counts, strict=True))


def _is_count(value) -> bool:
    return type(value) is int and 1 <= value <= SUGGEST_TOTAL


def check_count(value) -> int:
    """How many companies to ask the AI for: a whole number from 1 to SUGGEST_TOTAL."""
    if not _is_count(value):
        raise SurveyError(f"Companies to suggest: a whole number from 1 to {SUGGEST_TOTAL}")
    return value


def suggest_count(answers: Mapping[str, object]) -> int:
    """How many companies the person asked the AI to draft; SUGGEST_TOTAL until they choose."""
    value = answers.get(COUNT_KEY)
    return value if _is_count(value) else SUGGEST_TOTAL


def suggest_basis(answers: Mapping[str, object]) -> dict:
    """Every answer the company list is drafted from, and how many companies it asks for; a
    list drafted from another basis is stale."""

    def listed(key: str) -> list:
        value = answers.get(key)
        return list(value) if isinstance(value, list) else []

    return {
        "fields": listed("fields"),
        "titles": listed("titles"),
        "company_types": listed("company_types"),
        "home": home(answers),
        "count": suggest_count(answers),
    }


def needs_ai_titles(fields: list[str]) -> list[str]:
    """The fields with no built-in job titles (ones the person added), each once."""
    known = {f.lower() for f in TITLE_SUGGESTIONS}
    out: dict[str, str] = {}
    for f in fields:
        if f.lower() not in known:
            out.setdefault(f.lower(), f)
    return list(out.values())


def titles_for(fields: list[str], drafted: Mapping[str, list[str]]) -> dict[str, list[str]]:
    """Suggested job titles per field: the built-in list, else the AI's draft for it."""
    out = {}
    for f in fields:
        titles = TITLE_SUGGESTIONS.get(f) or drafted.get(f)
        if titles:
            out[f] = list(titles)
    return out


TITLES_PER_FIELD = 10  # AI-drafted titles kept for one field
VARIANTS_PER_TITLE = 10  # ways to write one title, the drafted ones and the person's own


def titles_answered(answers: Mapping[str, object]) -> tuple[str, ...]:
    """The survey's job titles in the person's order, most wanted first, each once (any case)."""
    raw = answers.get("titles")
    out: dict[str, str] = {}
    for t in raw if isinstance(raw, list) else []:
        if isinstance(t, str) and (title := " ".join(t.split())):
            out.setdefault(title.lower(), title)
    return tuple(out.values())


def answered_title(answers: Mapping[str, object], title: object) -> str:
    """title as the survey answer spells it (any case); SurveyError if it isn't one of them."""
    wanted = " ".join(title.split()).lower() if isinstance(title, str) else ""
    for answered in titles_answered(answers):
        if answered.lower() == wanted:
            return answered
    raise SurveyError("that isn't one of your job titles")


def _variants_key(variants: Mapping[str, object], title: str) -> str:
    """The key title's variants are kept under (any case, as target_for_answers reads them)."""
    return next((t for t in variants if t.lower() == title.lower()), title)


def _listed(variants: object) -> list[str]:
    return [v for v in variants if isinstance(v, str)] if isinstance(variants, list) else []


def degree_answered(answers: Mapping[str, object]) -> str:
    """The degree typed on the education step, on one line; "" for none."""
    edu = answers.get("education")
    degree = edu.get("degree") if isinstance(edu, dict) else None
    return " ".join(degree.split()) if isinstance(degree, str) else ""


def target_for_answers(
    answers: Mapping[str, object], variants: Mapping[str, object] | None = None
) -> Target | None:
    """The roles a scan looks for: the survey's job titles and experience level, with the
    other ways each title is written that an AI drafted (variants, Onboarding.title_variants;
    none: the titles alone), or None before any title is answered (the scan then keeps its
    AI/ML roles)."""
    titles = titles_answered(answers)
    if not titles:
        return None
    level = answers.get("experience")
    drafted = {str(t).lower(): vs for t, vs in (variants or {}).items() if isinstance(vs, list)}
    written = tuple(
        (t, vs)
        for t in titles
        if (vs := tuple(v for v in drafted.get(t.lower(), []) if isinstance(v, str) and v))
    )
    return Target(
        titles, level if level in LEVELS else "", written, degree=degree_answered(answers)
    )


def pull_basis(answers: Mapping[str, object]) -> list:
    """What the setup pull's outcomes hold for (Pull.start's basis): the job titles, in their
    order, and the experience level."""
    return [list(titles_answered(answers)), answers.get("experience")]


# --- saving: answers.json and the uploaded templates in the onboarding folder ---

VERSION = 1
ANSWERS_FILE = "answers.json"
# What each kind of document starts with, so a renamed file of another kind is refused.
_MAGIC = {
    ".docx": b"PK\x03\x04",
    ".odt": b"PK\x03\x04",
    ".pdf": b"%PDF",
    ".doc": b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
    ".rtf": rb"{\rtf",
    ".pptx": b"PK\x03\x04",
    ".png": b"\x89PNG\r\n\x1a\n",
    ".jpg": b"\xff\xd8\xff",
    ".jpeg": b"\xff\xd8\xff",
}


def profiles_folder(root: Path, environ: Mapping[str, str] | None = None) -> Path:
    """Where each account's survey is kept: JOB_PIPELINE_PROFILES (relative to the project unless
    absolute), else profiles/ in the project."""
    env = os.environ if environ is None else environ
    value = (env.get("JOB_PIPELINE_PROFILES") or "").strip()
    return root / Path(value).expanduser() if value else root / "profiles"


def _is_document(ext: str, data: bytes) -> bool:
    if ext in _MAGIC:
        return data.startswith(_MAGIC[ext])
    try:
        data.decode("utf-8")  # .md and .txt: text
    except UnicodeDecodeError:
        return False
    return True


def _drop_old_staging(folder: Path) -> None:
    """Remove the survey's OLD_STAGING folder when all it holds are the files old builds wrote
    in it (resume.<ext>, cover_letter.<ext>, setup-answers.json): a folder holding anything
    else, or a link, is someone's own and left alone."""
    staging = folder / OLD_STAGING
    if staging.is_symlink() or not staging.is_dir():
        return
    written = {f"{s}{ext}" for s in ("resume", "cover_letter") for ext in DOCUMENTS}
    written.add("setup-answers.json")
    try:
        entries = list(staging.iterdir())
        if not all(p.name in written and p.is_file() and not p.is_symlink() for p in entries):
            return
        for path in entries:
            path.unlink()
        staging.rmdir()
    except OSError:  # in use, or not ours to remove: the next save tries again
        logging.getLogger(__name__).warning("couldn't remove the old staging folder %s", staging)


def _write_atomic(path: Path, data: bytes) -> None:
    """Write path whole or not at all: a crash mid-write never leaves half a file."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        retrying(lambda: os.replace(tmp, path))
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _check_cleanable(path: Path) -> None:
    """OnboardingError if what is at path can't be cleaned of AI keys while the server starts:
    reading a pipe would keep it waiting for good, a link leads to a file that isn't ours to
    change, and nothing the app saves is as big as redact.BIGGEST_FILE."""
    with suppress(FileNotFoundError):
        found = path.lstat()
        if not stat.S_ISREG(found.st_mode) or found.st_size > redact.BIGGEST_FILE:
            raise OnboardingError(f"{path.name} is no ordinary file, or too big")


def _upload_names(step_id: str) -> list[str]:
    """Every name an upload step's file may have in the folder. Two for each kind: a new upload
    is saved beside the one it replaces, which stays until the new one is recorded."""
    return [f"{step_id}{n}{ext}" for ext in _BY_ID[step_id]["accept"] for n in ("", "-2")]


def _checked_upload(name: str, data: bytes, accept, refused: str) -> tuple[str, str]:
    """An upload's name as shown back (its last part only, tidied) and its extension;
    SurveyError for a kind accept doesn't list ("'x' <refused> one of ..."), an empty or too
    big file, or one that isn't what its extension says."""
    shown = _line(PurePosixPath(str(name).replace("\\", "/")).name, "The file name", FIELD_LIMIT)
    ext = PurePosixPath(shown).suffix.lower()
    if ext not in accept:
        raise SurveyError(f"'{shown or 'That file'}' {refused} one of {', '.join(accept)}")
    if not data:
        raise SurveyError(f"'{shown}' is empty")
    if len(data) > UPLOAD_LIMIT:
        raise SurveyError(f"'{shown}' is too big (at most {UPLOAD_LIMIT // 1024 // 1024} MB)")
    if not _is_document(ext, data):
        raise SurveyError(f"'{shown}' isn't a {ext} file")
    return shown, ext


def _attachment_names(experiences: list[dict]) -> set[str]:
    return {f["file"] for item in experiences for f in item["files"]}


def _has_experiences(answers: Mapping[str, object]) -> bool:
    saved = answers.get("experiences")
    return isinstance(saved, list) and bool(saved)


def _letter_skipped(answers: Mapping[str, object]) -> bool:
    """Whether the person skipped the cover letter upload: "write one for me"."""
    return "cover_letter" in answers and answers["cover_letter"] is None


def _counted(suggested: dict | None) -> dict | None:
    """A saved company suggestion whose basis says how many companies it asked for: one
    drafted before the person could choose asked for SUGGEST_TOTAL."""
    basis = suggested.get("basis") if suggested else None
    if isinstance(basis, dict):
        basis.setdefault("count", SUGGEST_TOTAL)
    return suggested


class Onboarding:
    """The survey's saved answers in one folder: answers.json, plus one file per upload step
    named after the step (resume.docx, or resume-2.docx when it replaced that one), never after
    what the person called it. The folder is made on the first answer. Safe to share between the
    server's threads, and with other processes (`job-pipeline prefs from-survey`)."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self.folder / ANSWERS_FILE

    @contextmanager
    def _changing(self) -> Iterator[None]:
        """Hold answers.json from the read to the write of one change, against this server's
        threads and other processes; TimeoutError when another process keeps it
        (file_lock.WAIT). Neither lock is reentrant: nothing inside may take them again."""
        with self._lock, locked(self.path):
            yield

    def _read(self) -> dict:
        if not self.path.exists():
            return {"answers": {}, "suggested": None, "commute": None, "titles_suggested": {},
                    "title_variants": {}, "synced": {}}  # fmt: skip
        try:
            data = json.loads(retrying(lambda: self.path.read_text(encoding="utf-8")))
        except ValueError as e:
            raise OnboardingError(f"{ANSWERS_FILE} can't be read: {e}") from None
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("answers"), dict)
            or not isinstance(data.get("suggested"), dict | None)
        ):
            raise OnboardingError(f"{ANSWERS_FILE} can't be read: it isn't the survey's answers")
        commute, titles = data.get("commute"), data.get("titles_suggested")
        if isinstance(commute, dict) and isinstance(commute.get("error"), str):
            # a draft that failed on an earlier version may still name a path or an AI key
            commute = commute | {"error": redact.saved(redact.paths(commute["error"]))}
        synced, variants = data.get("synced"), data.get("title_variants")
        answers = data["answers"]
        if isinstance(ranked := answers.get("priorities"), list):
            kept = [p for p in ranked if p not in RETIRED_PRIORITIES]
            answers = answers | {"priorities": kept}
        return {
            "answers": answers,
            "suggested": _counted(data.get("suggested")),
            "commute": commute if isinstance(commute, dict) else None,
            "titles_suggested": titles if isinstance(titles, dict) else {},
            "title_variants": variants if isinstance(variants, dict) else {},
            "synced": synced if isinstance(synced, dict) else {},
        }

    def clean_saved(self) -> None:
        """Take paths and AI keys out of the failed commute draft the file holds (Download my data
        takes it as it is). Takes the file's lock and writes only when it has one in it."""
        with self._lock:
            _check_cleanable(self.path)
            data = self._read()
            if data["commute"] is None:
                return
            stored = json.loads(retrying(lambda: self.path.read_text(encoding="utf-8")))
            if stored["commute"] == data["commute"]:
                return
        with self._changing():
            self._write(self._read())

    def _write(self, data: dict) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        record = {
            "version": VERSION,
            "updated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "answers": data["answers"],
            "suggested": data["suggested"],
            "commute": data["commute"],
            "titles_suggested": data["titles_suggested"],
            "title_variants": data["title_variants"],
            "synced": data["synced"],
        }
        text = json.dumps(record, indent=2, ensure_ascii=False) + "\n"
        _write_atomic(self.path, text.encode("utf-8"))
        _drop_old_staging(self.folder)

    @staticmethod
    def _view(data: dict) -> dict:
        upcoming = next_step(data["answers"])
        return {
            "steps": STEPS,
            "answers": data["answers"],
            "suggested": data["suggested"],
            "basis": suggest_basis(data["answers"]),
            "commute": data["commute"],
            "titles_suggested": data["titles_suggested"],
            "title_variants": data["title_variants"],
            "unused_priorities": unused_priorities(data["answers"]),
            "needs_last_name": needs_last_name(data["answers"]),
            "next": upcoming,
            "complete": upcoming is None,
            "set_up": set_up(data["answers"]),
        }

    def _shown(self, data: dict) -> dict:
        return self._view(data) | {"letter_drafted": self._draft(data["answers"]) is not None}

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
        with self._changing():
            data = self._read()
            if step_id == "experiences":
                checked = self._on_disk(checked)
            data["answers"][step_id] = checked
            self._write(data)
            if step_id == "experiences":
                self._drop_attachments(keep=_attachment_names(checked))
            return self._shown(data)

    def answer_companies(self, value, base=None) -> dict:
        """Save the companies answer from a page that showed base, the list as it was when read:
        what the person changed in it is made to the list as it is now, in one step, so a save
        from an old page undoes nothing done since on the Companies tab, in another tab or in
        the background. Without base there is no telling, so a save that would change a list
        already saved is refused (StaleAnswer). The view after it; SurveyError leaves everything
        as it was."""
        mine = validate("companies", value)
        shown = None if base is None else _company_list(base)
        with self._changing():
            data = self._read()
            saved = data["answers"].get("companies")
            if isinstance(saved, list):
                now = _company_list([c for c in saved if isinstance(c, dict)])
                if shown is not None:
                    mine = _merge_companies(shown, mine, now)
                elif mine != now:
                    raise StaleAnswer(
                        "your companies may have changed since this page read them: reload the "
                        "page, then make your change again"
                    )
                if not any(c["selected"] for c in mine):
                    raise StaleAnswer(
                        "the companies you selected were removed or unchecked since you opened "
                        "this list: select another, or open the list again to see it as it is now"
                    )
            data["answers"]["companies"] = validate("companies", mine)
            self._write(data)
            return self._shown(data)

    def _on_disk(self, experiences: list[dict]) -> list[dict]:
        """experiences with each file's size read from the file attached; SurveyError for a
        file that isn't attached (never uploaded, or deleted since)."""
        for item in experiences:
            for f in item["files"]:
                path = self.folder / f["file"]
                if not path.is_file():
                    raise SurveyError(f"'{f['name']}' isn't attached any more: upload it again")
                f["size"] = path.stat().st_size
        return experiences

    def _attachments(self) -> list[Path]:
        if not self.folder.is_dir():
            return []
        return [p for p in self.folder.iterdir() if _ATTACHED.fullmatch(p.name) and p.is_file()]

    def _drop_attachments(self, keep: set[str]) -> None:
        """Delete the attached files the saved experiences no longer list."""
        for path in self._attachments():
            if path.name not in keep:
                path.unlink(missing_ok=True)

    def save_attachment(self, name: str, data: bytes) -> dict:
        """Keep a file for an experience as attachment-<random hex><ext>: {"name" (what the
        person called it), "file", "size"}. It joins the answers once the experiences listing it
        are saved, and is deleted when a save of them no longer lists it."""
        shown, ext = _checked_upload(name, data, ATTACHMENTS, "can't be attached: attach")
        with self._lock:
            if len(self._attachments()) >= ATTACHMENT_LIMIT:
                raise SurveyError(
                    f"you can attach at most {ATTACHMENT_LIMIT} files: remove some and save "
                    "your experiences first"
                )
            self.folder.mkdir(parents=True, exist_ok=True)
            stored = f"{ATTACHMENT_PREFIX}{secrets.token_hex(16)}{ext}"
            _write_atomic(self.folder / stored, data)
        return {"name": shown, "file": stored, "size": len(data)}

    def save_file(self, step_id: str, name: str, data: bytes) -> dict:
        """Save an upload step's file as <step><ext> (<step>-2<ext> while the one it replaces has
        that name) and record it; the view after it. A save that fails leaves the earlier upload
        and its record as they were. The name is only shown back: the folder never gets a path
        or name the person sent."""
        spec = step(step_id)
        if spec["kind"] != "file":
            raise SurveyError(f"{spec['label']} doesn't take a file")
        shown, ext = _checked_upload(name, data, spec["accept"], "isn't a document: upload")
        with self._changing():
            answers = self._read()
            stored = f"{step_id}{ext}"
            if stored == self._in_use(step_id, answers["answers"]):
                stored = f"{step_id}-2{ext}"
            _write_atomic(self.folder / stored, data)
            answers["answers"][step_id] = {"name": shown, "file": stored, "size": len(data)}
            try:
                self._write(answers)
            except Exception:
                with suppress(OSError):  # not recorded: the earlier upload is still the one
                    (self.folder / stored).unlink()
                raise
            self._drop_files(step_id, keep=stored)
            return self._shown(answers)

    def _in_use(self, step_id: str, answers: dict) -> str:
        """The name of the file an upload step uses now, the drafted letter included, or ""."""
        saved = answers.get(step_id)
        if isinstance(saved, dict):
            return str(saved.get("file") or "")
        draft = self._draft(answers) if step_id == "cover_letter" else None
        return draft.name if draft else ""

    def uploaded(self, step_id: str) -> tuple[Path, str] | None:
        """The file saved for an upload step and the name the person uploaded it as; None for a
        step with no upload, a skipped one or a question that takes no file. Only save_file's
        own name in this folder: any other path in answers.json is never followed."""
        spec = _BY_ID.get(step_id)
        if spec is None or spec["kind"] != "file":
            return None
        with self._lock:
            saved = self._read()["answers"].get(step_id)
        if not isinstance(saved, dict):
            return None
        stored, name = saved.get("file"), saved.get("name")
        if stored not in _upload_names(step_id):
            return None
        path = self.folder / stored
        if path.is_symlink() or not path.is_file():
            return None
        return path, name if isinstance(name, str) and name else stored

    def skip(self, step_id: str) -> dict:
        """Skip an optional upload (None: use a standard style), dropping any file it had once
        that is saved. A cover letter skipped already keeps the style drafted for it, if any:
        drop_letter_draft is what discards that."""
        spec = step(step_id)
        if not (spec["kind"] == "file" and spec.get("optional")):
            raise SurveyError(f"{spec['label']} is needed: it can't be skipped")
        with self._changing():
            data = self._read()
            before = data["answers"].get(step_id)
            keep = self._in_use(step_id, data["answers"]) if before is None else ""
            data["answers"][step_id] = None
            self._write(data)
            self._drop_files(step_id, keep=keep)
            if before is not None and self._draft(data["answers"]) is not None:
                # The upload has the draft's name and couldn't be deleted (open in another
                # program on Windows): it would pass for a drafted style, so it isn't skipped.
                data["answers"][step_id] = before
                self._write(data)
                raise OSError(f"couldn't delete {LETTER_DRAFT}: it may be open somewhere")
            return self._shown(data)

    def _drop_files(self, step_id: str, keep: str) -> None:
        """Delete an upload step's files but keep, those a stopped server left included. One that
        can't be deleted now is only logged: the next upload or skip tries again."""
        for name in _upload_names(step_id):
            path = self.folder / name
            if name == keep:
                continue
            try:
                retrying(lambda path=path: path.unlink(missing_ok=True))
            except OSError:
                logging.getLogger(__name__).warning("couldn't delete the old upload %s", path)

    def save_count(self, value) -> dict:
        """Check and save how many companies to ask the AI for; the view after it. A list
        drafted for another number is then stale. SurveyError leaves everything as it was."""
        count = check_count(value)
        with self._changing():
            data = self._read()
            data["answers"][COUNT_KEY] = count
            self._write(data)
            return self._shown(data)

    def save_suggestions(self, basis: dict, companies: list[dict]) -> dict:
        """Keep the AI's last company suggestions and the fields and titles they came from, so
        a reload shows them without asking again."""
        with self._changing():
            data = self._read()
            data["suggested"] = _counted({"basis": dict(basis), "companies": companies})
            self._write(data)
            return self._shown(data)

    def save_commute(
        self,
        place: str,
        tiers: dict | None = None,
        error: str = "",
        current_only: bool = False,
    ) -> dict:
        """Keep the commute tiers drafted around place, or why drafting them failed, beside
        the tiers an earlier draft gave the same home.
        current_only: change nothing when place is no longer the answered home, which the
        person may have corrected while the draft ran."""
        with self._changing():
            data = self._read()
            if current_only and home(data["answers"]) != place:
                return self._shown(data)
            earlier = data["commute"] or {}
            if error and _place_key(str(earlier.get("home", ""))) == _place_key(place):
                tiers = tiers or earlier.get("tiers")
            data["commute"] = {"home": place, "tiers": tiers, "error": error}
            self._write(data)
            return self._shown(data)

    def commute(self) -> dict | None:
        """The last commute draft: {"home", "tiers", "error"}, or None. With both tiers and an
        error, drafting them again failed and the tiers are the earlier ones."""
        with self._lock:
            return self._read()["commute"]

    def save_titles(self, drafted: Mapping[str, list[str]]) -> dict:
        """Keep AI-drafted job titles for fields the survey has no built-in titles for."""
        with self._changing():
            data = self._read()
            data["titles_suggested"].update({f: list(t) for f, t in drafted.items()})
            self._write(data)
            return self._shown(data)

    def title_variants(self) -> dict:
        """The other ways of writing each survey title an AI drafted: {title: [variants]}
        ([] for a title drafted with none, so it isn't asked again)."""
        with self._lock:
            return self._read()["title_variants"]

    def save_title_variants(self, drafted: Mapping[str, list[str]], new_only: bool = False) -> dict:
        """Keep AI-drafted variants of the survey's job titles (match.Target.variants), each
        replacing that title's list. new_only: leave a title that has a list by now, which the
        person may have edited while the draft ran."""
        with self._changing():
            data = self._read()
            kept = data["title_variants"]
            for title, variants in drafted.items():
                key = _variants_key(kept, title)
                if not (new_only and key in kept):
                    kept[key] = list(variants)
            self._write(data)
            return self._shown(data)

    def add_title_variant(self, title: object, variant: object) -> dict:
        """Add the person's own way of writing an answered title; the view after it.
        SurveyError, leaving everything as it was, for one match.is_variant refuses."""
        with self._changing():
            data = self._read()
            title = answered_title(data["answers"], title)
            text = _line(variant, "The other way to write it")
            if not is_variant(text, title):
                raise SurveyError(
                    f"'{text}' can't stand for '{title}': use other words, not the same ones or "
                    "only some of them, and no level (such as Senior) the title doesn't have"
                )
            key = _variants_key(data["title_variants"], title)
            listed = _listed(data["title_variants"].get(key))
            if text.lower() not in {v.lower() for v in listed}:
                if len(listed) >= VARIANTS_PER_TITLE:
                    raise SurveyError(
                        f"'{title}' has {VARIANTS_PER_TITLE} already: remove one first"
                    )
                data["title_variants"][key] = [*listed, text]
                self._write(data)
            return self._shown(data)

    def remove_title_variant(self, title: object, variant: object) -> dict:
        """Take one way of writing an answered title off its list; the view after it. One not
        there (removed in another tab) is no error."""
        with self._changing():
            data = self._read()
            title = answered_title(data["answers"], title)
            key = _variants_key(data["title_variants"], title)
            if key in data["title_variants"]:
                gone = str(variant).lower()
                listed = _listed(data["title_variants"][key])
                data["title_variants"][key] = [v for v in listed if v.lower() != gone]
                self._write(data)
            return self._shown(data)

    def synced(self) -> dict:
        """What the survey itself wrote into prefs.yaml and the applicant profile, never a value
        the person wrote: {"wrote": {"prefs": {key: value}, "applicant": {key: value}}}, keys
        dotted when nested (from_survey.sync). Earlier versions saved both files' values without
        "wrote", the person's own among them."""
        with self._lock:
            return self._read()["synced"]

    def save_synced(self, record: dict) -> None:
        with self._changing():
            data = self._read()
            data["synced"] = record
            self._write(data)

    def update_companies(self, change: Callable[[list[dict]], list[dict]]) -> dict:
        """Change the company list in one step, as the Companies tab does: change gets a copy
        of the saved list ([] before it is answered) and returns the new one, which is checked
        as the companies answer is. The view after it; SurveyError leaves everything as it was."""
        with self._changing():
            data = self._read()
            saved = data["answers"].get("companies")
            listed = saved if isinstance(saved, list) else []
            companies = [dict(c) for c in listed if isinstance(c, dict)]
            data["answers"]["companies"] = validate("companies", change(companies))
            self._write(data)
            return self._shown(data)

    def selected_companies(self) -> list[str]:
        """The companies the person kept ticked, in their list's order."""
        companies = self.answers().get("companies") or []
        return [c["name"] for c in companies if isinstance(c, dict) and c.get("selected")]

    def has_sources(self) -> bool:
        """Whether the survey has something to build packets from: saved experiences (a
        resume upload then gives its style and whatever work they leave out) or an uploaded
        resume on disk."""
        with self._lock:
            answers = self._read()["answers"]
            return _has_experiences(answers) or self._resume(answers) is not None

    def _resume(self, answers: dict) -> Path | None:
        saved = answers.get("resume")
        if not isinstance(saved, dict) or not isinstance(saved.get("file"), str):
            return None
        path = self.folder / saved["file"]
        return path if path.is_file() else None

    def _letter(self, answers: dict) -> Path | None:
        """The cover letter style guide: the person's upload, else one drafted for them earlier."""
        saved = answers.get("cover_letter")
        if isinstance(saved, dict) and isinstance(saved.get("file"), str):
            path = self.folder / saved["file"]
        elif _letter_skipped(answers):
            path = self.folder / LETTER_DRAFT
        else:
            return None
        return path if path.is_file() else None

    def _draft(self, answers: dict) -> Path | None:
        """The drafted cover letter style, when the letter was skipped and one is on disk."""
        return self._letter(answers) if _letter_skipped(answers) else None

    def letter_drafted(self) -> bool:
        """Whether the person skipped the cover letter and an earlier build left a drafted one
        in its place (new builds draft none: a skipped letter uses the prompt's standard style)."""
        return self.letter_draft() is not None

    def letter_draft(self) -> Path | None:
        """The cover letter style an earlier build drafted for a skipped letter (LETTER_DRAFT in
        this folder, which every letter follows), or None. The ui's summary downloads it."""
        with self._lock:
            return self._draft(self._read()["answers"])

    def drop_letter_draft(self) -> dict:
        """Discard the drafted cover letter style, so every letter from now on uses the prompt's
        standard style; the view after it. Only a draft in place of a skipped letter, never an
        upload (a .docx one is saved under the same name)."""
        with self._changing():
            data = self._read()
            draft = self._draft(data["answers"])
            if draft is not None:
                draft.unlink(missing_ok=True)
            return self._shown(data)

    def _sourced_experiences(self, answers: dict, dest: Path) -> list[dict]:
        """The saved experiences for setup-answers.json, each file copied into dest under its
        attachment-<hex>.<ext> name and listed as {"name", "file"}. Only a file a saved
        experience lists, by that name, in this folder: anything else (a hand-edited path, an
        attachment not saved yet) is never copied, and a listed file deleted since is left out."""
        saved = answers.get("experiences")
        out = []
        for item in saved if isinstance(saved, list) else []:
            if not isinstance(item, dict):
                continue
            files = []
            for f in item.get("files") or []:
                stored = f.get("file") if isinstance(f, dict) else None
                if not (isinstance(stored, str) and _ATTACHED.fullmatch(stored)):
                    continue
                path = self.folder / stored
                if not path.is_file():
                    continue
                shutil.copyfile(path, dest / stored)
                files.append({"name": f.get("name") or stored, "file": stored})
            entry = {"title": item.get("title", ""), "description": item.get("description", ""),
                     "links": item.get("links") or [], "files": files}  # fmt: skip
            for key in ("company", "start", "end", "skills"):
                if item.get(key):
                    entry[key] = item[key]
            out.append(entry)
        return out

    def _documents(
        self, tries: int = 3
    ) -> tuple[dict, Path | None, Path | None, dict[Path, bytes]]:
        """The answers, the resume and cover letter files they name, and what is in those. Read
        again when the answers changed meanwhile: a packet is built in a process of its own,
        and the server deletes an upload once another replaces it."""
        answers = self._read()["answers"]
        resume, letter = self._resume(answers), self._letter(answers)
        try:
            data = {p: p.read_bytes() for p in (resume, letter) if p}
        except FileNotFoundError:
            if tries == 1:
                raise
            return self._documents(tries - 1)
        if tries > 1 and self._read()["answers"] != answers:
            return self._documents(tries - 1)
        return answers, resume, letter, data

    def copy_sources(self, dest: Path) -> dict[str, str | None]:
        """Write a packet's resume sources from the survey into dest: the resume (a .docx as
        template.docx, the layout the resume prompt keeps; any other file as resume.<ext>, its
        content; none when it was skipped, so the prompt uses its standard layout), the cover
        letter template as cover_letter_template.<ext>, each experience's attached files under
        their attachment-<hex>.<ext> names, and the answers the prompts can use as
        setup-answers.json (with no resume upload, the personal and education answers too; with
        one, only the education answer's skills, as a "skills" list; its "experiences" each
        {"title", "description", "links", "files": [{"name", "file"}]}, file named relative to
        dest, and "company", "start", "end" and "skills" when it has them, which apply.run_note
        explains to the agent). The names written: {"resume", "letter"}. OnboardingError, nothing
        written, with neither a resume upload nor saved experiences to write a resume from."""
        with self._lock:
            answers, resume, letter, data = self._documents()
            if resume is None and not _has_experiences(answers):
                raise OnboardingError(NO_SOURCES)
            dest.mkdir(parents=True, exist_ok=True)
            kept = None
            if resume is not None:
                ext = resume.suffix.lower()
                kept = "template.docx" if ext == ".docx" else f"resume{ext}"
                (dest / kept).write_bytes(data[resume])
            names: dict[str, str | None] = {
                "resume": kept,
                "letter": f"{LETTER_TEMPLATE}{letter.suffix.lower()}" if letter else None,
            }
            if letter:
                (dest / names["letter"]).write_bytes(data[letter])
            keys = CONTEXT_KEYS if resume else (*CONTEXT_KEYS, *HEADER_KEYS)
            context = {key: answers[key] for key in keys if key in answers}
            if resume and (skills := _education_skills(answers)):
                context["skills"] = skills  # the upload gives the education lines, not these
            if "experiences" in answers:
                context["experiences"] = self._sourced_experiences(answers, dest)
            (dest / "setup-answers.json").write_text(
                json.dumps(context, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            return names


def _commute_around(base: Prefs, place: str, drafted: Mapping | None) -> Prefs:
    """base with its commute tiers for place: its own when it already lives there, tiers
    drafted around place when there are some (place itself always in the nearest), else place
    alone as the nearest tier."""
    if not place or _place_key(place) == _place_key(base.home):
        return base
    tiers = drafted.get("tiers") if drafted else None
    if not isinstance(tiers, dict) or _place_key(str(drafted.get("home", ""))) != _place_key(place):
        tiers = {}
    named = [(str(n), ps) for n, ps in tiers.items() if isinstance(ps, list)] or [("A", [])]
    lists = [
        [p for p in places if isinstance(p, str) and _place_key(p) != _place_key(place)]
        for _, places in named
    ]
    lists[0].insert(0, place)
    commute = tuple((name, tuple(ps)) for (name, _), ps in zip(named, lists, strict=True) if ps)
    names = {name for name, _ in commute}
    return replace(base, commute=commute, hybrid_only=base.hybrid_only & names)


def unused_priorities(answers: Mapping[str, object]) -> list[str]:
    """The ranked priorities no rank key measures yet, by label, in the person's order: kept in
    the answers, but not ranking jobs."""
    labels = dict(PRIORITIES)
    ranked = answers.get("priorities")
    order = ranked if isinstance(ranked, list) else []
    return [labels.get(p, str(p)) for p in order if p not in PRIORITY_RANK]


def employer_types(answers: Mapping[str, object]) -> tuple[tuple[str, str], ...]:
    """Each listed company's kind (the type the AI drafted it as), as (name, kind) pairs in
    the list's order, ticked or not: a job found earlier keeps its kind. Companies typed in,
    or of a kind prefs doesn't know, have none."""
    companies = answers.get("companies")
    out: dict[str, tuple[str, str]] = {}
    for c in companies if isinstance(companies, list) else []:
        if not isinstance(c, dict) or not isinstance(c.get("name"), str):
            continue
        if c.get("type") in COMPANY_KINDS:
            out.setdefault(c["name"].lower(), (c["name"], c["type"]))
    return tuple(out.values())


def prefs_for_answers(
    base: Prefs, answers: Mapping[str, object], commute: Mapping | None = None
) -> Prefs:
    """Overlay survey choices that the current ranker can represent on ``base``.

    The survey has broader priorities than the current data model. Pay, location, benefits,
    career growth, work-life balance, team and culture, mission, job security, company size
    and fit map to the ranker's comp, location, benefits, growth, balance, culture,
    mission, stability, size and fit keys (PRIORITY_RANK), and the causes answer becomes the
    mission prefs the AI judges jobs against (a blank one keeps base's own); the established
    preferences remain as stable fallbacks for priorities the scraper does not yet measure. A
    priorities answer saved before a priority was asked ranks it after the ones it ordered, as
    the survey shows it. The job titles are kept in the person's order.
    A home in the basics that isn't base's own brings its commute tiers: those drafted around
    it (commute), else just the home.
    The ways of working picked (workplace) become the workplace filter. The company types, in
    the person's order, and the kind each listed company was drafted as are what the size key
    ranks by.
    """
    requested = answers.get("priorities")
    if isinstance(requested, list) and requested:
        requested = [*requested, *(p for p in NEWER_PRIORITIES if p not in requested)]
    ranked = (
        [PRIORITY_RANK[p] for p in requested if p in PRIORITY_RANK]
        if isinstance(requested, list)
        else []
    )
    rank = tuple(dict.fromkeys([*ranked, *base.rank]))
    place = home(answers)
    picked = answers.get("workplace")
    wanted = frozenset(
        key for w in (picked if isinstance(picked, list) else []) if (key := workplace_key(str(w)))
    )
    causes = answers.get("causes")
    kinds = answers.get("company_types")
    fields = answers.get("fields")
    level = answers.get("experience")
    certs = tuple(credentials(answers))
    exp_skills = tuple(skills_answered(answers))
    return replace(
        _commute_around(base, place, commute),
        home=place or base.home,
        rank=rank,
        titles=titles_answered(answers) or base.titles,
        fields=tuple(str(f) for f in fields if isinstance(f, str) and f.strip())
        if isinstance(fields, list) and fields
        else base.fields,
        degree=degree_answered(answers) if "education" in answers else base.degree,
        experience_level=(
            level if isinstance(level, str) and level in LEVELS else base.experience_level
        ),
        skills=exp_skills if (exp_skills or "experiences" in answers) else base.skills,
        certifications=certs if "education" in answers else base.certifications,
        company_types=tuple(k for k in kinds if k in COMPANY_KINDS)
        if isinstance(kinds, list) and kinds
        else base.company_types,
        employer_types=employer_types(answers) or base.employer_types,
        workplace=wanted or base.workplace,
        mission=" ".join(causes.split())
        if isinstance(causes, str) and causes.strip()
        else base.mission,
    )


def _split(text: object) -> list[str]:
    return [c.strip() for c in text.split(",") if c.strip()] if isinstance(text, str) else []


def credentials(answers: dict) -> list[str]:
    """The trade licenses, certifications and apprenticeships the education step holds."""
    edu = answers.get("education") if isinstance(answers.get("education"), dict) else {}
    return list(dict.fromkeys([*_split(edu.get("licenses")), *_split(edu.get("apprenticeships"))]))


def _education_skills(answers: dict) -> list[str]:
    """The skills typed on the education step, each once."""
    edu = answers.get("education") if isinstance(answers.get("education"), dict) else {}
    return list(dict.fromkeys(_split(edu.get("skills"))))


def skills_answered(answers: dict) -> list[str]:
    """The skills typed on the education step, then those listed on each experience."""
    exps = answers.get("experiences") if isinstance(answers.get("experiences"), list) else []
    found = _education_skills(answers)
    for item in exps:
        if isinstance(item, dict):
            found += [
                s.strip() for s in (item.get("skills") or []) if isinstance(s, str) and s.strip()
            ]
    return list(dict.fromkeys(found))


# --- pulling jobs from the approved companies while the person ranks their priorities ---

# company -> {"state", "jobs", "source", "message"} and, when it left any out, "left_out",
# and, when it skipped any the person had removed, "was_removed"
Fetch = Callable[[str], dict]
PULL_STATES = ("done", "skipped", "failed")
NOT_LISTED = "no longer on your list"  # the skip of a company removed while it was scanned
PULL_FILE = "pull.json"  # an unfinished pull, in the account's folder (Pull's saved)
# The jobs a scan left out for their link, as a pull's outcome keeps them: at most this many
# per company, each title, link and reason cut to these lengths (an Add job's own limits).
LEFT_OUT_LIMIT = 100
LEFT_OUT_TEXT = {"title": 300, "url": 2000, "reason": 100}
WAS_REMOVED_LIMIT = 500  # job ids per company, more than a scan classifies (scan.MAX_CANDIDATES)


def left_out(value: object) -> list[dict]:
    """The jobs a scan left out for their link (scan.Result.link_left_out) as the page is
    given them: each {"title", "url", "reason"} as text, cut to LEFT_OUT_TEXT and at most
    LEFT_OUT_LIMIT of them; anything that isn't one (a hand-edited file's) is left out."""
    out: list[dict] = []
    for item in value if isinstance(value, list) else ():
        if not isinstance(item, dict):
            continue
        row = {
            k: " ".join(item[k].split())[:n] if isinstance(item.get(k), str) else ""
            for k, n in LEFT_OUT_TEXT.items()
        }
        if row["reason"] and (row["title"] or row["url"]):
            out.append(row)
        if len(out) == LEFT_OUT_LIMIT:
            break
    return out


def was_removed(value: object) -> list[int]:
    """The ids of the jobs a scan matched but skipped because the person removed them
    (db.AddResult.was_removed), once each and at most WAS_REMOVED_LIMIT; anything that isn't a
    job id (a hand-edited file's) is left out."""
    ids = (
        i
        for i in (value if isinstance(value, list) else ())
        if isinstance(i, int) and not isinstance(i, bool) and i > 0
    )
    return list(dict.fromkeys(ids))[:WAS_REMOVED_LIMIT]


def board_finder(sources: Mapping[str, Mapping]) -> Fetch:
    """The first step of pulling a company's jobs: find its job board in sources.yaml
    (board_scanner then reads it)."""
    boards = {str(name).lower(): (entry or {}).get("source") for name, entry in sources.items()}

    def find(company: str) -> dict:
        source = boards.get(company.lower())
        if not source or source == "none":
            return {"state": "skipped", "source": None, "jobs": None,
                    "message": "no job board on file yet"}  # fmt: skip
        return {"state": "done", "source": str(source), "jobs": None,
                "message": f"{source} job board found: ready to scan"}  # fmt: skip

    return find


def _jobs(n: int) -> str:
    return f"{n} job" if n == 1 else f"{n} jobs"


def scan_message(jobs: int, notes: Iterable[str] = ()) -> str:
    """What a company's row says of its scan: the jobs found, then the scan's own notes on how
    far it got ("0 jobs (the AI found no postings on its careers site)")."""
    said = "; ".join(notes)
    return f"{_jobs(jobs)} ({said})" if said else _jobs(jobs)


def board_scanner(
    sources: Mapping[str, Mapping] | Callable[[], Mapping[str, Mapping]],
    scan: Callable[[Company], object],
    save: Callable[[list[Job]], object],
    find: Fetch | None = None,
    saving: Callable[[str], AbstractContextManager[bool]] = lambda company: nullcontext(True),
) -> Fetch:
    """Pull one company's jobs: find its board (find, else board_finder in sources.yaml,
    either skipping a company with none), scan it (scan(company) answers like
    scan.scan_company: .matches, .error and .link_left_out(), the jobs its link kept out, which
    the outcome's left_out lists), and save the matches (save may answer with the ids of the
    ones it skipped because the person removed them, the outcome's was_removed). sources may be
    a function that reads sources.yaml afresh, so a board find just added (boards.Finder) is
    scanned; the row then says what was found. The company keeps its sources.yaml name, as
    a scan of the checklist would. A scan's error is that company's failure;
    one that raises fails too. The matches are saved within saving(company)
    (CompanyBook.saving), and not at all when it gives False: the company was removed while it
    was scanned."""

    def on_file() -> Mapping[str, Mapping]:
        return sources() if callable(sources) else sources

    def pull(company: str) -> dict:
        found = (find or board_finder(on_file()))(company)
        if found["state"] != "done":
            return found
        current = on_file()
        names = {str(name).lower(): str(name) for name in current}
        if company.lower() not in names:
            return {"state": "failed", "source": found.get("source"), "jobs": None,
                    "message": "its job board isn't on file"}  # fmt: skip
        board = Company(names[company.lower()])
        attach_sources([board], {board.name: dict(current[board.name] or {})})
        result = scan(board)
        error = str(getattr(result, "error", "") or "")
        if error:
            return {"state": "failed", "source": found["source"], "jobs": None, "message": error}
        matches = list(getattr(result, "matches", None) or [])
        with saving(company) as listed:
            if not listed:
                return {"state": "skipped", "source": found["source"], "jobs": None,
                        "message": NOT_LISTED}  # fmt: skip
            # far ones: only rated
            skipped = was_removed(save([*matches, *(getattr(result, "far", None) or [])]))
        message = scan_message(len(matches), getattr(result, "notes", None) or [])
        if found.get("found"):  # a board just found: say so
            message = f"{found['found']}: {message}"
        done = {"state": "done", "source": found["source"], "jobs": len(matches),
                "message": message}  # fmt: skip
        dropped = getattr(result, "link_left_out", None)
        if kept_out := left_out(dropped() if callable(dropped) else []):
            done["left_out"] = kept_out
        if skipped:
            done["was_removed"] = skipped
        return done

    return pull


def outcome(result: object) -> dict:
    """A fetch's answer in the shape the page shows, with left_out only when it left jobs out
    for their link and was_removed only when it skipped jobs the person removed; anything else
    is the fetch failing."""
    if not isinstance(result, dict):
        return {"state": "failed", "message": "the pull returned nothing usable"}
    state = result.get("state", "done")
    jobs = result.get("jobs")
    out = {
        "state": state if state in PULL_STATES else "done",
        "jobs": jobs if isinstance(jobs, int) and not isinstance(jobs, bool) else None,
        "source": str(result["source"]) if result.get("source") else None,
        "message": redact.paths(str(result.get("message") or "")),
    }
    if kept_out := left_out(result.get("left_out")):
        out["left_out"] = kept_out
    if skipped := was_removed(result.get("was_removed")):
        out["was_removed"] = skipped
    return out


def fetch_once(fetch: Fetch, company: str) -> dict:
    """Pull one company's jobs with fetch: its outcome, a failure when fetch raises (the error
    goes to the log, the page gets it without server paths)."""
    try:
        return outcome(fetch(company))
    except Exception as e:  # noqa: BLE001 - shown on the page; the rest still run
        logging.getLogger(__name__).exception("couldn't pull %s", company)
        return {"state": "failed", "jobs": None, "source": None,
                "message": redact.paths(str(e)) or type(e).__name__}  # fmt: skip


def done_with(on_done: Callable[[str, dict], object], company: str, result: dict) -> None:
    """Tell on_done how a company's pull went; a record that can't be kept is only logged."""
    try:
        on_done(company, dict(result))
    except Exception:  # noqa: BLE001 - the jobs are saved; only the record is missing
        logging.getLogger(__name__).exception("couldn't record how %s's pull went", company)


class Pull:
    """Pulls the approved companies' jobs in the background, one company at a time, so the
    page can show each one's progress. Asking again carries on: a company added to the list
    since is scanned, one no longer on it is dropped, and the others keep their outcome or
    their turn. A new basis (pull_basis: the titles and level the outcomes were found with)
    starts over, and the old pull stops after the company it is on. on_done(company,
    outcome) is told each company's outcome as it finishes (the Companies tab keeps them).
    wanted(company) is asked as each one's turn comes: one removed or unticked since the pull
    started is skipped, on_done isn't told, and the pull then counts as one of the others.
    saved is the file an unfinished pull is kept in, so that resume() carries on with it after
    the server restarts; it is gone once the pull ends. None: a restart forgets the pull."""

    def __init__(
        self,
        fetch: Fetch,
        on_done: Callable[[str, dict], object] | None = None,
        wanted: Callable[[str], bool] | None = None,
        saved: Path | None = None,
    ):
        self._saved = saved
        self._fetch = fetch
        self._on_done = on_done
        self._wanted = wanted
        self._lock = threading.Condition()
        self._run: dict | None = None
        self._scanning: dict | None = None  # this run's company being scanned, listed or not
        self._generation = 0

    def start(self, companies: list[str], basis: object = None) -> dict:
        with self._lock:
            names = list(dict.fromkeys(companies))
            if self._run is None or self._run["basis"] != basis:
                self._generation += 1
                self._scanning = None
                self._run = {
                    "key": names,
                    "basis": basis,
                    "state": "running",
                    "started": time.time(),
                    "ended": None,
                    "companies": [self._queued(n) for n in names],
                }
                self._save()
                self._launch()
            elif self._run["key"] != names:
                self._change_list(self._run, names)
            return self._view()

    @staticmethod
    def _queued(name: str) -> dict:
        return {"name": name, "state": "queued", "jobs": None, "source": None, "message": ""}

    def _change_list(self, run: dict, names: list[str]) -> None:
        """Make names the run's list, keeping the entry of each company already on it. One
        taken off while it is scanned and put back before that ends is not scanned twice.
        Call it holding the lock."""
        kept = {c["name"]: c for c in run["companies"] if c["name"] in run["key"]}
        if self._scanning is not None:
            kept.setdefault(self._scanning["name"], self._scanning)
        run |= {"key": names, "companies": [kept.get(n) or self._queued(n) for n in names]}
        ended = run["state"] != "running"
        if ended and any(c["state"] == "queued" for c in run["companies"]):
            run |= {"state": "running", "started": time.time(), "ended": None}
            self._launch()
        self._save()

    def resume(self) -> dict:
        """Carry on with the pull a stopped server left unfinished, if there is one: the
        companies it had finished keep their outcomes, and the one it was on starts again."""
        with self._lock:
            if self._run is None and (left := self._left()) is not None:
                self._generation += 1
                self._run = left
                self._launch()
            return self._view()

    def _launch(self) -> None:
        threading.Thread(
            target=self._work, args=(self._generation, self._run), name="ui-pull", daemon=True
        ).start()

    def _save(self) -> None:
        """Keep the pull as it stands, or drop its file once it is done. Without the file the
        pull still runs, so a failure is only logged. Call it holding the lock."""
        if self._saved is None or self._run is None:
            return
        try:
            if self._run["state"] != "running":
                retrying(lambda: self._saved.unlink(missing_ok=True))
                return
            data = json.dumps(self._run, ensure_ascii=False).encode("utf-8")
            _write_atomic(self._saved, data)
        except OSError:
            logging.getLogger(__name__).exception("couldn't save how far the pull has got")

    def _left(self) -> dict | None:
        """The unfinished pull in the file; None when there is none, or it can't be used."""
        if self._saved is None or not self._saved.exists():
            return None
        try:
            _check_cleanable(self._saved)
            run = json.loads(retrying(lambda: self._saved.read_text(encoding="utf-8")))
            companies = []
            for c in run["companies"]:
                kept = {"state": "queued", "jobs": None, "source": None, "message": ""}
                if c["state"] in PULL_STATES:
                    kept = outcome(c)
                    kept["message"] = redact.saved(kept["message"])
                companies.append({"name": str(c["name"])} | kept)
            return {
                "key": [str(n) for n in run["key"]],
                "basis": run.get("basis"),
                "state": "running",
                "started": float(run["started"]),
                "ended": None,
                "companies": companies,
            }
        except (OSError, OnboardingError, ValueError, TypeError, KeyError, RecursionError):
            logging.getLogger(__name__).exception("couldn't read the unfinished pull")
            return None

    def _still_wanted(self, company: str) -> bool:
        try:
            return self._wanted is None or self._wanted(company)
        except Exception:  # noqa: BLE001 - the list can't be read: pull it as asked
            logging.getLogger(__name__).exception("couldn't check %s is still wanted", company)
            return True

    def _work(self, generation: int, run: dict) -> None:
        while True:
            with self._lock:
                if generation != self._generation:
                    return  # a newer pull replaced this one
                # looked up each time, as start may have changed the list
                company = next((c for c in run["companies"] if c["state"] == "queued"), None)
                if company is None:
                    run |= {"state": "done", "ended": time.time()}
                    self._save()
                    self._lock.notify_all()
                    return
            wanted = self._still_wanted(company["name"])
            with self._lock:
                if generation != self._generation:
                    return
                if not any(c is company for c in run["companies"]):
                    continue  # taken off the list meanwhile
                if not wanted:
                    company |= {"state": "skipped", "message": "no longer checked"}
                    self._ask_again(run, company)
                    self._save()
                    continue
                company["state"] = "running"
                self._scanning = company
            result = fetch_once(self._fetch, company["name"])
            with self._lock:
                company.update(result)
                if generation == self._generation:
                    self._scanning = None
                    if result["state"] == "skipped" and result["message"] == NOT_LISTED:
                        self._ask_again(run, company)
            if self._on_done is not None:
                done_with(self._on_done, company["name"], result)
            with self._lock:  # after on_done, so a restart in between doesn't lose its record
                if generation == self._generation:
                    self._save()

    @staticmethod
    def _ask_again(run: dict, company: dict) -> None:
        """Have start scan this company, skipped for being off the list, once it is back."""
        run["key"] = [n for n in run["key"] if n != company["name"]]

    def _view(self) -> dict:
        if self._run is None:
            return {"state": "idle", "companies": []}
        view = {k: v for k, v in self._run.items() if k not in ("key", "basis", "companies")}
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
