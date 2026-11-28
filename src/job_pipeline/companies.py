"""The company checklist (Markdown) and the per-company source registry (YAML)."""

from __future__ import annotations

import contextlib
import re
from pathlib import Path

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
)


def is_job_board(url: str) -> bool:
    """True when url is on a job board or aggregator (LinkedIn, Indeed, ...), not a company's
    own careers site."""
    m = re.match(r"^\s*(?:[a-z][a-z0-9+.-]*:)?//([^/?#:@\s]+@)?([^/?#:\s]+)", url, re.I)
    host = (m.group(2) if m else "").lower().rstrip(".")
    return any(host == b or host.endswith("." + b) for b in JOB_BOARDS)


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


def _source_blocks(text: str) -> dict[str, str]:
    """Each top-level company's own lines in sources.yaml text: the comment lines right above
    its name, its name and its settings, without the blank lines after."""
    lines = text.splitlines(keepends=True)
    keys = [i for i, line in enumerate(lines)
            if line.strip() and not line[0].isspace() and line[0] != "#"]  # fmt: skip
    blocks: dict[str, str] = {}
    for n, i in enumerate(keys):
        start = i
        while start > (keys[n - 1] + 1 if n else 0) and lines[start - 1].startswith("#"):
            start -= 1
        end = keys[n + 1] if n + 1 < len(keys) else len(lines)
        while end > i + 1 and (not lines[end - 1].strip() or lines[end - 1].startswith("#")):
            end -= 1  # the next company's comments and the blank lines between
        block = "".join(lines[start:end])
        with contextlib.suppress(yaml.YAMLError):
            parsed = yaml.safe_load(block)
            if isinstance(parsed, dict) and len(parsed) == 1:
                blocks.setdefault(str(next(iter(parsed))), block)
    return blocks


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
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    for i, line in enumerate(lines):
        m = _ITEM.match(line.rstrip("\r\n"))
        if m and m.group(4).lower() == name.lower() and m.group(2) == " ":
            end = line[len(line.rstrip("\r\n")) :]
            lines[i] = f"{m.group(1)}x{m.group(3)}{m.group(4)}{end}"
            path.write_text("".join(lines), encoding="utf-8")
            return True
    return False
