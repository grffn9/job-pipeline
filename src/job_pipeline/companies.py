"""The company checklist (Markdown) and the per-company source registry (YAML)."""

from __future__ import annotations

import contextlib
import re
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import unquote, urlsplit

import yaml

from .file_lock import locked
from .file_retry import retrying
from .models import Company

# Job boards and aggregators: fine for spotting who is hiring, never where a posting is read or
# an application sent. Jobs always come from the company's own careers site or its ATS.
JOB_BOARDS = (
    "linkedin.com",
    "indeed.com",
    "glassdoor.com",
    "ziprecruiter.com",
    "monster.com",
    "simplyhired.com",
    "careerbuilder.com",
    "dice.com",
    "joinhandshake.com",
    "wellfound.com",
    "talent.com",
    "snagajob.com",
    "adzuna.com",
    "jooble.org",
    "angel.co",
    "remotive.com",
    "arbeitnow.com",
    "themuse.com",
    "weworkremotely.com",
    "flexjobs.com",
    "builtin.com",
    "otta.com",
    "hired.com",
    "theladders.com",
)
_REGIONAL_AGGREGATOR_RE = re.compile(
    r"^(?:[^.]+\.)*(?:linkedin|indeed|glassdoor|ziprecruiter|monster|adzuna|talent)"
    r"\.(?:com|co\.[a-z]{2}|com\.[a-z]{2}|[a-z]{2})$",
    re.I,
)


def is_job_board(url: str) -> bool:
    """True when url is on a job board or aggregator (LinkedIn, Indeed, ...), not a company's
    own careers site."""
    m = re.match(r"^\s*(?:[a-z][a-z0-9+.-]*:)?//([^/?#:@\s]+@)?([^/?#:\s]+)", url, re.I)
    host = (m.group(2) if m else "").lower().rstrip(".")
    if not host:
        return False
    return any(host == b or host.endswith("." + b) for b in JOB_BOARDS) or bool(
        _REGIONAL_AGGREGATOR_RE.fullmatch(host)
    )


def job_board_refusal(link: str) -> str:
    """What to tell someone whose job link is on a job board (is_job_board)."""
    return (
        f"Direct aggregator URL is not allowed ({link!r}): provide the company's own "
        "career site or ATS board link instead"
    )


_ITEM = re.compile(r"^(\s*[-*]\s*\[)([ xX])(\]\s*)(.+?)\s*$")
_HEADING = re.compile(r"^(#{2,6})\s+(.+?)\s*$")


def parse_checklist(text: str) -> list[Company]:
    """Read `- [ ] Name` items; the nearest headings become the category ("AI/ML Startup / ...")."""
    stack: list[tuple[int, str]] = []
    out: list[Company] = []
    for line in text.splitlines():
        if h := _HEADING.match(line):
            depth = len(h.group(1))
            stack = [s for s in stack if s[0] < depth] + [(depth, h.group(2))]
            continue
        if m := _ITEM.match(line):
            out.append(
                Company(
                    name=m.group(4),
                    category=" / ".join(s[1] for s in stack),
                    checked=m.group(2).lower() == "x",
                )
            )
    return out


def add_item(text: str, name: str, headings: list[str]) -> str:
    """The checklist with `- [ ] name` after the last item under headings[-1] (a heading line
    such as "### Defense"), or, when the checklist has no such heading, at its end under all of
    headings (the item's heading lines from the outermost in), so its category stays the same."""
    item = f"- [ ] {name}\n"
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    at = next((i for i, line in enumerate(lines) if headings and line.rstrip() == headings[-1]),
              None)  # fmt: skip
    if at is None:
        start = [] if lines else ["# Companies\n", "\n"]
        added: list[str] = []
        tail = lines[-1] if lines else ""
        for heading in headings:
            added += ["\n", f"{heading}\n"] if tail.strip() else [f"{heading}\n"]
            tail = heading
        return "".join([*start, *lines, *added, item])
    end = at + 1  # after the heading's last item, before the next heading
    for i in range(at + 1, len(lines)):
        if lines[i].lstrip().startswith("#"):
            break
        if lines[i].strip():
            end = i + 1
    return "".join([*lines[:end], item, *lines[end:]])


