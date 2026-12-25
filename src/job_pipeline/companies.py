"""The company checklist (Markdown) and the per-company source registry (YAML)."""

from __future__ import annotations

import contextlib
import re
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import unquote, urlsplit

import yaml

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


def _source_spans(lines: list[str]) -> dict[str, tuple[int, int, int]]:
    """Where each top-level company's own lines are in sources.yaml lines: (start, key, end),
    start being the first comment line right above its name, key its name's line and end just
    past its settings, before the blank lines after."""
    keys = [i for i, line in enumerate(lines)
            if line.strip() and not line[0].isspace() and line[0] != "#"]  # fmt: skip
    spans: dict[str, tuple[int, int, int]] = {}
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
                spans.setdefault(str(next(iter(parsed))), (start, i, end))
    return spans


def _source_blocks(text: str) -> dict[str, str]:
    """Each top-level company's own lines in sources.yaml text: the comment lines right above
    its name, its name and its settings, without the blank lines after."""
    lines = text.splitlines(keepends=True)
    return {
        name: "".join(lines[start:end]) for name, (start, _, end) in _source_spans(lines).items()
    }


def merge_sources(text: str, seed: str) -> tuple[str, list[str], list[str]]:
    """The sources.yaml text with every company the seed text maps and it lacks (names compared
    ignoring case) appended, each with the comment above it in the seed; nothing already in text
    changes, its comments included. Returns the text, the names added, and the names both map
    differently (text's mapping is the one kept). Raises ValueError for a text that isn't a
    mapping of companies, or a merge that wouldn't read back."""
    mine, theirs = _source_map(text, "the copy"), _source_map(seed, "the seed")
    lowered = {k.lower(): v for k, v in mine.items()}
    added = [k for k in theirs if k.lower() not in lowered]
    conflicts = [next(m for m in mine if m.lower() == k.lower())
                 for k, v in theirs.items()
                 if k.lower() in lowered and (lowered[k.lower()] or {}) != (v or {})]  # fmt: skip
    if not added:
        return text, [], conflicts
    blocks = _source_blocks(seed)
    out = text
    for name in added:
        block = blocks.get(name)
        if block is None or _source_map(block, name).get(name) != theirs[name]:
            block = yaml.safe_dump({name: theirs[name]}, sort_keys=False, allow_unicode=True,
                                   width=1000)  # fmt: skip
        block = block if block.endswith("\n") else block + "\n"
        lead = "" if not out or out.endswith("\n\n") else ("\n" if out.endswith("\n") else "\n\n")
        out = f"{out}{lead}{block}"
    merged = _source_map(out, "the merged copy")
    if any(merged.get(k) != v for k, v in mine.items()) or any(
        merged.get(k) != theirs[k] for k in added
    ):  # never save a broken file
        raise ValueError("the merged sources didn't read back")
    return out, added, conflicts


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
    """Set `- [ ]` or `- [x]` for name in the checklist file. Returns True if changed."""
    if not path.exists():
        return False
    text = path.read_text(encoding="utf-8")
    updated = _with_checked(text, name, checked)
    if updated == text:
        return False
    path.write_text(updated, encoding="utf-8")
    return True


def toggle(path: Path, name: str) -> bool | None:
    """Flip `- [ ]` <-> `- [x]` for name in the checklist file; returns the new checked state,
    or None if name is not listed."""
    if not path.exists():
        return None
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    for i, line in enumerate(lines):
        m = _ITEM.match(line.rstrip("\r\n"))
        if m and m.group(4).lower() == name.lower():
            new_checked = m.group(2).lower() != "x"
            mark = "x" if new_checked else " "
            end = line[len(line.rstrip("\r\n")) :]
            lines[i] = f"{m.group(1)}{mark}{m.group(3)}{m.group(4)}{end}"
            path.write_text("".join(lines), encoding="utf-8")
            return new_checked
    return None


def remove_item(text: str, name: str) -> str:
    """Remove `- [ ] name` or `- [x] name` (ignoring case) from checklist text."""
    lines = text.splitlines(keepends=True)
    kept = []
    for line in lines:
        m = _ITEM.match(line.rstrip("\r\n"))
        if m and m.group(4).lower() == name.lower():
            continue
        kept.append(line)
    return "".join(kept)


