"""Enter a job by hand for `job-scan add`: check what was typed and read its posting."""

from __future__ import annotations

from urllib.parse import urlsplit

from . import comp, llm, match, posting
from .apply import MIN_POSTING
from .db import parse_date
from .models import Job


class EntryError(ValueError):
    """Something entered can't be saved; the message says what to fix."""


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
