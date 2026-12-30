"""A resume's top and bottom margins, which job-pipeline sets itself to finish the one-page fit:
wider to take up the last bit of a page the text doesn't fill, narrower to bring back a line or two
that runs over. Only those two change. The side margins stay as they are, so no line wraps anew
and no tab stop moves, and nothing else in the file is touched."""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

from . import docx_page

NARROWEST, WIDEST = 0.5, 0.85  # inches: how far either margin may be set
SLACK = 0.15  # inches left free, since Word and LibreOffice don't break a page at the same point
_TWIPS = 1440  # to an inch
_DOCUMENT = "word/document.xml"
_PAGE = re.compile(rb"<w:pgMar\b[^>]*>")
_SIDE = {side: re.compile(rb'(\bw:%s=")(\d+)(")' % side.encode()) for side in ("top", "bottom")}


def read(docx: Path) -> tuple[float, float] | None:
    """The top and bottom margins in inches. None when the file doesn't give one plain pair: it
    can't be read, says nothing, or has sections with pages of their own."""
    try:
        with zipfile.ZipFile(docx) as z:
            xml = docx_page.unpacked(z, _DOCUMENT, docx_page.MAX_XML)
    except docx_page.UNREADABLE:
        return None
    found = _PAGE.findall(xml)
    if len(found) != 1:
        return None
    sides = [_SIDE[side].search(found[0]) for side in ("top", "bottom")]
    if not all(sides):
        return None
    top, bottom = (int(side[2]) / _TWIPS for side in sides)
    return top, bottom


def widened(now: tuple[float, float], space: float) -> tuple[float, float] | None:
    """The margins that share out a page's empty space, less SLACK, between its top and bottom,
    neither past WIDEST. None when that changes nothing worth a render."""
    each = (space - SLACK) / 2
    top, bottom = (max(side, min(side + each, WIDEST)) for side in now)
    return (top, bottom) if top + bottom - sum(now) >= 0.05 else None


def narrowed(now: tuple[float, float]) -> tuple[float, float] | None:
    """The margins at their narrowest, None when they are there already."""
    top, bottom = (min(side, NARROWEST) for side in now)
    return (top, bottom) if (top, bottom) != now else None


def write(docx: Path, to: tuple[float, float]) -> None:
    """Set docx's top and bottom margins, every other byte of its parts kept. ValueError when it
    can't be read, and docx is then as it was."""
    try:
        docx_page.rewrite(docx, _DOCUMENT, lambda xml: _PAGE.sub(lambda m: _set(m[0], to), xml))
    except docx_page.UNREADABLE as e:
        raise ValueError(f"couldn't set the margins of {docx.name}: {e}") from e


def _set(tag: bytes, to: tuple[float, float]) -> bytes:
    for side, inches in zip(("top", "bottom"), to, strict=True):
        twips = b"%d" % round(inches * _TWIPS)
        tag = _SIDE[side].sub(lambda m, twips=twips: m[1] + twips + m[3], tag)
    return tag
