"""Re-read one stored job's posting at apply time: its full text and its application form.

The database keeps only what ranking needs, so `apply` asks the board again. Every step is
best-effort: one that fails moves on to the next, ending with the posting's own page.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from html.parser import HTMLParser
from itertools import accumulate
from urllib.parse import parse_qs, urljoin, urlsplit

from . import forms
from .addresses import is_public_url
from .companies import is_job_board
from .db import ENTERED_MANUAL
from .http import get_text, html_to_text
from .models import Job
from .sources import Link, Source, parse_board, parse_link, registry

# Board text shorter than this is a stub ("Apply on our careers site"), so the posting's own
# page is read too and kept when it says more.
MIN_TEXT = 300


@dataclass
class Posting:
    text: str = ""
    fields: list[forms.Field] | None = None  # the application form; None when none was read
    via: str = ""  # where text came from: "describe" | "board" | "page" | "" (nowhere)
    # The board's own record of it (title, location), when read: a side result of the read.
    listed: Job | None = field(default=None, compare=False)


class Listings:
    """Board listings already read, so a batch of links downloads each board once. A board
    that failed isn't retried for every link: find() raises its error again.

    It is for boards with neither read_one nor describe, whose postings can only be read from
    their listing. Today that is Amazon (sources/amazon.py): a batch of its links (`add --file`)
    and a check of its saved jobs' links (link_check.check_saved) share one search. Every other
    board is asked for one posting at a time and never gets here."""

    def __init__(self) -> None:
        self._read: dict[tuple, dict[str, Job] | Exception] = {}

    def find(self, src: Source, params: dict, queries: list[str], job_id: str) -> Job | None:
        key = (src.name, tuple(sorted((k, str(v)) for k, v in params.items())), tuple(queries))
        if key not in self._read:
            try:
                listed = src.fetch(params, queries)
            except Exception as e:  # noqa: BLE001 - kept for the rest of the batch
                self._read[key] = e
            else:
                # Reversed: the first of any repeat is kept.
                self._read[key] = {j.key(): j for j in reversed(listed)}
        read = self._read[key]
        if isinstance(read, Exception):
            raise read
        return read.get(job_id)


def lookup(sources: dict[str, dict], company: str) -> dict | None:
    """company's sources.yaml entry, matched case-insensitively as companies.attach_sources
    does; None when it has none."""
    lowered = {k.lower(): v for k, v in sources.items()}
    return lowered.get(str(company or "").lower()) or None


def _job(row: dict, source: str) -> Job:
    locations = row.get("locations") or []
    return Job(
        company=row.get("company") or "",
        title=row.get("title") or "",
        url=row.get("url") or "",
        location=locations[0] if locations else "",
        source=source,
        job_id=row.get("job_id") or "",
    )


def _board(job: Job, entry: dict, params: dict) -> Source | None:
    """job's registered source, when its row and sources.yaml entry say enough to ask it: not
    for llm/none/unknown sources, a missing entry or params, or a row without a board id."""
    src = registry().get(job.source)
    if src is None or not entry or not job.job_id:
        return None
    return None if any(k not in params for k in src.required) else src


def _form(src: Source, job: Job, params: dict) -> list[forms.Field] | None:
    try:
        return src.form(job, params) if src.form else None
    except Exception:  # noqa: BLE001 - the form is best-effort; apply works without it
        return None


@dataclass(frozen=True)
class Board:
    """The board a stored job is on, with what its source needs to ask about it."""

    source: Source
    job: Job
    params: dict


def board(row: dict, entry: dict | None) -> Board | None:
    """row's board (a decoded DB row): through the link of a job entered by hand, else the
    company's sources.yaml entry. None when they don't say enough to ask it."""
    if link := _entered_link(row, entry):
        row = {**row, "source": link.source, "job_id": link.job_id}
        entry = {"source": link.source, **link.params}
    entry = entry or {}
    params = {k: v for k, v in entry.items() if k not in ("source", "ai_native", "notes")}
    job = _job(row, row.get("source") or entry.get("source") or "")
    src = _board(job, entry, params)
    return Board(src, job, params) if src else None


def apply_link(row: dict) -> str:
    """The link the person gave for where row is applied to (apply_url), when it is another page
    than the job's own link; "" when they apply through the posting."""
    link = str(row.get("apply_url") or "").strip()
    return "" if link == str(row.get("url") or "").strip() else link