def merge_checklist(text: str, seed: str) -> tuple[str, list[str]]:
    """The checklist text with every company the seed checklist lists and it lacks (names
    compared ignoring case) added unticked under the seed's heading for it; nothing already in
    text changes, its ticks included. Returns the text and the names added."""
    have = {c.name.lower() for c in parse_checklist(text)}
    added: list[str] = []
    stack: list[tuple[int, str]] = []
    for line in seed.splitlines():
        if h := _HEADING.match(line):
            depth = len(h.group(1))
            stack = [s for s in stack if s[0] < depth] + [(depth, line.rstrip())]
        elif (m := _ITEM.match(line)) and (name := m.group(4)).lower() not in have:
            text = add_item(text, name, [s[1] for s in stack])
            have.add(name.lower())
            added.append(name)
    return text, added


def _source_map(text: str, what: str) -> dict[str, object]:
    data = yaml.safe_load(text) if text.strip() else {}
    if not isinstance(data, dict):
        raise ValueError(f"{what} must be a mapping of company name -> source settings")
    return {str(k): v for k, v in data.items()}


def _source_spans(lines: list[str]) -> dict[str, tuple[int, int]]:
    """Where each top-level company's own lines are in sources.yaml lines: (start, end), start
    being the first comment line right above its name and end just past its settings, before
    the blank lines after."""
    keys = [i for i, line in enumerate(lines)
            if line.strip() and not line[0].isspace() and line[0] != "#"]  # fmt: skip
    spans: dict[str, tuple[int, int]] = {}
    for n, i in enumerate(keys):
        start = i
        while start > (keys[n - 1] + 1 if n else 0) and lines[start - 1].startswith("#"):
            start -= 1
        end = keys[n + 1] if n + 1 < len(keys) else len(lines)
        while end > i + 1 and (not lines[end - 1].strip() or lines[end - 1].startswith("#")):
            end -= 1  # the next company's comments and the blank lines between
        with contextlib.suppress(yaml.YAMLError):
            parsed = yaml.safe_load("".join(lines[i:end]))
            if isinstance(parsed, dict) and len(parsed) == 1:
                spans.setdefault(str(next(iter(parsed))), (start, end))
    return spans


def _source_blocks(text: str) -> dict[str, str]:
    """Each top-level company's own lines in sources.yaml text: the comment lines right above
    its name, its name and its settings, without the blank lines after."""
    lines = text.splitlines(keepends=True)
    return {name: "".join(lines[start:end]) for name, (start, end) in _source_spans(lines).items()}


def _board_now_read(mine: dict, theirs: dict) -> bool:
    """Whether mine has an AI browse the careers site that theirs reads through its board."""
    site = mine.get("careers_url")
    return (
        mine.get("source") == "llm"
        and theirs.get("source") not in (None, "", "llm", "none")
        and bool(site)
        and site == theirs.get("careers_url")
    )


