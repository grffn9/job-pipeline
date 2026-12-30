"""job-pipeline ui: a web page with the job table, spreadsheet-style, an Apply button per job
that runs `job-pipeline apply <id>` in the background, and the setup survey (onboarding.py) that
asks a new user what they are looking for.

Each signed-in account works in its own Workspace (accounts.py says where its files are): its
jobs, survey, apply and scan runs and packets. A request only ever reaches the Workspace of the
identity signed in for it: the one Cloudflare Access verified, or, on a server with its own
sign-in (App.users, AUTH_PROVIDER=app), the account whose session cookie it carries."""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import math
import mimetypes
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import zipfile
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler
from importlib import resources
from pathlib import Path
from typing import BinaryIO
from urllib.parse import parse_qs, quote, unquote

from . import (
    accounts,
    agent_fill,
    ai_usage,
    apply,
    central_ai,
    culture,
    discovery,
    docx_page,
    edits,
    file_retry,
    fit,
    forms,
    from_survey,
    interview_api,
    link_check,
    llm,
    location,
    manual,
    mission,
    packet_api,
    pages,
    posting,
    progress,
    rank,
    redact,
    service_tokens,
    stability,
    survey_background,
    xlsx_io,
)
from . import onboarding as survey
from .auth import cloudflare_access
from .auth import users as app_users
from .auth.mailer import Mailer, MailError
from .column_prefs import ColumnPrefs
from .comp import Pay
from .company_book import CompanyBook
from .db import (
    EDITABLE,
    MANUAL_SOURCE,
    DBError,
    JobDB,
    JobNotFound,
    NoDatabase,
    norm,
    removed_message,
    started,
    untouched,
)
from .interview_prep import NO_AI as INTERVIEW_NO_AI
from .interview_prep import NoAIConfigured
from .llm import PROVIDER_KEY_VARS, AISetupRequired, AIUnreachable, LLMError
from .local_server import LocalServer
from .models import STATUSES, Job
from .prefs import Prefs, PrefsError, workplace_key
from .previews import UNREADABLE, ApprovalRequired, Previews

# --- the job table: every stored property of each job, best first, plus what list shows ---

# What a column's "?" explains, for the scores that aren't plain from their name.
HELP = {
    "culture": (
        "What the AI read about the team and its culture in the posting. Good signs: a real "
        "onboarding plan or mentorship, how the team works together, a sustainable pace, "
        "inclusion backed by specifics. Warning signs: “work hard, play hard”, "
        "“like a family”, always on call, long hours or constant pressure. Ordinary: "
        "mixed, or nothing that stands out. Blank: the posting says nothing about its team."
    ),
    "growth": (
        "How many kinds of career-growth support the posting lists, 0 to 4, one point each: "
        "mentorship for you, a learning or conference budget (or tuition help), a new-grad, "
        "rotational or apprenticeship program, and a career ladder or promotion path. "
        "Blank: it lists none, which usually means it doesn't say."
    ),
    "fit": (
        "How likely your experience is to get you an interview, 1 to 5, as the AI judges it from "
        "the posting's qualifications and the experiences in your profile (or your uploaded "
        "resume). 5: you meet every minimum and most extras. 4: you meet the minimums. 3: most of "
        "them. Scans leave out jobs rated 1 or 2. It is an estimate, not a promise. Blank: not "
        "rated yet."
    ),
    "balance": (
        "How the posting leans on work-life balance: +1 for each sign for it (flexible hours, "
        "no on-call, a four-day week, stated core hours) and −1 for each sign against it "
        "(an on-call rotation, required travel, “fast-paced”, long hours or weekend "
        "work). Blank: the posting says nothing either way, or as much each way. Remote or "
        "hybrid work counts under Location, not here."
    ),
}
# The spreadsheet's columns, in order: a row's key, its header, for a field the person may
# correct or track how its cell is edited (edits.spec; status has its own picker), and for a
# score that needs it what its "?" explains (HELP). An account with survey job titles gets
# them as category choices too (columns_for).
COLUMNS = [
    {"key": key, "label": label}
    | ({"edit": spec} if (spec := edits.spec(key)) else {})
    | ({"help": HELP[key]} if key in HELP else {})
    for key, label in (
        ("rank", "Rank"),
        ("id", "ID"),
        ("status", "Status"),
        ("category", "Category"),
        ("title", "Position"),
        ("company", "Company"),
        ("size", "Company size"),
        ("where", "Location"),
        ("pay", "Pay"),
        ("effort", "Effort"),
        ("benefits", "Benefits"),
        ("culture", "Culture"),
        ("growth", "Growth"),
        ("mission", "Mission"),
        ("fit", "Fit"),
        ("balance", "Balance"),
        ("stability", "Job security"),
        ("clearance", "Clearance"),
        ("deadline", "Deadline"),
        ("materials", "Materials"),
        ("form_read", "Form read"),
        ("level", "Level"),
        ("url", "Link"),
        ("apply_url", "Apply link"),
        ("packet", "Packet"),
        ("ai_rule", "AI rule"),
        ("submitted", "Submitted"),
        ("network", "Network"),
        ("interview", "Interview"),
        ("notes", "Notes"),
        ("learned_via", "Learned via"),
        ("source", "Source"),
        ("job_id", "Board job ID"),
        ("scan_date", "Found"),
    )
]


def columns_for(titles: Sequence[str] = ()) -> list[dict]:
    """COLUMNS for an account whose survey asked for titles (most wanted first): its category
    correction offers them ahead of the AI categories (edits.category_field). No titles:
    COLUMNS itself."""
    if not titles:
        return COLUMNS
    return [
        c | {"edit": edits.spec("category", titles)} if c["key"] == "category" else c
        for c in COLUMNS
    ]


# Stored properties the page doesn't show: the duplicate-check keys, how the row got here,
# whether it was removed (a shown row never is), the classifier's old reasons, the places
# and ways of working that the Location column sums up, the hash of the causes the mission
# score was rated against, where the job security signal came from, the folder a posting was
# saved in before any build, and the link the job had before it was corrected.
_INTERNAL = (
    "title_key", "company_key", "entered", "removed", "reason", "variants",
    "locations", "countries", "workplace", "mission_causes", "fit_profile", "stage",
    "stability_from", "posting_folder", "original_url", "_interviewed",
)  # fmt: skip


def job_rows(rows: list[dict], prefs: Prefs, applications: Path) -> list[dict]:
    """rows (as JobDB.list gives them) in the prefs' rank order, as `list` shows them, each
    with every stored property plus: its rank, where (the best place with its tier and how the
    job is worked, and how many other places it lists; where_all names them; where_sort), pay as
    text (and pay_sort, its annual USD minimum), effort, culture as text (and culture_sort, its
    score, None for no signal), stability as text (and stability_sort, -1 stable or 1 temporary,
    None for no signal), the employer's kind of company in
    short (size, "" when unknown, and size_sort, its place in prefs.company_types from 1, a kind
    left out after those, None for unknown), why the prefs filter it out ("" when they keep it),
    whether it can be applied or opened, whether the person has started on it, and which Apply
    options its form leaves to choose (offers, apply_offers)."""
    ranked = rank.rank_rows(rows, prefs)
    out = []
    for n, row in enumerate(ranked, start=1):
        summary = rank.summary(row, prefs)
        verdict = rank.verdict(row, prefs)
        rec = {k: v for k, v in row.items() if k not in _INTERNAL}
        pay = _pay(row.get("pay"))
        usd = pay is not None and str(pay.currency).upper() == "USD"
        where, where_all = _where(row, summary["where"], verdict)
        rec |= {
            "rank": n,
            "where": where,
            "where_all": where_all,
            "where_sort": verdict.sort,  # lower suits you better, as the location rank key
            "pay": pay_text(pay),
            "pay_sort": pay.annual_min if usd and math.isfinite(pay.annual_min) else None,
            "effort": summary["effort"],
            "culture": culture.label(row.get("culture")),
            "culture_sort": culture.read(row.get("culture")) or None,
            "stability": stability.label(row.get("stability")),
            "stability_sort": -stability.read(row.get("stability")) or None,  # stable first
            "size": summary["size"],
            "size_sort": int(rank.size_fit(row, prefs)) + 1 if summary["size"] else None,
            "filtered": "" if verdict.keep else verdict.reason or "filtered out",
            "can_apply": row.get("status") == "new",
            "started": started(row),
            "can_open": packet_folder(row, applications) is not None,
            "offers": apply_offers(row),
        }
        out.append(rec)
    return out


WORKPLACE_LABELS = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site"}


def _where(row: dict, place: str, verdict: location.Verdict) -> tuple[str, str]:
    """The Location column, short and in full: the place that suits you best (its commute tier
    in brackets) and how that posting is worked, or why your prefs rule the job out, then how
    many other places the job lists, or in full which they are."""
    places = rank.places(row)
    worked = dict(places).get(verdict.best, str(row.get("workplace") or ""))
    parts = [place]
    mode = workplace_key(worked)
    if verdict.keep and mode and mode != workplace_key(place):  # a drop reason says it
        parts.append(WORKPLACE_LABELS[mode])
    others = [p for p, _ in places if p != verdict.best]
    short = " · ".join(parts + ([f"+{len(others)} more"] if others else []))
    full = " · ".join(parts + (["also " + "; ".join(others)] if others else []))
    return short, full


def _pay(data) -> Pay | None:
    if not isinstance(data, dict):
        return None
    try:
        return Pay.from_dict(data)
    except (KeyError, TypeError, ValueError):
        return None


def _amount(value: float, symbol: str) -> str:
    text = f"{value:,.0f}" if float(value).is_integer() else f"{value:,.2f}"
    return f"{symbol}{text}"


def pay_text(pay: Pay | None) -> str:
    """A pay range as people write it: "$120,000–$150,000 USD/year + equity"; "" if unknown."""
    if pay is None or not (math.isfinite(pay.min) and math.isfinite(pay.max)):
        return ""
    currency = str(pay.currency or "").upper()
    symbol = "$" if currency == "USD" else ""
    span = _amount(pay.min, symbol)
    if pay.max != pay.min:
        span += f"–{_amount(pay.max, symbol)}"
    text = f"{span} {currency}/{pay.interval}".replace(" /", "/")
    if pay.has_equity:
        text += " + equity"
    if pay.location:
        text += f" ({pay.location})"
    return text


def packet_folder(row: dict, applications: Path) -> Path | None:
    """The job's packet folder when apply built one and it is still there; None otherwise, and
    for a stored name that isn't a plain folder name inside the applications folder."""
    name = str(row.get("packet") or "")
    if not name or Path(name).name != name or name in (".", ".."):
        return None
    folder = Path(applications) / name
    return folder if folder.is_dir() else None


def own_files(folder: Path) -> list[Path]:
    """The person's plain files directly in folder, by name: no folders, no links (one left
    by an agent run could point anywhere) and no dot files (the builder's lock and work
    files). What the page downloads from a packet and what the data export takes."""
    folder = Path(folder)
    if not folder.is_dir():
        return []
    found = [p for p in folder.iterdir() if apply.plain_file(p)]
    return sorted((p for p in found if not p.name.startswith(".")), key=lambda p: p.name)


def packet_files(folder: Path) -> list[str]:
    """The files of a packet folder the person downloads, by name: its resume, cover letter,
    notes, essay drafts and posting (own_files)."""
    return [p.name for p in own_files(folder)]


PIECE_LABELS = {
    "resume": "Resume",
    "letter": "Cover letter",
    "answers": "Essay answers",
    "references": "References",
    apply.REFERENCES_DOC: "References document",
}


def review_pieces(folder: Path, pdf: bool = False) -> list[dict]:
    """The pieces of a packet to review and submit, in order (resume, cover letter, essay
    answers, references and their Word document), each one the folder has: {piece, label,
    file, text, page, undo, remove, pdf}, text being what it says, page a .docx's page
    layout for the review to draw (docx_page.read; None for a piece that is no .docx or one it
    can't read), undo whether a revision kept the version it replaced, to put back, remove whether
    the review added it (apply.was_added), so it may be taken out again, and pdf the name
    its PDF downloads as, for a .docx when pdf is set ("" otherwise). The references
    document also has follows, the piece it is written from, which is the one to change, undo or
    remove."""
    names = set(packet_files(folder))
    found = []
    for piece, label in PIECE_LABELS.items():
        file = apply.piece_file(folder, piece)
        if file not in names:
            continue
        try:
            if not file.endswith(".docx"):
                text = (folder / file).read_text(encoding="utf-8")
            else:
                text = apply.docx_text(folder / file)
        except (OSError, ValueError):  # UnicodeDecodeError is a ValueError
            text = UNREADABLE
        page = None
        if file.endswith(".docx") and text != UNREADABLE:
            try:
                page = docx_page.read(folder / file)
            except ValueError:
                pass  # the text is the preview
        undo = apply.earlier_version(folder, piece) is not None
        remove = apply.was_added(folder, piece)
        pdf_name = pdf_file(file) if pdf and file.endswith(".docx") else ""
        found.append(
            {"piece": piece, "label": label, "file": file, "text": text, "page": page,
             "undo": undo, "remove": remove, "pdf": pdf_name}
        )  # fmt: skip
        if piece == apply.REFERENCES_DOC:
            found[-1]["follows"] = "references"
    return found


MORE_QUESTIONS = "More essay questions"


def _form_known(row: dict, field: str) -> bool:
    """Whether what a job's row says of field ("materials" or "essays") is what its application
    form asks: the form was read, or the person typed it in (not for the form at another apply
    link, which what they typed may predate)."""
    typed = field in (row.get("edited") or []) and not posting.apply_link(row)
    return bool(row.get("form_read")) or typed


def form_asks(row: dict) -> dict[str, bool]:
    """Whether a job's application form asks for a cover letter (letter; an optional one
    counts) and for essay answers (answers), as far as is known: True for one it may ask for,
    since a form nobody has read may ask for anything."""
    return {
        "letter": apply.letter_need(row.get("materials") or "") != "none"
        or not _form_known(row, "materials"),
        "answers": bool(row.get("essays")) or not _form_known(row, "essays"),
    }


def apply_offers(row: dict) -> dict[str, bool]:
    """Which APPLY_SWITCHES the Apply dialog shows for a job: those that could change what its
    form gets. A letter the form requires is written either way, so that is no choice."""
    required = apply.letter_need(row.get("materials") or "") == "required"
    asks = form_asks(row)
    return {
        "optional_letters": asks["letter"] and not (required and _form_known(row, "materials")),
        "essays": asks["answers"],
    }


def addable_pieces(pieces: list[dict], asks: dict[str, bool]) -> list[dict]:
    """The pieces a packet lacks that the review offers to add, should the application form
    ask for them too ({piece, label}, in order), from review_pieces, without those the form is
    known not to ask for (asks, form_asks), and for a packet with essay answers, more questions
    to draft after them ({..., "more": True})."""
    have = {p["piece"] for p in pieces}
    found = []
    for piece, label in PIECE_LABELS.items():
        if piece == apply.REFERENCES_DOC:  # written with the references, for a form that takes it
            continue
        if piece not in have:
            if not asks.get(piece, True):
                continue
            found.append({"piece": piece, "label": label})
        elif piece == "answers":
            found.append({"piece": piece, "label": MORE_QUESTIONS, "more": True})
    return found


FORM_UNREAD = (
    "Couldn't read the application form from the job's board: some forms can only be read in "
    "a browser. If it asks for something this packet lacks, pick it below."
)
FORM_UNREAD_BROWSER = (
    "Couldn't read the application form from the job's board. The AI can read it in a "
    "browser instead, which takes a few minutes; or, if it asks for something this packet "
    "lacks, pick it below."
)
NO_FORM_READER = (
    "This server can't read application forms. If the form asks for something this packet "
    "lacks, pick it below."
)


@dataclass
class BrowserForms:
    """The browser agent's reads of application forms its board can't serve (`job-pipeline
    read-form`, which the review queues as a run), one JSON file per job in folder: the
    account's runs folder, outside every packet, so no packet's agent can write one."""

    folder: Path
    args: list[str]  # the flags each read-form run gets after its id, --out and --headless

    def path(self, job_id: int) -> Path:
        return Path(self.folder) / f"{int(job_id)}.json"

    def fields(self, job_id: int, url: str = "") -> list[forms.Field] | None:
        """The job's last browser read, None when there is none (or it can't be read back), or
        when it was of another page than url, if given."""
        if url and agent_fill.read_url(self.path(job_id)) != url:
            return None
        return agent_fill.load_form(self.path(job_id))

    def recent(self, job_id: int, url: str) -> agent_fill.SavedRead | None:
        """The job's browser read of the form at url, if it is one a build uses (saved_read)."""
        return agent_fill.saved_read(self.path(job_id), url)

    def forget(self, job_id: int) -> None:
        """Drop the job's read: it is applied to through another link now."""
        self.path(job_id).unlink(missing_ok=True)

    def read_args(self, job_id: int) -> list[str]:
        """The command that reads the job's form and keeps it here."""
        out = str(self.path(job_id))
        return ["read-form", str(job_id), "--out", out, "--headless", *self.args]


def _one_line(text: str) -> str:
    return " ".join(str(text or "").split())


def _cut(text: str, limit: int) -> str:
    """text, or as much of it as fits in limit characters with "…" after it, cut between
    words where that keeps most of it."""
    if len(text) <= limit:
        return text
    head = text[: limit - 1]
    space = head.rfind(" ")
    if not text[limit - 1].isspace() and space > limit // 2:
        head = head[:space]
    return head.rstrip() + "…"


HELP = "Help text: "  # the line under a question that apply.essay_fields reads as its help


def _essay_block(field: forms.Field, limit: int | None = None) -> str:
    """One essay question as the add reads it (apply.essay_fields): the question, then its help
    text on a "Help text:" line, cut to fit in limit characters when given."""
    label, about = _one_line(field.label), _one_line(field.description)
    block = f"{label}\n{HELP}{about}" if about else label
    if limit is None or len(block) <= limit:
        return block
    room = limit - len(label) - 1 - len(HELP)
    return f"{label}\n{HELP}{_cut(about, room)}" if about and room >= 2 else _cut(label, limit)


def _fit_essays(essays: list[forms.Field]) -> tuple[str, list[forms.Field]]:
    """The essay questions to fill in for one add, blank lines between them, as many whole
    ones as fit in MAX_REQUEST characters (the first cut to fit should it alone run over),
    and the ones left over for a second pass."""
    blocks: list[str] = []
    for n, f in enumerate(essays):
        block = _essay_block(f)
        if len("\n\n".join([*blocks, block])) > MAX_REQUEST:
            if blocks:
                return "\n\n".join(blocks), essays[n:]
            block = _essay_block(f, MAX_REQUEST)
        blocks.append(block)
    return "\n\n".join(blocks), []


def _question_key(text: str) -> str:
    """A question compared loosely: case, spacing and punctuation aside."""
    return " ".join(re.findall(r"\w+", str(text or "").casefold()))


def _unanswered(essays: list[forms.Field], pieces: list[dict]) -> list[forms.Field] | None:
    """The essays the packet's answers.md doesn't answer yet (all of them for a packet with
    none), by its question headings; None when its text can't be compared."""
    answers = next((p for p in pieces if p["piece"] == "answers"), None)
    if answers is None:
        return essays
    text = answers.get("text")
    if not isinstance(text, str) or text == UNREADABLE:
        return None
    done = {_question_key(q) for q in apply.answered_questions(text)}
    return [f for f in essays if _question_key(f.label) not in done]


def _questions(n: int) -> str:
    return f"{n} essay question{'s' if n != 1 else ''}"


def form_check(fields: list[forms.Field] | None, pieces: list[dict]) -> dict:
    """What a fresh read of the application form says a packet lacks, for the review's add
    section: {read, materials, missing, rule, message}. missing is each piece the form asks
    for that pieces (review_pieces) lacks, in order, as {piece, label, why, details}: details
    pre-fills what the person sends to add it (the cover letter's help text, or the essay
    questions, each with its help text, as apply.essay_fields reads them back), never more
    than the add takes (MAX_REQUEST: the message names the questions left for a second pass).
    For a packet with essay answers, the required essays its answers.md doesn't answer yet
    are More essay questions ({..., "more": True}). rule is one on applicants using AI the
    form's questions state ("" for none), which the message shows. fields None: the form
    wasn't read."""
    if fields is None:
        return {"read": False, "materials": [], "missing": [], "rule": "", "message": FORM_UNREAD}
    materials = forms.summarize(fields).materials
    rule = apply.ai_rule("", [(f.label, f.description) for f in fields]) or ""
    have = {p["piece"] for p in pieces}
    missing = []
    if "Resume" in materials and "resume" not in have:
        missing.append({"piece": "resume", "why": "The form asks for a resume", "details": ""})
    letter = next((m for m in materials if m.startswith("Cover Letter")), None)
    if letter and "letter" not in have:
        about = [f.description for f in fields if forms.document(f) == "Cover Letter"]
        why = "The form asks for a cover letter" + letter.removeprefix("Cover Letter").lower()
        details = _cut("\n".join(_one_line(a) for a in about if a.strip()), MAX_REQUEST)
        missing.append({"piece": "letter", "why": why, "details": details})
    essays = [f for f in fields if forms.is_essay(f)]
    unanswered = _unanswered(essays, pieces)
    ask = unanswered or []
    more = "answers" in have
    left: list[forms.Field] = []
    if ask:
        details, left = _fit_essays(ask)
        why = f"The form asks {_questions(len(ask))}"
        if more:
            why += " your essay answers don't answer yet"
        extra = {"label": MORE_QUESTIONS, "more": True} if more else {}
        missing.append({"piece": "answers", **extra, "why": why, "details": details})
    asked = [f for f in fields if forms.asks_references(f)]
    if asked and "references" not in have:
        details = _cut("\n\n".join(_essay_block(f) for f in asked), MAX_REQUEST)
        why = "The form asks for references"
        missing.append({"piece": "references", "why": why, "details": details})
    if missing:
        message = "The form asks for what's picked below: check it, then have the AI write it."
    else:
        message = "The form doesn't ask for anything this packet lacks."
    if left:
        now, rest = len(ask) - len(left), len(left)
        named = ", ".join(f'"{_one_line(f.label)}"' for f in left)
        message += (
            " That's more than one add takes: add "
            + (f"these {now}" if now != 1 else "this one")
            + " first, then check the form again for the other "
            + (str(rest) if rest != 1 else "one")
            + f" ({named})."
        )
    if more and essays and unanswered == []:
        n = len(essays)
        message += " Your essay answers already answer " + (
            f"all {n} of its essay questions." if n != 1 else "its essay question."
        )
    if rule:
        message += f" Also, {apply.rule_note(rule)}"
    return {
        "read": True,
        "materials": materials,
        "missing": [{"label": PIECE_LABELS[m["piece"]], **m} for m in missing],
        "rule": rule,
        "message": message,
    }


def pdf_file(docx: str) -> str:
    """The name a packet .docx's PDF downloads as."""
    return f"{Path(docx).stem}.pdf"


def packet_checks(row: Mapping, folder: Path) -> list[str]:
    """review_checks, led by the job's recorded rule on applicants using AI when notes.md
    doesn't show it (one found since the build, say)."""
    checks = review_checks(folder)
    rule = row.get("ai_rule")
    return (
        [apply.rule_note(rule), *checks] if rule and not any(rule in c for c in checks) else checks
    )


def review_checks(folder: Path) -> list[str]:
    """What notes.md's "Review before you submit" lists, one item each; [] for none."""
    try:
        notes = apply.read_plain(Path(folder) / apply.NOTES)
    except (OSError, ValueError):
        return []
    _, found, rest = notes.partition("## Review before you submit\n")
    if not found:
        return []
    section = rest.split("\n## ", 1)[0]
    return [line[2:].strip() for line in section.splitlines() if line.startswith("- ")]


# --- the account's own data, to take away ---


def _packet_folders(applications: Path) -> list[Path]:
    """The account's packet folders, by name: no links, Windows' junctions included (is_symlink
    misses those), and no dot folders."""
    packets = Path(applications)
    folders = sorted(packets.iterdir(), key=lambda p: p.name) if packets.is_dir() else []
    return [
        f
        for f in folders
        if f.is_dir() and not (f.is_symlink() or f.is_junction() or f.name.startswith("."))
    ]


def has_account_data(
    rows: list[dict], survey_folder: Path, applications: Path, removed: Sequence[dict] = ()
) -> bool:
    """Whether account_archive would hold anything of the account's own: a job (one it
    removed counts too), a saved survey file or a packet file. A new account has nothing to
    download yet."""
    return (
        bool(rows)
        or bool(removed)
        or bool(own_files(survey_folder))
        or any(own_files(folder) for folder in _packet_folders(applications))
    )


def _pack(zf: zipfile.ZipFile, path: Path, name: str) -> None:
    """Add path to zf as name, whatever its date and name, which ZipFile.write refuses when a zip
    can't hold them: a date outside 1980-2107 becomes the nearest one it can (1980 for one this
    system can't read at all), and a part of the name that isn't valid Unicode its code, as in
    caf%DCE9.docx."""
    name = re.sub("[\ud800-\udfff]", lambda m: f"%{ord(m[0]):X}", name)
    try:
        info = zipfile.ZipInfo.from_file(path, name, strict_timestamps=False)
    except (OSError, OverflowError, ValueError):  # Windows can't read a date before 1970
        info = zipfile.ZipInfo(name)
        info.file_size = path.stat().st_size  # so zf.open knows a file too large for a plain zip
    info.compress_type = zf.compression
    with path.open("rb") as src, zf.open(info, "w") as dest:
        shutil.copyfileobj(src, dest)


def account_archive(
    rows: list[dict],
    prefs: Prefs,
    survey_folder: Path,
    applications: Path,
    out: BinaryIO,
    removed: Sequence[dict] = (),
) -> None:
    """Write to out a zip of one account's data: jobs.xlsx (its jobs in the order it dragged
    them into, else best first, as `export` writes them), removed-jobs.xlsx (the jobs it
    removed, best first, when there are any), survey/ (its answers.json and uploads) and
    packets/<folder>/ (each packet's files). out is a file, so an account with many packets
    isn't held in memory."""
    with (
        tempfile.TemporaryDirectory() as tmp,
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf,
    ):
        # Each sheet is read through the retry, as every file export replaces is: zf.write opens
        # it before it writes anything to the zip, so a refused open is safe to try again.
        sheet = Path(tmp) / "jobs.xlsx"
        xlsx_io.export(rank.in_your_order(rank.rank_rows(rows, prefs)), sheet, prefs)
        file_retry.retrying(lambda: zf.write(sheet, "jobs.xlsx"))
        if removed:
            gone = Path(tmp) / "removed-jobs.xlsx"
            xlsx_io.export(rank.rank_rows(list(removed), prefs), gone, prefs)
            file_retry.retrying(lambda: zf.write(gone, "removed-jobs.xlsx"))
        for path in own_files(survey_folder):
            _pack(zf, path, f"survey/{path.name}")
        for folder in _packet_folders(applications):
            for path in own_files(folder):
                _pack(zf, path, f"packets/{folder.name}/{path.name}")