def form_board(row: dict, entry: dict | None) -> Board | None:
    """The board that serves the form row is applied through: the one its apply link names,
    when it has one (None for a page of no known board), else the posting's own (board)."""
    url = apply_link(row)
    if not url:
        return board(row, entry)
    link = parse_link(url, entry)
    if link is None:
        return None
    job = _job({**row, "url": url, "job_id": link.job_id}, link.source)
    src = _board(job, {"source": link.source, **link.params}, link.params)
    return Board(src, job, link.params) if src else None


def form_on_board(row: dict, entry: dict | None) -> bool:
    """Whether row's form is on a board that serves its forms, so reading it needs no browser."""
    b = form_board(row, entry)
    return b is not None and bool(b.source.form or b.source.read_one)


def form(b: Board) -> list[forms.Field] | None:
    """The board's application form for the job, None when it can't be read."""
    return _form(b.source, b.job, b.params)


def apply_url(row: dict, entry: dict | None) -> str:
    """Where row's application form is (a decoded DB row): its board's hosted form page when
    the board has one, else the job's own link, or the apply link the person gave in its place
    (form_board, apply_link); "" when there is neither, or that isn't to a public site (a
    browser on the server may open it)."""
    b = form_board(row, entry)
    if b is not None and b.source.apply_page:
        return b.source.apply_page(b.params, b.job.job_id)
    url = apply_link(row) or str(row.get("url") or "")
    return url if is_public_url(url) else ""


def read_form(row: dict, entry: dict | None) -> list[forms.Field] | None:
    """row's application form (a decoded DB row) read again from the board that serves it
    (form_board), and nothing else: no posting text and no page. None when it can't be read."""
    b = form_board(row, entry)
    if b is None:
        return None
    if b.source.form:
        return form(b)
    return _one(b, True)[0] if b.source.read_one else None


def still_listed(row: dict, entry: dict | None, listings: Listings | None = None) -> bool | None:
    """Whether row's board (a decoded DB row, found as read() finds it) still has its posting:
    read_one or describe ask for just that one, other boards are searched in their listing
    (reused from listings when given). False when it has no board, or the board no longer has it;
    None when the board couldn't be asked (it failed, or its reply made no sense)."""
    b = board(row, entry)
    if b is None:
        return False
    src, job = b.source, b.job
    try:
        if src.read_one:
            return src.read_one(job, b.params, False)[0] is not None
        if src.describe:
            return bool((src.describe(job, b.params) or "").strip())
        queries = [job.title] if src.searchable else []
        return (listings or Listings()).find(src, b.params, queries, job.job_id) is not None
    except Exception:  # noqa: BLE001 - a board that changed or failed can't say
        return None


def _board_text(
    src: Source, job: Job, params: dict, listings: Listings | None = None
) -> tuple[str, str, Job | None]:
    """The posting's text, where it came from and the board's record of it: describe() where
    the source has it, else the board's own listing of it (searched by title on boards too
    large to list), reused from listings when given."""
    try:
        if src.describe:
            text, via, found = src.describe(job, params), "describe", job
        else:
            queries = [job.title] if src.searchable else []
            found = (listings or Listings()).find(src, params, queries, job.job_id)
            text, via = (found.description if found else ""), "board"
    except Exception:  # noqa: BLE001 - a board that changed or failed falls back to the page
        return "", "", None
    text = (text or "").strip()
    return text, via if text else "", found if text else None


def _one(b: Board, form: bool) -> tuple[list[forms.Field] | None, str, str, Job | None]:
    """The form (when asked), text, where it came from and the board's record of a posting
    read on its own (read_one), without downloading the board. A read that fails still
    tries the form on its own."""
    try:
        found, fields = b.source.read_one(b.job, b.params, form)
    except Exception:  # noqa: BLE001 - a board that changed or failed falls back to the page
        found, fields = None, _form(b.source, b.job, b.params) if form else None
    text = (found.description if found else "").strip()
    return fields, text, "board" if text else "", found if text else None


_REDIRECT_PARAMS = (
    "url",
    "u",
    "redirect",
    "redirect_url",
    "target",
    "dest",
    "destination",
    "next",
    "to",
    "apply_url",
    "job_url",
)
_CAPTCHA_RE = re.compile(
    r"captcha|challenges\.cloudflare\.com|turnstile|arkoselabs|funcaptcha|g-recaptcha|h-captcha",
    re.I,
)
_BOT_CHECK_RE = re.compile(
    r"verify\s+(?:that\s+)?you\s+are\s+(?:a\s+)?human|are\s+you\s+a\s+robot|"
    r"verify\s+that\s+you(?:'|’|\s+a)re\s+not\s+a\s+robot|"
    r"checking\s+(?:if\s+the\s+site\s+connection\s+is\s+secure|your\s+browser)|"
    r"<title>\s*(?:just\s+a\s+moment|attention\s+required)\b",
    re.I,
)
_LOGIN_GATE_RE = re.compile(
    r"\b(?:sign|log)\s*in\s+to\s+(?:apply|continue|view|unlock)\b|"
    r"\bcreate\s+(?:an|your)\s+account\s+to\s+(?:apply|continue|view)\b|"
    r"\bauthwall\b|type=[\"']?password[\"']?",
    re.I,
)