_CAREER_SUBDOMAINS = frozenset(
    {"www", "careers", "career", "jobs", "job", "apply", "hire", "talent"}
)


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

    labels = [p for p in host.split(".") if p]
    while len(labels) > 2 and labels[0] in _CAREER_SUBDOMAINS:
        labels.pop(0)
    if len(labels) >= 3 and labels[-2] in ("co", "com", "org", "net", "edu", "gov"):
        main = labels[-3]
    elif len(labels) >= 2:
        main = labels[0] if labels[0] not in _CAREER_SUBDOMAINS else labels[-2]
    else:
        main = labels[0]
    name = _humanize_slug(main)
    if not name:
        raise ValueError(f"Could not determine a company name from {text!r}")
    return name


def _source_key(parsed: dict[str, object], name: str) -> str | None:
    """The name sources.yaml lists name under (ignoring case), or None."""
    return next((k for k in parsed if k.lower() == name.lower()), None)


def _edit_source(text: str, key: str, entry: dict | None, note: str = "") -> str:
    """sources.yaml text with only key's own lines changed: replaced by entry, or with entry
    None removed along with the comment lines right above it. Every other company's settings,
    comments and blank lines stay exactly as they were. ValueError when key's lines can't be
    found on their own or the result wouldn't read back, so a broken file is never saved."""
    lines = text.splitlines(keepends=True)
    span = _source_spans(lines).get(key)
    if span is None:
        raise ValueError(f"can't find {key}'s own lines in the sources file")
    start, key_line, end = span
    if entry is None:
        stop = end
        while stop < len(lines) and not lines[stop].strip():
            stop += 1  # the blank lines after it go too, so no gap is left behind
        before = lines[:start]
        if stop == len(lines):  # the last company: the blank lines before it end the file
            while before and not before[-1].strip():
                before.pop()
        if not before or not before[-1].strip() or stop == len(lines):
            new_lines = before + lines[stop:]
        else:
            new_lines = before + lines[end:]
    else:
        comments = lines[start:key_line]
        if note and not any(note in c for c in comments):
            comments = [*comments, f"# {note}\n"]
        block = yaml.safe_dump({key: entry}, sort_keys=False, allow_unicode=True, width=1000)
        new_lines = [*lines[:start], *comments, block, *lines[end:]]
    out = "".join(new_lines)
    expected = _source_map(text, "the sources file")
    if entry is None:
        expected.pop(key)
    else:
        expected[key] = entry
    if _source_map(out, "the edited sources file") != expected:  # never save a broken file
        raise ValueError(f"the sources file didn't read back after changing {key}")
    return out


def _save_sources_entry(sources_path: Path, name: str, entry: dict, note: str = "") -> None:
    from . import boards

    with boards._SAVING:
        text = sources_path.read_text(encoding="utf-8") if sources_path.exists() else ""
        parsed = _source_map(text, sources_path.name)
        existing_key = _source_key(parsed, name)
        if existing_key is None:
            updated = boards._with_entry(text, name, entry, note)
        else:
            updated = _edit_source(text, existing_key, entry, note)
        boards.write_file(sources_path, updated)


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


def _resolve_mapping(
    *, url: str = "", entry: Mapping | None = None, note: str = ""
) -> tuple[dict, str]:
    from . import boards
    from .sources import registry

    reg = registry()
    if entry is not None:
        checked_entry, checked_note = _check_entry(entry, reg)
        if checked_entry is None:
            checked_entry = {"source": "none"}
        return checked_entry, note or checked_note
    if url:
        resolved = boards.from_url(url, boards=reg, allow_llm=True)
        if resolved is None:
            raise ValueError(
                f"Cannot map {url!r}: must be a public company career site or ATS board"
            )
        return resolved, note
    raise ValueError("Provide a career URL or source entry to map")


def map_source(
    sources_path: Path,
    name: str,
    *,
    url: str = "",
    entry: dict | None = None,
    note: str = "",
) -> dict:
    """Map name in sources.yaml to an ATS board or browsable career site (source: llm)."""
    clean_name = " ".join(str(name or "").split())
    if not clean_name:
        raise ValueError("Company name is required")
    resolved, resolved_note = _resolve_mapping(url=url, entry=entry, note=note)
    _save_sources_entry(Path(sources_path), clean_name, resolved, note=resolved_note)
    return resolved


