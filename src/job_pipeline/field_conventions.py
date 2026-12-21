"""Field conventions for generated resumes and CVs: which document a field expects (a
multi-page CV or a one-page resume) and the order of its sections, from the survey's fields and
its portfolio, exhibitions, licenses, certifications and apprenticeships answers. The prompts
get the result as guidance in the run note, and check_document holds the saved file to it."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import docx_page, onboarding

# Section headings by layout, in the order the document shows them.
STANDARD = ("Education", "Experience", "Projects", "Skills")
ACADEMIC = (
    "Education",
    "Research Experience",
    "Publications",
    "Teaching",
    "Grants and Awards",
    "Skills",
)
PORTFOLIO_LED = (
    "Portfolio",
    "Exhibitions",
    "Experience",
    "Education",
    "Skills",
)
LICENSES_FIRST = (
    "Licenses",
    "Certifications",
    "Apprenticeships",
    "Experience",
    "Education",
    "Skills",
)
INTERNATIONAL = ("Personal Profile", "Education", "Experience", "Skills", "Languages")

# (layout, document, docx_page convention, the words in a field's name that pick it), most
# specific first. Whole words only, so "trading" is no trade and "artificial" is no art.
_LAYOUTS = (
    ("portfolio-led", "resume", "creative", {
        "creative", "art", "arts", "artist", "artists", "design", "designer", "media", "music",
        "film", "photo", "photography", "writing", "writer", "illustration", "animation",
    }),
    ("licenses-first", "resume", "", {
        "trade", "trades", "construction", "hvac", "plumbing", "plumber", "carpentry",
        "carpenter", "welding", "welder", "electrician", "apprenticeship", "manufacturing",
    }),
    ("academic", "CV", "academic", {
        "research", "academic", "academia", "professor", "faculty", "postdoc", "phd", "scholar",
    }),
    ("international", "CV", "international", {
        "international", "europe", "european", "eu", "uk",
    }),
)  # fmt: skip

_ORDERS = {
    "standard": STANDARD,
    "academic": ACADEMIC,
    "portfolio-led": PORTFOLIO_LED,
    "licenses-first": LICENSES_FIRST,
    "international": INTERNATIONAL,
}


@dataclass(frozen=True)
class Convention:
    field: str  # the survey field that decided it ("" when none did)
    layout: str  # a key of _ORDERS
    document: str  # "CV" or "resume"
    sections: tuple[str, ...]  # headings in order (those the applicant has material for)
    docx_convention: str  # docx_page's name for its page policy ("" = one-page default)
    multipage: bool
    max_pages: int | None  # None: no limit when multipage

    @property
    def page_policy(self) -> dict:
        return docx_page.resolve_layout(self.docx_convention or None)

    def pages_note(self) -> str:
        if not self.multipage:
            return "one page"
        if self.max_pages is None:
            return "as many pages as the material needs (a multi-page CV, no page limit)"
        return f"no more than {self.max_pages} pages"


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _items(value: object) -> list[str]:
    if isinstance(value, str):
        return [p.strip() for p in value.split(",") if p.strip()]
    return (
        [str(v).strip() for v in value or () if str(v).strip()] if isinstance(value, list) else []
    )


def _extras(answers: Mapping) -> dict[str, list[str]]:
    """The survey's portfolio, exhibitions, licenses, certifications and apprenticeships."""
    edu = answers.get("education") if isinstance(answers.get("education"), dict) else {}
    links = answers.get("links") if isinstance(answers.get("links"), dict) else {}
    extras = {
        "portfolio": _items(links.get("portfolio")),
        "exhibitions": _items(links.get("exhibitions")),
        "licenses": _items(edu.get("licenses")),
        "apprenticeships": _items(edu.get("apprenticeships")),
        "certifications": _items(edu.get("certifications")),
    }
    return {k: v for k, v in extras.items() if v}


def for_answers(answers: Mapping | None) -> Convention:
    """The convention for a survey's answers: its chosen fields in order (the first that
    matches a layout decides), else the signals the other answers give (a portfolio or
    exhibitions link means creative work; licenses or an apprenticeship, a trade), but only for
    no field or one the survey doesn't list: a listed field that matches no layout stays the
    standard one-page resume."""
    answers = answers or {}
    fields = [f for f in (answers.get("fields") or []) if isinstance(f, str) and f.strip()]
    extras = _extras(answers)
    for field in fields:
        words = re.findall(r"[a-z]+", field.lower())
        for layout, document, convention, keys in _LAYOUTS:
            if keys.intersection(words):
                return _build(field, layout, document, convention, extras)
    known = {f.lower() for f in onboarding.FIELDS}
    if not fields or any(f.lower() not in known for f in fields):
        # no field, or one the survey doesn't know: the other answers say what kind of work
        # it is. A known field that matched no layout (Software Engineering) stays standard,
        # whatever links the applicant lists.
        if "portfolio" in extras or "exhibitions" in extras:
            return _build(
                fields[0] if fields else "", "portfolio-led", "resume", "creative", extras
            )
        if "licenses" in extras or "apprenticeships" in extras:
            return _build(fields[0] if fields else "", "licenses-first", "resume", "", extras)
    return _build(fields[0] if fields else "", "standard", "resume", "", extras)