def gate_reason(html_or_text: str) -> str | None:
    """Why a fetched public page cannot be read without bypassing a login, CAPTCHA, or
    anti-bot check; None when the page is open."""
    raw = str(html_or_text or "")
    if not raw.strip():
        return None
    if _CAPTCHA_RE.search(raw):
        return "CAPTCHA"
    if _BOT_CHECK_RE.search(raw):
        return "anti-bot check"
    if _LOGIN_GATE_RE.search(raw):
        return "login wall"
    return None


def is_gated(html_or_text: str) -> bool:
    """True when HTML or text shows a login wall, CAPTCHA, or anti-bot gate."""
    return gate_reason(html_or_text) is not None


def _is_http_url(url: str) -> bool:
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.hostname)


_NON_CAREER_HOSTS = (
    "facebook.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "pinterest.com",
    "reddit.com",
    "discord.com",
    "discord.gg",
    "play.google.com",
    "apps.apple.com",
    "itunes.apple.com",
    "onelink.me",
    "bit.ly",
    "t.co",
    "goo.gl",
    "tinyurl.com",
    "schema.org",
    "w3.org",
    "gravatar.com",
    "cloudflare.com",
    "recaptcha.net",
    "hcaptcha.com",
    "sentry.io",
    "googletagmanager.com",
    "doubleclick.net",
    "onetrust.com",
    "cookiebot.com",
    "trustarc.com",
)
# Those of them whose own careers pages are at careers.<host> or jobs.<host>. Not reddit.com
# or sentry.io: a subdomain there is a community's or a customer's.
_CAREERS_SUBDOMAIN_HOSTS = (
    "facebook.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "youtube.com",
    "tiktok.com",
    "pinterest.com",
    "discord.com",
    "cloudflare.com",
    "hcaptcha.com",
    "onetrust.com",
    "cookiebot.com",
    "trustarc.com",
)
# And at <host>/careers or <host>/jobs. Not the hosts where the first folder is a member's name
# (x.com/jobs), nor facebook.com, whose /jobs lists other employers' postings.
_CAREERS_PATH_HOSTS = (
    "tiktok.com",
    "reddit.com",
    "discord.com",
    "cloudflare.com",
    "hcaptcha.com",
    "sentry.io",
    "onetrust.com",
    "cookiebot.com",
    "trustarc.com",
)
# The careers folder comes first, or right after a language (/en-gb/careers).
_CAREERS_FOLDER_RE = re.compile(r"/+(?:[a-z]{2}(?:-[a-z]{2,4})?/+)?(?:careers|jobs)(?:/|$)", re.I)
_NON_CAREER_ANY_SEGMENT = frozenset(
    {
        "privacy",
        "privacy-policy",
        "privacypolicy",
        "terms",
        "terms-of-use",
        "terms-of-service",
        "termsofuse",
        "termsofservice",
        "tos",
        "eula",
        "cookie",
        "cookies",
        "cookie-policy",
        "cookiepolicy",
        "gdpr",
        "ccpa",
        "disclaimer",
        "imprint",
        "accessibility-statement",
        "opt-out",
        "optout",
        "unsubscribe",
        "subscribe",
        "newsletter",
        "newsletters",
        "alerts",
        "job-alerts",
        "your-privacy-choices",
        "login",
        "signin",
        "sign-in",
        "signup",
        "sign-up",
        "logout",
    }
)
# A longer policy name (privacy-notice-california, terms-and-conditions): policy words all the way
# through, so a job title that only starts with one (privacy-engineer) isn't one.
_POLICY_NAME_RE = re.compile(
    r"(?:privacy|terms|cookie)(?:-(?:privacy|terms|cookies?|polic(?:y|ies)|notices?|statements?|"
    r"conditions|use|services?|sale|business|website|settings|preferences|choices|rights|requests?|"
    r"cent(?:er|re)|consent|disclosures?|declaration|shield|gdpr|ccpa|and|of|for|the|to|your|"
    r"applicants?|candidates?|recruitment|california|us|eu|uk|en|\d{1,4}))+"
)
_NON_CAREER_TAIL_SEGMENT = frozenset(
    {
        "legal",
        "accessibility",
        "help",
        "support",
        "faq",
        "contact",
        "contact-us",
        "press",
        "blog",
        "investors",
    }
)
_NON_CAREER_TEXT_RE = re.compile(
    r"\b(?:privacy(?:\s+policy|\s+choices)?|terms(?:\s+of\s+(?:use|service))?|"
    r"cookie(?:\s+(?:policy|settings))?|manage\s+cookies|legal|accessibility|"
    r"sign\s*in|log\s*in|create\s+account|report\s+(?:this\s+)?job|"
    r"(?:job|email|career)\s+alerts?|newsletters?|subscribe|follow\s+us|share)\b",
    re.I,
)
_CAREER_SUBDOMAINS = frozenset(
    {"careers", "career", "jobs", "job", "apply", "hire", "talent", "recruiting", "join"}
)
_CAREER_PATH_RE = re.compile(
    r"(?:^|/)(?:careers?|jobs?|apply|applications?|positions?|openings?|requisitions?|"
    r"vacanc(?:y|ies)|postings?|roles?|opportunit(?:y|ies)|join-?us|work-?with-?us|"
    r"employment|hiring|talent)(?:/|$|-)",
    re.I,
)
_CAREER_TEXT_RE = re.compile(
    r"\b(?:apply(?:\s+now|\s+here|\s+on\s+(?:the\s+)?company|\s+directly)?|careers?|"
    r"open\s+positions?|view\s+(?:job|posting|role)|company\s+(?:site|careers)|"
    r"employer\s+(?:site|page))\b",
    re.I,
)
_CORP_SUFFIXES = frozenset(
    {
        "inc",
        "incorporated",
        "llc",
        "llp",
        "lp",
        "ltd",
        "limited",
        "corp",
        "corporation",
        "co",
        "company",
        "plc",
        "gmbh",
        "sa",
        "ag",
        "nv",
        "bv",
        "pty",
        "group",
        "holdings",
        "international",
        "intl",
        "industries",
        "technologies",
        "technology",
        "solutions",
        "services",
        "systems",
        "partners",
        "ventures",
        "labs",
    }
)
_STOP_COMPANY_WORDS = frozenset({"the", "and", "of", "for", "by", "at"})
_GENERIC_BRAND_WORDS = frozenset(
    {
        "new",
        "good",
        "best",
        "open",
        "top",
        "first",
        "all",
        "my",
        "pro",
        "american",
        "national",
        "global",
        "united",
        "general",
        "public",
        "custom",
        "example",
    }  # fmt: skip
)