def _check_derived_name(sources_path: Path, name: str, url: str) -> None:
    """ValueError when name, read from url alone, is already mapped in sources.yaml to another
    board or careers site: mapping it again would overwrite a different company's board."""
    from . import boards
    from .sources import registry

    on_file = load_sources(sources_path)
    key = _source_key(on_file, name)
    if key is None:
        return
    wanted = boards.from_url(url, boards=registry(), allow_llm=True)
    have = on_file[key] if isinstance(on_file[key], dict) else {}
    if wanted is not None and any(have.get(k) != v for k, v in wanted.items()):
        raise ValueError(
            f"{key} is already mapped to a different board or careers site: give this "
            f"company's name to add {url!r}"
        )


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


def add_company(
    companies_path: Path,
    sources_path: Path | None = None,
    *,
    name: str = "",
    url: str = "",
    entry: dict | None = None,
    headings: list[str] | None = None,
    checked: bool = False,
    note: str = "",
) -> Company:
    """Add a company by name or career URL to companies.md and optionally map its board or
    browsable career site in sources.yaml."""
    from . import boards

    clean_url = str(url or "").strip()
    if clean_url and is_job_board(clean_url):
        raise ValueError(
            f"{clean_url!r} is a job aggregator, not a company career site or ATS board"
        )
    resolved_mapping: tuple[dict, str] | None = None
    if entry is not None or clean_url:
        resolved_mapping = _resolve_mapping(url=clean_url, entry=entry, note=note)

    clean_name = " ".join(str(name or "").split())
    if not clean_name:
        if not clean_url:
            raise ValueError("Provide a company name or career URL")
        clean_name = company_name_from_url(clean_url)
        if sources_path is not None and entry is None and Path(sources_path).exists():
            _check_derived_name(Path(sources_path), clean_name, clean_url)

    c_path = Path(companies_path)
    orig_text = c_path.read_text(encoding="utf-8") if c_path.exists() else ""
    target_headings = headings if headings is not None else ["### Added in Setup"]
    new_text = orig_text
    if not any(c.name.lower() == clean_name.lower() for c in parse_checklist(orig_text)):
        new_text = add_item(orig_text, clean_name, target_headings)
    if checked:
        new_text = _with_checked(new_text, clean_name, True)

    company = Company(name=clean_name, checked=checked)
    if sources_path is not None:
        s_path = Path(sources_path)
        if resolved_mapping is not None:
            mapped, resolved_note = resolved_mapping
            _save_sources_entry(s_path, clean_name, mapped, note=resolved_note)
            attach_sources([company], {clean_name: mapped})
        elif s_path.exists():
            attach_sources([company], load_sources(s_path))
    elif resolved_mapping is not None:
        attach_sources([company], {clean_name: resolved_mapping[0]})

    if new_text != orig_text:
        boards.write_file(c_path, new_text)
    return company


def remove_company(companies_path: Path, sources_path: Path | None = None, name: str = "") -> bool:
    """Remove a company from companies.md (and optionally sources.yaml). sources.yaml is read
    and its edit made before either file is written, so a file that can't be read or edited
    raises with both unchanged: a removal never half happens."""
    from . import boards

    clean_name = " ".join(str(name or "").split())
    if not clean_name:
        return False
    c_path = Path(companies_path)
    s_path = Path(sources_path) if sources_path is not None else None
    with boards._SAVING:
        new_sources: str | None = None
        if s_path is not None and s_path.exists():
            s_text = s_path.read_text(encoding="utf-8")
            match_key = _source_key(_source_map(s_text, s_path.name), clean_name)
            if match_key is not None:
                new_sources = _edit_source(s_text, match_key, None)
        text = c_path.read_text(encoding="utf-8") if c_path.exists() else ""
        updated = remove_item(text, clean_name) if c_path.exists() else text
        if updated != text:
            boards.write_file(c_path, updated)
        if new_sources is not None and s_path is not None:
            try:
                boards.write_file(s_path, new_sources)
            except BaseException:
                if updated != text:
                    boards.write_file(c_path, text)  # put the checklist back as it was
                raise
    return updated != text or new_sources is not None
