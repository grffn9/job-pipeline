"""Enter a job by hand for `job-pipeline add`: check what was typed and read its posting."""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from . import balance, benefits, comp, growth, llm, match, posting, stability
from .addresses import is_public_url
from .apply import MIN_POSTING, is_web_link
from .companies import is_job_board, job_board_refusal
from .db import parse_date
from .models import Company, Job
from .scan import CultureBook, _company_culture
from .sources import parse_link

PASTE_END = "END"  # the line that ends a pasted posting


class EntryError(ValueError):
    """Something entered can't be saved; the message says what to fix."""


def interactive() -> bool:
    """Whether someone is at the terminal to answer questions."""
    return sys.stdin.isatty()


def clean_link(
    text: str | None,
    *,
    resolve: Callable[[str], str | None] | None = None,
) -> str:
    """The link without surrounding space, "" for none. Only web addresses on a company's
    own career site or ATS board are accepted: direct aggregator URLs (LinkedIn, Indeed,
    Glassdoor, ZipRecruiter, ...) are rejected with EntryError unless resolved, and so is a link
    to anything but a public site."""
    link = (text or "").strip()
    if not link:
        return ""
    if not is_web_link(link):
        raise EntryError(f"Not a web link: {link!r} (it should start with http:// or https://)")
    if is_job_board(link):
        if resolve is not None:
            resolved = (resolve(link) or "").strip()
            if (
                resolved
                and is_web_link(resolved)
                and not is_job_board(resolved)
                and not posting.is_non_career_url(resolved)
                and is_public_url(resolved)
            ):
                return resolved
        raise EntryError(job_board_refusal(link))
    if not is_public_url(link):
        raise EntryError(f"Not a link to a public site: {link!r}")
    return link


def resolve_link(
    text: str | None,
    *,
    resolve: Callable[[str], str | None] | None = None,
    fetch_html: Callable[[str], str] | None = None,
    company: str = "",
) -> str:
    """Validate and resolve a link to a canonical company career-site or ATS-board URL,
    raising EntryError for direct aggregator URLs that remain unresolved."""
    resolver = resolve
    if resolver is None:
        resolver = lambda u: posting.resolve_canonical_url(  # noqa: E731
            u, fetch_html=fetch_html, company=company
        )
    return clean_link(text, resolve=resolver)


def read_link(link: str, listings: posting.Listings | None = None) -> posting.Posting:
    """The posting from its job board or page, or an empty one when there is no link, neither
    can be read or it says too little to be a posting (a page that needs JavaScript, say)."""
    if not link:
        return posting.Posting()
    found = posting.from_link(link, listings)
    found.text = found.text.strip()
    return found if len(found.text) >= MIN_POSTING else posting.Posting()


def _with_rules(job: Job, text: str) -> Job:
    """job with what the rule-based parsers read from the posting: they win over the model
    wherever they can tell, as in a scan, and the model's materials only add to theirs."""
    materials = match.rule_materials(text)
    for m in job.materials:
        if not any(x.split(" (")[0] == m for x in materials):
            materials.append(m)
    job.materials = materials
    if not text:
        return job
    if deadline := parse_date(match.rule_deadline(text)):
        job.deadline = deadline.isoformat()
    rule = match.clearance_status(text)
    if (rule != "unclear" and match.mentions_clearance(text)) or not job.clearance:
        job.clearance = rule
    pays = comp.parse_pay(text)
    if pay := comp.choose(pays, [job.location] if job.location else []):
        job.pays, job.pay = pays, pay
    job.benefits = benefits.score(text)
    job.growth = growth.score(text)
    job.balance = balance.score(text)
    job.stability = stability.score(job.title, text, job.company)
    job.stability_from = stability.POSTING if job.stability else ""
    return job


def draft(
    link: str,
    text: str,
    backend: llm.Backend | llm.Chain | None,
    listed: Job | None = None,
    *,
    resolve: Callable[[str], str | None] | None = None,
) -> tuple[Job, str]:
    """A job drafted from its posting text, and why the AI step gave nothing ("" if it ran or
    was off). The rules still fill what they can without it, and listed, the board's record of
    a posting read from it, gives the title and location. llm.NotAPosting passes through, so
    the caller can ask for the posting instead."""
    link = clean_link(link, resolve=resolve)
    job, note = Job("", "", link), ""
    if text and backend is not None:
        try:
            job = llm.read_posting(text, backend)
            job.url = link
        except llm.NotAPosting:
            raise
        except llm.LLMError as e:
            note = llm.one_line(str(e))[:200]  # a CLI's error output, for one line on screen
    if board := parse_link(link):  # `apply` reads this board's application form
        job.source, job.job_id = board.source, board.job_id
    if listed:  # the board's own fields, before the rules choose the pay for this place
        job.title = llm.one_line(listed.title) or job.title
        job.location = llm.one_line(listed.location) or job.location
    return _with_rules(job, text), note