def _is_hosts_own_careers(host: str, path: str) -> bool:
    """True for the careers pages of a company in _NON_CAREER_HOSTS (cloudflare.com/careers)."""
    if any(host in (f"careers.{h}", f"jobs.{h}") for h in _CAREERS_SUBDOMAIN_HOSTS):
        return True
    return host.removeprefix("www.") in _CAREERS_PATH_HOSTS and bool(_CAREERS_FOLDER_RE.match(path))


def is_non_career_url(url: str) -> bool:
    """True when url points to a social, shortener, privacy, terms, cookie, or auth page. A
    posting's link on an ATS board never does, whatever its title, nor do the careers pages of a
    social or web-service company itself."""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return True
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return True
    if parse_link(url):
        return False
    if any(host == h or host.endswith("." + h) for h in _NON_CAREER_HOSTS):
        if not _is_hosts_own_careers(host, parts.path):
            return True
    raw_segs = [s.lower() for s in parts.path.split("/") if s]
    segs = [re.sub(r"\.(?:html?|php|aspx?|jsp)$", "", s) for s in raw_segs]
    for idx, seg in enumerate(segs):
        if seg in _NON_CAREER_ANY_SEGMENT or _POLICY_NAME_RE.fullmatch(seg):
            return True
        if idx == len(segs) - 1 and seg in _NON_CAREER_TAIL_SEGMENT:
            return True
    return False


def has_career_signal(url: str, anchor_text: str = "") -> bool:
    """True when url (or its anchor text) positively indicates a career site or job posting."""
    if not _is_http_url(url) or is_job_board(url) or is_non_career_url(url):
        return False
    if parse_link(url) or parse_board(url):
        return True
    if anchor_text and _NON_CAREER_TEXT_RE.search(anchor_text):
        return False
    parts = urlsplit(url)
    host_labels = [p for p in (parts.hostname or "").lower().split(".") if p]
    if any(lbl in _CAREER_SUBDOMAINS for lbl in host_labels[:-1]):
        return True
    if _CAREER_PATH_RE.search(parts.path or ""):
        return True
    return bool(anchor_text and _CAREER_TEXT_RE.search(anchor_text))


