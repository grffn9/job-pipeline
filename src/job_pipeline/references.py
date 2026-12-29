"""The references a packet gives: the person's saved ones as the AI reads them to pick from, its
pick read back, and references.md, which holds it.

The AI picks by number from who each person is, how the applicant knows them and what they can
speak to. Their email and phone are never put in a prompt: job-pipeline copies those into
references.md from the saved answer, so a pick can't get one wrong either. For a form that takes
references as a file, it writes them as a Word document too, from references.md.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from xml.sax.saxutils import escape

from . import docx_write

FILE = "references.md"
PROMPT = "pick-references"  # the bundled prompt that picks them
SHAPE = {"references": [{"number": 1, "why": "..."}], "note": ""}  # what parse reads
NONE_SAVED = "your Profile has no references: add them there first"

# How well the person knows a reference: the saved value and what it is called.
CLOSENESS = (
    ("very_well", "Very well"),
    ("well", "Well"),
    ("somewhat", "Somewhat"),
    ("a_little", "A little"),
)
_FENCE_RE = re.compile(r"^```text\n(.*?)\n```$", re.S | re.M)
_HEADING_RE = re.compile(r"^## \d+\. (.+)$", re.M)
# what no XML, a .docx's included, may hold
_NO_XML_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]"
)  # no .docx holds it


def _line(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def describe(saved: Sequence[Mapping]) -> str:
    """The saved references as the AI's prompt lists them, numbered from 1, without how to
    reach them."""
    lines = []
    for n, r in enumerate(saved, 1):
        lines.append(f"{n}. {_line(r.get('name'))}")
        closeness = dict(CLOSENESS).get(str(r.get("closeness")), "")
        for label, text in (
            ("Role", r.get("role")),
            ("Company or organization", r.get("company")),
            ("Relation to the applicant", r.get("relation")),
            ("How well the applicant knows them", closeness),
            ("What the applicant says about them", r.get("notes")),
        ):
            if text := _line(text):
                lines.append(f"   {label}: {text}")
    return "\n".join(lines) + "\n"


def parse(text: str, count: int) -> tuple[list[tuple[int, str]], str]:
    """The AI's pick among count references, best first, as (number, why), and its note on
    what the form asks for that they can't give. Numbers that name none, or one already
    picked, are dropped. ValueError for text that isn't such JSON."""
    try:
        found = json.loads(text)
    except (ValueError, RecursionError) as e:
        raise ValueError(f"not JSON ({e})") from None
    items = found.get("references") if isinstance(found, dict) else None
    if not isinstance(items, list):
        raise ValueError('no "references" list')
    picks: dict[int, str] = {}
    for item in items:
        n = item.get("number") if isinstance(item, dict) else None
        if type(n) is int and 1 <= n <= count:
            picks.setdefault(n, _line(item.get("why")))
    return list(picks.items()), _line(found.get("note"))


def render(title: str, saved: Sequence[Mapping], picks: Sequence[tuple[int, str]]) -> str:
    """references.md: each picked reference's details ready to copy, best first, and why."""
    lines = [
        f"# References: {title}",
        "",
        "Picked from your Profile for this job, best fit first. Ask each person before you give "
        "out their details, and tell them about the job.",
        "",
    ]
    for i, (number, why) in enumerate(picks, 1):
        r = saved[number - 1]
        details = [
            f"{label}: {text}"
            for label, key in (
                ("Name", "name"),
                ("Role", "role"),
                ("Company", "company"),
                ("Relationship", "relation"),
                ("Email", "email"),
                ("Phone", "phone"),
            )
            if (text := _line(r.get(key)))
        ]
        lines += [f"## {i}. {_line(r.get('name'))}", "", "```text", *details, "```", ""]
        if why:
            lines += [f"Why: {why}", ""]
    return "\n".join(lines).rstrip() + "\n"


def paste_text(text: str) -> str:
    """The details in references.md alone, a blank line between people: what goes in a form."""
    return "\n\n".join(_FENCE_RE.findall(text.replace("\r\n", "\n")))


def _paragraph(text: str, *, half_points: int, bold: bool = False, before: int = 0) -> str:
    look = f'{"<w:b/>" if bold else ""}<w:sz w:val="{half_points}"/>'
    fonts = '<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:cs="Calibri"/>'
    keep = "<w:keepNext/>" if bold else ""  # a name never ends a page alone
    return (
        f'<w:p><w:pPr>{keep}<w:keepLines/><w:spacing w:before="{before}" w:after="0"/></w:pPr>'
        f'<w:r><w:rPr>{fonts}{look}</w:rPr><w:t xml:space="preserve">'
        f"{escape(_NO_XML_RE.sub('', text))}</w:t></w:r></w:p>"
    )


def write_document(path: Path, text: str) -> None:
    """Write the people in references.md's text as the Word document at path: each one's
    details, in its order, without why they were picked or the notes to the applicant."""
    paragraphs = [_paragraph("References", half_points=32, bold=True)]
    for details in _FENCE_RE.findall(text.replace("\r\n", "\n")):
        name, *rest = details.split("\n")
        name = name.removeprefix("Name: ")
        paragraphs.append(_paragraph(name, half_points=24, bold=True, before=240))
        paragraphs += [_paragraph(line, half_points=22) for line in rest]
    docx_write.save(path, docx_write.parts("".join(paragraphs)))


def picked(text: str, saved: Sequence[Mapping]) -> list[int]:
    """The numbers in saved of the people references.md lists, in its order; one no longer
    saved is left out."""
    names = [_line(r.get("name")) for r in saved]
    listed = _HEADING_RE.findall(text.replace("\r\n", "\n"))
    return [names.index(name) + 1 for name in listed if name in names]