def rate_mission(job: Job, text: str, causes: str, backend: llm.Backend | llm.Chain | None) -> None:
    """Score how well job fits the causes the person named (prefs mission) with
    llm.rate_mission, judged from its posting text (or, without one, its company and title),
    in place. No AI, no causes or a failed call leave mission 0 (no signal)."""
    if backend is None or not causes.strip():
        return
    rated = replace(job, description=text or job.description)
    llm.rate_mission([rated], causes, backend)
    job.mission, job.mission_causes = rated.mission, rated.mission_causes


def rate_fit(job: Job, text: str, background: str, backend: llm.Backend | llm.Chain | None) -> None:
    """Score how likely the person's background is to get them an interview, from the posting
    text, in place (llm.rate_fit). No AI, background or text leaves fit 0 (not rated)."""
    if backend is None or not background:
        return
    rated = replace(job, description=text or job.description)
    llm.rate_fit([rated], background, backend)
    job.fit, job.fit_profile = rated.fit, rated.fit_profile


def fill_culture(
    job: Job, backend: llm.Backend | llm.Chain | None, book: CultureBook | None = None
) -> None:
    """Give a job whose posting showed nothing of its team and culture (0) the score its
    company's own pages show, in place, as a scan does: a posting's own score wins, and a score
    book keeps is reused. Only the company's name goes to that web task, never the posting's
    text. No AI or a failed call leaves culture 0 (no signal)."""
    if backend is not None and job.company:
        _company_culture([job], Company(job.company), backend, book)


def parse_links(text: str) -> list[str]:
    """The links in a batch file, one per line, without blanks, # comments or repeats."""
    lines = (line.strip() for line in text.lstrip("﻿").splitlines())
    return list(dict.fromkeys(line for line in lines if line and not line.startswith("#")))


@dataclass
class Given:
    """What the command line already says about the job; the rest is asked for."""

    link: str = ""
    company: str = ""
    title: str = ""
    location: str = ""
    category: str = ""
    posting: str = ""  # text from --posting-file


@dataclass
class Entry:
    """A job ready to save, or the row it already is."""

    job: Job
    text: str = ""  # the posting
    fetched: bool = False  # the text was read from the link, not pasted
    existing: dict | None = None


def _ask(label: str, default: str = "") -> str:
    shown = f"{label} [{default}]: " if default else f"{label}: "
    try:
        answer = input(shown)
    except EOFError:
        raise EntryError("Input ended before the job was complete: nothing saved") from None
    return llm.one_line(answer) or default


def ask_yes(question: str) -> bool:
    """A yes/no question where Enter means yes."""
    try:
        return input(f"{question} [Y/n]: ").strip().lower() in ("", "y", "yes")
    except EOFError:
        return False


def _ask_link(resolve: Callable[[str], str | None] | None = None) -> str:
    while True:
        answer = _ask("Link (or Enter to paste the posting)")  # input ending stops the entry
        try:
            return clean_link(answer, resolve=resolve)
        except EntryError as e:
            print(e, flush=True)


def _read_paste() -> str:
    """Pasted lines up to a line saying END (or end of input); "" for Enter on an empty paste.
    A terminal with bracketed paste hands over many lines as one answer."""
    lines: list[str] = []
    while True:
        try:
            answer = input()
        except EOFError:
            break
        for line in answer.splitlines() or [""]:
            if line.strip() == PASTE_END:
                return "\n".join(lines).strip()
            lines.append(line)
        if not any(line.strip() for line in lines):
            return ""
    return "\n".join(lines).strip()


def _allow_long_lines() -> None:
    """Have input() read the terminal through readline: a plain read stops at the terminal's
    line limit (1,024 bytes on macOS), and a posting's paragraph can be longer."""
    with contextlib.suppress(ImportError):  # not on Windows, whose console has no such limit
        import readline  # noqa: F401