def merge_sources(text: str, seed: str) -> tuple[str, list[str], list[str]]:
    """The sources.yaml text with every company the seed text maps and it lacks (names compared
    ignoring case) appended, each with the comment above it in the seed; nothing already in text
    changes, its comments included, but a company text has an AI browse (`source: llm`) whose
    same careers_url the seed now reads through its board: that entry becomes the seed's.
    Returns the text, the names added or changed so, and the names both map
    differently (text's mapping is the one kept). Raises ValueError for a text that isn't a
    mapping of companies, or a merge that wouldn't read back."""
    mine, theirs = _source_map(text, "the copy"), _source_map(seed, "the seed")
    lowered = {k.lower(): v for k, v in mine.items()}
    added = [k for k in theirs if k.lower() not in lowered]
    now_read = {m: k for m, v in mine.items() for k, w in theirs.items()
                if m.lower() == k.lower() and _board_now_read(v or {}, w or {})}  # fmt: skip
    conflicts = [next(m for m in mine if m.lower() == k.lower())
                 for k, v in theirs.items()
                 if k.lower() in lowered and (lowered[k.lower()] or {}) != (v or {})
                 and k not in now_read.values()]  # fmt: skip
    if not added and not now_read:
        return text, [], conflicts
    blocks = _source_blocks(seed)

    def seed_block(name: str) -> str:
        block = blocks.get(name)
        if block is None or _source_map(block, name).get(name) != theirs[name]:
            block = yaml.safe_dump({name: theirs[name]}, sort_keys=False, allow_unicode=True,
                                   width=1000)  # fmt: skip
        return block if block.endswith("\n") else block + "\n"

    out = text
    for old, name in now_read.items():
        lines = out.splitlines(keepends=True)
        if old not in (spans := _source_spans(lines)):
            raise ValueError(f"can't find {old}'s entry to update")
        start, end = spans[old]
        lines[start:end] = [seed_block(name)]
        out = "".join(lines)
    for name in added:
        block = seed_block(name)
        lead = "" if not out or out.endswith("\n\n") else ("\n" if out.endswith("\n") else "\n\n")
        out = f"{out}{lead}{block}"
    merged = _source_map(out, "the merged copy")
    if any(merged.get(k) != v for k, v in mine.items() if k not in now_read) or any(
        merged.get(k) != theirs[k] for k in [*added, *now_read.values()]
    ):  # never save a broken file
        raise ValueError("the merged sources didn't read back")
    return out, [*added, *now_read.values()], conflicts


def load_sources(path: Path) -> dict[str, dict]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must be a mapping of company name -> source settings")
    return {str(k): (v or {}) for k, v in data.items()}


def attach_sources(companies: list[Company], sources: dict[str, dict]) -> list[str]:
    """Fill each company's source from the registry. Returns names with no entry."""
    lowered = {k.lower(): v for k, v in sources.items()}
    missing = []
    for c in companies:
        entry = lowered.get(c.name.lower())
        if not entry:
            missing.append(c.name)
            continue
        params = dict(entry)
        c.source = params.pop("source", "")
        c.ai_native = bool(params.pop("ai_native", False))
        params.pop("notes", None)
        c.params = params
    return missing


def tick(path: Path, name: str) -> bool:
    """Mark `- [ ] name` as `- [x] name` in the checklist file. Returns True if changed."""
    return set_checked(path, name, True)


def set_checked(path: Path, name: str, checked: bool) -> bool:
    """Set `- [ ]` or `- [x]` for name in the checklist file. Returns True if changed. A change
    is made under the file's lock, so a company another process adds meanwhile (boards.Finder,
    cli._merge_data_file) is kept; TimeoutError when one keeps the lock (file_lock.WAIT)."""
    from . import boards

    def change() -> tuple[bool, str]:
        # decoded from bytes, so the file's own line endings are kept
        text = retrying(path.read_bytes).decode("utf-8")
        updated = _with_checked(text, name, checked)
        return updated != text, updated

    if not path.exists() or not change()[0]:
        return False
    with locked(path):
        changed, updated = change()
        if changed:
            boards.write_file(path, updated)
    return changed


_CAREER_SUBDOMAINS = frozenset(
    {"www", "careers", "career", "jobs", "job", "apply", "hire", "talent"}
)
# The part of the world a company's site serves (jobs.eu.acme.com), never its name.
_REGION_SUBDOMAINS = frozenset({"eu", "us", "uk", "na", "emea", "apac", "latam"})
_SLD_LABELS = ("co", "com", "org", "net", "edu", "gov")

# Which board setting names the company, per ATS. Workday's and Oracle HCM's "site" is the
# board's own name (Careers, External, CX_1001), never the company's: Workday names it by its
# tenant, Oracle HCM by its host (company_name_from_url).
_BOARD_NAME_KEYS = {
    "greenhouse": "board",
    "lever": "site",
    "ashby": "org",
    "smartrecruiters": "company",
    "workable": "account",
    "workday": "tenant",
    "eightfold": "domain",
}


