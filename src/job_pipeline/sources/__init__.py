"""Job sources. Each module exposes a `Source` with fetch() and optional describe()/materials()/
details()/form().

fetch(params, queries) returns every posting the board lists (small boards) or the union of
keyword searches (large boards), filling workplace, countries and pays when the list endpoint
states them. describe() returns a posting's description when the list endpoint leaves it out,
and may also fill the Job's location fields (workplace, countries, location, extra_locations)
from the same detail response. It returns "" for a posting the board no longer has (HTTP 404
or 410, FetchError.gone) and raises FetchError when the board couldn't be asked.
materials() returns the application's required documents when the ATS exposes its form;
otherwise None and the description is used instead. details() runs on
matches only and may fill materials, pays and a fuller description in place (one extra request
per match at most). A details() that reads the application form also sets Job.form_read and
Job.essays (see forms.summarize); the form's materials then replace any guess from the
description. form() reads the posting's application form and returns its fields (labels, kinds,
help text), or None when the board shows none; `apply` uses it to see what the application
asks. A source's details() reads the same form, so the two never disagree. read_one(job,
params, form) reads one posting by its id at apply time, for boards whose fetch() lists every
posting with its text (so a scan needs no describe()) but which can also serve a single one:
it returns the board's record of the posting (title, location, description; None when the
board no longer has it, FetchError as describe() raises it) and, when form is True, its
application form as form() would; scans never call it. link() reads a
posting's own link (host, decoded path parts, query) into the params and job id fetch() would
give it, or None when the link isn't one of this board's postings. site_link() does the same
for a link on the company's own site, from its query and the company's sources.yaml entry.
apply_page() gives the address of a posting's hosted application form, where the keys form()
returns name its fields (as element ids or names), for `apply --fill`; None for boards whose
form job-pipeline can't read. A fetch() that couldn't read everything the board lists returns a
Listing that says so, and one that got nothing usable raises FetchError: never a short list that
looks whole.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlsplit

from .. import forms
from ..models import Job

# What a link may put into a board's API address: no "/", "..", or anything else that would
# send the request somewhere other than this board's posting.
SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
UUID_RE = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


@dataclass
class Source:
    name: str
    fetch: Callable[[dict, list[str]], list[Job]]
    required: tuple[str, ...]
    describe: Callable[[Job, dict], str] | None = None
    materials: Callable[[Job, dict], list[str] | None] | None = None
    searchable: bool = False  # True when fetch() uses the queries instead of listing everything
    details: Callable[[Job, dict], None] | None = None
    form: Callable[[Job, dict], list[forms.Field] | None] | None = None
    link: Callable[[str, list[str], dict[str, list[str]]], tuple[dict, str] | None] | None = None
    board_link: Callable[[str, list[str], dict[str, list[str]]], dict | None] | None = None
    site_link: Callable[[dict[str, list[str]], dict], tuple[dict, str] | None] | None = None
    apply_page: Callable[[dict, str], str] | None = None  # (params, job_id) -> the form's URL
    read_one: Callable[[Job, dict, bool], tuple[Job | None, list[forms.Field] | None]] | None = None


class Listing(list[Job]):
    """What fetch() returns when some of the board may be missing: partial says what."""

    def __init__(self, jobs: Iterable[Job], partial: str = "") -> None:
        super().__init__(jobs)
        self.partial = partial


@dataclass(frozen=True)
class Link:
    """The board a posting's link points to: enough to ask it without a sources.yaml entry."""

    source: str
    params: dict
    job_id: str


@dataclass(frozen=True)
class BoardRef:
    """The ATS board a board-level or posting URL points to."""

    source: str
    params: dict


def _split_url(url: str) -> tuple[str, list[str], dict[str, list[str]]] | None:
    try:
        parts = urlsplit(str(url or "").strip())
        host = (parts.hostname or "").lower()
    except ValueError:  # e.g. a malformed [IPv6] host
        return None
    if parts.scheme.lower() not in ("http", "https") or not host:
        return None
    path = [unquote(p) for p in parts.path.split("/") if p]
    query = parse_qs(parts.query)
    return host, path, query


def parse_link(url: str, entry: dict | None = None) -> Link | None:
    """The board and job a posting's link names, None for any other link. Only a board's own
    hosts count, so a look-alike address is never treated as that board. A link on a company's
    own site doesn't name its board: entry, its sources.yaml entry, supplies it."""
    parsed = _split_url(url)
    if parsed is None:
        return None
    host, path, query = parsed
    sources = registry()
    for src in sources.values():
        if src.link and (found := src.link(host, path, query)):
            return Link(src.name, *found)
    entry = entry or {}
    src = sources.get(str(entry.get("source") or ""))
    if src and src.site_link and (found := src.site_link(query, entry)):
        return Link(src.name, *found)
    return None


def parse_board(url: str) -> BoardRef | None:
    """The ATS board and params an ATS board-level or posting URL points to, else None."""
    parsed = _split_url(url)
    if parsed is None:
        return None
    host, path, query = parsed
    for src in registry().values():
        if src.board_link and (params := src.board_link(host, path, query)) is not None:
            return BoardRef(src.name, params)
    return None


def registry() -> dict[str, Source]:
    from . import (
        amazon,
        apple,
        ashby,
        eightfold,
        google,
        greenhouse,
        ibm,
        lever,
        meta,
        microsoft,
        oracle_hcm,
        phenom,
        smartrecruiters,
        workable,
        workday,
    )

    sources = [
        greenhouse.SOURCE,
        lever.SOURCE,
        ashby.SOURCE,
        workday.SOURCE,
        smartrecruiters.SOURCE,
        workable.SOURCE,
        microsoft.SOURCE,  # before eightfold, which reads its older links as its own
        eightfold.SOURCE,
        oracle_hcm.SOURCE,
        amazon.SOURCE,
        apple.SOURCE,
        ibm.SOURCE,
        meta.SOURCE,
        phenom.SOURCE,
        google.SOURCE,
    ]
    return {s.name: s for s in sources}


# Keyword searches for boards too large to list in full.
SEARCH_QUERIES = [
    "forward deployed",
    "machine learning engineer",
    "machine learning",
    "AI engineer",
    "applied AI",
    "artificial intelligence",
    "ML engineer",
    "LLM",
    "generative AI",
    "AI automation",
    "deep learning",
]