# --- the account's own AI, as its Profile shows it ---

AI_CONNECT_PARAM = "ai_connect"  # on the page's link a provider's sign-in comes back to


CLAUDE_TYPED = 2000  # characters of one line typed into the Claude sign-in terminal


def ai_provider(
    provider: accounts.Provider,
    connected: bool,
    cred: accounts.Credential,
    *,
    active: bool = False,
    cap: dict | None = None,
) -> dict:
    """One provider an account may connect, for the page: how ("oauth" a redirect, "device" a
    code typed at the provider, "terminal" its CLI's own sign-in, "key" a pasted key), where to
    get a key, what it opens here, whether it is connected, and the monthly cap on it (None: a
    plan, which has no per-call price). Never its key."""
    methods = [provider.signin] if provider.signin and cred.can_sign_in(provider.id) else []
    unavailable = ""
    if provider.signin == "terminal" and cred.claude is not None:
        unavailable = cred.claude.unavailable()
    elif provider.signin == "terminal":
        unavailable = "This server can't sign in to Claude"
    no_agent = accounts.no_agent(provider.id) if provider.agent else ""
    note = provider.note
    if no_agent:
        note += f" This server can't build packets with it: {no_agent}."
    return {
        "id": provider.id,
        "label": provider.label,
        "connected": connected,
        "active": active,
        "methods": methods + (["key"] if provider.pasted else []) if cred.can_save() else [],
        "unavailable": unavailable,
        "key_url": provider.key_url,
        "placeholder": provider.placeholder,
        "packets": provider.agent and not no_agent,  # signs in the agent that builds packets
        "web": provider.web,  # searches the web: company suggestions and site scans
        "note": note,
        "cap": cap,
    }


# --- apply runs: what the Apply buttons start, one `job-pipeline apply` process at a time ---

Launch = Callable[[list[str], Path], int]  # (job-pipeline arguments, log file) -> exit code
LOG_TAIL = 64_000  # characters of a scan's output the page shows
# What the page is told when a file can't be read or written: the error itself, which names
# the server's folders, goes to the server log only.
FILE_TROUBLE = "the server couldn't read or write your files"
SERVER_TROUBLE = "something went wrong on the server: try again"  # any error nobody expected
RUN_FIELDS = ("id", "ids", "what", "state", "code", "error", "started", "ended")  # as shown
# a packet build, a revision of one of its documents, or a browser read of its application form
RUN_KINDS = ("apply", "revise", "form")
BUILDS = ("apply", "revise")  # the runs that write a packet's documents


class Conflict(Exception):
    """A job asked for again while a run for it is still queued or building."""


class OverLimit(Exception):
    """An apply run that would take the account past its packets for the day, or an apply or
    revise run while its own AI key is over its spending cap (Runs over_cap)."""


class NotWaiting(Exception):
    """Answers for a run that isn't waiting for that round of questions (or no such run)."""


class Slots:
    """The agent processes the server runs at once, across every account: at most limit, and
    the rest wait, still queued, in the order they asked. Every account's runs share the one
    claude or copilot login and its plan's rate limits, and the machine."""

    def __init__(self, limit: int = 1):
        if limit < 1:
            raise ValueError("the server must allow at least one run at a time")
        self.limit = limit
        self._lock = threading.Condition()
        self._running = 0
        self._waiting: deque[object] = deque()

    @contextmanager
    def hold(self) -> Iterator[None]:
        """Wait for this run's turn and a free slot, and keep it while the block runs."""
        self.acquire()
        try:
            yield
        finally:
            self.release()

    def acquire(self, give_up: threading.Event | None = None) -> bool:
        """Wait, behind every run that asked before, for a free slot and take it: True. False,
        without one, once give_up is set (the run that wanted it ended), and the next in line
        moves up."""
        ticket = object()
        with self._lock:
            self._waiting.append(ticket)
            while not (self._waiting[0] is ticket and self._running < self.limit):
                if give_up is not None and give_up.is_set():
                    self._waiting.remove(ticket)
                    self._lock.notify_all()
                    return False
                self._lock.wait(None if give_up is None else 0.05)
            self._waiting.popleft()
            self._running += 1
            self._lock.notify_all()  # the next in line may fit too
        return True

    def release(self) -> None:
        """Give back a slot acquire took."""
        with self._lock:
            self._running -= 1
            self._lock.notify_all()


class _Lent:
    """A Runs run's server slot, lent out while its process waits for the person's answers
    (progress.py): it watches the run's progress folder every poll seconds, frees the slot when
    the run shows "waiting", and once the run wants one again ("slot") takes a turn for it
    behind the runs already waiting and grants it. Without slots it grants at once.

    A second thread counts up a beat in the run's slot file every beat seconds, also while the
    watcher is queued for a slot: a run waiting for its grant that sees no new beat knows this
    server stopped."""

    def __init__(
        self, slots: Slots | None, folder: Path, poll: float, beat: float = progress.BEAT_EVERY
    ):
        self.slots = slots
        self.folder = folder
        self.poll = poll
        self.beat = beat
        self.held = slots is not None  # the run starts holding the slot it waited for
        self.granted = 0
        self._beats = 0
        self._publish = threading.Lock()  # the slot file has these two threads as writers
        self._done = threading.Event()
        progress.lend(folder)
        self._watcher = threading.Thread(target=self._watch, name="ui-run-slot", daemon=True)
        self._beater = threading.Thread(target=self._beat, name="ui-run-beat", daemon=True)
        self._watcher.start()
        self._beater.start()

    def _write(self, granted: int, beats: int) -> None:
        progress.grant(self.folder, granted, beats)

    def _beat(self) -> None:
        while not self._done.wait(self.beat):
            with self._publish:
                try:
                    self._write(self.granted, self._beats + 1)
                except OSError:  # the next beat tries again
                    logging.getLogger(__name__).warning("couldn't write a run's heartbeat")
                    continue
                self._beats += 1

    def _watch(self) -> None:
        while not self._done.wait(self.poll):
            status = progress.read(self.folder)
            state, ask = status.get("state"), status.get("ask")
            if state == "waiting" and self.held:
                self.slots.release()
                self.held = False
            elif state == "slot" and isinstance(ask, int) and ask > self.granted:
                if not self.held and self.slots is not None:
                    if not self.slots.acquire(give_up=self._done):
                        return
                    self.held = True
                with self._publish:
                    try:
                        self._write(ask, self._beats)
                    except OSError:  # tried again at the next poll
                        logging.getLogger(__name__).warning("couldn't grant a run its slot")
                        continue
                    self.granted = ask

    def end(self) -> None:
        """The run's process ended: stop watching and give back the slot if it holds one."""
        self._done.set()
        self._watcher.join()
        self._beater.join()
        if self.held:
            self.slots.release()
            self.held = False


@contextmanager
def _no_limit() -> Iterator[None]:
    yield


@dataclass(frozen=True)
class DailyCaps:
    """The packets each account may start building per day: a cap for every account, and
    caps of their own for some (by sign-in email or service token name, any case). None: no
    cap."""

    default: int | None = None
    accounts: dict[str, int] = field(default_factory=dict)

    def for_account(self, account: str) -> int | None:
        return self.accounts.get(account.strip().lower(), self.default)

    @classmethod
    def parse(cls, text: str, name: str) -> DailyCaps:
        """A cap list such as "10,friend@example.com=3": at most one bare whole number of at
        least 1 for every account, and account=N (0 or more) for an account's own. ValueError,
        naming the setting, for anything else."""
        hint = (
            f"{name} must be a whole number of at least 1, or a list like 10,friend@example.com=3"
        )
        default, own = None, {}
        if not text.strip():
            return cls()
        for part in (p.strip() for p in text.split(",")):
            account, sep, value = part.rpartition("=")
            account = account.strip().lower()
            value = value.strip()
            if not (value.isascii() and value.isdigit()) or (sep and not account):
                raise ValueError(f"{hint}, not {part!r}")
            if not sep:
                if default is not None or int(value) < 1:
                    raise ValueError(
                        f"{hint} (one cap for every account, at least 1), not {text!r}"
                    )
                default = int(value)
            elif account in own:
                raise ValueError(f"{name} gives {account} two caps")
            else:
                own[account] = int(value)
        return cls(default, own)


@dataclass
class Usage:
    """Where one account's runs are written down: the server's shared ledger (ai_usage.py)
    under the account's name, with its optional cap on packets started per day."""

    ledger: ai_usage.Ledger
    account: str
    daily_jobs: int | None = None  # None: no cap

    def started(self, what: str, **fields) -> float:
        """Record a run's start; returns when it was."""
        return self._record(what, "start", fields)

    def ended(self, what: str, started: float | None, code: int | None) -> None:
        self._record(what, "end", {"started": started, "code": code})

    def _record(self, what: str, event: str, fields: dict) -> float:
        try:
            return self.ledger.run(self.account, what, event, **fields)["t"]
        except OSError as e:  # the run goes on; only its record is missing
            logging.getLogger(__name__).warning("couldn't record a %s run: %s", what, e)
            return self.ledger.clock()

    def jobs_today(self) -> int:
        """The packets the account's apply runs started since local midnight."""
        now = datetime.fromtimestamp(self.ledger.clock())
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        starts = self.ledger.runs_started(self.account, "apply", midnight)
        return sum(len(e.get("jobs") or []) for e in starts)

    def check(self, asked: int, queued: int) -> None:
        """OverLimit when asked more packets, with queued already waiting, pass today's cap."""
        cap = self.daily_jobs
        if cap is None:
            return
        left = max(0, cap - self.jobs_today() - queued)
        if asked <= left:
            return
        packets = "application packet" if cap == 1 else "application packets"
        if not cap:
            raise OverLimit("Your account can't build application packets on this server")
        if not left:
            raise OverLimit(
                f"Your account has used today's {cap} {packets}: Apply works again tomorrow"
            )
        more = "application packet" if left == 1 else "application packets"
        raise OverLimit(
            f"Only {left} more {more} can be built today (your limit is {cap} a day): "
            f"pick fewer jobs, or the rest tomorrow"
        )


def launch(
    args: list[str], log: Path, cwd: Path | None = None, environ: dict[str, str] | None = None
) -> int:
    """Run `job-pipeline <args>` as its own process, with no input and its output to log, the
    same as typing the command; returns its exit code. A file, never a pipe: a process the
    agent leaves behind could hold a pipe open forever."""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    if environ:
        env.update(environ)
    env.update(service_tokens.BLANK)
    argv = [sys.executable, "-m", "job_pipeline.cli", *args]
    with log.open("wb") as out:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT
        )
        return proc.wait()


class Runs:
    """The apply runs an account's page started, oldest first: packet builds, revisions of a
    packet's documents, and browser reads of a job's application form (`read-form`). They
    run one at a time in the order asked, as `job-pipeline apply` builds packets: each takes
    minutes and its own agent session. With slots, a run also
    waits, queued, for one of the server's slots, and gives it back while it waits for the
    person's answers (_Lent); with usage, each run's start and end are recorded and its daily
    cap on packets is kept; with over_cap, no apply or revise run is queued while it says why
    the account's own key may spend no more (agent_spend.AgentSpend.blocked), the check the
    run itself makes before each job.

    Each run reports what it is doing to a folder of its own beside its log (`--progress`,
    progress.py), which its view shows: the job and step it is on, each job's result, and the
    questions its agent asks the person, which answer() passes back while it waits."""

    def __init__(
        self,
        launch: Launch,
        log_dir: Path,
        slots: Slots | None = None,
        usage: Usage | None = None,
        poll: float = 0.5,
        beat: float = progress.BEAT_EVERY,
        over_cap: Callable[[], str] | None = None,
    ):
        self._launch = launch
        self._log_dir = Path(log_dir)
        self.slots = slots
        self.usage = usage
        self.over_cap = over_cap
        self.poll = poll  # seconds between looks at a running run's progress, for its slot
        self.beat = beat  # seconds between its heartbeats to a run lent its slot
        # Called in a thread of its own with a run's job ids once it ends well, after its slot
        # is back and its result is shown: it never holds up a run. Workspace sets it.
        self.after_build: Callable[[list[int]], None] | None = None
        self._lock = threading.Condition()
        self._runs: list[dict] = []
        self._queue: queue.Queue[dict] = queue.Queue()
        self._worker: threading.Thread | None = None

    def submit(
        self,
        ids: list[int],
        args: list[str],
        what: str = "apply",
        first: Sequence[list[str]] = (),
    ) -> dict:
        """Queue one run of `job-pipeline <args>` for these job ids: what is "apply" (a packet
        build, which counts toward the daily cap), "revise" or "form" (a browser read).
        first: commands the same run goes through before that one, whatever becomes of them
        (the browser reads of the forms a build then prepares for).
        Conflict when one of them is queued or building already; OverLimit when they would
        pass the account's daily cap, or an apply or revise run while its own AI key is over
        its spending cap (over_cap)."""
        if what not in RUN_KINDS:
            raise ValueError(f"unknown run kind {what!r}")
        if what in BUILDS and self.over_cap is not None and (why := self.over_cap()):
            raise OverLimit(why[:1].upper() + why[1:])
        with self._lock:
            busy = sorted(set(ids) & self._active())
            if busy:
                which = ", ".join(f"#{i}" for i in busy)
                verb = "is" if len(busy) == 1 else "are"
                raise Conflict(f"{which} {verb} already queued or building")
            if self.usage is not None and what == "apply":
                queued = sum(
                    len(r["ids"])
                    for r in self._runs
                    if r["state"] == "queued" and r["what"] == "apply"
                )
                self.usage.check(len(ids), queued)
            run = {
                "id": len(self._runs) + 1,
                "ids": list(ids),
                "what": what,
                "args": list(args),
                "first": [list(a) for a in first],
                "reading": False,  # whether it is on one of those
                "unread": {},  # job id -> why its form couldn't be read, from the first ones
                "state": "queued",  # queued | running | done | failed
                "code": None,
                "error": "",
                "started": None,
                "ended": None,
                "log": None,
                "progress": None,  # its --progress folder, once it starts
            }
            self._runs.append(run)
            self._queue.put(run)
            if self._worker is None:
                self._worker = threading.Thread(target=self._work, name="ui-runs", daemon=True)
                self._worker.start()
            return self._view(run)

    def active_ids(self) -> set[int]:
        """The job ids of runs queued or building."""
        with self._lock:
            return self._active()

    def _active(self) -> set[int]:
        return {i for r in self._runs if r["state"] in ("queued", "running") for i in r["ids"]}

    def snapshot(self) -> list[dict]:
        """Every run, newest first, with what it is doing."""
        with self._lock:
            return [self._view(r) for r in reversed(self._runs)]

    def answer(self, run_id: int, ask: int, answers: list[str] | None) -> dict:
        """Hand a waiting run the person's answers to its question round ask (None: they
        skipped them); its view. NotWaiting when that run isn't waiting for that round."""
        with self._lock:
            run = next((r for r in self._runs if r["id"] == run_id), None)
            status = self._status(run) if run is not None else {}
            if run is None or status.get("state") != "waiting" or status.get("ask") != ask:
                raise NotWaiting(f"run #{run_id} isn't waiting for those answers")
            progress.answer(run["progress"], ask, answers)
            return self._view(run)

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Wait until no run is queued or building; False if timeout passed first."""
        with self._lock:
            return self._lock.wait_for(lambda: not self._active(), timeout)

    def _work(self) -> None:
        while True:
            run = self._queue.get()
            if self.slots:
                self.slots.acquire()
            self._run(run)

    def _run(self, run: dict) -> None:
        """Run it, holding the slot acquired for it except while it waits for answers."""
        stamp = f"{datetime.now():%Y%m%d-%H%M%S}-run{run['id']}"
        log = self._log_dir / f"{stamp}.log"
        folder = self._log_dir / stamp  # where it reports what it is doing (progress.py)
        what = run["what"]
        with self._lock:  # recorded as it leaves the queue, so the daily cap counts it once
            run |= {"state": "running", "started": time.time(), "log": log, "progress": folder}
            logged = self.usage.started(what, jobs=run["ids"]) if self.usage else None
        code, error, lent = None, "", None
        try:
            self._log_dir.mkdir(parents=True, exist_ok=True)
            lent = _Lent(self.slots, folder, self.poll, self.beat)
            for n, args in enumerate(run["first"], start=1):
                self._read_first(run, args, self._log_dir / f"{stamp}-form{n}")
            code = self._launch([*run["args"], "--progress", str(folder)], log)
        except central_ai.ProfileUnreachable as e:  # nothing started: not on the server's AI
            error = str(e)
        except Exception:  # noqa: BLE001 - the server keeps going; the reason goes to its log
            logging.getLogger(__name__).exception("couldn't start %s run %s", what, run["id"])
            error = "couldn't run job-pipeline"
        finally:
            if lent is not None:
                lent.end()
            elif self.slots:
                self.slots.release()
        if self.usage:
            self.usage.ended(what, logged, code)
        with self._lock:
            state = "done" if code == 0 else "failed"
            run |= {"state": state, "code": code, "error": error, "ended": time.time()}
            self._lock.notify_all()
        if state == "done" and what in BUILDS and self.after_build is not None:
            _in_thread(lambda: self._after(self.after_build, list(run["ids"])))

    def _read_first(self, run: dict, args: list[str], folder: Path) -> None:
        """One of the run's first commands, which reports to a folder of its own: its step
        shows as the run's, but its result isn't the job's, so only a failure is kept
        (unread). The build after it goes ahead either way."""
        after = run["progress"]
        with self._lock:
            run |= {"progress": folder, "reading": True}
        try:
            code = self._launch([*args, "--progress", str(folder)], folder.with_suffix(".log"))
        finally:
            results = progress.read(folder).get("results")
            with self._lock:
                run |= {"progress": after, "reading": False, "status": {}}
        if code == 0:
            return
        results = results if isinstance(results, dict) else {}
        why = {
            k: str(v.get("message") or "")
            for k, v in results.items()
            if isinstance(v, dict) and v.get("state") == "failed"
        }
        with self._lock:
            run["unread"] |= why or {args[1]: "the browser agent stopped before it finished"}

    @staticmethod
    def _after(hook: Callable[[list[int]], None], ids: list[int]) -> None:
        try:
            hook(ids)
        except Exception:  # noqa: BLE001 - nothing waits on it: the reason goes to the log
            logging.getLogger(__name__).exception("couldn't pre-render the packets' PDFs")

    @staticmethod
    def _status(run: dict) -> dict:
        """What a running run last reported (progress.read); {} for one not running. A read
        that finds nothing (on Windows, the moment the run replaces the file) keeps the last
        one, so a run waiting for answers doesn't flicker to running."""
        if run["state"] != "running" or run["progress"] is None:
            return {}
        found = progress.read(run["progress"])
        if found:
            run["status"] = found
        return run.get("status") or {}

    def _view(self, run: dict) -> dict:
        """The run as the page sees it: never its command line, log or folders. A running run
        waiting for the person's answers shows as "waiting", with its questions; each job's
        result says why it failed, with no server path in it."""
        view = {k: run[k] for k in RUN_FIELDS}
        status = self._status(run)
        found = progress.read(run["progress"]) if run["progress"] is not None else {}
        found = found or run.get("status") or {}
        waiting = status.get("state") == "waiting"
        if waiting:
            view["state"] = "waiting"
        results = None if run["reading"] else found.get("results")
        job = status.get("job")
        view |= {
            "job": job if isinstance(job, int) and not isinstance(job, bool) else None,
            "step": str(status.get("step") or ""),
            "ask": status.get("ask", 0) if waiting else 0,
            "kind": str(status.get("kind") or "") if waiting else "",
            "questions": [str(q) for q in status.get("questions") or []] if waiting else [],
            "results": {
                str(k): {
                    "state": str(v.get("state") or ""),
                    "message": redact.paths(str(v.get("message") or "")),
                }
                for k, v in (results.items() if isinstance(results, dict) else ())
                if isinstance(v, dict)
            },
        }
        if run["unread"]:  # why a job's packet was built without a read of its form
            view["unread"] = {k: redact.paths(v) for k, v in run["unread"].items()}
        return view


# --- the scan run: `job-pipeline scan` triggered from the Companies tab ---

SCAN_OUTCOMES = ("done", "skipped", "failed")  # a company's state in `scan --summary`


def scan_summary(path: Path) -> dict | None:
    """What a scan's --summary file says, as the page shows it: how many companies were
    scanned, skipped (no job board) and failed, and each one's outcome (name, state, jobs,
    source, message without server paths, left_out: the jobs it left out for their link, as
    survey.left_out keeps them, was_removed: the ids of the matches it skipped because the
    person removed them) in the order scanned. None when the file is missing or can't be read;
    a company row that isn't one is left out."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    rows = data.get("companies") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return None
    companies = []
    for row in rows:
        name = str(row.get("name") or "").strip() if isinstance(row, dict) else ""
        if not name or row.get("state") not in SCAN_OUTCOMES:
            continue
        jobs = row.get("jobs")
        companies.append({
            "name": name,
            "state": row["state"],
            "jobs": jobs if isinstance(jobs, int) and not isinstance(jobs, bool) else None,
            "source": str(row["source"]) if row.get("source") else None,
            "message": redact.paths(str(row.get("message") or "")),
            "left_out": survey.left_out(row.get("left_out")),
            "was_removed": survey.was_removed(row.get("was_removed")),
        })  # fmt: skip
    states = Counter(c["state"] for c in companies)
    return {"scanned": states["done"], "skipped": states["skipped"], "failed": states["failed"],
            "companies": companies}  # fmt: skip


class ScanRun:
    """A single background scan kicked off from the UI.  One at a time: a queued or running
    scan must finish before a new one starts.  With slots it waits, queued, for one of the
    server's slots; with usage its start and end are recorded.  The UI polls /api/scan (GET)
    for progress.  The scan writes how each company went to a summary file next to its log
    (`scan --summary`): the view's summary, and on_done(company, outcome) is told each one, as
    CompanyScans tells it.  A scan that saved some companies while others failed is done (its
    summary says which failed); one that scanned none and had an error has failed."""

    def __init__(
        self,
        launch: Launch,
        log_dir: Path,
        base_args: list[str],
        slots: Slots | None = None,
        usage: Usage | None = None,
        on_done: Callable[[str, dict], object] | None = None,
    ):
        self._launch = launch
        self._log_dir = Path(log_dir)
        self._base_args = list(base_args)
        self.slots = slots
        self.usage = usage
        self._on_done = on_done
        self._lock = threading.Condition()
        self._run: dict | None = None

    def _busy(self) -> bool:
        return self._run is not None and self._run["state"] in ("queued", "running")

    def start(self, companies: list[str]) -> dict:
        """Queue a selected-company scan. Return its current view if one is already queued or
        running."""
        with self._lock:
            if self._busy():
                return self._view()
            log = self._log_dir / f"{datetime.now():%Y%m%d-%H%M%S}-scan.log"
            self._run = {
                "state": "queued",
                "companies": list(companies),
                "started": None,
                "ended": None,
                "code": None,
                "error": "",
                "log": log,
                "summary": None,
            }
            summary = log.with_name(f"{log.stem}.summary.json")
            args = [*self._base_args, "--summary", str(summary), "--only", *companies]
            worker = threading.Thread(
                target=self._work, args=(self._run, args, log, summary), name="ui-scan",
                daemon=True,
            )  # fmt: skip
            worker.start()
            return self._view()

    def _work(self, run: dict, args: list[str], log: Path, summary: Path) -> None:
        with self.slots.hold() if self.slots else _no_limit():
            self._scan(run, args, log, summary)

    def _scan(self, run: dict, args: list[str], log: Path, summary_file: Path) -> None:
        with self._lock:
            run |= {"state": "running", "started": time.time()}
        logged = self.usage.started("scan", companies=run["companies"]) if self.usage else None
        code, error = None, ""
        try:
            self._log_dir.mkdir(parents=True, exist_ok=True)
            summary_file.unlink(missing_ok=True)  # never an earlier scan's
            code = self._launch(args, log)
        except central_ai.ProfileUnreachable as e:  # nothing started: not on the server's AI
            error = str(e)
        except Exception:  # noqa: BLE001 - the reason goes to the server log
            logging.getLogger(__name__).exception("couldn't start scan")
            error = "couldn't run scan"
        if self.usage:
            self.usage.ended("scan", logged, code)
        summary = scan_summary(summary_file) if not error else None
        for company in (summary or {}).get("companies", []) if self._on_done else ():
            survey.done_with(self._on_done, company["name"], company)
        finished = code == 0 or bool(summary and summary["scanned"])
        with self._lock:
            run |= {
                "state": "done" if finished else "failed",
                "code": code,
                "error": error,
                "ended": time.time(),
                "summary": summary,
            }
            self._lock.notify_all()

    def _view(self) -> dict:
        if self._run is None:
            return {"state": "idle"}
        keys = ("state", "companies", "started", "ended", "code", "error", "summary")
        v = {k: self._run[k] for k in keys}
        try:
            v["output"] = Path(self._run["log"]).read_text(encoding="utf-8", errors="replace")[
                -LOG_TAIL:
            ]
        except OSError:
            v["output"] = self._run.get("error", "")
        return v

    def snapshot(self) -> dict:
        with self._lock:
            return self._view()

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Wait for the current scan to finish; useful to the local-server tests."""
        with self._lock:
            return self._lock.wait_for(lambda: not self._busy(), timeout)


# --- the Companies tab: rescans of one company at a time, and each company as listed ---


RESCANS_FILE = "rescans.json"  # the unfinished ones, in the account's folder