def _paste(say: Callable[[str], None]) -> str:
    """The posting, pasted, or "" if you skip it."""
    say(f"Paste the posting, then type {PASTE_END} on its own line (or press Enter to skip).")
    while True:
        text = _read_paste()
        if not text or len(text) >= MIN_POSTING:
            return text
        say(f"That's too short to be the posting ({len(text)} characters): paste it again, "
            "or press Enter to skip.")  # fmt: skip


def _field(label: str, given: str, drafted: str, *, required: bool = False) -> str:
    """A field's value: what the command line gave, else your answer with the draft as its
    default; with nobody at the terminal, the draft (a required field must have one)."""
    if value := llm.one_line(given):
        return value
    name = label.lower()
    if not interactive():
        if required and not drafted:
            raise EntryError(f"Missing the job's {name}: pass --{name}")
        return drafted
    value = _ask(label if required else f"{label} (optional)", drafted)
    while required and not value:
        value = _ask(label)
    return value


def _read_text(path: Path, what: str) -> str:
    """A text file in UTF-8 or the UTF-16 Windows tools write."""
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise EntryError(f"Can't read the {what} file {path}: {e}") from e
    utf16 = raw.startswith((b"\xff\xfe", b"\xfe\xff"))
    text = raw.decode("utf-16" if utf16 else "utf-8-sig", errors="replace").strip()
    if "\x00" in text:
        raise EntryError(f"Can't read the {what} file {path}: save it as UTF-8 text")
    return text


def read_links_file(path: Path) -> list[str]:
    """The links in a batch file; an error if it has none."""
    links = parse_links(_read_text(path, "links"))
    if not links:
        raise EntryError(f"No links in {path}: put one link on each line")
    return links


def read_posting_file(path: Path) -> str:
    """A posting saved as a text file."""
    text = _read_text(path, "posting")
    if len(text) < MIN_POSTING:
        raise EntryError(f"The posting file {path} is too short to be the posting")
    return text


def enter(
    given: Given,
    backend: llm.Backend | llm.Chain | None,
    say: Callable[[str], None],
    known: Callable[[str], dict | None],
    *,
    resolve: Callable[[str], str | None] | None = None,
) -> Entry:
    """Gather one job: the link, its posting, a draft of its fields, then your corrections.
    known(link) finds a job already saved with that link, which ends the entry early."""
    if interactive():
        _allow_long_lines()
    link = clean_link(given.link, resolve=resolve)
    if not link and not given.posting and interactive():
        link = _ask_link(resolve=resolve)
    if link and (row := known(link)):
        return Entry(Job(row["company"], row["title"], link), existing=row)
    text, fetched, listed = given.posting, False, None  # a pasted posting is drafted on its own
    if not text and link:
        say("Reading the posting...")
        found = read_link(link)
        text, fetched, listed = found.text, bool(found.text), found.listed
    if not text and interactive():
        text = _paste(say)
    try:
        job, note = draft(link, text, backend, listed)
    except llm.NotAPosting:
        say("That doesn't look like a job posting.")
        if fetched:  # the page was something else: its text is no use to the packet
            text, fetched = _paste(say) if interactive() else "", False
        job, note = draft(link, text, None)
    if note:
        say(f"AI autofill didn't work ({note}): enter the details yourself.")
    job.company = _field("Company", given.company, job.company, required=True)
    job.title = _field("Title", given.title, job.title, required=True)
    job.location = _field("Location", given.location, job.location)
    # The draft chose its pay for the drafted place: a corrected place may have its own range.
    if pay := comp.choose(job.pays, [job.location] if job.location else []):
        job.pay = pay
    job.category = _field("Category", given.category, job.category)
    return Entry(job, text, fetched)


def from_link(
    link: str,
    backend: llm.Backend | llm.Chain | None,
    listings: posting.Listings | None = None,
    *,
    resolve: Callable[[str], str | None] | None = None,
) -> Entry:
    """A job from its link alone, for a batch (listings keeps each board's download for the
    next link): nobody is there to paste or correct it, so a page that can't be read or a
    draft without a company and title is an EntryError."""
    link = clean_link(link, resolve=resolve)
    found = read_link(link, listings)
    text = found.text
    if not text:
        raise EntryError("couldn't read the posting: run `job-pipeline add` on it to paste it")
    try:
        job, note = draft(link, text, backend, found.listed)
    except llm.NotAPosting:
        raise EntryError("the page doesn't look like a job posting") from None
    if not (job.company and job.title):
        why = f" ({note})" if note else ""
        raise EntryError(f"no company and title found{why}: run `job-pipeline add` on it")
    return Entry(job, text, fetched=True)