def _humanize_slug(slug: str) -> str:
    cleaned = " ".join(unquote(slug).replace("_", " ").replace("-", " ").split())
    if not cleaned:
        return ""
    return cleaned.title() if cleaned.islower() else cleaned


def company_name_from_url(url: str) -> str:
    """Derive a clean company name from an ATS board URL or company career site URL.
    Raises ValueError for invalid, non-http(s), or aggregator URLs."""
    text = str(url or "").strip()
    try:
        parts = urlsplit(text)
    except ValueError as e:
        raise ValueError(f"Invalid career URL {text!r}") from e
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() not in ("http", "https") or not host:
        raise ValueError(f"Career URL must start with http:// or https://: {text!r}")
    if is_job_board(text):
        raise ValueError(f"{text!r} is a job aggregator, not a company career site or ATS board")

    from .sources import parse_board

    board = parse_board(text)
    if board is not None and board.source == "amazon":
        return "Amazon"
    if board is not None and board.source == "apple":
        return "Apple"
    if board is not None and board.source == "ibm":
        return "IBM"
    if board is not None and board.source == "meta":
        return "Meta"
    if board is not None and board.source == "google":
        return "Google"
    if board is not None and board.source == "microsoft":
        return "Microsoft"
    if board is not None and (key := _BOARD_NAME_KEYS.get(board.source)):
        val = str(board.params.get(key) or "")
        label = val.split(".", 1)[0] if key == "domain" else val
        if name := _humanize_slug(label):
            return name
    if board is not None and board.source == "oracle_hcm":
        # An Oracle HCM site is named like CX_1001: the company is the pod's first host label
        # (jpmc.fa.oraclecloud.com), or the custom domain's name when it has its own.
        oracle_host = str(board.params.get("host") or host).lower()
        if oracle_host.endswith(".oraclecloud.com"):
            if name := _humanize_slug(oracle_host.split(".", 1)[0]):
                return name
        host = oracle_host

    if host == "jobs.jobvite.com":  # jobs.jobvite.com/acme, or its older /careers/acme
        path = [p for p in parts.path.split("/") if p]
        if path and path[0].lower() == "careers":
            path.pop(0)
        if path and (name := _humanize_slug(path[0])):
            return name

    labels = [p for p in host.split(".") if p]
    own = 3 if len(labels) >= 3 and labels[-2] in _SLD_LABELS else 2  # acme.co.uk, acme.com
    while (len(labels) > 2 and labels[0] in _CAREER_SUBDOMAINS) or (
        len(labels) > own and labels[0] in _REGION_SUBDOMAINS
    ):
        labels.pop(0)
    if len(labels) >= 3 and labels[-2] in _SLD_LABELS:
        main = labels[-3]
    elif len(labels) >= 2:
        main = labels[0] if labels[0] not in _CAREER_SUBDOMAINS else labels[-2]
    else:
        main = labels[0]
    name = _humanize_slug(main)
    if not name:
        raise ValueError(f"Could not determine a company name from {text!r}")
    return name


def _check_entry(entry: Mapping, reg: Mapping) -> tuple[dict | None, str]:
    """Validate either a flat sources.yaml entry or an AI-shaped {source, params} mapping."""
    from . import boards

    data = dict(entry)
    source = str(data.get("source") or "").strip().lower()
    if source not in ("", "none", "llm") and "params" not in data:
        notes = data.pop("notes", None)
        data.pop("ai_native", None)
        data = {
            "source": source,
            "params": {k: v for k, v in data.items() if k != "source"},
            **({"notes": notes} if notes is not None else {}),
        }
    return boards.check(data, reg)


def _with_checked(text: str, name: str, checked: bool) -> str:
    lines = text.splitlines(keepends=True)
    mark = "x" if checked else " "
    for i, line in enumerate(lines):
        m = _ITEM.match(line.rstrip("\r\n"))
        if m and m.group(4).lower() == name.lower() and (m.group(2).lower() == "x") != checked:
            end = line[len(line.rstrip("\r\n")) :]
            lines[i] = f"{m.group(1)}{mark}{m.group(3)}{m.group(4)}{end}"
            return "".join(lines)
    return text