class CompanyScans:
    """The rescans an account's Companies tab asked for, one company at a time in the order
    asked. Each pulls the company's jobs as the setup survey's pull does (fetch: finds its job
    board when none is on file, scans it and saves the matches). With slots each waits, queued,
    for one of the server's slots; with usage each is recorded as a scan run; on_done(company,
    outcome) is told how each went. keep_only drops the queued ones no longer wanted. saved is
    the file the unfinished ones are kept in, so that resume() carries on with them after the
    server restarts; it is gone once none is left. None: a restart forgets them."""

    def __init__(
        self,
        fetch: survey.Fetch,
        slots: Slots | None = None,
        usage: Usage | None = None,
        on_done: Callable[[str, dict], object] | None = None,
        saved: Path | None = None,
    ):
        self._fetch = fetch
        self._saved = saved
        self.slots = slots
        self.usage = usage
        self._on_done = on_done
        self._lock = threading.Condition()
        self._states: dict[str, str] = {}  # norm(company) -> "queued" | "running"
        self._queue: deque[str] = deque()
        self._scanning: str | None = None  # the company being scanned, as it was named
        self._worker: threading.Thread | None = None

    def submit(self, names: list[str]) -> list[str]:
        """Queue a rescan of each company not already queued or scanning; the names queued."""
        queued = []
        with self._lock:
            for name in names:
                key = norm(name)
                if key and key not in self._states:
                    self._states[key] = "queued"
                    self._queue.append(name)
                    queued.append(name)
            if queued:
                self._save()
            if queued and self._worker is None:
                self._worker = threading.Thread(target=self._work, name="ui-rescan", daemon=True)
                self._worker.start()
            self._lock.notify_all()
        return queued

    def resume(self, wanted: Callable[[str], bool]) -> list[str]:
        """Queue again the rescans a stopped server left unfinished, the one it was on first,
        leaving out any company no longer wanted; the names queued."""
        return self.submit([name for name in self._left() if wanted(name)])

    def _save(self) -> None:
        """Keep the unfinished rescans, or drop their file once there are none. They still run
        without it, so a failure is only logged. Call it holding the lock."""
        if self._saved is None:
            return
        names = [*([self._scanning] if self._scanning is not None else []), *self._queue]
        try:
            if names:
                data = json.dumps({"companies": names}, ensure_ascii=False).encode("utf-8")
                survey._write_atomic(self._saved, data)
            else:
                file_retry.retrying(lambda: self._saved.unlink(missing_ok=True))
        except OSError:
            logging.getLogger(__name__).exception("couldn't save the unfinished rescans")

    def _left(self) -> list[str]:
        """The unfinished rescans in the file; none when there is no file or it can't be used."""
        if self._saved is None or not self._saved.exists():
            return []
        try:
            survey._check_cleanable(self._saved)
            data = json.loads(file_retry.retrying(lambda: self._saved.read_text(encoding="utf-8")))
            return [name for name in data["companies"] if isinstance(name, str)]
        except (OSError, survey.OnboardingError, ValueError, TypeError, KeyError, RecursionError):
            logging.getLogger(__name__).exception("couldn't read the unfinished rescans")
            return []

    def keep_only(self, wanted: Callable[[], Iterable[str]]) -> None:
        """Drop each queued company that isn't among wanted() (the ticked ones). It is asked
        with the queue held, so a company ticked and queued meanwhile is never dropped by an
        older list. The one being scanned carries on."""
        with self._lock:
            if not self._queue:
                return
            keys = {norm(name) for name in wanted()}
            for name in [n for n in self._queue if norm(n) not in keys]:
                self._queue.remove(name)
                self._states.pop(norm(name), None)
            self._save()
            self._lock.notify_all()

    def states(self) -> dict[str, str]:
        """The companies queued or scanning, by db.norm of their name."""
        with self._lock:
            return dict(self._states)

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Wait until no company is queued or scanning; False if timeout passed first."""
        with self._lock:
            return self._lock.wait_for(lambda: not self._states, timeout)

    def _work(self) -> None:
        while True:
            with self._lock:
                self._lock.wait_for(lambda: self._queue)
            with self.slots.hold() if self.slots else _no_limit():
                with self._lock:  # taken only now: one may be dropped while waiting for the slot
                    if not self._queue:
                        continue
                    name = self._queue.popleft()
                    self._states[norm(name)] = "running"
                    self._scanning = name
                self._scan(name)

    def _scan(self, name: str) -> None:
        logged = self.usage.started("scan", companies=[name]) if self.usage else None
        result = survey.fetch_once(self._fetch, name)
        if self.usage:
            self.usage.ended("scan", logged, 1 if result["state"] == "failed" else 0)
        if self._on_done is not None:
            survey.done_with(self._on_done, name, result)
        with self._lock:  # after on_done, so a restart in between doesn't lose its record
            self._states.pop(norm(name), None)
            self._scanning = None
            self._save()
            self._lock.notify_all()


class DiscoveryRun:
    """One account's aggregator-assisted discovery run via discovery.py.

    Only one discovery run runs at a time per account; starting while queued or running returns
    the active run's view. Resolved canonical jobs are saved into the account's JobDB, while
    unresolved aggregator-only hits are discarded. Errors always have server paths redacted.
    """

    def __init__(
        self,
        open_db: Callable[..., JobDB],
        prefs: Callable[[], Prefs],
        onboarding: survey.Onboarding,
        *,
        sources: Callable[[], Mapping[str, Mapping]] | None = None,
        adapters: Callable[[], Sequence[discovery.AggregatorAdapter] | None] | None = None,
        fetch_page: Callable[[], Callable[[str], str] | None] | None = None,
        slots: Slots | None = None,
        usage: Usage | None = None,
        backups: Callable[[], Path | None] | None = None,
        clock: Callable[[], float] = time.time,
        ai: Callable[[], object] | None = None,
    ):
        # The account's own AI (llm.user_backend, through Workspace.own_ai_backend), which
        # raises llm.AISetupRequired when it has none; None: discovery has no AI step.
        self._ai = ai
        self._open_db = open_db
        self._prefs = prefs
        self._onboarding = onboarding
        self._sources = sources
        self._adapters = adapters
        self._fetch_page = fetch_page
        self.slots = slots
        self.usage = usage
        self._backups = backups
        self._clock = clock
        self._lock = threading.Condition()
        self._run: dict | None = None

    def _busy(self) -> bool:
        return self._run is not None and self._run["state"] in ("queued", "running")

    def start(self, extra_queries: list[str] | None = None, *, filter_prefs: bool = False) -> dict:
        """Queue an online discovery run; returns the current run if one is already active.
        llm.AISetupRequired, with nothing started and no provider asked, when the account has
        no AI of its own: discovery asks it for the boards of companies the hits don't link."""
        queries = list(dict.fromkeys(q for q in (extra_queries or []) if q))
        with self._lock:
            if self._busy():
                return self._view()
            backend = self._ai() if self._ai is not None else None
            self._run = {
                "state": "queued",
                "queries": queries,
                "filter_prefs": filter_prefs,
                "started": None,
                "ended": None,
                "fetched": 0,
                "discovered": 0,
                "added": 0,
                "updated": 0,
                "removed": 0,
                "discarded": 0,
                "errors": [],
                "error": "",
                "jobs": [],
            }
            worker = threading.Thread(
                target=self._work,
                args=(self._run, backend),
                name="ui-discover",
                daemon=True,
            )
            worker.start()
            return self._view()

    def _work(self, run: dict, backend: object = None) -> None:
        with self.slots.hold() if self.slots else _no_limit():
            self._discover(run, backend)

    def _save_jobs(self, jobs: list[Job]) -> tuple[int, int, int]:
        if not jobs:
            return 0, 0, 0
        backups = self._backups() if self._backups is not None else None
        try:
            db = self._open_db()
        except NoDatabase:
            db = self._open_db(create=True)
        else:
            if backups is not None:
                db.backup_dir = backups / date.today().isoformat() / "backup"
        with db:
            res = db.add(jobs, date.today().isoformat())
        return res.added, res.updated, res.removed

    def _discover(self, run: dict, backend: object = None) -> None:
        with self._lock:
            run |= {"state": "running", "started": self._clock()}
        logged = self.usage.started("discover", queries=len(run["queries"])) if self.usage else None
        state, error = "done", ""
        fetched = discovered = added = updated = removed = discarded = 0
        errors: list[dict[str, str]] = []
        jobs: list[dict[str, str]] = []
        try:
            answers = self._onboarding.answers()
            prefs = survey.prefs_for_answers(self._prefs(), answers, self._onboarding.commute())
            target = survey.target_for_answers(answers, self._onboarding.title_variants())
            src_map = dict(self._sources()) if self._sources is not None else {}
            active_adapters = self._adapters() if self._adapters is not None else None
            page_fn = self._fetch_page() if self._fetch_page is not None else None
            result = discovery.discover(
                prefs=prefs,
                answers=answers,
                adapters=active_adapters,
                sources=src_map,
                fetch_boards=True,
                fetch_page=page_fn,
                target=target,
                filter_prefs=run["filter_prefs"],
                extra_queries=run["queries"],
                ai=backend,
            )
            if backend is not None:
                known = survey_background.for_fit(self._onboarding.folder, llm.FIT_BACKGROUND)
                llm.rate_fit([d.job for d in result.discovered], known, backend)
            found = [d for d in result.discovered if not fit.too_far(d.job.fit)]
            fetched = result.fetched
            discovered = len(found)
            discarded = len(result.discarded) + len(result.discovered) - len(found)
            errors = [
                {"aggregator": name, "error": redact.paths(msg)} for name, msg in result.errors
            ]
            jobs = [
                {
                    "company": d.job.company,
                    "title": d.job.title,
                    "url": d.canonical_url,
                    "aggregator": d.aggregator,
                    "resolution": d.resolution,
                }
                for d in found
            ]
            added, updated, removed = self._save_jobs(result.jobs)
            if errors and fetched == 0 and discovered == 0:
                state = "failed"
                error = errors[0]["error"]
        except Exception as e:  # noqa: BLE001 - shown in discovery status without paths
            logging.getLogger(__name__).exception("aggregator discovery failed")
            state = "failed"
            error = redact.paths(str(e)) or type(e).__name__
        if self.usage:
            self.usage.ended("discover", logged, 1 if state == "failed" else 0)
        with self._lock:
            run |= {
                "state": state,
                "ended": self._clock(),
                "fetched": fetched,
                "discovered": discovered,
                "added": added,
                "updated": updated,
                "removed": removed,
                "discarded": discarded,
                "errors": errors,
                "error": error,
                "jobs": jobs,
            }
            self._lock.notify_all()

    def _view(self) -> dict:
        if self._run is None:
            return {"state": "idle"}
        return {
            k: list(v) if isinstance(v, list) else v
            for k, v in self._run.items()
            if k != "filter_prefs"
        }

    def snapshot(self) -> dict:
        with self._lock:
            return self._view()

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Wait for the active discovery run to finish; useful in tests."""
        with self._lock:
            return self._lock.wait_for(lambda: not self._busy(), timeout)


class LinkCheck:
    """One account's check of its saved jobs' links (link_check.check_saved), in the background,
    one at a time: start(rows) while one runs returns that one's view. The view lists only the
    jobs whose link failed, each with its reason and whether it is dead or only couldn't be
    checked; it removes nothing, so what goes is the person's choice. sources: the boards on
    file (Workspace.effective_sources); check: a seam for tests."""

    def __init__(
        self,
        sources: Callable[[], Mapping[str, Mapping]],
        *,
        check: Callable[..., list[link_check.Checked]] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self._sources = sources
        self._check = check
        self._clock = clock
        self._lock = threading.Condition()
        self._run: dict | None = None

    def _busy(self) -> bool:
        return self._run is not None and self._run["state"] == "running"

    def start(self, rows: list[dict]) -> dict:
        """Check the links of rows (decoded DB rows; link_check.checkable leaves out the ones
        removed or started on) in a thread of its own."""
        rows = [r for r in rows if link_check.checkable(r)]
        with self._lock:
            if self._busy():
                return self._view()
            self._run = {"state": "running", "total": len(rows), "checked": 0, "jobs": [],
                         "error": "", "started": self._clock(), "ended": None}  # fmt: skip
            run = self._run
        threading.Thread(target=self._work, args=(run, rows), name="ui-links", daemon=True).start()
        return self.snapshot()

    def _work(self, run: dict, rows: list[dict]) -> None:
        def done(c: link_check.Checked) -> None:
            with self._lock:
                run["checked"] += 1
                if c.problem:
                    keys = ("id", "company", "title", "url", "problem")
                    run["jobs"].append({k: getattr(c, k) for k in keys} | {"dead": c.dead})

        state, error = "done", ""
        try:
            check = self._check or link_check.check_saved
            check(rows, dict(self._sources() or {}), done=done)
        except Exception as e:  # noqa: BLE001 - shown on the page without paths
            logging.getLogger(__name__).exception("checking the jobs' links failed")
            state, error = "failed", redact.paths(str(e)) or type(e).__name__
        with self._lock:
            run |= {"state": state, "error": error, "ended": self._clock()}
            self._lock.notify_all()

    def _view(self) -> dict:
        if self._run is None:
            return {"state": "idle"}
        return {k: [dict(j) for j in v] if k == "jobs" else v for k, v in self._run.items()}

    def snapshot(self) -> dict:
        with self._lock:
            return self._view()

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Wait for the check to finish; useful in tests."""
        with self._lock:
            return self._lock.wait_for(lambda: not self._busy(), timeout)


# How a company stands, by the word company_rows gives: busy first, then how its last scan went.
COMPANY_STATES = (
    "unchecked", "queued", "scanning", "scanned", "no_board", "failed", "not_scanned", "unlisted",
)  # fmt: skip
_SCAN_STATUS = {"done": "scanned", "skipped": "no_board", "failed": "failed"}


def _job_counts(jobs: list[dict]) -> dict:
    dates = [str(r["scan_date"]) for r in jobs if r.get("scan_date")]
    return {
        "jobs": len(jobs),
        "new_jobs": sum(r.get("status") == "new" for r in jobs),
        "untouched_jobs": sum(untouched(r) for r in jobs),  # the ones Remove deletes
        "last_found": max(dates) if dates else None,
    }


def company_rows(
    companies: list[dict],
    book: dict[str, dict],
    rows: list[dict],
    busy: dict[str, str],
    removed: Iterable[dict] = (),
) -> list[dict]:
    """The survey's companies, in its list's order, as the Companies tab shows them: what the
    survey has (name, selected, custom, type, why, careers), the person's notes, the company's
    stored jobs (jobs, new_jobs, untouched_jobs: the ones removing it deletes, last_found: the
    latest day one was found) and how it stands:
    status, one of COMPANY_STATES, with the last scan's message, source and scanned_at, and
    left_out: the jobs that scan left out for their link (title, url, reason), less any whose
    link is a stored job's now, as one added through Add job is, and was_removed: the ids of
    the matches that scan skipped because the person removed them, less any restored since
    (none for an unticked company, whose jobs don't show). book is CompanyBook.entries(), rows
    the account's stored jobs, removed the ones the person removed, busy the companies queued or
    scanning ("queued" | "running"), each keyed by db.norm of the name. Companies that have
    stored jobs but aren't on the list follow the listed ones, by name, with listed False and
    status "unlisted": their jobs show on Jobs, and the page offers to add them."""
    found: dict[str, list[dict]] = {}
    for row in rows:
        found.setdefault(norm(row.get("company")), []).append(row)
    saved = {str(r.get("url") or "").strip() for r in rows} - {""}
    gone = {r["id"] for r in removed}
    out = []
    for c in companies:
        key = norm(c.get("name"))
        entry = book.get(key) or {}
        scan = entry.get("scan") if isinstance(entry.get("scan"), dict) else {}
        jobs = found.get(key, [])
        if not c.get("selected"):
            status = "unchecked"
        elif key in busy:
            status = "queued" if busy[key] == "queued" else "scanning"
        elif scan.get("state") in _SCAN_STATUS:
            status = _SCAN_STATUS[scan["state"]]
        else:
            status = "scanned" if jobs else "not_scanned"
        out.append(
            {
                "name": str(c.get("name") or ""),
                "listed": True,
                "selected": bool(c.get("selected")),
                "custom": bool(c.get("custom")),
                "type": str(c.get("type") or ""),
                "why": str(c.get("why") or ""),
                "careers": str(c.get("careers") or ""),
                "notes": str(entry.get("notes") or ""),
                "status": status,
                "message": str(scan.get("message") or ""),
                "source": scan.get("source") or None,
                "scanned_at": scan.get("at"),
                "left_out": [
                    j for j in survey.left_out(scan.get("left_out")) if j["url"] not in saved
                ],
                "was_removed": [
                    i
                    for i in survey.was_removed(scan.get("was_removed"))
                    if i in gone and c.get("selected")
                ],
            }
            | _job_counts(jobs)
        )
    listed_keys = {norm(c.get("name")) for c in companies}
    unlisted_names: dict[str, str] = {}
    for row in rows:
        key = norm(row.get("company"))
        if key and key not in listed_keys:
            unlisted_names.setdefault(key, " ".join(str(row["company"]).split()))
    for key, name in sorted(unlisted_names.items(), key=lambda kv: kv[1].casefold()):
        out.append(
            {
                "name": name,
                "listed": False,
                "selected": False,
                "custom": False,
                "type": "",
                "why": "",
                "careers": "",
                "notes": str((book.get(key) or {}).get("notes") or ""),
                "status": "unlisted",
                "message": "",
                "source": None,
                "scanned_at": None,
                "left_out": [],
                "was_removed": [],
            }
            | _job_counts(found[key])
        )
    return out


# --- the server: the page, its JSON API, and nothing reachable from another site ---

HOST = "127.0.0.1"  # this machine only: the page starts agents on it
DEFAULT_PORT = 8737
TOKEN_HEADER = "X-Job-Pipeline-Token"
MAX_BODY = 256_000  # a JSON request; an upload has its own limit, survey.UPLOAD_LIMIT
DRAIN_LIMIT = survey.UPLOAD_LIMIT  # the most of a refused body read before closing (_drain)
DRAIN_TIMEOUT = 5.0  # seconds _drain waits for each read of a body that stops coming
UPLOAD_PATH = (
    "/api/onboarding/files/"  # + the upload step's id: POST saves its file, GET downloads it
)
ATTACH_PATH = "/api/onboarding/attachments"  # a file for an experience (save_attachment)
# GET: the cover letter style drafted for a skipped letter; + "/remove" (POST): discard it
LETTER_DRAFT_PATH = "/api/onboarding/letter-draft"
# GET: the other ways each job title is written; + "/add", "/remove" or "/draft" (POST): edit them
VARIANTS_PATH = "/api/onboarding/variants"
MISSIONS_PATH = "/api/onboarding/missions"  # how rating the jobs against new causes stands
NO_COMMUTE_DRAFTER = "this server can't draft commute tiers"
PACKET_PATH = "/api/packet/"  # + job id + "/" + one of packet_files' names
# The apply switches the page may turn on or off for one run (/api/apply), by request key.
# Nothing else reaches the command line from the page: --force stays terminal-only.
APPLY_SWITCHES = {"optional_letters": "--optional-letters", "essays": "--essays"}
REVIEW_PATH = "/api/review/"  # + job id: its packet to review; + "/" + REVIEW_ZIP: its pieces
REVIEW_ZIP = "packet.zip"
REVIEW_PDF_ZIP = "packet-with-pdfs.zip"  # its pieces and each .docx's PDF
# + job id + "/" + RENDER + piece: render that .docx's PDF (cached); + "/" + piece + ".pdf": it
RENDER = "pdf/"
# + job id + "/" + IMAGE + piece + "/" + name: an image of that .docx, for its drawn page
IMAGE = "image/"
NO_PDF = "This server can't make PDFs, so the review shows each document's text"
PDF_FAILED = "Couldn't make the PDF"
MAX_REQUEST = 2000  # characters of what the person asks a revision to change
EXPORT_PATH = "/api/export"  # the account's own data as one zip (account_archive)
SEND_CHUNK = 64 * 1024  # bytes of a file written to the browser at a time (_send_file)
NO_JOBS_YET = "There are no jobs yet: scan your companies or add a job first"
NOTHING_TO_DOWNLOAD = "There's nothing to download yet: set up your profile first"
SET_UP_FIRST = "Finish your profile first: your jobs and runs open once it is set up"
# What reads or changes an account's jobs or runs (and its packets, under PACKET_PATH): closed
# until its setup survey is complete, as the page hides them until then. The survey, sign-in,
# AI key and scan routes it needs stay open.
# The Interview Prep section's routes (interview_api.ENDPOINTS), each answered from the signed-in
# account's own folder; the prep ones also ask that account's own AI, never the server's.
INTERVIEW_GETS = frozenset(p for m, p in interview_api.ENDPOINTS if m == "GET")
INTERVIEW_POSTS = frozenset(p for m, p in interview_api.ENDPOINTS if m == "POST")
INTERVIEW_PREP_POSTS = frozenset({"/api/interviews/prep", "/api/interviews/prep/refresh"})
# The packet routes (packet_api.ENDPOINTS): generate, preview, revise, approve and the approved
# archive, answered from the signed-in account's own folder. Generating and revising ask that
# account's own AI, never the server's. "/api/review/revise" is also the older queued revision
# (its body says "id"): the packet_api one is told apart by its "job_id".
PACKET_GETS = frozenset(p for m, p in packet_api.ENDPOINTS if m == "GET")
PACKET_POSTS = frozenset(p for m, p in packet_api.ENDPOINTS if m == "POST")
PACKET_AI_POSTS = frozenset(
    {"/api/review/generate", "/api/review/revise", "/api/review/tailor", "/api/review/questions"}
)
PACKET_UPLOAD = "/api/review/upload"  # a resume/CV, as raw bytes (X-File-Name) or JSON base64
# The person's own edit of a packet document: raw bytes (X-File-Name) for ?job_id= and &piece=
PACKET_REPLACE = "/api/review/replace"
SET_UP_GETS = (
    frozenset(
        {
            "/api/jobs",
            "/api/jobs/removed",
            "/api/jobs/links",
            "/api/runs",
            "/api/companies",
            "/api/companies/more",
            "/api/discover",
        }
    )
    | INTERVIEW_GETS
    | PACKET_GETS
)  # + PACKET_, REVIEW_PATH
COMPANY_POSTS = frozenset(
    {
        "/api/companies/add",
        "/api/companies/more",
        "/api/companies/more/add",
        "/api/companies/select",
        "/api/companies/toggle",
        "/api/companies/notes",
        "/api/companies/remove",
        "/api/companies/rescan",
        "/api/companies/refresh",
        "/api/companies/board",
        "/api/companies/widths",
    }
)
# a run's answers, and the review's revisions, undos, added (and removed) pieces and form checks
RUN_POSTS = frozenset(
    {"/api/runs/answer", "/api/review/revise", "/api/review/undo", "/api/review/add",
     "/api/review/remove", "/api/review/form", "/api/review/form/browser"}
)  # fmt: skip
SET_UP_POSTS = (
    frozenset(
        {
            "/api/apply",
            "/api/open",
            "/api/update",
            "/api/order",
            "/api/add",
            "/api/jobs/remove",
            "/api/jobs/restore",
            "/api/jobs/links",
            "/api/jobs/toggle",
            "/api/jobs/unmark",
            "/api/columns",
            "/api/discover",
        }
    )
    | COMPANY_POSTS
    | RUN_POSTS
    | INTERVIEW_POSTS
    | PACKET_POSTS
)
NO_RESCAN = "this server can't rescan one company: use Scan checked companies"
STATIC = {  # path -> (file in ui_files, content type)
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/onboarding.js": ("onboarding.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/signin.js": ("signin.js", "text/javascript; charset=utf-8"),
    "/account.js": ("account.js", "text/javascript; charset=utf-8"),
}
# The server's own sign-in (App.users): its pages, which carry the page token as index.html does.
SIGN_IN_PAGE, ACCOUNT_PAGE = "/signin", "/account"
PAGES = {SIGN_IN_PAGE: "signin.html", ACCOUNT_PAGE: "account.html"}
# What a signed-out visitor may reach: the sign-in page and what it loads, and its actions.
PUBLIC_GETS = frozenset({SIGN_IN_PAGE, "/signin.js", "/app.css", "/api/auth/options"})
PUBLIC_POSTS = frozenset(
    {"/api/auth/signin", "/api/auth/signup", "/api/auth/reset", "/api/auth/forgot"}
)
# Behind the Cloudflare tunnel (APP_HOSTNAME set), the address Cloudflare saw the client at;
# trusted only there, since anyone may send it to a server reached directly.
CLIENT_IP_HEADER = "CF-Connecting-IP"
SIGN_IN_FIRST = "You're signed out: sign in again."
NO_SIGN_IN = "this server signs in with Cloudflare Access, not accounts of its own"
OWNER_ONLY = "Only the server's owner manages accounts."
NO_MAIL = "This server sends no email: ask its owner for a code."
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)
# A review's PDF, which the page shows in a frame of its own: only this site may frame it.
PDF_CSP = CSP.replace("frame-ancestors 'none'", "frame-ancestors 'self'")


def _in_thread(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="ui-background", daemon=True).start()