def _build(
    field: str, layout: str, document: str, convention: str, extras: Mapping[str, list[str]]
) -> Convention:
    sections = _ORDERS[layout]
    if layout == "licenses-first":
        # certifications and apprenticeships head the page only when the applicant has them
        sections = tuple(
            s for s in sections if s not in ("Certifications", "Apprenticeships")
            or s.lower() in extras
        )  # fmt: skip
    if layout == "portfolio-led" and "exhibitions" not in extras:
        sections = tuple(s for s in sections if s != "Exhibitions")
    limits = {"academic": None, "international": 2, "portfolio-led": 2}
    multipage = layout in limits
    return Convention(
        field, layout, document, sections, convention, multipage, limits.get(layout, 1)
    )


def answers_from_prefs(fields: Sequence[str], certifications: Sequence[str]) -> dict:
    """Survey-shaped answers from a prefs file's fields and certifications, for a resume built
    from your own resume folder (which has no survey)."""
    return {"fields": list(fields), "education": {"certifications": ", ".join(certifications)}}


def has_signal(convention: Convention, answers: Mapping | None) -> bool:
    """Whether the answers say anything about the field: a layout beyond the standard one, a
    chosen field or any of the survey's extras. Without one, the run note stays as it was."""
    answers = answers or {}
    return bool(convention.layout != "standard" or convention.field or _extras(answers))


def guidance(convention: Convention, answers: Mapping | None = None) -> str:
    """The run note's field-conventions section: the field and survey answers the resume
    prompts act on, the document to write and its section order and page limit."""
    answers = answers or {}
    extras = _extras(answers)
    fields = [f for f in (answers.get("fields") or []) if isinstance(f, str) and f.strip()]
    lines = [
        "### Field conventions",
        "",
        f"- The applicant's field: {', '.join(fields) if fields else 'not given (infer it)'}.",
        f"- Write a {convention.document}"
        + (" (a CV, not a resume)" if convention.document == "CV" else "")
        + f", {convention.pages_note()}.",
        f"- Layout: {convention.layout}. Put these sections in this order, headed this way, "
        f"leaving out any the sources give nothing for: {' > '.join(convention.sections)}.",
    ]
    if convention.layout == "portfolio-led":
        lines.append(
            "- Lead with the portfolio and exhibitions (the link, then the shows, "
            "commissions and publications), ahead of work history."
        )
    elif convention.layout == "licenses-first":
        lines.append(
            "- Lead with licenses, certifications and apprenticeships (name, number or "
            "issuer, and dates), ahead of work history."
        )
    if convention.multipage:
        lines.append(
            "- Don't squeeze it onto one page: the one-page rule in the prompt doesn't apply "
            f"here; the limit is {convention.pages_note()}."
        )
    for key, label in (
        ("portfolio", "Portfolio"),
        ("exhibitions", "Exhibitions or shows"),
        ("licenses", "Trade licenses or certifications"),
        ("certifications", "Certifications"),
        ("apprenticeships", "Apprenticeships"),
    ):
        if key in extras:
            lines.append(f"- {label} from the survey: {'; '.join(extras[key])}")
    return "\n".join(lines) + "\n"


def headings(path: Path) -> list[str]:
    """The text of each paragraph of a saved .docx that is short enough to be a heading, but
    for those in text boxes, which stand beside the text and so have no place in its order."""
    found = []
    for block in docx_page.read(path).get("blocks", []):
        if block.get("box"):
            continue
        text = "".join(r.get("text", "") for r in block.get("runs", []) if "text" in r).strip()
        if text and len(text) <= 40:
            found.append(text)
    return found


def section_order(found: list[str], convention: Convention) -> list[str]:
    """The convention's sections that `found` headings contain, in the order found."""
    wanted = {s.lower(): s for s in convention.sections}
    seen: list[str] = []
    for heading in found:
        name = wanted.get(heading.strip().rstrip(":").lower())
        if name and name not in seen:
            seen.append(name)
    return seen


def check_document(
    path: Path | Mapping, convention: Convention, *, page_count: int | None = None
) -> dict:
    """Hold a saved resume or CV to its convention: its page count against the limit, and the
    convention's sections it has appearing in the convention's order."""
    layout = docx_page.check_layout(
        path,
        convention=convention.docx_convention or None,
        max_pages=convention.max_pages if convention.max_pages else None,
        page_count=page_count,
        kind="cv" if convention.document == "CV" else "resume",
    )
    violations = list(layout["violations"])
    if isinstance(path, Path):
        order = section_order(headings(path), convention)
        expected = [s for s in convention.sections if s in order]
        if order != expected:
            violations.append(f"sections are out of order: {order}, expected {expected}")
    else:
        order = []
    return {
        "ok": not violations,
        "pages": layout["pages"],
        "sections": order,
        "violations": violations,
    }
