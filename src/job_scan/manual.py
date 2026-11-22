"""Enter a job by hand for `job-scan add`: check what was typed and read its posting."""

from __future__ import annotations

from urllib.parse import urlsplit

from . import posting
from .apply import MIN_POSTING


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


def parse_links(text: str) -> list[str]:
    """The links in a batch file, one per line, without blanks, # comments or repeats."""
    lines = (line.strip() for line in text.lstrip("﻿").splitlines())
    return list(dict.fromkeys(line for line in lines if line and not line.startswith("#")))