@dataclass
class Workspace:
    """One account's data and runs: everything a request of theirs reads, writes or starts."""

    # The account's job database, opened for each request: open_db() to read, which never
    # creates it (NoDatabase when there is none yet), open_db(create=True) to add a job.
    open_db: Callable[..., JobDB]
    prefs: Callable[[], Prefs]  # read for each request, so a prefs change shows on refresh
    applications: Path  # where its packets are built
    apply_args: list[str]  # the flags every apply run gets after its ids
    runs: Runs  # its apply queue
    onboarding: survey.Onboarding  # its setup survey's saved answers
    pull: survey.Pull  # pulls its approved companies' jobs in the background
    database: str = ""  # its job database's path: never sent to the page
    scan_run: ScanRun | None = None
    ai: bool = True  # whether it may use the server's AI account (accounts.Policy)
    # The prefs file and applicant profile a finished survey fills in (from_survey.sync);
    # None: the survey fills neither.
    prefs_path: Path | None = None
    applicant_path: Path | None = None
    credential: accounts.Credential | None = None  # its own AI key; None: none can be kept
    # Where a table edit or added job backs up its database first, once a day, as the CLI does:
    # <backups>/<YYYY-MM-DD>/backup. None: edits make no backup.
    backups: Path | None = None
    # The AI its survey drafts use on its own key, or None for the server's.
    own_ai: Callable[[], object | None] = lambda: None
    # The model list's monthly cap (USD) each provider's own key keeps until the account sets
    # one, by provider id; one left out has no cap.
    own_cap_defaults: Mapping[str, float] = field(default_factory=dict)
    # The flags every revision the review starts gets after its id, piece and request; None:
    # apply_args.
    revise_args: list[str] | None = None
    # Its notes and last scan per company (the Companies tab); None: kept with its survey.
    book: CompanyBook | None = None
    # Rescans of one company at a time from the Companies tab; None: this server can't.
    company_scans: CompanyScans | None = None
    # The review's PDF of each packet .docx, cached outside its packets; None: no PDFs.
    previews: Previews | None = None
    # The applicant's name (apply.applicant_name), read as each review opens: a packet built
    # before it was known has its documents renamed after it then. "": they keep their names.
    person: Callable[[], str] = lambda: ""
    # Reads a job's application form again (a DB row -> its fields, None when it can't be
    # read), outside any agent, for the review's Check the form again; None: this server can't.
    read_form: Callable[[dict], list[forms.Field] | None] | None = None
    # Where the browser agent's reads of forms the board can't serve go, and their runs'
    # flags; None: this server can't run the browser agent (agent_fill.unavailable).
    browser_forms: BrowserForms | None = None
    # The Jobs table's saved column order, hidden columns and sizes; None: kept with its survey.
    columns: ColumnPrefs | None = None
    # Server sources.yaml (read-only base) and optional test/discovery seams.
    sources: Callable[[], Mapping[str, Mapping]] = lambda: {}
    discovery_adapters: Callable[[], Sequence[discovery.AggregatorAdapter] | None] | None = None
    discovery_fetch_page: Callable[[str], str] | None = None
    discovery: DiscoveryRun | None = None
    # The check of its saved jobs' links (the Jobs tab's Check links); made when not given.
    links: LinkCheck | None = None
    # Its own folder (profiles/<key>/, accounts.own_paths), where the Interview Prep section
    # keeps its stages, interviews and prep; None: the folder its job database is in.
    folder: Path | None = None

    def account_folder(self) -> Path:
        """The account's own folder, whose jobs.db is the database its jobs are in."""
        if self.folder is not None:
            return Path(self.folder)
        if self.database:
            return Path(self.database).parent
        return Path(self.onboarding.folder).parent

    def own_ai_backend(self):
        """The AI the account connected itself (own_ai: llm.user_backend over its encrypted
        credentials), which discovery, interview prep and packets run on. Never the server's
        keys or CLI logins: llm.AISetupRequired when it has none, before any provider is asked."""
        if not self.own_key():
            raise AISetupRequired()
        backend = self.own_ai()
        if backend is None:  # its key was removed since: ask it to connect one again
            raise AISetupRequired()
        return backend

    def own_ai_caller(self) -> Callable[..., str] | None:
        """The account's own AI as a caller (``ai(prompt, web=, task=) -> str``), or None when
        it has none connected: never the server's AI account."""
        if not self.own_key():
            return None

        def ask(prompt: str, web: bool = False, task: str | None = None) -> str:
            try:
                backend = self.own_ai_backend()
            except AIUnreachable:
                raise
            except AISetupRequired:
                raise NoAIConfigured(INTERVIEW_NO_AI) from None
            return backend.run(prompt, web=web, task=task)

        return ask

    def __post_init__(self) -> None:
        if self.book is None:
            self.book = CompanyBook(self.onboarding.folder, survey=self.onboarding)
        if self.columns is None:
            self.columns = ColumnPrefs(self.onboarding.folder)
        if self.discovery is None:
            self.discovery = DiscoveryRun(
                self.open_db,
                self.prefs,
                self.onboarding,
                sources=self.effective_sources,
                adapters=lambda: (
                    self.discovery_adapters() if self.discovery_adapters is not None else None
                ),
                fetch_page=lambda: self.discovery_fetch_page,
                backups=lambda: self.backups,
                ai=self.own_ai_backend,
            )
        if self.links is None:
            self.links = LinkCheck(self.effective_sources)
        self.runs.after_build = self.prerender

    def effective_sources(self) -> dict[str, dict]:
        """Server sources.yaml plus this account's own mapped boards (isolated per account)."""
        base = {
            str(k): dict(v) for k, v in (self.sources() or {}).items() if isinstance(v, Mapping)
        }
        return self.book.with_boards(base) if self.book is not None else base

    def read_posting(self, row: dict) -> str:
        """A stored job's posting text read again from its board, else its own page; "" when
        neither gives enough to be the posting rather than a stub or an error page."""
        entry = posting.lookup(self.effective_sources(), row.get("company") or "")
        text = posting.read(row, entry, form=False).text.strip()
        return text if len(text) >= apply.MIN_POSTING else ""

    def prerender(self, ids: list[int]) -> None:
        """Render the PDF of each .docx in these jobs' packets now, so the review's first open
        shows the pages straight away. A document that can't be rendered is only logged: the
        review then renders it on open, as it would have."""
        previews = self.previews
        if previews is None or not previews.available():
            return
        for job_id in ids:
            try:
                with self.open_db() as db:
                    row = db.get(job_id)
            except (JobNotFound, NoDatabase):
                continue
            folder = packet_folder(row, self.applications)
            if folder is None:
                continue
            for piece in review_pieces(folder, pdf=True):
                if not piece["pdf"]:
                    continue
                try:
                    previews.pdf(folder / piece["file"])
                except (pages.Unavailable, pages.ExportError, OSError) as e:
                    logging.getLogger(__name__).warning("%s: %s", piece["file"], e)

    def own_key(self) -> bool:
        """Whether it has its own AI connected (a key saved for any provider), which its runs
        and drafts then use instead of the server's AI."""
        return self.credential is not None and self.credential.saved()

    def may_use_ai(self) -> bool:
        """Whether it may use AI at all: on its own keys, or on the server's AI account."""
        return self.ai or self.own_key()

    def may_run_agent(self) -> bool:
        """Whether it may build packets, which runs an agent: on its own AI only when that signs
        one in here (accounts.AGENT_ORDER), else on the server's."""
        if self.own_key():
            return self.credential.can_run_agent()
        return self.ai

    def may_read_in_browser(self) -> bool:
        """Whether its AI signs in the browser agent, which is Claude Code whatever builds its
        packets."""
        if self.own_key():
            return self.credential.agent_provider(accounts.BROWSER_AGENTS) is not None
        return self.ai

    def sync_profile(self, view: dict, *, force: bool = False, dry_run: bool = False) -> dict:
        """Once the survey is complete, fill the prefs file and applicant profile from it,
        keeping values the person wrote themselves unless force; view plus "profile_sync", how
        that went. dry_run only works it out (what is held, and what would change), writing no
        file and no synced record, as reading the survey on a page load does."""
        if not view.get("complete") or self.prefs_path is None:
            return view
        try:
            outcome = from_survey.sync(
                self.onboarding,
                self.prefs_path,
                self.applicant_path,
                force=force,
                dry_run=dry_run,
            )
            synced = outcome.view() | {"error": ""}
        except (ValueError, OSError):  # a file that can't be read: nothing written
            logging.getLogger(__name__).exception("couldn't update the profile from the survey")
            synced = {"written": [], "held": [], "changes": [], "notes": [],
                      "unused": [], "error": "couldn't update your preferences"}  # fmt: skip
        return view | {"profile_sync": synced}


class Workspaces:
    """Each account's Workspace, built by build the first time it signs in and kept while the
    server runs, so its queued runs and survey drafts carry on between requests. folder(user) is
    where the account's files are now: once that is another folder (`job-pipeline remove-account`
    deleted the one before, and the account was invited again), it gets a new Workspace, with
    none of the earlier runs. None: an account's folder never changes."""

    def __init__(
        self,
        build: Callable[[dict], Workspace],
        folder: Callable[[dict], Path] | None = None,
    ):
        self._build = build
        self._folder = folder or (lambda user: None)
        self._lock = threading.Lock()
        self._spaces: dict[str, tuple[Path | None, Workspace]] = {}

    def __call__(self, user: dict | None) -> Workspace:
        if user is None:
            raise accounts.AccountError("nobody is signed in")
        key = accounts.key(user)
        with self._lock:
            folder = self._folder(user)  # with the lock held, so an older answer never wins
            if key not in self._spaces or self._spaces[key][0] != folder:
                self._spaces[key] = (folder, self._build(user))
            return self._spaces[key][1]


@dataclass
class App:
    """What the server works from; `job-pipeline ui` builds it from its flags (tests from fakes)."""

    workspace_for: Callable[[dict | None], Workspace]  # the signed-in account's Workspace
    # Each AI draft also takes the account's own AI (Workspace.own_ai; None: the server's).
    suggest: Callable[[dict, object], list[dict]]  # survey.suggest_basis(answers) -> companies
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    hostname: str | None = None
    bind_host: str = HOST
    access: cloudflare_access.Verifier | None = None
    # The server's own sign-in (AUTH_PROVIDER=app): its accounts, which then replace Cloudflare
    # Access; None: every request carries an Access assertion instead.
    users: app_users.UserStore | None = None
    local_owner: bool = False  # the owner makes their account without a code (running locally)
    mailer: Mailer | None = None  # sends the sign-in's emails; None: this server sends none
    # Job titles for fields with no built-in list: (fields) -> {field: [titles]}.
    suggest_titles: Callable[[list[str], object], dict[str, list[str]]] | None = None
    # The kind (prefs.COMPANY_TYPES) of a company the person typed in: (name) -> kind; it
    # raises LLMError when the AI can't say. None: this server doesn't classify them.
    classify_company: Callable[[str, object], str] | None = None
    # Commute tiers around a home ("City, ST 02108"): {"A": [...], "B": [...], "C": [...]}.
    draft_commute: Callable[[str, object], dict] | None = None
    # Other ways each survey job title is written: (titles) -> {title: [variants]}.
    draft_variants: Callable[[list[str], object], dict[str, list[str]]] | None = None
    # Each job's fit with the causes (prefs mission), in place: (jobs, causes, own_ai) -> None,
    # as llm.rate_mission scores them.
    rate_mission: Callable[[list[Job], str, object], None] | None = None
    background: Callable[[Callable[[], None]], None] = _in_thread  # tests run work in place
    # drafts running: (folder, home) for commute tiers, (folder, "title variants")
    _drafting: set = field(default_factory=set, init=False)
    # folder -> the latest company suggestion: {"state": running|done|failed, "error"}
    _suggesting: dict = field(default_factory=dict, init=False)
    # folder -> its latest search for more companies (the Companies tab): {"state":
    # running|done|failed, "error", "companies": every one found since the server started}
    _finding: dict = field(default_factory=dict, init=False)
    # folder -> its latest mission re-rating: {"state": running|done|failed, "rated": jobs given
    # a new score}
    _rerating: dict = field(default_factory=dict, init=False)
    _drafting_lock: threading.Lock = field(default_factory=threading.Lock, init=False)


_EDITS = ", ".join(sorted(EDITABLE))  # what the table may change, for error messages


def _declared_size(header: str | None) -> int:
    """A request's Content-Length as a byte count, 0 when it is missing or not a count."""
    try:
        return max(0, int(header or 0))
    except ValueError:
        return 0


class _Refused(Exception):
    def __init__(self, status: HTTPStatus, message: str):
        super().__init__(message)
        self.status = status


def _not_approved(folder: Path) -> _Refused:
    """Why a packet's archive isn't sent: the person hasn't approved it as it is now."""
    return _Refused(
        HTTPStatus.FORBIDDEN, f"Approve {folder.name} first: its archive downloads once you have"
    )


class UIServer(LocalServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], app: App):
        super().__init__(address, Handler)
        self.app = app

    @property
    def url(self) -> str:
        host = self.app.hostname or HOST
        return f"http://{host}:{self.server_address[1]}/"


def serve(app: App, port: int = DEFAULT_PORT) -> UIServer:
    """Listen on host:port (0: any free port). The caller runs serve_forever()."""
    return UIServer((app.bind_host, port), app)


class _ClientGone(ConnectionError):
    """The browser went away while its request was read or answered. A type of its own, so an
    error from the server's own work (a file, a board, an AI provider) is never taken for it."""


class _ClientFile:
    """The browser's end of a request, to read from or write to: every OSError there becomes
    _ClientGone, since which one a dropped connection raises differs between systems."""

    def __init__(self, file):
        self._file = file

    def __getattr__(self, name: str):
        return getattr(self._file, name)

    def read(self, size: int = -1) -> bytes:
        return self._try(self._file.read, size)

    def readline(self, size: int = -1) -> bytes:
        return self._try(self._file.readline, size)

    def write(self, data: bytes) -> int:
        return self._try(self._file.write, data)

    @staticmethod
    def _try(act: Callable, arg):
        try:
            return act(arg)
        except OSError as e:
            raise _ClientGone(str(e)) from e