_COMMON_TLDS = frozenset(
    {
        "com",
        "org",
        "net",
        "edu",
        "gov",
        "io",
        "co",
        "ai",
        "app",
        "dev",
        "jobs",
        "careers",
        "example",
        "test",
    }
)
_SLD_PARTS = frozenset({"co", "com", "org", "net", "edu", "gov"})


def _brand_labels(host: str) -> list[str]:
    labels = [p for p in host.lower().rstrip(".").split(".") if p]
    if len(labels) >= 2 and labels[-1] in _COMMON_TLDS:
        labels = labels[:-1]
    elif len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in _SLD_PARTS:
        labels = labels[:-2]
    elif len(labels) >= 2:
        labels = labels[:-1]
    while len(labels) > 1 and labels[-1] in ("example", "test"):
        labels.pop()
    while len(labels) > 1 and labels[0] in ("www", *_CAREER_SUBDOMAINS):
        labels.pop(0)
    return labels


def _registrable_brand(host: str) -> str:
    """The domain name a host is registered under, without its subdomains or ending: the
    brand of careers.acme.com and acme.com is "acme", while acme.hiringfeed.example is
    "hiringfeed", whose subdomain only names one tenant of someone else's site."""
    labels = _brand_labels(host)
    return re.sub(r"[^a-z0-9]", "", labels[-1]) if labels else ""


_BRAND_SUFFIXES = frozenset(
    {"careers", "career", "inc", "corp", "corporation", "co", "group", "hq", "global", "usa", "us"}
    | {"company", "llc", "ltd"}
)
_BRAND_PREFIXES = frozenset({"the", "get", "join", "go"})


def _made_of(brand: str, tokens: list[str]) -> bool:
    """True when brand is two or more of tokens run together, in order."""
    pos = used = 0
    for token in tokens:
        if brand.startswith(token, pos):
            pos += len(token)
            used += 1
    return used >= 2 and pos == len(brand)


def _name_matches_brand(company: str, brand: str) -> bool:
    """True when brand (a domain name or board slug, letters and digits only) reads as
    company's name: the name itself, with or without a corporate word (acmecareers, getacme),
    its first word(s) (acme for Acme Robotics), its words run together or its initials.
    A name merely inside a longer brand (acmejobboard) doesn't count, nor does a brand that is
    only part of a word of the name (acme for Acmetric Labs)."""
    tokens = [t for t in re.findall(r"[a-z0-9]+", str(company or "").lower()) if t]
    if not tokens or not brand or brand in _GENERIC_BRAND_WORDS:
        return False

    core = list(tokens)
    while len(core) > 1 and core[-1] in _CORP_SUFFIXES:
        core.pop()
    core_no_stop = [t for t in core if t not in _STOP_COMPANY_WORDS] or core

    joined_full = "".join(tokens)
    joined_core = "".join(core_no_stop)
    if brand in (joined_full, joined_core):
        return True
    for base in (joined_full, joined_core):
        if len(base) >= 3 and brand.startswith(base) and brand[len(base) :] in _BRAND_SUFFIXES:
            return True
        if len(base) >= 3 and brand.endswith(base) and brand[: -len(base)] in _BRAND_PREFIXES:
            return True
    if len(brand) >= 4 and brand in accumulate(core_no_stop):  # its first word(s), whole
        return True
    sig = [t for t in core_no_stop if len(t) >= 3]
    if len(sig) >= 2 and _made_of(brand, sig):
        return True
    return len(core_no_stop) >= 3 and "".join(t[0] for t in core_no_stop) == brand


def company_matches_host(company: str, host: str) -> bool:
    """True when host is on company's own domain: its registered domain name (not just a
    subdomain of someone else's) reads as the company's name."""
    return bool(host) and _name_matches_brand(company, _registrable_brand(host))


_BOARD_PARAMS_NOT_EMPLOYER = frozenset({"host", "wd"})  # which server, not whose board


def _eightfold_matches(company: str, params: Mapping) -> bool:
    """True when an Eightfold link's domain setting (acme.com) is company's, and so is the site
    serving it: company's own, or its tenant of eightfold.ai. The domain alone is only a word in
    the link, which a page on any site could carry."""
    if not company_matches_host(company, str(params.get("domain") or "")):
        return False
    host = (urlsplit(str(params.get("base") or "")).hostname or "").lower()
    if host.endswith(".eightfold.ai"):
        tenant = host.removesuffix(".eightfold.ai")
        return _name_matches_brand(company, re.sub(r"[^a-z0-9]", "", tenant))
    return company_matches_host(company, host)


