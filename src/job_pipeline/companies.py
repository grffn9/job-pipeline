"""The company checklist (Markdown) and the per-company source registry (YAML)."""

from __future__ import annotations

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