class Handler(BaseHTTPRequestHandler):
    server: UIServer
    server_version = "job-pipeline-ui"
    sys_version = ""
    _space: Workspace | None = None  # the account's, once this request asks for it (_ws)

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - the base class's name
        pass  # quiet: the terminal is for the apply runs' messages

    @property
    def app(self) -> App:
        return self.server.app

    def _origins(self) -> tuple[str, ...]:
        port = self.server.server_address[1]
        configured = self.app.hostname
        if configured:
            return (configured.lower(),)
        return (f"{HOST}:{port}", f"localhost:{port}")

    def _page_origins(self) -> tuple[str, ...]:
        """The Origins the page itself sends: https on the configured public hostname (the
        Cloudflare edge terminates TLS), plain http on the local addresses."""
        if self.app.hostname:
            return tuple(f"https://{o}" for o in self._origins())
        return tuple(f"http://{o}" for o in self._origins())

    def setup(self) -> None:
        super().setup()
        self.rfile, self.wfile = _ClientFile(self.rfile), _ClientFile(self.wfile)

    def handle(self) -> None:
        try:
            super().handle()
        except _ClientGone:  # closed the tab or moved on: nobody to answer, nothing to log
            self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802 - the base class's naming
        self._handle(self._get)

    def do_POST(self) -> None:  # noqa: N802
        self._handle(self._post)

    def _handle(self, route: Callable[[str], None]) -> None:
        self._unread = _declared_size(self.headers.get("Content-Length"))
        self._answering = False  # whether any of the answer has been sent
        self._space = None  # a connection can carry more than one request
        try:
            self._route(route)
        finally:
            self._drain()

    def _drain(self) -> None:
        """Read and drop what's left of the request body once the answer is sent. Closing a
        socket with bytes still unread resets the connection, and the client can lose the
        answer, as a refused upload did on Windows. A body declared bigger than
        DRAIN_LIMIT isn't waited for, and a client that stops sending only holds the thread
        for DRAIN_TIMEOUT."""
        left = self._unread
        if not 0 < left <= DRAIN_LIMIT:
            return
        try:
            self.connection.settimeout(DRAIN_TIMEOUT)
            while left > 0:
                chunk = self.rfile.read(min(left, 64 * 1024))
                if not chunk:
                    break
                left -= len(chunk)
        except OSError:
            pass  # the client went away or stalled: nothing more to answer
        self._unread = 0

    def _read(self, size: int) -> bytes:
        """The next size bytes of the request body. A connection that ends in order before them
        reads as a short body, not an error: what came is part of a file or an action, so the
        request ends there, as for any client that goes away, and nothing is saved."""
        data = self.rfile.read(size)
        self._unread = max(0, self._unread - len(data))
        if len(data) < size:
            raise _ClientGone(f"the body ended after {len(data)} of {size} bytes")
        return data

    def _route(self, route: Callable[[str], None]) -> None:
        try:
            # Every request must name this server: a site that points its own name at
            # 127.0.0.1 (DNS rebinding) then can't read the job list or the page's token.
            if (self.headers.get("Host") or "").strip().lower() not in self._origins():
                raise _Refused(HTTPStatus.FORBIDDEN, "unexpected Host header")
            path = self.path.split("?", 1)[0]
            if self.app.users is not None:
                if not self._signed_in(path):
                    return
                route(path)
                return
            verifier = self.app.access or cloudflare_access.Verifier(cloudflare_access.settings())
            assertion = self.headers.get(cloudflare_access.HEADER)
            if not assertion and not verifier.config.bypass:
                raise _Refused(HTTPStatus.FORBIDDEN, "forbidden")
            try:
                self.user = verifier.verify(assertion or "")
            except cloudflare_access.AccessError as exc:
                logging.getLogger(__name__).warning("Cloudflare Access rejected request: %s", exc)
                raise _Refused(HTTPStatus.FORBIDDEN, "forbidden") from None
            route(path)
        except _Refused as e:
            self._answer_error({"error": redact.paths(str(e))}, e.status)
        except AISetupRequired as e:  # every web AI action: 409 {"error", "code"}, nothing asked
            self._answer_error({**e.body(), "error": redact.paths(str(e))}, HTTPStatus(e.status))
        except app_users.TryLater as e:  # too many tries, or every hashing slot taken
            self._retry_after = e.seconds
            busy = isinstance(e, app_users.ServerBusy)
            status = HTTPStatus.SERVICE_UNAVAILABLE if busy else HTTPStatus.TOO_MANY_REQUESTS
            self._answer_error({"error": redact.paths(str(e))}, status)
        except app_users.SignInError as e:
            self._answer_error({"error": redact.paths(str(e))}, HTTPStatus.BAD_REQUEST)
        except accounts.AccountError as e:
            self._answer_error({"error": redact.paths(str(e))}, HTTPStatus.FORBIDDEN)
        except NoDatabase:  # a new account: it has no jobs to read yet
            self._answer_error({"error": NO_JOBS_YET}, HTTPStatus.NOT_FOUND)
        except survey.StaleAnswer as e:
            self._answer_error({"error": redact.paths(str(e))}, HTTPStatus.CONFLICT)
        except survey.SurveyError as e:
            self._answer_error({"error": redact.paths(str(e))}, HTTPStatus.BAD_REQUEST)
        except accounts.CredentialError as e:
            self._answer_error({"error": redact.paths(str(e))}, HTTPStatus.CONFLICT)
        except _ClientGone:
            raise  # no answer can reach it: handle() ends the request
        except OSError as e:  # its text names the file, and so the server's folders
            self._log_failure(e)
            self._answer_error({"error": FILE_TROUBLE}, HTTPStatus.INTERNAL_SERVER_ERROR)
        except (DBError, PrefsError, survey.OnboardingError) as e:
            # its text may name a file: the page gets the name alone, the log the whole error
            self._log_failure(e)
            self._answer_error({"error": redact.paths(str(e))}, HTTPStatus.INTERNAL_SERVER_ERROR)
        except Exception as e:  # noqa: BLE001 - a bug: the page still gets an answer
            self._log_failure(e)
            self._answer_error({"error": SERVER_TROUBLE}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _log_failure(self, error: Exception) -> None:
        """Log the whole error a request failed with, but no AI key it may quote, nor the
        request's query, which may hold a sign-in's one-time code."""
        logging.getLogger(__name__).error(
            "%s %s failed\n%s",
            self.command,
            redact.saved(self.path.split("?", 1)[0]),
            redact.saved("".join(traceback.format_exception(error))),
        )

    def flush_headers(self) -> None:
        self._answering = True
        super().flush_headers()

    def _answer_error(self, data, status: HTTPStatus) -> None:
        """Answer a request that failed. Once an answer has begun to go out nothing can follow
        it, so the connection only ends; headers still held back are dropped for this answer's."""
        if self._answering:
            self.close_connection = True
            return
        self._headers_buffer = []
        self._json(data, status)

    # --- the server's own sign-in (App.users) ---

    def _signed_in(self, path: str) -> bool:
        """Set self.user from the request's session cookie. A signed-out visitor may reach only
        the sign-in page and its actions: a page sends them there, anything else is refused 401.
        False when the answer has been sent."""
        self._session = self._cookie_token()
        found = self.app.users.session(self._session)
        if found is not None:
            self.user = {"email": found["email"], "name": found["name"]}
            return True
        public = PUBLIC_GETS if self.command == "GET" else PUBLIC_POSTS
        if path in public:
            return True
        if self.command == "GET" and path in ("/", ACCOUNT_PAGE):
            # An AI provider's sign-in coming back (?ai_connect=) arrives without the
            # SameSite=Strict cookie: the sign-in page carries its code on to the app.
            self._redirect(SIGN_IN_PAGE + self._ai_return())
            return False
        raise _Refused(HTTPStatus.UNAUTHORIZED, SIGN_IN_FIRST)

    def _ai_return(self) -> str:
        """The request's query when it is an AI provider's sign-in coming back (?ai_connect=),
        to carry on to the app, which finishes it; else ""."""
        query = self.path.partition("?")[2]
        return f"?{query}" if AI_CONNECT_PARAM in parse_qs(query) else ""

    def _cookie_token(self) -> str:
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie") or "")
        except CookieError:
            return ""
        morsel = jar.get(app_users.COOKIE)
        return morsel.value if morsel else ""

    def _give_session(self, token: str) -> None:
        """Set (or, with "", clear) the browser's session cookie on this answer: script can't
        read it, other sites' requests don't carry it, and on the public hostname (https at
        the Cloudflare edge) it is sent over https only."""
        age = app_users.SESSION_SECONDS if token else 0
        parts = [f"{app_users.COOKIE}={token}", "Path=/", "HttpOnly", "SameSite=Strict"]
        parts.append(f"Max-Age={age}")
        if self.app.hostname:
            parts.append("Secure")
        self._set_cookie = "; ".join(parts)

    def _store(self) -> app_users.UserStore:
        if self.app.users is None:
            raise _Refused(HTTPStatus.NOT_FOUND, NO_SIGN_IN)
        return self.app.users

    def _is_owner(self) -> bool:
        user = self._user() or {}
        return self.app.users is not None and user.get("email") == self.app.users.owner

    def _need_owner(self) -> app_users.UserStore:
        store = self._store()
        if not self._is_owner():
            raise _Refused(HTTPStatus.FORBIDDEN, OWNER_ONLY)
        return store

    def _page(self, path: str) -> None:
        """The sign-in or Account page: the first sends a signed-in visitor to the app, and a
        server without its own sign-in has neither."""
        if self.app.users is None or (path == SIGN_IN_PAGE and self._user()):
            self._redirect("/" + self._ai_return())
            return
        text = (resources.files("job_pipeline") / "ui_files" / PAGES[path]).read_text(
            encoding="utf-8"
        )
        self._send(
            text.replace("{{TOKEN}}", self.app.token).encode("utf-8"), "text/html; charset=utf-8"
        )

    def _redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _me(self) -> dict:
        provider = "app" if self.app.users is not None else "cloudflare"
        return {
            "user": self._user(),
            "authenticated": True,
            "ai": self._ws().may_use_ai(),
            "agent": self._ws().may_run_agent(),  # may build packets (runs an agent)
            "builders": accounts.builders(),  # whose AI does, for "connect one" messages
            "provider": provider,
            "owner": self._is_owner(),
        } | self._email_state()

    def _email_state(self) -> dict:
        """For the Account page: whether the server sends email, and whether the account's own
        is verified. Nothing where Cloudflare Access signs people in."""
        if self.app.users is None:
            return {}
        email = (self._user() or {})["email"]
        return {"mail": self.app.mailer is not None, "verified": self.app.users.verified(email)}

    def _need_mailer(self) -> Mailer:
        if self.app.mailer is None:
            raise _Refused(HTTPStatus.NOT_FOUND, NO_MAIL)
        return self.app.mailer

    def _owner_code(self, body, make: Callable[..., str], kind: str) -> dict:
        """The answer to the owner's request for a code (make is the store's invite or
        reset_code): the code to hand over, or with "mail": true, that it was mailed. When the
        mail fails, a code to hand over after all, which replaces the mailed one."""
        email = _texts(body)("email")
        if (body or {}).get("mail") is not True:
            return {"code": make(email)}
        send = getattr(self._need_mailer(), kind)
        code = make(email, mailed=True)
        try:
            send(app_users.normal_email(email), code)
        except MailError as e:
            return {"mailed": False, "mail_error": str(e), "code": make(email)}
        return {"mailed": True}

    def _forgot(self, email: str) -> None:
        """Answer, then mail a reset link to email's account if it may have one: the lookup and
        the mail come after the answer, so neither what it says nor how long it takes tells
        whether there is such an account."""
        store, mailer = self._store(), self._need_mailer()
        email = app_users.normal_email(email)

        def send() -> None:
            if code := store.forgotten(email):
                try:
                    mailer.forgotten(email, code)
                except MailError:
                    pass  # the mailer logged it; the person was told to ask the owner

        self._json({"asked": True})
        self.app.background(send)

    def _client_address(self) -> str:
        """The address a sign-in try counts against: behind the Cloudflare tunnel
        (APP_HOSTNAME set) the client's address that Cloudflare puts in CF-Connecting-IP, and
        otherwise the socket's peer, so a made-up header can't dodge the limit."""
        if self.app.hostname:
            given = (self.headers.get(CLIENT_IP_HEADER) or "").strip()
            try:
                return str(ipaddress.ip_address(given))
            except ValueError:
                pass  # no address Cloudflare gave: the tunnel's own, like every such request
        return self.client_address[0]

    def _start_session(self, email: str, password: str) -> dict:
        store = self._store()
        token = store.sign_in(email, password)
        self._give_session(token)
        return {"user": store.session(token)}

    def _auth_post(self, path: str, body) -> bool:
        """The sign-in page's and Account page's actions; False for any other path."""
        text = _texts(body)
        # each costs a password hash or may send an email: limited per client address
        if path in PUBLIC_POSTS:
            self._store().addresses.attempt(self._client_address())
        if path == "/api/auth/signin":
            self._json(self._start_session(text("email"), text("password")))
        elif path == "/api/auth/signup":
            store = self._store()
            made = store.sign_up(
                text("email"), text("name"), text("password"), code=text("code"),
                owner_without_code=self.app.local_owner,
            )  # fmt: skip
            self._json(self._start_session(made["email"], text("password")), HTTPStatus.CREATED)
        elif path == "/api/auth/reset":
            self._store().reset_password(text("email"), text("code"), text("password"))
            self._json(self._start_session(text("email"), text("password")))
        elif path == "/api/auth/forgot":
            self._forgot(text("email"))
        elif path == "/api/auth/verify/send":
            store, mailer = self._store(), self._need_mailer()
            email = (self._user() or {})["email"]
            try:
                mailer.verify(email, store.verification_code(email))
            except MailError as e:
                raise _Refused(HTTPStatus.BAD_GATEWAY, str(e)) from None
            self._json({"sent": True})
        elif path == "/api/auth/verify":
            self._store().verify((self._user() or {})["email"], text("code"))
            self._json({"verified": True})
        elif path == "/api/auth/signout":
            self._store().sign_out(self._session)
            self._give_session("")
            self._json({"signed_out": True})
        elif path == "/api/auth/password":
            store = self._store()
            email = (self._user() or {})["email"]
            store.change_password(email, text("current"), text("password"), keep=self._session)
            self._json({"changed": True})
        elif path == "/api/users/invite":
            store = self._need_owner()
            made = self._owner_code(body, store.invite, "invite")
            self._json(store.listing() | made)
        elif path == "/api/users/cancel-invite":
            store = self._need_owner()
            store.cancel_invite(text("email"))
            self._json(store.listing())
        elif path == "/api/users/reset":
            store = self._need_owner()
            made = self._owner_code(body, store.reset_code, "reset")
            self._json(store.listing() | made)
        elif path == "/api/users/disable":
            store = self._need_owner()
            store.set_disabled(text("email"), (body or {}).get("disabled") is True)
            self._json(store.listing())
        elif path == "/api/users/remove":
            store = self._need_owner()
            store.remove(text("email"))
            self._json(store.listing())
        else:
            return False
        return True

    def _get(self, path: str) -> None:
        if path in PAGES:
            self._page(path)
            return
        if path == "/api/auth/options":
            store = self.app.users
            if store is None:
                self._json({"provider": "cloudflare"})
            else:
                mail = {"mail": True} if self.app.mailer else {}
                self._json({"provider": "app", "sign_up": "invite"} | mail)
            return
        if path == "/api/users":
            self._json(self._need_owner().listing())
            return
        if path in STATIC:
            name, kind = STATIC[path]
            text = (resources.files("job_pipeline") / "ui_files" / name).read_text(encoding="utf-8")
            if name == "index.html":
                if self._user() is not None:
                    try:
                        self._ws()  # opening the page makes the account's own folder
                    except accounts.AccountError:
                        pass  # the page itself says why, when it asks for its data
                text = text.replace("{{TOKEN}}", self.app.token)
            self._send(text.encode("utf-8"), kind)
            return
        if path in SET_UP_GETS or path.startswith((PACKET_PATH, REVIEW_PATH)):
            self._need_profile()
        if path == "/api/auth/me":
            self._json(self._me())
        elif path == "/api/jobs":
            self._json(self._jobs())
        elif path == "/api/jobs/removed":
            self._json(self._removed_jobs())
        elif path == "/api/jobs/links":
            self._json(self._links())
        elif path == "/api/runs":
            self._json({"runs": self._ws().runs.snapshot()})
        elif path == "/api/companies":
            self._json(self._companies())
        elif path == "/api/companies/more":
            self._json(self._found_companies())
        elif path == "/api/onboarding":
            # with what a finished survey's sync would keep, so a reload still shows it
            view = self._ws().sync_profile(self._onboarding().view(), dry_run=True)
            store = self._onboarding()
            self._json(view | self._variants(store) | self._mission_rating(store))
        elif path == MISSIONS_PATH:
            self._json(self._mission_rating(self._onboarding()))
        elif path == VARIANTS_PATH:
            self._json(self._variants(self._onboarding()))
        elif path == "/api/onboarding/companies":
            self._json(self._suggestion(self._onboarding()))
        elif path == "/api/onboarding/commute":
            self._json(self._commute(self._onboarding()))
        elif path == "/api/onboarding/pull":
            self._json(self._ws().pull.snapshot())
        elif path.startswith(UPLOAD_PATH):
            self._uploaded(path.removeprefix(UPLOAD_PATH))
        elif path == LETTER_DRAFT_PATH:
            self._letter_draft()
        elif path == "/api/ai-key":
            self._json(self._ai_key())
        elif path == "/api/ai-key/claude":
            self._json(self._claude_login())
        elif path == "/api/scan":
            scan = self._ws().scan_run
            self._json(scan.snapshot() if scan else {"state": "unavailable"})
        elif path == "/api/discover":
            disc = self._ws().discovery
            self._json(disc.snapshot() if disc else {"state": "unavailable"})
        elif path in INTERVIEW_GETS:
            query = parse_qs(self.path.partition("?")[2])
            self._interviews(path, {k: v[-1] for k, v in query.items()})
        elif path in PACKET_GETS:
            self._packets(
                path, {k: v[-1] for k, v in parse_qs(self.path.partition("?")[2]).items()}
            )
        elif path.startswith(PACKET_PATH):
            self._download(path.removeprefix(PACKET_PATH))
        elif path.startswith(REVIEW_PATH):
            self._review(path.removeprefix(REVIEW_PATH))
        elif path == EXPORT_PATH:
            self._export()
        else:
            raise _Refused(HTTPStatus.NOT_FOUND, f"no such page: {path}")

    def _prefs(self) -> Prefs:
        """The account's prefs with its survey answers on top: what its jobs are ranked by."""
        store = self._onboarding()
        return survey.prefs_for_answers(self._ws().prefs(), store.answers(), store.commute())

    def _survey_titles(self) -> tuple[str, ...]:
        """The account's survey job titles, most wanted first: its own category choices."""
        return survey.titles_answered(self._onboarding().answers())

    def _stored(self, removed: bool = False) -> tuple[list[dict], bool]:
        """The account's stored jobs (with removed, only the ones the person removed), and
        whether it has no database yet (viewing the page never creates one)."""
        try:
            with self._ws().open_db() as db:
                return db.list(removed=removed), False
        except NoDatabase:
            return [], True

    def _removed_jobs(self) -> dict:
        """The jobs the person removed, most recently removed first, for the page's Removed
        jobs list: {"jobs": [{id, company, title, status, url, removed (its date)}]}. Those of
        unchecked companies are left out, as the table leaves them out."""
        rows, _ = self._stored(removed=True)
        rows = sorted(self._shown(rows), key=lambda r: (r["removed"], r["id"]), reverse=True)
        keys = ("id", "company", "title", "status", "url", "removed")
        return {"jobs": [{k: r.get(k) or "" for k in keys} for r in rows]}

    def _check_links(self, body) -> dict:
        """Start checking the links of the account's saved jobs shown on its table ({}), leaving
        out the ones it has started on; the check's view, as _links gives it."""
        if body not in (None, {}):
            raise _Refused(HTTPStatus.BAD_REQUEST, "send {}")
        rows, _ = self._stored()
        self._ws().links.start(self._shown(rows))
        return self._links()

    def _links(self) -> dict:
        """The latest check of the saved jobs' links: {"state": idle|running|done|failed,
        "total", "checked", "error", "jobs": [{id, company, title, url, problem, dead}]}. Only
        jobs still on the table and not started on since are listed, so one removed (or put
        back) leaves (or rejoins) the list."""
        view = self._ws().links.snapshot()
        if "jobs" in view:
            rows, _ = self._stored()
            here = {r["id"] for r in self._shown(rows) if link_check.checkable(r)}
            view["jobs"] = [j for j in view["jobs"] if j["id"] in here]
        return view

    def _unticked(self) -> set[str]:
        """The norm()ed names of the companies unchecked on the Companies tab, whose jobs the
        Jobs tab hides."""
        companies = self._onboarding().answers().get("companies")
        return {
            norm(c.get("name"))
            for c in (companies if isinstance(companies, list) else [])
            if isinstance(c, dict) and not c.get("selected")
        }

    def _shown(self, rows: list[dict]) -> list[dict]:
        """rows without the jobs of companies unchecked on the Companies tab."""
        off = self._unticked()
        return [r for r in rows if norm(r.get("company")) not in off]

    def _job_and_table(self, row: dict, rows: list[dict]) -> tuple[dict, list[dict]]:
        """The job as the table shows it and the shown table ranked again; a job of an
        unticked company is still returned, though the table leaves it out."""
        ws = self._ws()
        prefs = self._prefs()
        table = job_rows(self._shown(rows), prefs, ws.applications)
        job = next((r for r in table if r["id"] == row["id"]), None)
        if job is None:
            job = job_rows([row], prefs, ws.applications)[0]
        return job, table

    def _jobs(self) -> dict:
        """The Jobs tab: every stored job but those of companies unchecked on the Companies tab
        (hidden says how many those are), best first."""
        ws = self._ws()
        prefs = self._prefs()
        rows, missing = self._stored()
        shown = self._shown(rows)
        return {
            "columns": columns_for(self._survey_titles()),
            "layout": ws.columns.load(),
            "jobs": job_rows(shown, prefs, ws.applications),
            "hidden": len(rows) - len(shown),
            "removed": len(self._shown(self._stored(removed=True)[0])),
            "no_database": missing,
            "statuses": list(STATUSES),
            "ai": ws.may_use_ai(),
            "agent": ws.may_run_agent(),  # may build packets (the Apply and review buttons)
            "builders": accounts.builders(),
            # Which apply switches a run gets unless the person picks (the Apply dialog's ticks).
            "apply_options": {k: f in ws.apply_args for k, f in APPLY_SWITCHES.items()},
            "has_data": has_account_data(rows, ws.onboarding.folder, ws.applications),
        }

    def _post(self, path: str) -> None:
        self._check_caller()
        if self._user() is not None:
            self._ws()  # before the body, which can take a while to come: see _ws
        if path.startswith(UPLOAD_PATH):
            self._json(self._ws().sync_profile(self._upload(path.removeprefix(UPLOAD_PATH))))
            return
        if path == ATTACH_PATH:
            self._json(self._onboarding().save_attachment(*self._file_body()))
            return
        if path in SET_UP_POSTS and path != "/api/add":
            self._need_profile()
        if path == PACKET_UPLOAD:
            self._packet_upload()
            return
        if path == PACKET_REPLACE:
            self._packet_replace()
            return
        body = self._body()
        if path.startswith(("/api/auth/", "/api/users/")) and self._auth_post(path, body):
            return
        if path == "/api/add":
            clean_url = self._validate_manual_url(body)
            self._need_profile()
            self._json(self._add_manual(body, clean_url=clean_url), HTTPStatus.CREATED)
            return
        if path == "/api/apply":
            self._json(self._apply(body), HTTPStatus.ACCEPTED)
        elif path == "/api/open":
            self._json(self._open(body))
        elif path == "/api/runs/answer":
            self._json({"run": self._answer(body)})
        elif path in PACKET_POSTS and (
            path != "/api/review/revise" or (isinstance(body, dict) and "job_id" in body)
        ):
            self._packets(path, body)
        elif path == "/api/review/revise":
            self._json({"run": self._revise(body)}, HTTPStatus.ACCEPTED)
        elif path == "/api/review/undo":
            self._json(self._undo(body))
        elif path == "/api/review/add":
            self._json({"run": self._add_piece(body)}, HTTPStatus.ACCEPTED)
        elif path == "/api/review/form":
            self._json(self._check_form(body))
        elif path == "/api/review/form/browser":
            self._json({"run": self._read_form_in_browser(body)}, HTTPStatus.ACCEPTED)
        elif path == "/api/review/remove":
            self._json(self._remove_piece(body))
        elif path == "/api/onboarding/answer":
            step_id = self._step(body)
            if step_id == "companies":  # "base": the list the page showed, before its changes
                view = self._onboarding().answer_companies(body.get("value"), body.get("base"))
            else:
                view = self._onboarding().answer(step_id, body.get("value"))
            if step_id == "personal":
                self._draft_commute(self._onboarding())
            elif step_id == "titles":
                self._draft_variants(self._onboarding())
            elif step_id == "causes":
                self._rerate_missions()
            elif step_id == "companies":
                self._drop_unticked_scans()
                self._classify_typed_in(
                    [
                        c["name"]
                        for c in self._onboarding().answers().get("companies") or []
                        if c.get("custom") and not c.get("type")
                    ]
                )
            view = self._ws().sync_profile(view)
            if step_id == "titles":
                view |= self._variants(self._onboarding())
            elif step_id == "causes":
                view |= self._mission_rating(self._onboarding())
            self._json(view)
        elif path in (f"{VARIANTS_PATH}/add", f"{VARIANTS_PATH}/remove", f"{VARIANTS_PATH}/draft"):
            self._json(self._edit_variants(path.removeprefix(f"{VARIANTS_PATH}/"), body))
        elif path == "/api/onboarding/skip":
            self._json(self._ws().sync_profile(self._onboarding().skip(self._step(body))))
        elif path == "/api/onboarding/use-answers":
            self._json(self._use_answers())
        elif path == f"{LETTER_DRAFT_PATH}/remove":
            self._json(self._onboarding().drop_letter_draft())
        elif path == "/api/onboarding/companies":
            self._json(self._suggest(body), HTTPStatus.ACCEPTED)
        elif path == "/api/onboarding/company-count":
            count = body.get("count") if isinstance(body, dict) else None
            self._json(self._onboarding().save_count(count))
        elif path == "/api/onboarding/titles":
            self._json(self._titles())
        elif path == "/api/onboarding/commute":
            self._json(self._redraft_commute(), HTTPStatus.ACCEPTED)
        elif path == "/api/onboarding/pull":
            self._json(self._pull(), HTTPStatus.ACCEPTED)
        elif path == "/api/scan":
            self._json(self._scan(body), HTTPStatus.ACCEPTED)
        elif path == "/api/update":
            self._json(self._edit(body))
        elif path == "/api/jobs/remove":
            self._json(self._remove_job(body))
        elif path == "/api/jobs/restore":
            self._json(self._restore_jobs(body))
        elif path == "/api/jobs/links":
            self._json(self._check_links(body), HTTPStatus.ACCEPTED)
        elif path == "/api/jobs/toggle":
            self._json(self._toggle_job(body))
        elif path == "/api/jobs/unmark":
            self._json(self._unmark(body))
        elif path == "/api/order":
            self._json(self._order(body))
        elif path == "/api/columns":
            self._json(self._save_columns(body))
        elif path == "/api/discover":
            self._json(self._discover(body), HTTPStatus.ACCEPTED)
        elif path == "/api/companies/add":
            self._json(self._add_company(body), HTTPStatus.CREATED)
        elif path == "/api/companies/more":
            self._json(self._find_companies(body), HTTPStatus.ACCEPTED)
        elif path == "/api/companies/more/add":
            self._json(self._add_found(body), HTTPStatus.CREATED)
        elif path == "/api/companies/select":
            self._json(self._select_company(body))
        elif path == "/api/companies/toggle":
            self._json(self._toggle_company(body))
        elif path == "/api/companies/notes":
            self._json(self._company_notes(body))
        elif path == "/api/companies/remove":
            self._json(self._remove_company(body))
        elif path == "/api/companies/rescan":
            self._json(self._rescan(body), HTTPStatus.ACCEPTED)
        elif path == "/api/companies/refresh":
            self._json(self._refresh_companies(body), HTTPStatus.ACCEPTED)
        elif path == "/api/companies/board":
            self._json(self._set_board(body))
        elif path == "/api/companies/widths":
            self._json(self._save_company_widths(body))
        elif path == "/api/ai-key":
            self._json(self._save_ai_key(body))
        elif path == "/api/ai-key/validate":
            self._json(self._validate_ai_key(body))
        elif path == "/api/ai-key/switch":
            self._json(self._switch_ai_provider(body))
        elif path == "/api/ai-key/remove":
            self._json(self._remove_ai_key(body))
        elif path == "/api/ai-key/device":
            self._json(self._start_device(body))
        elif path == "/api/ai-key/device/poll":
            self._json(self._poll_device())
        elif path == "/api/ai-key/claude":
            self._json(self._claude_login(start=True))
        elif path == "/api/ai-key/claude/type":
            self._json(self._type_into_claude(body))
        elif path == "/api/ai-key/claude/cancel":
            self._claude().cancel()
            self._json(self._claude_login())
        elif path == "/api/ai-key/oauth":
            self._json(self._start_ai_sign_in(body))
        elif path == "/api/ai-key/oauth/finish":
            self._json(self._finish_ai_sign_in(body))
        elif path == "/api/ai-key/cap":
            self._json(self._set_ai_cap(body))
        elif path in INTERVIEW_POSTS:
            self._interviews(path, body)
        else:
            raise _Refused(HTTPStatus.NOT_FOUND, f"no such action: {path}")

    def _use_answers(self) -> dict:
        """The summary's "Use my answers instead": replace the values the person wrote in their
        own prefs file and applicant profile with the finished survey's answers."""
        ws = self._ws()
        view = ws.onboarding.view()
        if not view.get("complete"):
            raise _Refused(HTTPStatus.CONFLICT, "finish the survey first")
        return ws.sync_profile(view, force=True)

    def _interviews(self, path: str, payload) -> None:
        """An Interview Prep request, answered by its interview_api handler over the signed-in
        account's own folder. The prep routes get the account's own AI and whether it has any
        (Workspace.own_key), so one without its own AI gets the set-up prompt
        (interview_api.SETUP_REQUIRED) and the server's AI account is never asked."""
        handler = interview_api.ENDPOINTS.get((self.command, path))
        if handler is None:
            raise _Refused(HTTPStatus.NOT_FOUND, f"no such action: {path}")
        ws = self._ws()
        folder = ws.account_folder()
        if path in INTERVIEW_PREP_POSTS:
            status, body = handler(
                folder, payload, ai=ws.own_ai_caller(), ai_configured=ws.own_key,
                read_posting=ws.read_posting,
            )  # fmt: skip
        else:
            status, body = handler(folder, payload)
        self._json(body, status)

    def _packets(self, path: str, payload) -> None:
        """A packet request, answered by its packet_api handler over the signed-in account's
        own folder. Generating and revising get the account's own AI and whether it has any,
        so one without gets the set-up prompt and the server's AI account is never asked; an
        approval is recorded under the signed-in account's name, whatever the page sent. Both
        are refused (409) while a run is queued for or working on the job's packet. The
        archive is refused (403) until the packet is approved."""
        handler = packet_api.ENDPOINTS.get((self.command, path))
        if handler is None:
            raise _Refused(HTTPStatus.NOT_FOUND, f"no such action: {path}")
        ws = self._ws()
        folder = ws.account_folder()
        exporters = getattr(ws.previews, "exporters", None)
        if not isinstance(payload, dict):
            payload = {}

        def working(job_id: int) -> bool:
            return job_id in ws.runs.active_ids()

        if path in PACKET_AI_POSTS:
            status, body = handler(
                folder, payload, ai=ws.own_ai_caller(), ai_configured=ws.own_key,
                exporters=exporters, working=working, read_posting=ws.read_posting,
            )  # fmt: skip
        elif path == "/api/review/approve":
            who = accounts.identity(self._user() or {}) if self._user() else ""
            status, body = handler(
                folder, {**payload, "approved_by": who}, exporters=exporters, working=working
            )  # fmt: skip
        elif path == PACKET_REPLACE:
            status, body = handler(folder, payload, exporters=exporters, working=working)
        elif path == "/api/review/packet.zip":
            self._send_archive(folder, payload, exporters)
            return
        else:
            status, body = handler(folder, payload, exporters=exporters)
        self._json(body, status)

    def _packet_upload(self) -> None:
        """A resume/CV upload into the signed-in account's own uploads folder: the raw file
        (octet-stream, its name percent-encoded in X-File-Name) or {"name", "data": base64}."""
        kind = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if kind == "application/json":
            payload = self._body()
        else:
            name, data = self._file_body()
            payload = {"name": name, "data": data}
        status, body = packet_api.upload_resume(self._ws().account_folder(), payload)
        self._json(body, status)

    def _packet_replace(self) -> None:
        """The person's own edited .docx in place of a document of the signed-in account's
        packet: the raw file, for the job_id and piece the address names."""
        query = parse_qs(self.path.partition("?")[2])
        asked = {k: query[k][-1] for k in ("job_id", "piece") if k in query}
        name, data = self._file_body()
        self._packets(PACKET_REPLACE, {**asked, "name": name, "data": data})

    def _send_archive(self, folder: Path, payload: dict, exporters) -> None:
        """The approved packet archive as a download; anything else the handler says (an
        unapproved packet is 403), as its JSON error."""
        status, body, archive = packet_api.export_archive(folder, payload, exporters=exporters)
        if archive is None:
            self._json(body, status)
            return
        with archive.open("rb") as handle:
            self._send_file(
                handle, "application/zip",
                disposition=f'attachment; filename="{quote(body["packet"])}.zip"',
            )  # fmt: skip

    def _need_profile(self) -> None:
        """Refuse a jobs, companies or runs request until the account's setup survey has what
        they need (survey.set_up): every step that asks for something answered."""
        if not survey.set_up(self._onboarding().answers()):
            raise _Refused(HTTPStatus.CONFLICT, SET_UP_FIRST)

    def _check_caller(self) -> None:
        """Only the page itself may start or open anything: it alone has the token, and a
        browser sends another site's Origin with its requests."""
        token = self.headers.get(TOKEN_HEADER) or ""
        if not hmac.compare_digest(token.encode(), self.app.token.encode()):
            raise _Refused(HTTPStatus.FORBIDDEN, "missing or wrong page token: reload the page")
        origin = self.headers.get("Origin")
        if origin is not None and origin.lower() not in self._page_origins():
            raise _Refused(HTTPStatus.FORBIDDEN, f"requests from {origin} are not allowed")

    def _user(self) -> dict | None:
        return getattr(self, "user", None)

    def _ws(self) -> Workspace:
        """The signed-in account's Workspace: the only data this request can reach. The same one
        for the whole request, so one that began before the account was removed never goes on in
        the files of the person invited after."""
        if self._space is None:
            self._space = self.app.workspace_for(self._user())
        return self._space

    def _onboarding(self) -> survey.Onboarding:
        return self._ws().onboarding

    def _ai_place(self) -> str:
        """Where this account connects its AI, for a message."""
        cred = self._ws().credential
        in_portal = cred is not None and cred.profile() is not None
        return "your AI profile in the portal" if in_portal else "your Profile"

    def _no_ai(self, what: str) -> str:
        """Why this account can't do what (it would spend the server's AI account), or ""."""
        ws = self._ws()
        if ws.may_use_ai():  # on the server's AI account, or its own keys
            return ""
        who = accounts.identity(self._user() or {})
        own = ws.credential is not None and ws.credential.available()
        if own:
            return (
                f"{what} needs AI: connect your own (Anthropic, OpenRouter, OpenAI or Gemini) "
                f"in {self._ai_place()}, or ask whoever runs this server to let you use theirs"
            )
        return (
            f"{what} uses the server's AI account, which {who} isn't allowed to use: "
            f"ask whoever runs this server to add you to {accounts.AI_VAR}"
        )

    def _need_ai(self, what: str) -> None:
        """Refuse what would spend the server's AI account for an account not allowed to."""
        if reason := self._no_ai(what):
            raise _Refused(HTTPStatus.FORBIDDEN, reason)

    def _need_agent(self, what: str, setup_required: bool = False) -> None:
        """Refuse what runs the Claude Code agent (a packet build, revision or browser read) for
        an account whose AI can't sign it in (403). setup_required (building or revising a
        packet): an account with no AI at all gets llm.AISetupRequired instead, 409
        ``{"error", "code": "ai_setup_required"}`` as every web AI action answers, with
        nothing launched. The server's AI counts only when the owner opted in (ws.ai,
        llm.host_ai_opted_in)."""
        ws = self._ws()
        if setup_required and not ws.may_use_ai():
            raise AISetupRequired(
                f"{what} needs AI: connect your own ({accounts.builders()}) in {self._ai_place()}"
            )
        self._need_ai(what)
        if not ws.may_run_agent():
            profile = ws.credential.profile() if ws.credential is not None else None
            if profile and profile["error"]:  # what it needs may be connected there
                raise AIUnreachable(profile["error"])
            raise _Refused(
                HTTPStatus.FORBIDDEN,
                f"{what} needs {accounts.builders()}: connect one in " + self._ai_place(),
            )

    # --- the account's own AI: keys saved and removed here, never sent back ---

    def _ai_key(self) -> dict:
        ws = self._ws()
        cred = ws.credential
        if cred is None or not cred.available():
            return {"available": False, "saved": False, "error": ""}
        error, connected, active, preferred = "", [], None, None
        try:
            connected = cred.providers()
            active = cred.active_provider()
            preferred = cred.preferred_provider()
        except accounts.CredentialError as e:
            error = redact.paths(str(e))
        error = error or cred.take_notice()
        profile = cred.profile()
        if profile and not error:
            error = profile["error"]
        every, caps = cred.cap(), cred.caps()

        def cap_of(p: str) -> dict | None:
            if p not in PROVIDER_KEY_VARS:
                return None
            cap = caps.get(p, every)  # None: the model list's; math.inf: none, not for JSON
            return {
                "monthly_usd": None if cap is None or cap == math.inf else cap,
                "own": cap is not None,
                "default": ws.own_cap_defaults.get(p),
            }

        user = self._user()
        return {
            "available": True,
            # whose view it is: the page keeps a key being typed only for the same account
            "account": accounts.identity(user) if user else "",
            "saved": cred.saved(),
            "can_save": cred.can_save(),
            "error": error,
            "profile": {"page": profile["page"]} if profile else None,
            "active_provider": active,
            "preferred_provider": preferred,
            "providers": [
                ai_provider(p, p.id in connected, cred, active=(p.id == active), cap=cap_of(p.id))
                for p in cred.known.values()
                # the owner's plans only once their profile gives them: nobody connects them here
                if p.id in accounts.PROVIDERS or p.id in connected
            ],
            "ai": ws.may_use_ai(),
            "agent": ws.may_run_agent(),
            "builders": accounts.builders(),
        }

    def _credential(self) -> accounts.Credential:
        cred = self._ws().credential
        if cred is None or not cred.available():
            raise _Refused(
                HTTPStatus.CONFLICT,
                "this server can't keep your own AI key: ask whoever runs it to set "
                f"{accounts.SECRET_VAR}",
            )
        return cred

    def _save_ai_key(self, body) -> dict:
        """{"key": a key, "provider": whose (default Anthropic)}: checked with that provider,
        then saved."""
        cred = self._credential()
        key = body.get("key") if isinstance(body, dict) else None
        if not isinstance(key, str):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"key": your API key, "provider": whose}')
        try:
            checked = cred.save(key, body.get("provider", accounts.ANTHROPIC))
        except accounts.CredentialError as e:
            raise _Refused(HTTPStatus.BAD_REQUEST, redact.paths(str(e))) from None
        return self._ai_key() | {"checked": checked}

    def _validate_ai_key(self, body) -> dict:
        """{"provider": whose}: re-validate a connected provider's saved credential."""
        cred = self._credential()
        provider_id = body.get("provider") if isinstance(body, dict) else None
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise _Refused(
                HTTPStatus.BAD_REQUEST, 'send {"provider": whose credential to validate}'
            )
        try:
            checked = cred.validate(provider_id.strip())
        except accounts.CredentialError as e:
            raise _Refused(HTTPStatus.BAD_REQUEST, redact.paths(str(e))) from None
        return self._ai_key() | {"validated": provider_id.strip(), "checked": checked}

    def _switch_ai_provider(self, body) -> dict:
        """{"provider": whose, or null}: switch the active connected AI provider."""
        cred = self._credential()
        if not isinstance(body, dict) or "provider" not in body:
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"provider": whose, or null}')
        provider_id = body.get("provider")
        if provider_id is not None and not isinstance(provider_id, str):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"provider": whose, or null}')
        try:
            switched = cred.set_preferred(
                provider_id.strip() if isinstance(provider_id, str) else None
            )
        except accounts.CredentialError as e:
            raise _Refused(HTTPStatus.BAD_REQUEST, redact.paths(str(e))) from None
        return self._ai_key() | {"switched": switched}

    def _set_ai_cap(self, body) -> dict:
        """The monthly cap on the account's own keys: {"monthly_usd": amount, or null for none,
        "provider": whose key}; with no provider, every one's."""
        cred = self._credential()
        if not isinstance(body, dict) or "monthly_usd" not in body:
            raise _Refused(
                HTTPStatus.BAD_REQUEST, 'send {"monthly_usd": an amount in USD, or null for no cap}'
            )
        provider_id = body.get("provider")
        if provider_id is not None and not isinstance(provider_id, str):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send "provider" as whose key the cap is on')
        try:
            cred.set_cap(body["monthly_usd"], provider_id)
        except accounts.CredentialError as e:
            raise _Refused(HTTPStatus.BAD_REQUEST, redact.paths(str(e))) from None
        return self._ai_key()

    def _remove_ai_key(self, body=None) -> dict:
        """{"provider": whose key to delete}; with none, every saved key."""
        provider = body.get("provider") if isinstance(body, dict) else None
        try:
            self._credential().remove(provider)
        except accounts.CredentialError as e:
            raise _Refused(HTTPStatus.BAD_REQUEST, redact.paths(str(e))) from None
        return self._ai_key()

    def _start_ai_sign_in(self, body) -> dict:
        """{"provider": one that connects by signing in}: the link to send the person to. It
        comes back to this page (through the same sign-in check as every request), whose
        script then finishes it."""
        cred = self._credential()
        provider = body.get("provider") if isinstance(body, dict) else None
        return_to = body.get("return_to") if isinstance(body, dict) else "/"
        page_path = ACCOUNT_PAGE if return_to == ACCOUNT_PAGE else "/"
        host = (self.headers.get("Host") or "").strip().lower()  # one of _origins: checked
        scheme = "https" if self.app.hostname else "http"
        if not self.app.hostname and host.startswith(f"{HOST}:"):
            host = "localhost:" + host.rsplit(":", 1)[1]  # sign-ins come back to localhost
        callback = f"{scheme}://{host}{page_path}?{AI_CONNECT_PARAM}={provider}"
        try:
            return {"url": cred.start_oauth(provider, callback)}
        except accounts.CredentialError as e:
            raise _Refused(HTTPStatus.BAD_REQUEST, redact.paths(str(e))) from None

    def _start_device(self, body) -> dict:
        """{"provider": one that signs in with a device code}: the code to type, and where."""
        provider = body.get("provider") if isinstance(body, dict) else None
        try:
            return self._credential().start_device(provider)
        except accounts.CredentialError as e:
            raise _Refused(HTTPStatus.BAD_REQUEST, redact.paths(str(e))) from None

    def _poll_device(self) -> dict:
        """Whether the person finished the device sign-in: {"state": "pending", "interval"},
        or "connected" with the AI view. A 503 is worth asking again; a 400 ends the sign-in."""
        try:
            done = self._credential().poll_device()
        except accounts.GitHubUnreachable as e:
            raise _Refused(HTTPStatus.SERVICE_UNAVAILABLE, redact.paths(str(e))) from None
        except accounts.CredentialError as e:
            raise _Refused(HTTPStatus.BAD_REQUEST, redact.paths(str(e))) from None
        return self._ai_key() | done if done["state"] == "connected" else done

    def _claude(self):
        """The account's Claude Code sign-in (claude_login.ClaudeLogin)."""
        cred = self._credential()
        if cred.claude is None or (reason := cred.claude.unavailable()):
            raise _Refused(
                HTTPStatus.CONFLICT,
                (reason if cred.claude is not None else "")
                or "this server can't sign in to Claude",
            )
        return cred.claude

    def _claude_login(self, start: bool = False) -> dict:
        """The Claude sign-in terminal: what Claude Code shows, and whether it has signed in."""
        claude = self._claude()
        try:
            return claude.start() if start else claude.snapshot()
        except (OSError, RuntimeError) as e:
            logging.getLogger(__name__).warning("claude auth login: %s", e)
            raise _Refused(HTTPStatus.CONFLICT, "couldn't start Claude Code's sign-in") from None

    def _type_into_claude(self, body) -> dict:
        """{"text": one line}: typed into Claude Code's sign-in, as into a terminal."""
        text = body.get("text") if isinstance(body, dict) else None
        if not isinstance(text, str) or "\n" in text or "\r" in text or len(text) > CLAUDE_TYPED:
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"text": one line to type}')
        try:
            return self._claude().send(text)
        except RuntimeError as e:
            raise _Refused(HTTPStatus.CONFLICT, str(e)) from None

    def _finish_ai_sign_in(self, body) -> dict:
        """{"code", "state"}: what the provider's sign-in came back with, exchanged for its key."""
        cred = self._credential()
        code = body.get("code") if isinstance(body, dict) else None
        state = body.get("state") if isinstance(body, dict) else None
        try:
            checked = cred.finish_oauth(code, state)
        except accounts.CredentialError as e:
            raise _Refused(HTTPStatus.BAD_REQUEST, redact.paths(str(e))) from None
        return self._ai_key() | {"checked": checked}

    def _body(self):
        kind = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if kind != "application/json":
            raise _Refused(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "send JSON")
        size = self._size(MAX_BODY)
        try:
            return json.loads(self._read(size) or b"null")
        except ValueError:
            raise _Refused(HTTPStatus.BAD_REQUEST, "not valid JSON") from None

    def _size(self, limit: int) -> int:
        """The request body's size from Content-Length, refused when over limit."""
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = -1
        if size < 0:
            raise _Refused(HTTPStatus.BAD_REQUEST, "bad request size")
        if size > limit:
            raise _Refused(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"too big: at most {limit} bytes")
        return size

    # --- the setup survey ---

    @staticmethod
    def _step(body) -> str:
        step_id = body.get("step") if isinstance(body, dict) else None
        if not isinstance(step_id, str):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"step": question id, ...}')
        return step_id

    def _upload(self, step_id: str) -> dict:
        """Save the request's bytes as an upload step's file: the raw file, not a form, with its
        name percent-encoded in X-File-Name."""
        survey.step(step_id)  # an unknown step is refused before anything is read
        return self._onboarding().save_file(step_id, *self._file_body())

    def _file_body(self) -> tuple[str, bytes]:
        """An uploaded file's name (from X-File-Name) and bytes (the raw request body)."""
        kind = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if kind != "application/octet-stream":
            raise _Refused(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "send the file's bytes")
        data = self._read(self._size(survey.UPLOAD_LIMIT))
        return unquote(self.headers.get("X-File-Name") or ""), data

    def _suggest(self, body) -> dict:
        """Start asking the AI for companies from the saved fields, job titles, ranked company
        types and home, in the background: it can take minutes, longer than a proxy waits for
        one reply (Cloudflare gives up after 100 seconds), so the page polls _suggestion. A
        {"count": n} body saves how many to ask for first; without one, the saved number. A
        suggestion already running for this profile carries on instead of starting again."""
        store = self._onboarding()
        given = isinstance(body, dict) and "count" in body
        count = survey.check_count(body["count"]) if given else None
        basis = survey.suggest_basis(store.answers())
        if not basis["fields"] or not basis["titles"]:
            raise _Refused(HTTPStatus.CONFLICT, "answer the field and job title questions first")
        self._need_ai("Suggesting companies")
        if count is not None:
            basis = store.save_count(count)["basis"]
        own_ai = self._ws().own_ai
        key = str(store.folder)
        with self.app._drafting_lock:
            running = (self.app._suggesting.get(key) or {}).get("state") == "running"
            if not running:
                self.app._suggesting[key] = {"state": "running", "error": ""}
        if running:
            return self._suggestion(store)

        def work() -> None:
            try:
                store.save_suggestions(basis, self.app.suggest(basis, own_ai()))
                result = {"state": "done", "error": ""}
            except Exception as e:  # noqa: BLE001 - shown on the page, which offers Try again
                logging.getLogger(__name__).exception("couldn't suggest companies")
                why = redact.paths(str(e))
                result = {"state": "failed", "error": f"couldn't suggest companies: {why}"}
            with self.app._drafting_lock:
                self.app._suggesting[key] = result

        self.app.background(work)
        return self._suggestion(store)

    def _suggestion(self, store: survey.Onboarding) -> dict:
        """Where this profile's company suggestion stands, with the last companies kept."""
        with self.app._drafting_lock:
            job = dict(self.app._suggesting.get(str(store.folder)) or {"state": "idle"})
        return {"state": job["state"], "error": job.get("error", ""),
                "suggested": store.view()["suggested"]}  # fmt: skip

    def _titles(self) -> dict:
        """Job titles for each saved field: the built-in list, or titles an AI drafts (once) for
        a field the person added."""
        store = self._onboarding()
        fields = store.answers().get("fields") or []
        if not fields:
            raise _Refused(HTTPStatus.CONFLICT, "answer the field question first")
        drafted = store.view()["titles_suggested"]
        missing = [f for f in survey.needs_ai_titles(fields) if f not in drafted]
        ws = self._ws()
        if missing and self.app.suggest_titles is not None and ws.may_use_ai():
            try:
                new = self.app.suggest_titles(missing, ws.own_ai())
            except LLMError as e:
                logging.getLogger(__name__).exception("couldn't suggest job titles")
                # Not 502: Cloudflare swaps an origin's 502 for its own page, hiding the reason.
                raise _Refused(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    f"couldn't suggest job titles: {redact.paths(str(e))}",
                ) from None
            drafted = store.save_titles(new)["titles_suggested"]
        return {"titles": survey.titles_for(fields, drafted), "titles_suggested": drafted}

    def _redraft_commute(self) -> dict:
        """Draft the commute tiers around the saved home again (Try again), whatever the last
        draft was; no answer changes. A draft already running carries on instead."""
        store = self._onboarding()
        if not survey.home(store.answers()):
            raise _Refused(HTTPStatus.CONFLICT, "answer the basics (your city and state) first")
        self._need_ai("Drafting commute tiers")
        if self.app.draft_commute is None:
            raise _Refused(HTTPStatus.SERVICE_UNAVAILABLE, NO_COMMUTE_DRAFTER)
        self._draft_commute(store, again=True)
        return self._commute(store)

    def _commute(self, store: survey.Onboarding) -> dict:
        """Where the commute tiers around the saved home stand: none (no home yet), drafting
        (with the sizes of the tiers used until it ends, if any), ready (with each tier's size,
        and why when drafting them again failed), failed (with why and no tiers),
        idle (not drafted for this home) or unavailable (this account can't use the AI that
        drafts them)."""
        place = survey.home(store.answers())
        shown = {"state": "none", "home": place, "sizes": {}, "error": ""}
        if not place:
            return shown
        with self.app._drafting_lock:
            drafting = (str(store.folder), place) in self.app._drafting
        saved = store.commute() or {}
        tiers = saved.get("tiers")
        kept = saved.get("home") == place and isinstance(tiers, dict) and tiers
        if kept:
            shown["sizes"] = {str(n): len(ps) for n, ps in tiers.items() if isinstance(ps, list)}
        if drafting:
            return shown | {"state": "drafting"}
        if kept:
            return shown | {"state": "ready", "error": str(saved.get("error") or "")}
        if saved.get("home") == place and saved.get("error"):
            return shown | {"state": "failed", "error": str(saved["error"])}
        if reason := self._no_ai("Drafting commute tiers"):
            return shown | {"state": "unavailable", "error": reason}
        if self.app.draft_commute is None:
            return shown | {"state": "unavailable", "error": NO_COMMUTE_DRAFTER}
        return shown | {"state": "idle"}

    def _draft_commute(self, store: survey.Onboarding, again: bool = False) -> None:
        """Draft commute tiers around the basics' home in the background, unless they are
        being drafted for that home already, or (unless again) drafted for it already. The jobs
        table ranks by them. A draft that ends once the home has changed is discarded."""
        ws = self._ws()
        draft = self.app.draft_commute if ws.may_use_ai() else None
        answers = store.answers()
        place = survey.home(answers)
        saved = store.commute() or {}
        drafted = saved.get("home") == place and saved.get("tiers")
        if draft is None or not place or (drafted and not again):
            return
        key = (str(store.folder), place)
        with self.app._drafting_lock:
            if key in self.app._drafting:
                return
            self.app._drafting.add(key)
        query = survey.home(answers, with_zip=True)

        def finish(tiers: dict | None = None, error: str = "") -> dict:
            # Together, so a home changed back now is seen here or starts a draft of its own.
            with self.app._drafting_lock:
                try:
                    return store.save_commute(place, tiers, error, current_only=True)
                finally:
                    self.app._drafting.discard(key)

        def work() -> None:
            try:
                view = finish(tiers=draft(query, ws.own_ai()))
            except Exception as e:  # noqa: BLE001 - kept for the page; the home still ranks first
                logging.getLogger(__name__).exception("couldn't draft commute tiers")
                finish(error=redact.paths(str(e)) or type(e).__name__)
            else:
                ws.sync_profile(view)  # a finished survey's prefs get the tiers too

        self.app.background(work)

    def _draft_variants(self, store: survey.Onboarding, skip: Iterable[str] = ()) -> None:
        """Draft the other ways each answered job title is written, in the background, once
        per title (a title drafted with none is kept as [] and not asked again). Without AI,
        or if the draft fails, the scan matches the titles alone; the next titles save tries
        again. One run at a time per account: titles saved while it works are drafted next, by
        the same run, which asks for each title at most once. skip: titles to leave out."""
        ws = self._ws()
        draft = self.app.draft_variants if ws.may_use_ai() else None
        if draft is None:
            return
        key = (str(store.folder), "title variants")
        tried = {t.lower() for t in skip}

        def missing() -> list[str]:
            done = tried | {t.lower() for t in store.title_variants()}
            return [t for t in survey.titles_answered(store.answers()) if t.lower() not in done]

        with self.app._drafting_lock:
            if key in self.app._drafting or not missing():
                return  # a run looks at the titles again before it ends
            self.app._drafting.add(key)

        def work() -> None:
            log = logging.getLogger(__name__)
            try:
                while True:
                    with self.app._drafting_lock:  # so a save now is seen here or starts a run
                        titles = missing()
                        if not titles:
                            self.app._drafting.discard(key)
                            return
                    tried.update(t.lower() for t in titles)
                    try:
                        found = draft(titles, ws.own_ai())
                        new = {t: list(found.get(t) or []) for t in titles}
                        store.save_title_variants(new, new_only=True)
                    except Exception:  # noqa: BLE001 - the titles still match by their own words
                        log.exception("couldn't draft job title variants")
            except Exception:  # noqa: BLE001 - the answers can't be read
                log.exception("couldn't look for job titles to draft variants of")
                with self.app._drafting_lock:
                    self.app._drafting.discard(key)

        self.app.background(work)

    def _rerate_missions(self) -> None:
        """Rate the account's stored jobs against its causes as they now stand, in the
        background, when it may use AI (mission.rerate: only scores judged against other
        causes). One run at a time per account: causes saved while it works are rated against
        next, by the same run."""
        ws, rate = self._ws(), self.app.rate_mission
        if rate is None or not ws.may_use_ai():
            return
        store = self._onboarding()
        key = (str(store.folder), "mission")
        with self.app._drafting_lock:
            if key in self.app._drafting:
                return  # it looks at the causes again before it ends
            self.app._drafting.add(key)
            self.app._rerating[key[0]] = {"state": "running", "rated": 0}

        def causes() -> str:
            return survey.prefs_for_answers(ws.prefs(), store.answers(), store.commute()).mission

        def open_db() -> JobDB:
            db = ws.open_db()
            if ws.backups is not None:  # backed up before its first change of the day
                db.backup_dir = ws.backups / date.today().isoformat() / "backup"
            return db

        def work() -> None:
            done: str | None = None
            state, rated = "failed", 0

            def ended() -> None:  # with _drafting_lock held
                self.app._drafting.discard(key)
                self.app._rerating[key[0]] = {"state": state, "rated": rated}

            try:
                own_ai = ws.own_ai()
                while True:
                    with self.app._drafting_lock:  # so a save now is seen here or starts a run
                        now = causes()
                        if now == done:
                            state = "done"
                            ended()
                            return
                    rated += mission.rerate(
                        open_db, now, lambda jobs, c: rate(jobs, c, own_ai), ws.applications
                    ).rated
                    done = now
            except NoDatabase:
                state = "done"  # no jobs yet
            except Exception:  # noqa: BLE001 - the old scores stay until the next save or scan
                logging.getLogger(__name__).exception("couldn't rate the jobs' mission fit again")
            with self.app._drafting_lock:
                ended()

        self.app.background(work)

    def _mission_rating(self, store: survey.Onboarding) -> dict:
        """How rating the stored jobs against the causes stands (_rerate_missions): idle,
        running, done or failed, and how many jobs it gave a new score once it ended."""
        with self.app._drafting_lock:
            rating = self.app._rerating.get(str(store.folder)) or {"state": "idle", "rated": 0}
        return {"mission_rating": rating}

    def _variants(self, store: survey.Onboarding) -> dict:
        """The other ways each job title is written, and whether an AI is drafting some now."""
        with self.app._drafting_lock:
            drafting = (str(store.folder), "title variants") in self.app._drafting
        return {"title_variants": store.title_variants(), "variants_drafting": drafting}

    def _edit_variants(self, action: str, body) -> dict:
        """POST VARIANTS_PATH/add or /remove {"title", "variant"}: change one of the signed-in
        account's job titles' variants; /draft {"title"}: ask the AI for that title's list
        again, replacing it. The variants after it."""
        if not isinstance(body, dict):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"title": job title, ...}')
        store = self._onboarding()
        if action == "add":
            store.add_title_variant(body.get("title"), body.get("variant"))
        elif action == "remove":
            store.remove_title_variant(body.get("title"), body.get("variant"))
        else:
            self._redraft_variants(store, body.get("title"))
        return self._variants(store)

    def _redraft_variants(self, store: survey.Onboarding, title: object) -> None:
        answers = store.answers()
        title = survey.answered_title(answers, title)
        self._need_ai("Drafting other ways to write a job title")
        if self.app.draft_variants is None:
            raise _Refused(HTTPStatus.SERVICE_UNAVAILABLE, "this server can't draft them")
        key = (str(store.folder), "title variants")
        with self.app._drafting_lock:
            if key in self.app._drafting:
                raise _Refused(HTTPStatus.CONFLICT, "the AI is drafting already: try again soon")
            self.app._drafting.add(key)
        try:
            found = self.app.draft_variants([title], self._ws().own_ai())
            store.save_title_variants({title: list(found.get(title) or [])})
        except LLMError as e:
            logging.getLogger(__name__).exception("couldn't redraft job title variants")
            # Not 502: Cloudflare swaps an origin's 502 for its own page, hiding the reason.
            raise _Refused(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"couldn't draft other ways to write it: {redact.paths(str(e))}",
            ) from None
        finally:
            with self.app._drafting_lock:
                self.app._drafting.discard(key)
            # titles saved meanwhile found this running, so they are drafted now
            self._draft_variants(store, skip=survey.titles_answered(answers))

    def _classify_typed_in(self, names: list[str]) -> None:
        """Give the companies the person typed in (the ones in names that are still custom
        with no kind) the kind the AI says, in the background, then fill the prefs file from
        it. A company the AI can't classify keeps no kind and ranks in the middle; one already
        being classified isn't asked about again."""
        ws = self._ws()
        classify = self.app.classify_company if ws.may_use_ai() else None
        if classify is None or not names:
            return
        store = self._onboarding()
        keys = {name: (str(store.folder), "company kind", norm(name)) for name in names}
        with self.app._drafting_lock:
            taken = []
            for name in names:
                if keys[name] not in self.app._drafting:
                    self.app._drafting.add(keys[name])
                    taken.append(name)
        names = taken
        if not names:
            return

        def give(name: str, kind: str):
            def edit(companies: list[dict]) -> list[dict]:
                return [
                    c | {"type": kind}
                    if norm(c.get("name")) == norm(name) and c.get("custom") and not c.get("type")
                    else c
                    for c in companies
                ]

            return edit

        def work() -> None:
            for name in names:
                try:
                    view = store.update_companies(give(name, classify(name, ws.own_ai())))
                except Exception:  # noqa: BLE001 - the company is saved, it just has no kind
                    logging.getLogger(__name__).exception("couldn't classify a typed-in company")
                else:
                    ws.sync_profile(view)
                finally:
                    with self.app._drafting_lock:
                        self.app._drafting.discard(keys[name])

        self.app.background(work)

    def _pull(self) -> dict:
        """Start pulling jobs from the companies kept ticked. Asked again it scans only the ones
        added since, unless the job titles or level changed: then it starts over."""
        store = self._onboarding()
        names = store.selected_companies()
        if not names:
            raise _Refused(HTTPStatus.CONFLICT, "pick the companies to pull jobs from first")
        return self._ws().pull.start(names, survey.pull_basis(store.answers()))

    # --- the Companies tab: the survey's company list, edited in place ---

    def _companies(self) -> dict:
        """Each of the survey's companies as company_rows has it, busy ones by what is
        scanning them now: a rescan from this tab, the Jobs tab's scan or the survey's pull."""
        ws = self._ws()
        listed = self._onboarding().answers().get("companies")
        companies = [c for c in listed if isinstance(c, dict)] if isinstance(listed, list) else []
        busy: dict[str, str] = {}
        pull = ws.pull.snapshot()
        if pull.get("state") == "running":
            for c in pull.get("companies") or []:
                if c.get("state") in ("queued", "running"):
                    busy[norm(c.get("name"))] = c["state"]
        scan = ws.scan_run.snapshot() if ws.scan_run else {}
        if scan.get("state") in ("queued", "running"):
            busy |= {norm(n): scan["state"] for n in scan.get("companies") or []}
        if ws.company_scans is not None:
            busy |= ws.company_scans.states()
        rows, _ = self._stored()
        removed, _ = self._stored(removed=True)
        return {
            "companies": company_rows(companies, ws.book.entries(), rows, busy, removed),
            "can_rescan": ws.company_scans is not None,
            "widths": ws.columns.company_widths(),
        }

    @staticmethod
    def _name(body, what: str = 'send {"name": the company\'s name}') -> str:
        name = body.get("name") if isinstance(body, dict) else None
        if not isinstance(name, str) or not " ".join(name.split()):
            raise _Refused(HTTPStatus.BAD_REQUEST, what)
        return " ".join(name.split())

    def _listed(self, name: str) -> dict:
        """The survey's entry for this company; refused when it isn't on the list."""
        for c in self._onboarding().answers().get("companies") or []:
            if isinstance(c, dict) and norm(c.get("name")) == norm(name):
                return c
        raise _Refused(HTTPStatus.NOT_FOUND, f"{name} isn't one of your companies")

    def _known(self, name: str) -> tuple[str, bool]:
        """A company's name as the list has it (listed=True), else as its stored jobs do
        (listed=False); refused when it is neither."""
        try:
            return str(self._listed(name)["name"]), True
        except _Refused:
            rows, _ = self._stored()
            for row in rows:
                if norm(row.get("company")) == norm(name):
                    return " ".join(str(row["company"]).split()), False
            raise

    def _change_companies(self, name: str, change: Callable[[dict], dict | None]) -> None:
        """Change (or, when change gives None, drop) one listed company's survey entry."""
        self._listed(name)

        def edit(companies: list[dict]) -> list[dict]:
            out = []
            for c in companies:
                if norm(c.get("name")) == norm(name):
                    c = change(c)
                if c is not None:
                    out.append(c)
            return out

        self._onboarding().update_companies(edit)
        self._drop_unticked_scans()

    def _drop_unticked_scans(self) -> None:
        """Drop the queued rescans of companies just removed from the list or unticked."""
        scans = self._ws().company_scans
        if scans is not None:
            scans.keep_only(self._onboarding().selected_companies)

    def _add_company(self, body) -> dict:
        """Add a company by name or career URL (mapping ATS boards via boards.py), ticked by
        default, and queue its first scan when selected."""
        if not isinstance(body, dict):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"name": ...} or {"url": ...}')
        raw_name = body.get("name")
        if raw_name is not None and not isinstance(raw_name, str):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"name": the company\'s name}')
        raw_url = body.get("url")
        if raw_url is not None and not isinstance(raw_url, str):
            raise _Refused(HTTPStatus.BAD_REQUEST, "send the career url as text")
        raw_careers = body.get("careers")
        if raw_careers is not None and not isinstance(raw_careers, str):
            raise _Refused(HTTPStatus.BAD_REQUEST, "send the careers link as text")
        selected = body.get("selected", True)
        if not isinstance(selected, bool):
            raise _Refused(HTTPStatus.BAD_REQUEST, "selected must be true or false")
        name = " ".join((raw_name or "").split())
        link = ((raw_url if raw_url is not None else raw_careers) or "").strip()
        if raw_url is not None and not link and raw_careers:
            link = raw_careers.strip()
        ws = self._ws()
        before = {
            norm(c.get("name"))
            for c in (self._onboarding().answers().get("companies") or [])
            if isinstance(c, dict)
        }
        added_view = ws.book.add(name, url=link, selected=selected)
        added = norm(added_view["name"]) not in before
        if added:
            self._classify_typed_in([added_view["name"]])
        scans = ws.company_scans
        queued = (
            scans.submit([added_view["name"]])
            if (scans is not None and added_view["selected"])
            else []
        )
        return self._companies() | {"added": added, "queued": queued, "company": added_view}

    def _found_companies(self) -> dict:
        """The account's latest search for more companies: {"state": idle, running, done or
        failed, "error", "companies"}, the companies found that aren't on the page yet."""
        with self.app._drafting_lock:
            job = dict(self.app._finding.get(str(self._onboarding().folder)) or {})
        have = {norm(c["name"]) for c in self._companies()["companies"]}
        return {
            "state": job.get("state", "idle"),
            "error": job.get("error", ""),
            "companies": [c for c in job.get("companies", []) if norm(c["name"]) not in have],
        }

    def _find_companies(self, body) -> dict:
        """Ask the AI for {"count": n} companies beyond every one on the Companies tab and the
        ones found before, in the background as _suggest does; the page polls _found_companies.
        Nothing is added to the list: the person picks (_add_found). A search already running
        carries on."""
        count = survey.check_count(body.get("count") if isinstance(body, dict) else None)
        store = self._onboarding()
        answers = store.answers()
        basis = survey.suggest_basis(answers)
        if not basis["fields"] or not basis["titles"]:
            raise _Refused(HTTPStatus.CONFLICT, "answer the field and job title questions first")
        room = survey.COMPANY_LIMIT - len(answers.get("companies") or [])
        if room < 1:
            raise _Refused(
                HTTPStatus.CONFLICT,
                f"your list is full at {survey.COMPANY_LIMIT} companies: remove some first",
            )
        self._need_ai("Finding more companies")
        own_ai = self._ws().own_ai
        key = str(store.folder)
        shown = [c["name"] for c in self._companies()["companies"]]
        with self.app._drafting_lock:
            job = self.app._finding.get(key) or {}
            running = job.get("state") == "running"
            found = list(job.get("companies", []))
            if not running:
                self.app._finding[key] = {"state": "running", "error": "", "companies": found}
        if running:
            return self._found_companies()
        listed = list({norm(n): n for n in [*shown, *(c["name"] for c in found)]}.values())
        basis |= {"count": min(count, room), "listed": listed}

        def work() -> None:
            companies, error = found, ""
            try:
                known = {norm(n) for n in listed}
                new = survey.tidy_found(self.app.suggest(basis, own_ai()))
                companies = found + [c for c in new if norm(c["name"]) not in known]
            except Exception as e:  # noqa: BLE001 - shown on the page, which can ask again
                logging.getLogger(__name__).exception("couldn't find more companies")
                error = f"couldn't find more companies: {redact.paths(str(e))}"
            with self.app._drafting_lock:
                self.app._finding[key] = {
                    "state": "failed" if error else "done", "error": error, "companies": companies,
                }  # fmt: skip

        self.app.background(work)
        return self._found_companies()

    def _add_found(self, body) -> dict:
        """Add the {"names": [...]} picked from the companies found to the list, ticked, with
        the kind, reason and careers link the AI gave, and queue their first scan. One added
        another way meanwhile is left as it is; one that wasn't found is refused."""
        names = body.get("names") if isinstance(body, dict) else None
        if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"names": [companies]}')
        ws, store = self._ws(), self._onboarding()
        with self.app._drafting_lock:
            job = self.app._finding.get(str(store.folder)) or {}
        found = {norm(c["name"]): c for c in job.get("companies", [])}
        for name in names:
            if norm(name) not in found:
                raise _Refused(HTTPStatus.NOT_FOUND, f"{name} isn't one of the companies found")
        picked = [found[key] for key in dict.fromkeys(map(norm, names))]
        added: list[str] = []

        def add(companies: list[dict]) -> list[dict]:
            have = {norm(c.get("name")) for c in companies}
            new = [c for c in picked if norm(c["name"]) not in have]
            added.extend(c["name"] for c in new)
            return companies + new

        ws.sync_profile(store.update_companies(add))
        scans = ws.company_scans
        queued = scans.submit(added) if scans is not None and added else []
        return self._companies() | {
            "added": added, "queued": queued, "more": self._found_companies(),
        }  # fmt: skip

    def _select_company(self, body) -> dict:
        """Tick a company (its jobs show on the Jobs tab and it is scanned) or untick it (its
        jobs are hidden there, never deleted, and scans pass it by)."""
        name = self._name(body)
        selected = body.get("selected")
        if not isinstance(selected, bool):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"name": ..., "selected": true or false}')
        self._change_companies(name, lambda c: c | {"selected": selected})
        return self._companies()

    def _toggle_company(self, body) -> dict:
        """Toggle a listed company on or off, or set selected explicitly."""
        name = self._name(body)
        selected = body.get("selected") if isinstance(body, dict) else None
        if selected is not None and not isinstance(selected, bool):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"name": ..., "selected": true or false}')
        listed = self._listed(name)
        toggled = self._ws().book.toggle(str(listed["name"]), selected)
        self._drop_unticked_scans()
        return self._companies() | {"company": toggled}

    def _company_notes(self, body) -> dict:
        name = self._name(body)
        notes = body.get("notes")
        if not isinstance(notes, str):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"name": ..., "notes": text}')
        known, _ = self._known(name)
        self._ws().book.save_notes(known, notes)
        return self._companies()

    def _remove_company(self, body) -> dict:
        """Take a company off the list for good: its notes and scan record go, and so do its
        jobs that are still untouched (JobDB.remove_company); those you moved on stay. The
        list is changed first, so a removal the survey refuses deletes nothing. A company
        that is only in your stored jobs has no list entry to drop."""
        name = self._name(body)
        known, listed = self._known(name)
        if listed:
            self._change_companies(name, lambda c: None)
        ws = self._ws()
        ws.book.forget(known)
        deleted = kept = 0
        try:
            with self._write_db() as db:
                deleted, kept = db.remove_company(known)
        except NoDatabase:
            pass  # no jobs to delete
        return self._companies() | {"removed": known, "deleted_jobs": deleted, "kept_jobs": kept}

    def _rescan(self, body) -> dict:
        """Queue a rescan of each ticked company named: {"names": [companies]}."""
        names = body.get("names") if isinstance(body, dict) else None
        if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"names": [companies]}')
        scans = self._ws().company_scans
        if scans is None:
            raise _Refused(HTTPStatus.SERVICE_UNAVAILABLE, NO_RESCAN)
        listed = [self._listed(n) for n in names]
        for c in listed:
            if not c.get("selected"):
                raise _Refused(HTTPStatus.CONFLICT, f"Check {c['name']} first to scan it")
        queued = scans.submit(list(dict.fromkeys(str(c["name"]) for c in listed)))
        return self._companies() | {"queued": queued}

    def _set_board(self, body) -> dict:
        """Give a listed company its job board or careers site link ({"name", "url"}), in place
        of any it had, and queue a scan of it when the company is ticked. Refused while it is
        being scanned: that scan reads the board it started with."""
        what = 'send {"name": the company\'s name, "url": its job board link}'
        name = str(self._listed(self._name(body, what))["name"])
        url = body.get("url")
        if not isinstance(url, str) or not url.strip():
            raise _Refused(HTTPStatus.BAD_REQUEST, what)
        ws = self._ws()
        scans = ws.company_scans
        if scans is not None and scans.states().get(norm(name)) == "running":
            raise _Refused(
                HTTPStatus.CONFLICT, f"{name} is being scanned: add the link once that ends"
            )
        view = ws.book.map_source(name, url=url)
        queued = scans.submit([view["name"]]) if scans is not None and view["selected"] else []
        return self._companies() | {"queued": queued, "company": view}

    def _refresh_companies(self, body) -> dict:
        """Queue a refresh scan of one checked company ({"name"}) or all checked companies
        ({} or {"all": true}, or {"names": [...]})."""
        if body is None:
            body = {}
        if not isinstance(body, dict):
            raise _Refused(
                HTTPStatus.BAD_REQUEST,
                'send {}, {"all": true}, {"name": company}, or {"names": [companies]}',
            )
        keys = set(body)
        usage_msg = 'send {}, {"all": true}, {"name": company}, or {"names": [companies]}'
        if not keys or keys == {"all"}:
            if "all" in body and body["all"] is not True:
                raise _Refused(HTTPStatus.BAD_REQUEST, usage_msg)
            targets = self._onboarding().selected_companies()
            if not targets:
                raise _Refused(
                    HTTPStatus.CONFLICT, "Check at least one company first to refresh it"
                )
        elif keys == {"name"}:
            name = self._name(body)
            c = self._listed(name)
            if not c.get("selected"):
                raise _Refused(HTTPStatus.CONFLICT, f"Check {c['name']} first to scan it")
            targets = [str(c["name"])]
        elif keys == {"names"}:
            names = body["names"]
            if (
                not isinstance(names, list)
                or not names
                or not all(isinstance(n, str) and " ".join(n.split()) for n in names)
            ):
                raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"names": [companies]}')
            listed = [self._listed(n) for n in names]
            for c in listed:
                if not c.get("selected"):
                    raise _Refused(HTTPStatus.CONFLICT, f"Check {c['name']} first to scan it")
            targets = list(dict.fromkeys(str(c["name"]) for c in listed))
        else:
            raise _Refused(HTTPStatus.BAD_REQUEST, usage_msg)
        scans = self._ws().company_scans
        if scans is None:
            raise _Refused(HTTPStatus.SERVICE_UNAVAILABLE, NO_RESCAN)
        queued = scans.submit(targets)
        return self._companies() | {"queued": queued}

    def _discover(self, body) -> dict:
        """Start aggregator-assisted online discovery via discovery.py for this account."""
        if body is None:
            body = {}
        if not isinstance(body, dict):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {} or {"queries": [search terms]}')
        disc = self._ws().discovery
        if disc is None:
            raise _Refused(HTTPStatus.SERVICE_UNAVAILABLE, "online discovery is unavailable")
        queries_val = body.get("queries")
        query_val = body.get("query")
        queries: list[str] = []
        if queries_val is not None:
            if not isinstance(queries_val, list) or not all(
                isinstance(q, str) for q in queries_val
            ):
                raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"queries": [search terms]}')
            queries.extend(" ".join(q.split()) for q in queries_val if q.strip())
        if query_val is not None:
            if not isinstance(query_val, str):
                raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"query": search terms}')
            if q := " ".join(query_val.split()):
                queries.append(q)
        filter_prefs = body.get("filter_prefs", False)
        if not isinstance(filter_prefs, bool):
            raise _Refused(HTTPStatus.BAD_REQUEST, "filter_prefs must be true or false")
        return disc.start(queries, filter_prefs=filter_prefs)

    # --- apply and open ---

    def _apply(self, body) -> dict:
        """Queue `job-pipeline apply <ids>`: one run, built in the order given. New jobs are
        built; with "rebuild": true, ready ones are built again (--rebuild, the old packet
        moving to old-N/); with "essays_only": true, only a ready packet's essays are drafted
        again (--essays-only, keeping its resume and letter). "optional_letters" and "essays"
        (true or false) turn those switches on or off for this run, else it gets the server's
        own; no other option is taken. With one job, "apply_url" first saves the link where it
        is applied to ("" clears it). {"run"}, plus for jobs with such a link "form": how its
        form is read (_forms_first)."""
        ids = body.get("ids") if isinstance(body, dict) else None
        if not isinstance(ids, list) or not ids or not all(_is_id(i) for i in ids):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"ids": [job ids]}')
        modes = ("rebuild", "essays_only")
        link = body.get("apply_url")
        if "apply_url" in body and (not isinstance(link, str) or len(set(ids)) != 1):
            raise _Refused(HTTPStatus.BAD_REQUEST, "send apply_url as text, with one job's id")
        unknown = set(body) - {"ids", "apply_url", *modes, *APPLY_SWITCHES}
        switches = set(body) - {"ids", "apply_url"}
        if unknown or not all(isinstance(body[k], bool) for k in switches):
            known = ", ".join(f'"{k}"' for k in (*modes, *APPLY_SWITCHES))
            raise _Refused(HTTPStatus.BAD_REQUEST, f"apply takes only {known}, each true or false")
        rebuild, essays_only = (body.get(k, False) for k in modes)
        if rebuild and essays_only:
            raise _Refused(
                HTTPStatus.BAD_REQUEST,
                "essays_only keeps the resume and letter, rebuild writes them again: send one",
            )
        need = "ready" if rebuild or essays_only else "new"
        only = "only new jobs are built"
        if rebuild:
            only = "only ready packets are rebuilt"
        elif essays_only:
            only = "only a ready packet's essays are redrafted"
        ids = list(dict.fromkeys(ids))
        ws = self._ws()
        self._need_agent("Building an application packet", setup_required=True)
        rows = []
        with ws.open_db() as db:
            for job_id in ids:
                row = self._row(db, job_id)
                rows.append(row)
                status = row["status"]
                if row["removed"]:
                    raise _Refused(HTTPStatus.CONFLICT, removed_message(job_id))
                if status != need:
                    raise _Refused(
                        HTTPStatus.CONFLICT, f"#{job_id} is {status}, not {need}: {only} here"
                    )
        if link is not None:
            self._not_working(ids[0])
            with self._edit_db() as db:
                rows = [self._save_fields(db, ids[0], {"apply_url": link})]
        first, form = self._forms_first(rows)
        flags = list(ws.apply_args)
        for key, flag in APPLY_SWITCHES.items():
            if key in body:
                flags = [f for f in flags if f != flag] + ([flag] if body[key] else [])
        mode = ["--rebuild"] if rebuild else ["--essays-only"] if essays_only else []
        args = ["apply", *map(str, ids), *mode, *flags]
        try:
            run = ws.runs.submit(ids, args, first=first)
        except Conflict as e:
            raise _Refused(HTTPStatus.CONFLICT, str(e)) from None
        except OverLimit as e:
            raise _Refused(HTTPStatus.TOO_MANY_REQUESTS, str(e)) from None
        return {"run": run} | ({"form": form} if form else {})

    def _forms_first(self, rows: list[dict]) -> tuple[list[list[str]], str]:
        """What a build of rows goes through first to read the forms at their apply links, and
        how those are read, for the page to say: "browser" (the browser agent reads one, the
        commands returned), "read" (it did in the last day), "board" (the link's own job board
        serves it), "unread" (this server or account can't read one: the build says so in its
        notes) or "" when no job has such a link."""
        ws = self._ws()
        first, how = [], set()
        for row in rows:
            url = posting.apply_link(row)
            if not url:
                continue
            entry = posting.lookup(ws.effective_sources(), row.get("company") or "")
            if posting.form_on_board(row, entry):
                how.add("board")
            elif ws.browser_forms is None:
                how.add("unread")
            elif ws.browser_forms.recent(row["id"], url) is not None:
                how.add("read")
            elif ws.may_read_in_browser():
                how.add("browser")
                first.append(ws.browser_forms.read_args(row["id"]))
            else:
                how.add("unread")
        return first, next((h for h in ("unread", "browser", "read", "board") if h in how), "")

    def _save_fields(self, db: JobDB, job_id: int, fields: dict) -> dict:
        """Save the person's edit of a job's fields and return its row. A browser read of the
        form at an apply link they changed is dropped, so it is never taken for the new one's."""
        before = db.get(job_id)["apply_url"]
        db.edit(job_id, date.today().isoformat(), titles=self._survey_titles(), **fields)
        row = db.get(job_id)
        kept = self._ws().browser_forms
        if kept is not None and row["apply_url"] != before:
            kept.forget(job_id)
        return row

    def _answer(self, body) -> dict:
        """POST /api/runs/answer {"run", "ask", "answers": [text, ...]} (or "skip": true): the
        person's answers to the questions a run of theirs is waiting on."""
        run_id = body.get("run") if isinstance(body, dict) else None
        ask = body.get("ask") if isinstance(body, dict) else None
        skip = isinstance(body, dict) and body.get("skip") is True
        answers = None if skip else body.get("answers") if isinstance(body, dict) else None
        if (
            not _is_id(run_id)
            or not _is_id(ask)
            or (not skip and not isinstance(answers, list))
            or (answers is not None and len(answers) > progress.MAX_QUESTIONS)
            or (answers is not None and not all(isinstance(a, str) for a in answers))
        ):
            raise _Refused(
                HTTPStatus.BAD_REQUEST,
                'send {"run": run id, "ask": question round, "answers": [text, ...]} '
                'or "skip": true',
            )
        try:
            return self._ws().runs.answer(run_id, ask, answers)
        except NotWaiting as e:
            raise _Refused(HTTPStatus.CONFLICT, str(e)) from None

    def _review(self, rest: str) -> None:
        """GET REVIEW_PATH<job id>: its packet to review on the page (each piece's text,
        PDF name and, for a PDF, the version of its file, whether this server makes PDFs,
        the checks notes.md lists, its files);
        REVIEW_PATH<job id>/REVIEW_ZIP: the pieces as one zip, to submit (REVIEW_PDF_ZIP: with
        each .docx's PDF too); REVIEW_PATH<job id>/RENDER<piece>: render that piece's PDF
        and say which version of the file it shows;
        REVIEW_PATH<job id>/<piece>.pdf: the PDF itself, to show in a frame or download, as
        the document is now or, with ?version=, of that version only (404 once it's gone);
        REVIEW_PATH<job id>/IMAGE<piece>/<name>: an image in that piece (_review_image)."""
        job_id, _, what = rest.partition("/")
        piece_pdf = what.removeprefix(RENDER) if what.startswith(RENDER) else ""
        piece_pdf = piece_pdf or (what.removesuffix(".pdf") if what.endswith(".pdf") else "")
        known = what in ("", REVIEW_ZIP, REVIEW_PDF_ZIP) or piece_pdf in PIECE_LABELS
        known = known or what.startswith(IMAGE)
        number = _path_id(job_id)
        if number is None or not known:
            raise _Refused(HTTPStatus.NOT_FOUND, "no such job")
        row, folder = self._packet(number)
        if what.startswith(IMAGE):
            self._review_image(folder, what.removeprefix(IMAGE))
            return
        renamed = self._rename_documents(row) if what == "" else ""
        previews = self._ws().previews
        can_pdf = previews is not None and previews.available()
        if what in (REVIEW_ZIP, REVIEW_PDF_ZIP):
            if what == REVIEW_PDF_ZIP and not can_pdf:
                raise _Refused(HTTPStatus.SERVICE_UNAVAILABLE, NO_PDF)
            approved = self._approved_files(folder)  # the zip holds these bytes, never a reread
            pieces = review_pieces(folder, pdf=can_pdf)
            if any(p["file"] not in approved for p in pieces):  # added since
                raise _not_approved(folder)
            pdfs = [p for p in pieces if p["pdf"]] if what == REVIEW_PDF_ZIP else []
            with tempfile.TemporaryFile() as archive:
                with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
                    for piece in pieces:
                        zf.writestr(piece["file"], approved[piece["file"]])
                    for piece in pdfs:
                        pdf = self._pdf(folder, piece, approved[piece["file"]])
                        zf.write(pdf, piece["pdf"])
                if self._approved_files(folder) != approved:  # changed while the PDFs rendered
                    raise _not_approved(folder)
                self._send_file(
                    archive, "application/zip",
                    disposition=f'attachment; filename="{quote(folder.name)}.zip"',
                )  # fmt: skip
            return
        pieces = review_pieces(folder, pdf=can_pdf)
        if piece_pdf:
            piece = next((p for p in pieces if p["piece"] == piece_pdf), None)
            if piece is None or not piece["file"].endswith(".docx"):
                raise _Refused(HTTPStatus.NOT_FOUND, "this packet has no such document")
            if not piece["pdf"]:
                raise _Refused(HTTPStatus.SERVICE_UNAVAILABLE, NO_PDF)
            if what.startswith(RENDER):
                version = self._pdf(folder, piece).stem  # the version rendered, not the latest
                self._json({"pdf": piece["pdf"], "version": version})
                return
            asked = parse_qs(self.path.partition("?")[2]).get("version", [""])[-1]
            pdf = previews.cached(asked) if asked else self._pdf(folder, piece)
            if pdf is None:
                raise _Refused(HTTPStatus.NOT_FOUND, "this version of the document is gone")
            with pdf.open("rb") as body:
                self._send_file(
                    body, "application/pdf",
                    disposition=f'inline; filename="{quote(piece["pdf"])}"', csp=PDF_CSP,
                )  # fmt: skip
            return
        for piece in pieces:
            piece["version"] = previews.version(folder / piece["file"]) if piece["pdf"] else ""
        url, skipped = apply.browser_link(apply.apply_page(row))
        self._json(
            {
                "id": row["id"],
                "title": row.get("title") or "",
                "company": row.get("company") or "",
                "status": row.get("status") or "",
                "kept": apply.kept_as_sent(row),  # why Revise with AI is off, "" while it isn't
                "url": url,  # the apply page, a web link only
                "skipped": skipped,  # a stored link left out for not being one, to say so
                "checks": ([renamed] if renamed else []) + packet_checks(row, folder),
                "pdf": can_pdf,
                "pieces": pieces,
                "addable": addable_pieces(pieces, form_asks(row)),
                "asks": form_asks(row),
                "files": packet_files(folder),
            }
        )

    def _review_image(self, folder: Path, rest: str) -> None:
        """Send <piece>/<name>: the image of that name in the word/media/ of one of folder's
        documents (docx_page.image). The document is untrusted: the name is looked up only
        inside it, and the type sent is the image's own, never one that could run."""
        piece, _, name = rest.partition("/")
        file = apply.piece_file(folder, piece) if piece in PIECE_LABELS else ""
        if not file.endswith(".docx") or file not in packet_files(folder):
            raise _Refused(HTTPStatus.NOT_FOUND, "this packet has no such document")
        try:
            data, kind = docx_page.image(folder / file, unquote(name))
        except ValueError as e:
            raise _Refused(HTTPStatus.NOT_FOUND, str(e)) from None
        self._send(data, kind)

    def _approved_files(self, folder: Path) -> dict[str, bytes]:
        """The packet's pieces by file name, as approved (Previews.approved_files). Refused
        (403) until the person has approved the packet as it is now: an approval is cleared by
        any change to its files."""
        ws = self._ws()
        cache = Previews(
            ws.account_folder() / "runs" / "previews",
            exporters=getattr(ws.previews, "exporters", None),
        )  # the store packet_api approves into
        try:
            return cache.approved_files(folder)
        except ApprovalRequired:
            raise _not_approved(folder) from None

    def _rename_documents(self, row: dict) -> str:
        """Name the documents of a packet built before the applicant's name was known after
        it (apply.rename_documents), as its review opens, so what they download carries it.
        "" once they have it (or with no name to give them, or while a run works on the
        packet, until the review opens again); else why not, for the review's checks, cut of
        server paths."""
        ws = self._ws()
        person = ws.person()
        if not apply.file_stem(person):
            return ""
        out = apply.rename_documents(row, applications=ws.applications, person=person)
        if out.status != "failed":
            return ""
        logging.getLogger(__name__).warning("#%s: %s", row["id"], out.message)
        why = redact.paths(out.message)
        return f"Your documents are still named after the job, not you: {why}"

    def _pdf(self, folder: Path, piece: dict, data: bytes | None = None) -> Path:
        """The cached PDF of one of folder's review pieces (of data, when given, instead of
        what its file holds now), rendered first if this version of it has none yet. Refused
        (503) when no exporter renders it; the page then keeps the text preview and says why,
        its reason cut of server paths (the log has it whole)."""
        previews = self._ws().previews
        if previews is None:
            raise _Refused(HTTPStatus.SERVICE_UNAVAILABLE, NO_PDF)
        try:
            return previews.pdf(folder / piece["file"]) if data is None else previews.pdf_of(data)
        except pages.Unavailable:
            raise _Refused(HTTPStatus.SERVICE_UNAVAILABLE, NO_PDF) from None
        except pages.ExportError as e:
            logging.getLogger(__name__).warning("%s: %s", piece["file"], e)
            raise _Refused(
                HTTPStatus.SERVICE_UNAVAILABLE, f"{PDF_FAILED}: {redact.paths(str(e))}"
            ) from None

    def _revise(self, body) -> dict:
        """POST /api/review/revise {"id", "piece": resume|letter|answers|references, "request"}:
        queue a revision of that piece of the job's packet, as the person asks. Refused for a job
        marked applied, or further on, as packet_api's writes are."""
        job_id = body.get("id") if isinstance(body, dict) else None
        piece = body.get("piece") if isinstance(body, dict) else None
        request = body.get("request") if isinstance(body, dict) else None
        request = request.strip() if isinstance(request, str) else ""
        if not _is_id(job_id) or piece not in apply.REVISABLE or not request:
            raise _Refused(
                HTTPStatus.BAD_REQUEST,
                'send {"id": job id, "piece": "resume" | "letter" | "answers" | "references", '
                '"request": what to change}',
            )
        if len(request) > MAX_REQUEST:
            raise _Refused(
                HTTPStatus.BAD_REQUEST, f"say what to change in at most {MAX_REQUEST} characters"
            )
        self._need_agent("Revising your documents", setup_required=True)
        row, folder = self._packet(job_id)
        if why := apply.kept_as_sent(row):
            raise _Refused(HTTPStatus.CONFLICT, why)
        if not apply.plain_file(folder / apply.piece_file(folder, piece)):
            raise _Refused(
                HTTPStatus.CONFLICT, f"the packet has no {apply.REVISABLE[piece]} to revise"
            )
        ws = self._ws()
        flags = ws.apply_args if ws.revise_args is None else ws.revise_args
        # --request=: a request that starts with "-" is still the request, not a flag.
        args = ["revise", str(job_id), piece, f"--request={request}", *flags]
        try:
            return ws.runs.submit([job_id], args, what="revise")
        except Conflict as e:
            raise _Refused(HTTPStatus.CONFLICT, str(e)) from None
        except OverLimit as e:
            raise _Refused(HTTPStatus.TOO_MANY_REQUESTS, str(e)) from None

    def _add_piece(self, body) -> dict:
        """POST /api/review/add {"id", "piece": resume|letter|answers|references, "details"}:
        queue a run that writes a piece the job's packet lacks, because the person found the
        application form asks for it too. details: what the form asks for it (optional), or for
        the essay answers the questions themselves (needed), drafted after the answers already
        there when the packet has them. Refused while a run is queued for or working on the
        packet."""
        job_id = body.get("id") if isinstance(body, dict) else None
        piece = body.get("piece") if isinstance(body, dict) else None
        details = body.get("details", "") if isinstance(body, dict) else None
        details = details.strip() if isinstance(details, str) else None
        if (
            not _is_id(job_id)
            or piece not in apply.REVISABLE
            or details is None
            or (piece == "answers" and not apply.essay_fields(details))
        ):
            raise _Refused(
                HTTPStatus.BAD_REQUEST,
                'send {"id": job id, "piece": "resume" | "letter" | "answers" | "references", '
                '"details": what the form asks for it (for the essay answers, the questions)}',
            )
        if len(details) > MAX_REQUEST:
            raise _Refused(
                HTTPStatus.BAD_REQUEST,
                f"say what the form asks in at most {MAX_REQUEST} characters",
            )
        self._need_agent("Adding to your documents", setup_required=True)
        row, folder = self._packet(job_id)
        label = apply.REVISABLE[piece]
        if piece != "answers" and apply.plain_file(folder / apply.piece_file(folder, piece)):
            raise _Refused(
                HTTPStatus.CONFLICT,
                f"the packet already has {'' if piece == 'references' else 'a '}{label}: "
                "ask the AI to change it",
            )
        ws = self._ws()
        self._not_working(job_id)
        flags = ws.apply_args if ws.revise_args is None else ws.revise_args
        # --request=: details that start with "-" are still the details, not a flag
        asks = [f"--request={details}"] if details else []
        args = ["revise", str(job_id), piece, "--add", *asks, *flags]
        try:
            return ws.runs.submit([job_id], args, what="revise")
        except Conflict as e:
            raise _Refused(HTTPStatus.CONFLICT, str(e)) from None
        except OverLimit as e:
            raise _Refused(HTTPStatus.TOO_MANY_REQUESTS, str(e)) from None

    def _check_form(self, body) -> dict:
        """POST /api/review/form {"id"}: read the job's application form again (no run and no
        agent) for what its packet lacks: form_check, plus the review's addable pieces as they
        are now. A form the board can't serve is taken from the browser agent's last read of
        it, when there is one (source "board" or "browser"), and browser says whether the
        review may offer a (new) browser read. A rule on applicants using AI the form shows is
        recorded on the job, as a build records it."""
        job_id = body.get("id") if isinstance(body, dict) else None
        if not _is_id(job_id):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"id": job id}')
        row, folder = self._packet(job_id)
        ws = self._ws()
        pieces = review_pieces(folder)
        fields, source = None, ""
        if ws.read_form is not None:
            try:
                fields = ws.read_form(row)
            except Exception as e:  # noqa: BLE001 - a board that changed: the form wasn't read
                logging.getLogger(__name__).warning("#%s form: %s", job_id, e)
            source = "board" if fields is not None else ""
        if fields is None and ws.browser_forms is not None:
            fields = ws.browser_forms.fields(job_id, posting.apply_link(row))
            source = "browser" if fields is not None else ""
        browser = source != "board" and ws.browser_forms is not None and ws.may_read_in_browser()
        check = form_check(fields, pieces)
        if fields is None:
            if browser:
                check["message"] = FORM_UNREAD_BROWSER
            elif ws.read_form is None:
                check["message"] = NO_FORM_READER
        new_rule = check["rule"] and not row.get("ai_rule")
        elsewhere = fields is not None and posting.apply_link(row)  # a form no scan reads
        if new_rule or elsewhere:
            try:
                with self._write_db() as db:
                    if new_rule:
                        db.set_ai_rule(job_id, check["rule"])
                    if elsewhere:
                        asked = forms.summarize(fields)
                        db.set_form(job_id, asked.materials, asked.essays)
            except DBError as e:
                logging.getLogger(__name__).warning("#%s form: %s", job_id, e)
        if fields is not None:  # this read is newer than the row's, but not than their own edits
            asked = forms.summarize(fields)
            now = {"materials": ", ".join(asked.materials), "essays": asked.essays}
            edited = row.get("edited") or []
            row = {**row, "form_read": True} | {k: v for k, v in now.items() if k not in edited}
        asks = form_asks(row)
        addable = addable_pieces(pieces, asks)
        return {**check, "source": source, "browser": browser, "addable": addable, "asks": asks}

    def _read_form_in_browser(self, body) -> dict:
        """POST /api/review/form/browser {"id"}: queue a run in which the browser agent reads
        the job's application form, for a form its board can't serve; once it is done,
        /api/review/form marks what the form asks for from that read. Refused on a server
        that can't run the browser agent."""
        job_id = body.get("id") if isinstance(body, dict) else None
        if not _is_id(job_id):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"id": job id}')
        ws = self._ws()
        if ws.browser_forms is None:
            raise _Refused(HTTPStatus.CONFLICT, "This server can't read forms in a browser")
        self._need_agent("Reading the form in a browser")
        if not ws.may_read_in_browser():
            raise _Refused(
                HTTPStatus.FORBIDDEN,
                "Reading the form in a browser needs Claude, Anthropic or OpenRouter: connect one "
                "in " + self._ai_place(),
            )
        self._packet(job_id)
        args = ws.browser_forms.read_args(job_id)
        try:
            return ws.runs.submit([job_id], args, what="form")
        except Conflict as e:
            raise _Refused(HTTPStatus.CONFLICT, str(e)) from None

    def _undo(self, body) -> dict:
        """POST /api/review/undo {"id", "piece": resume|letter|answers|references}: put back the
        version of that piece of the job's packet that its last revision replaced, on the spot (no
        run and no AI): {"undone": piece, "flags"}. Refused while a run is queued for or working
        on the packet, which would build on the version undo replaces."""
        job_id = body.get("id") if isinstance(body, dict) else None
        piece = body.get("piece") if isinstance(body, dict) else None
        if not _is_id(job_id) or piece not in apply.REVISABLE:
            raise _Refused(
                HTTPStatus.BAD_REQUEST,
                'send {"id": job id, "piece": "resume" | "letter" | "answers" | "references"}',
            )
        row, _ = self._packet(job_id)
        ws = self._ws()
        self._not_working(job_id)
        out = apply.undo(row, piece, applications=ws.applications)
        if out.status != "undone":
            logging.getLogger(__name__).warning("undo of #%s %s: %s", job_id, piece, out.message)
            raise _Refused(HTTPStatus.CONFLICT, redact.paths(out.message))
        return {"undone": piece, "flags": [redact.paths(f) for f in out.flags]}

    def _remove_piece(self, body) -> dict:
        """POST /api/review/remove {"id", "piece": resume|letter|answers|references}: delete that
        piece of the job's packet, one the review added (apply.was_added), on the spot (no run and
        no AI): {"removed": piece, "flags"}. Refused while a run is queued for or working on the
        packet, as undo is."""
        job_id = body.get("id") if isinstance(body, dict) else None
        piece = body.get("piece") if isinstance(body, dict) else None
        if not _is_id(job_id) or piece not in apply.REVISABLE:
            raise _Refused(
                HTTPStatus.BAD_REQUEST,
                'send {"id": job id, "piece": "resume" | "letter" | "answers" | "references"}',
            )
        row, _ = self._packet(job_id)
        ws = self._ws()
        self._not_working(job_id)
        out = apply.remove(row, piece, applications=ws.applications)
        if out.status != "removed":
            logging.getLogger(__name__).warning("removing #%s %s: %s", job_id, piece, out.message)
            raise _Refused(HTTPStatus.CONFLICT, redact.paths(out.message))
        return {"removed": piece, "flags": [redact.paths(f) for f in out.flags]}

    def _not_working(self, job_id: int) -> None:
        """Refuse (409) while a run is queued for or working on the job's packet, which would
        build on the version a change on the spot replaces."""
        if job_id in self._ws().runs.active_ids():
            raise _Refused(
                HTTPStatus.CONFLICT,
                f"a run is working on #{job_id}'s packet: try again once it's done",
            )

    def _open(self, body) -> dict:
        """What the person's own browser opens for a job: its apply page (a web link only; a
        stored link that isn't one comes back as "skipped", for the page to say so) and its
        packet's files, which download from PACKET_PATH. Nothing opens on the server: the
        person may be on another computer."""
        job_id = body.get("id") if isinstance(body, dict) else None
        if not _is_id(job_id):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"id": job id}')
        row, folder = self._packet(job_id)
        url, skipped = apply.browser_link(apply.apply_page(row))
        return {"ok": True, "url": url, "skipped": skipped, "files": packet_files(folder)}

    def _packet(self, job_id: int) -> tuple[dict, Path]:
        """The account's job and its packet folder; refused when it has none."""
        ws = self._ws()
        with ws.open_db() as db:
            row = self._row(db, job_id)
        folder = packet_folder(row, ws.applications)
        if folder is None:
            raise _Refused(HTTPStatus.CONFLICT, f"#{job_id} has no packet folder")
        return row, folder

    def _download(self, rest: str) -> None:
        """GET PACKET_PATH<job id>/<file name>: one of packet_files, as an attachment."""
        job_id, _, name = rest.partition("/")
        number = _path_id(job_id)
        if number is None:
            raise _Refused(HTTPStatus.NOT_FOUND, "no such job")
        _, folder = self._packet(number)
        name = unquote(name)
        if name not in packet_files(folder):  # a listed name is a plain file in the folder
            raise _Refused(HTTPStatus.NOT_FOUND, "no such file in the packet")
        data = (folder / name).read_bytes()
        kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
        self._send(data, kind, disposition=f"attachment; filename*=UTF-8''{quote(name)}")

    def _uploaded(self, step_id: str) -> None:
        """GET UPLOAD_PATH + step: the file the signed-in account uploaded for that step, from
        its own survey folder, as an attachment under the name it was uploaded as."""
        found = self._onboarding().uploaded(step_id)
        if found is None:
            raise _Refused(HTTPStatus.NOT_FOUND, "you haven't uploaded a file for that")
        path, name = found
        kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        with path.open("rb") as body:
            self._send_file(body, kind, f"attachment; filename*=UTF-8''{quote(name, safe='')}")

    def _letter_draft(self) -> None:
        """GET LETTER_DRAFT_PATH: the cover letter style drafted for the signed-in account's
        skipped letter, from its own survey folder, as an attachment."""
        path = self._onboarding().letter_draft()
        if path is None:
            raise _Refused(HTTPStatus.NOT_FOUND, "no cover letter style was drafted for you")
        kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        with path.open("rb") as body:
            self._send_file(body, kind, f"attachment; filename*=UTF-8''{quote(path.name)}")

    def _export(self) -> None:
        """GET EXPORT_PATH: the signed-in account's jobs, survey, uploads and packets as one
        zip attachment. Never creates the account's database."""
        ws = self._ws()
        try:
            with ws.open_db() as db:
                rows, removed = db.list(), db.list(removed=True)
        except NoDatabase:
            rows, removed = [], []
        if not has_account_data(rows, ws.onboarding.folder, ws.applications, removed):
            raise _Refused(HTTPStatus.NOT_FOUND, NOTHING_TO_DOWNLOAD)
        name = f"job-pipeline-data-{date.today().isoformat()}.zip"
        # Built in a temporary file, not in memory; it goes when this block ends, even when
        # the browser hangs up partway through the download.
        with tempfile.TemporaryFile() as archive:
            account_archive(
                rows, self._prefs(), ws.onboarding.folder, ws.applications, archive, removed
            )
            self._send_file(
                archive, "application/zip", disposition=f'attachment; filename="{name}"'
            )

    @staticmethod
    def _row(db: JobDB, job_id: int) -> dict:
        try:
            return db.get(job_id)
        except JobNotFound as e:
            raise _Refused(HTTPStatus.NOT_FOUND, str(e)) from None

    def _scan(self, body) -> dict:
        """Start a background scan for the given companies (empty = all)."""
        scan_run = self._ws().scan_run
        if scan_run is None:
            raise _Refused(HTTPStatus.SERVICE_UNAVAILABLE, "scan not available from the UI")
        companies = body.get("companies") if isinstance(body, dict) else None
        kept = self._onboarding().selected_companies()
        if companies is None:
            companies = kept
        if not isinstance(companies, list):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"companies": [names]}')
        companies = list(dict.fromkeys(str(c).strip() for c in companies if str(c).strip()))
        if not companies:
            raise _Refused(HTTPStatus.CONFLICT, "pick the companies to scan in Setup first")
        by_lower = {k.casefold(): k for k in kept}
        unknown = [c for c in companies if c.casefold() not in by_lower]
        if unknown:
            raise _Refused(
                HTTPStatus.CONFLICT,
                f"not among the companies kept in Setup: {', '.join(unknown)}",
            )
        return scan_run.start(list(dict.fromkeys(by_lower[c.casefold()] for c in companies)))

    def _edit(self, body) -> dict:
        """Change a job's EDITABLE fields: {"id": job id, field: text (or a list for materials
        and places), ...}: what the person tracks, as `job-pipeline update` does, or a scanned
        field they correct (edits.read). Marking it applied records today as submitted
        (JobDB.edit); every value is checked first, so a bad one saves nothing. The day's
        first edit backs up the database (Workspace.backups). Returns the job as the table
        shows it, and the table ranked again without unticked companies' jobs (jobs): a correction
        can move any row and changes what is worked out from it, such as effort."""
        job_id = body.get("id") if isinstance(body, dict) else None
        if not _is_id(job_id):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"id": job id, field: value, ...}')
        fields = {k: v for k, v in body.items() if k != "id"}
        if not fields:
            raise _Refused(HTTPStatus.BAD_REQUEST, f"nothing to change: send any of {_EDITS}")
        unknown = sorted(set(fields) - EDITABLE)
        if unknown:
            raise _Refused(
                HTTPStatus.BAD_REQUEST, f"can't edit {', '.join(unknown)}: only {_EDITS}"
            )
        lists = {k for k, f in edits.FIELDS.items() if f.kind in ("multi", "list", "countries")}
        if not all(
            isinstance(v, str) or (k in lists and isinstance(v, list)) for k, v in fields.items()
        ):
            raise _Refused(HTTPStatus.BAD_REQUEST, "send each field as text")
        with self._edit_db() as db:
            row = self._save_fields(db, job_id, fields)
            rows = db.list()
        job, table = self._job_and_table(row, rows)
        return {"ok": True, "id": job_id, "job": job, "jobs": table}

    @contextmanager
    def _write_db(self, create: bool = False) -> Iterator[JobDB]:
        """Open the account's job DB for a write that first backs it up, once a day, to
        <Workspace.backups>/<today>/backup, as the CLI's writes do. With create, a missing
        database is created instead, with no backup: an empty one has nothing to keep."""
        ws = self._ws()
        try:
            db = ws.open_db()
        except NoDatabase:
            if not create:
                raise
            db = ws.open_db(create=True)
        else:
            if ws.backups is not None:
                db.backup_dir = ws.backups / date.today().isoformat() / "backup"
        with db:
            yield db

    @contextmanager
    def _edit_db(self) -> Iterator[JobDB]:
        """Open the account's job DB for a write (_write_db), with 404/400 mapping."""
        with self._write_db() as db:
            try:
                yield db
            except JobNotFound as e:
                raise _Refused(HTTPStatus.NOT_FOUND, str(e)) from None
            except DBError as e:
                raise _Refused(HTTPStatus.BAD_REQUEST, str(e)) from None

    def _unmark(self, body) -> dict:
        """Let scans update corrected fields again: {"id": job id, "fields": [field, ...]}."""
        job_id = body.get("id") if isinstance(body, dict) else None
        fields = body.get("fields") if isinstance(body, dict) else None
        if (
            not _is_id(job_id)
            or not isinstance(fields, list)
            or not fields
            or not all(isinstance(f, str) and f for f in fields)
        ):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"id": job id, "fields": [field, ...]}')
        with self._edit_db() as db:
            db.unmark_edited(job_id, *dict.fromkeys(fields))
            row = db.get(job_id)
            rows = db.list()
        job, table = self._job_and_table(row, rows)
        return {"ok": True, "id": job_id, "job": job, "jobs": table}

    def _remove_job(self, body) -> dict:
        """Remove jobs the person doesn't want: {"id": job id} or {"ids": [job id, ...]}. They
        leave the table, and a scan that finds one again leaves it out (JobDB.remove_jobs); a
        job they applied to may go too. One that isn't there (404) removes none. The day's
        first change backs up the database, as an edit does."""
        ids = _job_ids(body)
        out = self._removed_or_restored(
            ids, lambda db: db.remove_jobs(ids, date.today().isoformat())
        )
        return out | ({"id": ids[0]} if "id" in body else {})

    def _restore_jobs(self, body) -> dict:
        """Put removed jobs back as they were: {"ids": [job id, ...]} (or {"id": job id}), as
        the toast's Undo, the Removed jobs list and the Companies tab's restore of the matches
        a scan skipped do (JobDB.restore_jobs). One that isn't
        there (404) restores none."""
        ids = _job_ids(body)
        return self._removed_or_restored(ids, lambda db: db.restore_jobs(ids))

    def _toggle_job(self, body) -> dict:
        """Toggle a job on (active) or off (removed), or set active/selected explicitly."""
        if not isinstance(body, dict) or not _is_id(body.get("id")):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"id": job id}')
        job_id = body["id"]
        state_keys = [
            k for k in ("active", "selected", "enabled") if k in body and body[k] is not None
        ]
        if len(state_keys) > 1:
            raise _Refused(
                HTTPStatus.BAD_REQUEST, 'send at most one of "active", "selected", or "enabled"'
            )
        desired: bool | None = None
        if state_keys:
            val = body[state_keys[0]]
            if not isinstance(val, bool):
                raise _Refused(HTTPStatus.BAD_REQUEST, f"{state_keys[0]} must be true or false")
            desired = val
        with self._edit_db() as db:
            row = db.get(job_id)
            turn_on = bool(row["removed"]) if desired is None else desired
            if turn_on:
                db.restore_jobs([job_id])
            else:
                db.remove_jobs([job_id], date.today().isoformat())
            updated = db.get(job_id)
            rows, gone = db.list(), db.list(removed=True)
        job, table = self._job_and_table(updated, rows)
        return {
            "ok": True,
            "id": job_id,
            "active": not bool(updated["removed"]),
            "job": job,
            "jobs": table,
            "removed": len(self._shown(gone)),
        }

    def _removed_or_restored(self, ids: list[int], change) -> dict:
        """Make change (a removal or restore of ids) in one backed-up write, then return the
        table ranked again (jobs) and how many removed jobs the Removed jobs list holds."""
        with self._edit_db() as db:
            change(db)
            rows, gone = db.list(), db.list(removed=True)
        jobs = job_rows(self._shown(rows), self._prefs(), self._ws().applications)
        return {"ok": True, "ids": ids, "jobs": jobs, "removed": len(self._shown(gone))}

    def _order(self, body) -> dict:
        """Save the order the person dragged the table's rows into: {"ids": [job id, ...]},
        first to last; jobs left out show first, in rank order, and [] goes back to rank order
        (JobDB.set_order). The jobs of unticked companies, which the page doesn't show, keep
        their places for when they're shown again. The day's first change backs up the
        database, as an edit does."""
        ids = body.get("ids") if isinstance(body, dict) else None
        if not isinstance(ids, list) or not all(_is_id(i) for i in ids):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"ids": [job ids, first to last]}')
        off = self._unticked()
        with self._edit_db() as db:  # a job listed twice is a DBError: nothing saved
            hidden = [r["id"] for r in db.list() if norm(r.get("company")) in off] if off else []
            db.set_order(ids, keep=hidden)
        return {"ok": True}

    def _save_columns(self, body) -> dict:
        """Save the Jobs table's column order, hidden columns and sort for the signed-in account:
        {"order": [column key, ..., left to right], "hidden": [column key, ...], "sort": {"key":
        column key, "dir": 1 | -1}}; [] for either list resets it to the server's own order, and
        no sort means the jobs aren't sorted by a column. "widths" ({column key: pixels}) and
        "heights" ({job id: pixels}) are kept as they are when left out (ColumnPrefs.save)."""
        body = body if isinstance(body, dict) else {}
        keys = ("order", "hidden", "sort", "widths", "heights")
        return {"layout": self._ws().columns.save(*(body.get(k) for k in keys))}

    def _save_company_widths(self, body) -> dict:
        """Save the Companies table's column widths for the signed-in account, apart from the
        Jobs table's: {"widths": {column key: pixels}}; {} resets them."""
        widths = body.get("widths") if isinstance(body, dict) else None
        return {"widths": self._ws().columns.save_company_widths(widths)}

    def _validate_manual_url(self, body) -> str:
        """Validate and resolve a manual job's URL before profile-completion gating.

        Empty/omitted URLs are allowed. Direct aggregator URLs are rejected unless the URL
        is an aggregator redirect carrying a verified canonical company/ATS destination;
        non-career URLs are also rejected.
        """
        if not isinstance(body, dict):
            return ""
        raw = body.get("url")
        if raw is None:
            return ""
        if not isinstance(raw, str):
            raise _Refused(HTTPStatus.BAD_REQUEST, "url must be text")
        text = raw.strip()
        if not text:
            return ""
        company = (
            str(body.get("company") or "").strip() if isinstance(body.get("company"), str) else ""
        )
        try:
            cleaned = manual.resolve_link(text, company=company)
        except manual.EntryError as e:
            raise _Refused(HTTPStatus.BAD_REQUEST, redact.paths(str(e))) from None
        if posting.is_non_career_url(cleaned):
            raise _Refused(
                HTTPStatus.BAD_REQUEST,
                f"Not a career site or ATS board URL ({cleaned!r}): provide the company's own "
                "career site or ATS board link instead",
            )
        return cleaned

    def _add_manual(self, body, *, clean_url: str | None = None) -> dict:
        """Add a job manually from the UI: title + company required, url, how you learned of
        it (learned_via) and notes optional. The day's first change backs up the database,
        as an edit does; a new account's first job creates it (_write_db)."""
        if not isinstance(body, dict):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"title": "...", "company": "..."}')
        title = str(body.get("title") or "").strip()
        company = str(body.get("company") or "").strip()
        url = clean_url if clean_url is not None else self._validate_manual_url(body)
        notes = str(body.get("notes") or "").strip()
        learned_via = str(body.get("learned_via") or "").strip()
        if not title or not company:
            raise _Refused(HTTPStatus.BAD_REQUEST, "title and company are required")
        job = Job(company=company, title=title, url=url, source=MANUAL_SOURCE)
        ws = self._ws()
        try:
            with self._write_db(create=True) as db:
                job_id, added = db.add_manual(job, date.today().isoformat(), learned_via)
                if notes:
                    db.update(job_id, notes=notes)
                row = db.get(job_id)
        except DBError as e:
            raise _Refused(HTTPStatus.CONFLICT, str(e)) from None
        prefs = self._prefs()
        if added and not row["mission"]:
            self._rate_mission(job_id, job, prefs.mission)
        rows = job_rows([row], prefs, ws.applications)
        return {"job": rows[0] if rows else row, "added": added}

    def _rate_mission(self, job_id: int, job: Job, causes: str) -> None:
        """Score a job added from the page against the causes, in the background, when the
        account may use AI. The score is saved as a scan's would be (not as a correction), and
        only while the job still has none; a failed call leaves 0 (no signal)."""
        ws, rate = self._ws(), self.app.rate_mission
        if rate is None or not causes.strip() or not ws.may_use_ai():
            return
        own_ai = ws.own_ai

        def work() -> None:
            log = logging.getLogger(__name__)
            try:
                rate([job], causes, own_ai())
            except LLMError:
                log.exception("couldn't rate job %s against the causes", job_id)
                return
            if not job.mission:
                return
            try:
                with ws.open_db() as db, db.write():
                    row = db.get(job_id)
                    if not row["mission"] and "mission" not in row["edited"]:
                        db.set_fields(
                            job_id, mission=job.mission, mission_causes=job.mission_causes
                        )
            except DBError:  # removed since, or the database is busy: no signal, as before
                log.exception("couldn't save job %s's mission score", job_id)

        self.app.background(work)

    def _json(self, data, status: HTTPStatus = HTTPStatus.OK) -> None:
        self._send(json.dumps(data).encode("utf-8"), "application/json", status)

    def _send(
        self, body: bytes, kind: str, status: HTTPStatus = HTTPStatus.OK, disposition: str = ""
    ) -> None:
        self._start(status, kind, len(body), disposition)
        self.wfile.write(body)

    def _send_file(self, body: BinaryIO, kind: str, disposition: str = "", csp: str = CSP) -> None:
        """Send the whole of an open file, a chunk at a time, from its start. A browser that
        hangs up partway (or a failed read) only ends this connection: the headers have gone,
        so no error answer can follow them."""
        size = body.seek(0, os.SEEK_END)
        body.seek(0)
        self._start(HTTPStatus.OK, kind, size, disposition, csp)
        try:
            shutil.copyfileobj(body, self.wfile, SEND_CHUNK)
        except OSError:  # ConnectionResetError, BrokenPipeError, ConnectionAbortedError, ...
            self.close_connection = True

    def _start(
        self, status: HTTPStatus, kind: str, length: int, disposition: str, csp: str = CSP
    ) -> None:
        """The status line and headers of an answer of length bytes."""
        self.send_response(status)
        self.send_header("Content-Type", kind)
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", csp)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        cookie = getattr(self, "_set_cookie", None)
        if cookie:
            self.send_header("Set-Cookie", cookie)
            del self._set_cookie
        retry = getattr(self, "_retry_after", None)
        if retry:
            self.send_header("Retry-After", str(retry))
            del self._retry_after
        self.end_headers()


def _texts(body) -> Callable[[str], str]:
    """A reader of a JSON object's string fields: "" for a missing or non-string one."""
    data = body if isinstance(body, dict) else {}

    def text(name: str) -> str:
        value = data.get(name)
        return value if isinstance(value, str) else ""

    return text


MAX_ID = 2**63 - 1  # the largest id SQLite can hold


def _is_id(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value <= MAX_ID


def _path_id(text: str) -> int | None:
    """The id a path names, or None for text that can't be one."""
    if not (text.isascii() and text.isdigit()) or len(text) > len(str(MAX_ID)):
        return None
    return int(text) if _is_id(int(text)) else None


def _job_ids(body) -> list[int]:
    """The job ids a remove or restore names: {"id": job id} or {"ids": [job id, ...]} (each
    once, in order). 400 for anything else."""
    if isinstance(body, dict) and "ids" not in body and _is_id(body.get("id")):
        return [body["id"]]
    ids = body.get("ids") if isinstance(body, dict) else None
    if not isinstance(ids, list) or not ids or not all(_is_id(i) for i in ids):
        raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"id": job id} or {"ids": [job id, ...]}')
    return list(dict.fromkeys(ids))