def _on_companys_site(url: str, company: str, board: str) -> bool:
    """True when url is on company's own site, by its name or its mapped board's."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    slug = re.sub(r"[^a-z0-9]", "", board.lower())
    return company_matches_host(company, host) or (bool(slug) and slug == _registrable_brand(host))


def ats_matches_company(url: str, company: str, entry: Mapping | None = None) -> bool:
    """True when an ATS posting or board URL is company's own: its sources.yaml entry (entry)
    names the same board, or the board's identifier (slug, tenant, site) reads as the
    company's name. A board with no identifier of its own (Amazon Jobs) counts when its host
    is the company's. A company-site link that names no board (?gh_jid=123) is read on the
    entry's, so it counts only on the company's own site. Any other employer's board, as in a
    page's "related jobs", is False."""
    link = parse_link(url)
    ref = None if link else parse_board(url)
    if link is not None:
        source, params = link.source, link.params
    elif ref is not None:
        source, params = ref.source, ref.params
    elif entry and parse_link(url, dict(entry)):
        return _on_companys_site(url, company, str(entry.get("board") or ""))
    else:
        return False
    if entry and str(entry.get("source") or "").lower() == source:
        if all(str(entry.get(k) or "").lower() == str(v).lower() for k, v in params.items()):
            return True
    if not params:
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:
            return False
        return company_matches_host(company, host)
    if source == "eightfold":
        return _eightfold_matches(company, params)
    if source == "phenom":  # the company's own site: nothing in the link but its host names it
        return company_matches_host(company, str(params.get("host") or ""))
    return any(
        _name_matches_brand(company, re.sub(r"[^a-z0-9]", "", str(value).lower()))
        for key, value in params.items()
        if key not in _BOARD_PARAMS_NOT_EMPLOYER and isinstance(value, str)
    )


def unwrap_redirect(url: str) -> str:
    """Extract an embedded http(s) destination from common aggregator redirect query params,
    returning url unchanged when none is present."""
    text = str(url or "").strip()
    if not _is_http_url(text):
        return text
    try:
        query = parse_qs(urlsplit(text).query)
    except ValueError:
        return text
    for key in _REDIRECT_PARAMS:
        for candidate in query.get(key, ()):
            candidate = candidate.strip()
            if _is_http_url(candidate) and not is_job_board(candidate):
                return candidate
    return text


# The markup an aggregator page gives its own Apply control (Indeed's applyButtonLinkContainer,
# an "apply-button" class, a data-testid of "apply"): the posting's one application destination.
_APPLY_MARK_RE = re.compile(r"apply", re.I)
# The markup or heading of a page's list of other postings, whose links are never this job's.
_RELATED_MARK_RE = re.compile(
    r"related|similar|recommend|also[-_ ]?viewed|more[-_ ]?jobs|other[-_ ]?jobs", re.I
)
_RELATED_HEADING_RE = re.compile(
    r"^\s*(?:related|similar|recommended|more|other)\b.*\b(?:jobs?|roles?|positions?|openings?)"
    r"\b|\bpeople\s+also\s+(?:viewed|searched)\b",
    re.I,
)
_MARK_ATTRS = ("id", "class", "data-testid", "data-test", "data-tn-element", "name")
_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source"}
    | {"track", "wbr"}
)
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})


@dataclass
class _Anchor:
    href: str
    text: str = ""
    apply: bool = False  # marked as the page's Apply control
    related: bool = False  # inside the page's list of other postings


