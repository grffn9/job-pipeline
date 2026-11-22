"""Enter a job by hand for `job-scan add`: check what was typed and read its posting."""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from . import comp, llm, match, posting
from .apply import MIN_POSTING
from .db import parse_date
from .models import Job


PASTE_END = "END"  # the line that ends a pasted posting


class EntryError(ValueError):
    """Something entered can't be saved; the message says what to fix."""


def interactive() -> bool:
    """Whether someone is at the terminal to answer questions."""
    return sys.stdin.isatty()


def _is_web_address(link: str) -> bool:
    if any(ch.isspace() or ord(ch) < 32 for ch in link):
        return False
    try:
        parts = urlsplit(link)
        return parts.scheme.lower() in ("http", "https") and bool(parts.hostname)
    except ValueError:  # e.g. a malformed [IPv6] host
        return False


def clean_link(text: str | None) -> str:
    """The link without surrounding space, "" for none. Only web addresses are accepted: apply
    fetches this link and opens it in the browser, so a file: or script link must not get in."""
    link = (text or "").strip()
    if link and not _is_web_address(link):
        raise EntryError(f"Not a web link: {link!r} (it should start with http:// or https://)")
    return link


def read_link(link: str) -> str:
    """The posting's text from its page, or "" when there is no link, the page can't be read
    or it says too little to be a posting (a page that needs JavaScript, say)."""
    if not link:
        return ""
    text = posting.page_text(link).strip()
    return text if len(text) >= MIN_POSTING else ""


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
    return job


def draft(link: str, text: str, backend: llm.Backend | llm.Chain | None) -> tuple[Job, str]:
    """A job drafted from its posting text, and why the AI step gave nothing ("" if it ran or
    was off). The rules still fill what they can without it. llm.NotAPosting passes through,
    so the caller can ask for the posting instead."""
    job, note = Job("", "", link), ""
    if text and backend is not None:
        try:
            job = llm.read_posting(text, backend)
            job.url = link
        except llm.NotAPosting:
            raise
        except llm.LLMError as e:
            note = str(e)
    return _with_rules(job, text), note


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


def _ask_link() -> str:
    while True:
        try:
            return clean_link(_ask("Link (or Enter to paste the posting)"))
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


def _paste(say: Callable[[str], None]) -> str:
    """The posting, pasted, or "" if you skip it."""
    say(f"Paste the posting, then type {PASTE_END} on its own line (or press Enter to skip).")
    while True:
        text = _read_paste()
        if not text or len(text) >= MIN_POSTING:
            return text
        say(f"That's too short to be the posting ({len(text)} characters): paste it again, "
            "or press Enter to skip.")  # fmt: skip


def _required(label: str, value: str) -> str:
    while not value:
        value = _ask(label)
    return value


def enter(
    given: Given,
    backend: llm.Backend | llm.Chain | None,
    say: Callable[[str], None],
    known: Callable[[str], dict | None],
) -> Entry:
    """Gather one job: the link, its posting, a draft of its fields, then your corrections.
    known(link) finds a job already saved with that link, which ends the entry early."""
    link = clean_link(given.link) or _ask_link()
    if link and (row := known(link)):
        return Entry(Job(row["company"], row["title"], link), existing=row)
    text, fetched = given.posting, False
    if not text and link:
        say("Reading the posting...")
        text = read_link(link)
        fetched = bool(text)
    if not text and interactive():
        text = _paste(say)
    try:
        job, note = draft(link, text, backend)
    except llm.NotAPosting:
        say("That doesn't look like a job posting.")
        if fetched:  # the page was something else: its text is no use to the packet
            text, fetched = _paste(say) if interactive() else "", False
        job, note = draft(link, text, None)
    if note:
        say(f"AI autofill didn't work ({note}): enter the details yourself.")
    job.company = given.company or _required("Company", _ask("Company", job.company))
    job.title = given.title or _required("Title", _ask("Title", job.title))
    job.location = given.location or _ask("Location (optional)", job.location)
    job.category = given.category or _ask("Category (optional)", job.category)
    return Entry(job, text, fetched)
