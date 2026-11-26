"""The README's own links: every in-page anchor names a heading, and every relative link names a
file in the repo."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
LINK_RE = re.compile(r"\]\(([^)\s]+)\)")
HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.MULTILINE)
FENCE_RE = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)


def _text() -> str:
    # Code blocks hold shell lines, not links or headings.
    return FENCE_RE.sub("", README.read_text(encoding="utf-8"))


def _slug(heading: str) -> str:
    """GitHub's anchor for a heading: lower case, punctuation dropped, spaces to hyphens."""
    heading = re.sub(r"`", "", heading).strip().lower()
    return re.sub(r"[^\w\- ]", "", heading).replace(" ", "-")


def _links() -> list[str]:
    return LINK_RE.findall(_text())


def test_every_in_page_anchor_names_a_heading():
    anchors = {_slug(h) for h in HEADING_RE.findall(_text())}
    broken = [link for link in _links() if link.startswith("#") and link[1:] not in anchors]
    assert broken == []


def test_every_relative_link_names_a_file():
    relative = [
        link.split("#", 1)[0]
        for link in _links()
        if not link.startswith(("#", "http://", "https://", "mailto:"))
    ]
    missing = [link for link in relative if not (ROOT / link).exists()]
    assert missing == []