class _LinkExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.canonical: list[str] = []
        self.links: list[_Anchor] = []
        self._open: _Anchor | None = None
        self._text: list[str] = []
        # Open elements: (tag, marked apply, marked related), so an anchor knows its section.
        self._stack: list[list] = []
        self._heading: list[str] | None = None

    @property
    def anchors(self) -> list[tuple[str, str]]:
        return [(a.href, a.text) for a in self.links]

    def _marked(self, attr_map: dict[str, str], pattern: re.Pattern[str]) -> bool:
        return any(pattern.search(attr_map.get(k, "")) for k in _MARK_ATTRS)

    def _inside(self, index: int) -> bool:
        return any(entry[index] for entry in self._stack)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag == "link" and "canonical" in attr_map.get("rel", "").lower().split():
            if href := attr_map.get("href", "").strip():
                self.canonical.append(href)
        elif tag == "meta" and attr_map.get("property", "").lower() == "og:url":
            if content := attr_map.get("content", "").strip():
                self.canonical.append(content)
        if tag in _VOID_TAGS:
            return
        apply = self._marked(attr_map, _APPLY_MARK_RE)
        related = self._marked(attr_map, _RELATED_MARK_RE)
        if tag == "a":
            self._close_anchor()
            if href := attr_map.get("href", "").strip():
                self._open = _Anchor(
                    href,
                    apply=apply or self._inside(1),
                    related=related or self._inside(2),
                )
                self._text = []
        if tag in _HEADINGS:
            self._heading = []
        self._stack.append([tag, apply, related])

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self._open is not None:
            self._text.append(data)
        if self._heading is not None:
            self._heading.append(data)

    def _close_anchor(self) -> None:
        if self._open is not None:
            self._open.text = " ".join("".join(self._text).split())
            self.links.append(self._open)
            self._open = None
            self._text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._close_anchor()
        if tag in _HEADINGS and self._heading is not None:
            if _RELATED_HEADING_RE.search(" ".join("".join(self._heading).split())):
                # "Related jobs": the rest of the section holding this heading lists others.
                for entry in reversed(self._stack):
                    if entry[0] != tag and entry[0] not in _HEADINGS:
                        entry[2] = True
                        break
            self._heading = None
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                del self._stack[i:]
                break

    def close(self) -> None:
        super().close()
        self._close_anchor()


def _parse_links(html: str) -> _LinkExtractor:
    parser = _LinkExtractor()
    parser.feed(html)
    parser.close()
    return parser


def extract_canonical_links(html: str, base_url: str = "", *, company: str = "") -> list[str]:
    """Extract non-aggregator http(s) career or ATS links from HTML, prioritizing ATS posting/
    board links before company career-site links and excluding policy/social anchors and links
    in the page's list of other postings ("Related jobs"). With company, only links that are
    that company's own (its ATS board, its domain) are kept."""
    if not html or is_gated(html):
        return []
    parser = _parse_links(html)

    base_host = (urlsplit(base_url).hostname or "").lower().rstrip(".") if base_url else ""
    ats_posting: list[str] = []
    ats_board: list[str] = []
    other: list[str] = []
    seen: set[str] = set()

    items = [_Anchor(u) for u in parser.canonical] + parser.links
    for item in items:
        if item.related:
            continue
        raw, anchor_text = item.href, item.text
        resolved = unwrap_redirect(urljoin(base_url, raw) if base_url else raw).strip()
        if not _is_http_url(resolved) or is_job_board(resolved) or resolved in seen:
            continue
        if parse_link(resolved) or parse_board(resolved):
            if company and not ats_matches_company(resolved, company):
                continue  # another employer's board, as in a page's "related jobs"
            seen.add(resolved)
            (ats_posting if parse_link(resolved) else ats_board).append(resolved)
        else:
            host = (urlsplit(resolved).hostname or "").lower().rstrip(".")
            if base_host and host == base_host:
                continue
            if not has_career_signal(resolved, anchor_text):
                continue
            if company and not company_matches_host(company, host):
                continue
            seen.add(resolved)
            other.append(resolved)
    return [*ats_posting, *ats_board, *other]


def apply_links(html: str, base_url: str = "") -> list[tuple[str, str]]:
    """The destinations of the page's own Apply control: (url, anchor text) of each link the
    page's markup marks as its Apply button, outside its list of other postings, that leaves
    the aggregator. Duplicates (an Apply button at the top and bottom) appear once."""
    if not html or is_gated(html):
        return []
    base_host = (urlsplit(base_url).hostname or "").lower().rstrip(".") if base_url else ""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for a in _parse_links(html).links:
        if not a.apply or a.related:
            continue
        url = unwrap_redirect(urljoin(base_url, a.href) if base_url else a.href).strip()
        if not _is_http_url(url) or is_job_board(url):
            continue  # the aggregator's own apply flow names no destination
        if base_host and (urlsplit(url).hostname or "").lower().rstrip(".") == base_host:
            continue
        if url.split("#")[0] not in seen:
            seen.add(url.split("#")[0])
            out.append((url, a.text))
    return out


def _board_key(url: str) -> tuple[str, str] | None:
    """Which ATS board a posting or board URL is on, so links to one board compare equal."""
    if link := parse_link(url):
        source, params = link.source, link.params
    elif ref := parse_board(url):
        source, params = ref.source, ref.params
    else:
        return None
    return source, repr(sorted((k, str(v).lower()) for k, v in params.items()))


def resolve_canonical_url(
    url: str,
    *,
    fetch_html: Callable[[str], str] | None = None,
    company: str = "",
) -> str | None:
    """Resolve url to a canonical company career-site or ATS-board URL without bypassing logins,
    CAPTCHAs, or anti-bot gates. Returns None if url remains an aggregator-only URL.

    A page that marks its own Apply control decides: its one destination is the answer when it
    is established (below), and several destinations, or one that isn't, give None rather than
    any other link on the page; links in its "Related jobs" list never count. Otherwise a
    destination counts only when it is established: an ATS posting or board link (which must
    be company's when it is given), or, with company, a career link on its own domain. Without
    company a page's links are ambiguous, so its ATS links count only when they all name one
    board, and no other link does."""
    raw = str(url or "").strip()
    if not _is_http_url(raw):
        return None
    if not is_job_board(raw):
        return None if is_non_career_url(raw) else raw
    unwrapped = unwrap_redirect(raw)
    if unwrapped != raw and _is_http_url(unwrapped) and not is_job_board(unwrapped):
        if _board_key(unwrapped):
            if not company or ats_matches_company(unwrapped, company):
                return unwrapped
        elif company and has_career_signal(unwrapped):
            host = (urlsplit(unwrapped).hostname or "").lower().rstrip(".")
            if company_matches_host(company, host):
                return unwrapped
    if fetch_html is None:
        return None
    try:
        html = fetch_html(raw)
    except Exception:  # noqa: BLE001 - network/fetch errors mean unresolved
        return None
    if is_gated(html):
        return None
    if applies := apply_links(html, base_url=raw):
        # The page names where to apply: that is the answer, or nothing is.
        if len(applies) != 1:
            return None
        target, text = applies[0]
        return target if _establishes(target, company, text) else None
    links = extract_canonical_links(html, base_url=raw, company=company)
    if company:
        return links[0] if links else None
    boards = [link for link in links if _board_key(link)]
    if boards and len(boards) == len(links) and len({_board_key(b) for b in boards}) == 1:
        return boards[0]
    return None


def _establishes(url: str, company: str, anchor_text: str = "") -> bool:
    """True when url, the page's Apply destination, is an application destination: an ATS
    posting or board (company's, when given) or a career page (on company's domain, when
    given), never a policy, newsletter or other non-career page."""
    if is_non_career_url(url):
        return False
    if _board_key(url):
        return not company or ats_matches_company(url, company)
    if not has_career_signal(url, anchor_text):
        return False
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return not company or company_matches_host(company, host)


def page_text(url: str) -> str:
    """The text of a posting's own page, "" when it can't be read or is an aggregator."""
    if is_job_board(url):
        return ""
    try:
        return html_to_text(get_text(url))
    except Exception:  # noqa: BLE001 - the page is the last resort
        return ""


def _entered_link(row: dict, entry: dict | None) -> Link | None:
    """The board of a job entered by hand. A link that names its board decides, since the
    company name typed in may match an entry for a different board; entry only fills in the
    board for a link on the company's own site."""
    if row.get("entered") != ENTERED_MANUAL:
        return None
    return parse_link(row.get("url") or "", entry)


def read(
    row: dict, entry: dict | None, *, form: bool = True, listings: Listings | None = None
) -> Posting:
    """row's posting (a decoded DB row) read again: the form (unless form=False) and text from
    its board, through the link of a job entered by hand or else the company's sources.yaml
    entry, then the posting's own page if the text is still short. A board that serves one
    posting (read_one) is asked for just that one, so listings only helps the others. A job
    with an apply link of its own (apply_link) gets that page's form, never its posting's."""
    if form and apply_link(row):
        out = read(row, entry, form=False, listings=listings)
        out.fields = read_form(row, entry)
        return out
    out = Posting()
    if (b := board(row, entry)) and b.source.read_one:
        out.fields, out.text, out.via, out.listed = _one(b, form)
    elif b:
        out.fields = _form(b.source, b.job, b.params) if form else None
        out.text, out.via, out.listed = _board_text(b.source, b.job, b.params, listings)
    url = row.get("url") or ""
    if len(out.text) < MIN_TEXT and url and len(text := page_text(url)) > len(out.text):
        out.text, out.via = text, "page"
    return out


def from_link(url: str, listings: Listings | None = None) -> Posting:
    """The posting at a link being entered: from its board when the link names one (many
    hosted pages need JavaScript), else from its page."""
    row = {"url": url, "entered": ENTERED_MANUAL}
    return read(row, None, form=False, listings=listings)
