"""What an application form asks for: its required documents and the essays to write.

Each source turns its board's form into Fields; summarize() decides which are documents
(materials) and which are required written answers (essays). Name, contact, link, yes/no and
logistics questions are neither.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Field kinds: "file" upload, "long" text area, "short" one-line text, "url", "choice" (select,
# yes/no, checkbox) and "other" (email, phone, location, date, ...).
TEXT_KINDS = ("long", "short")

# (pattern, material name, kinds that count as submitting it). Resume and cover letter may be
# typed in; the rest only count as uploads (a "Portfolio" text field is a link, not a document).
_DOCUMENTS = (
    (re.compile(r"\b(resume|résumé|cv)\b"), "Resume", ("file", "long", "short")),
    (re.compile(r"\bcover[ _-]?letter\b"), "Cover Letter", ("file", "long", "short")),
    (re.compile(r"\btranscript"), "Transcript", ("file",)),
    (re.compile(r"\breferences?\b"), "References", ("file", "long")),
    (re.compile(r"\bportfolio\b"), "Portfolio", ("file",)),
    (re.compile(r"\bwriting[ _-]?sample"), "Writing Sample", ("file", "long")),
)
# A take-home handed in through the form is real work, whatever the field type.
_EXERCISE_RE = re.compile(r"\b(exercise|assignment|take[- ]?home|coding challenge)\b")
# A question asking for a link: short labels naming a profile or site, or "where can we find".
_LINK_RE = re.compile(
    r"\b(linked ?in|git ?hub|website|web site|url|link|links|portfolio|profile|twitter|x\.com|"
    r"scholar|blog|homepage|personal site)\b"
)
_WHERE_RE = re.compile(r"^where (can|do|should) (we|i)\b")
# Facts and logistics, and follow-ups that only apply after a choice ("If yes, ...").
_FACTUAL_RE = re.compile(
    r"^\s*(\(optional\)|if\b)|\b(name|e-?mail|phone|pronouns?|address|city|location|zip|"
    r"postal|salary|compensation|pay|hear about|heard about|referr\w*|referred|start|"
    r"earliest|available|availability|notice period|visa|sponsor\w*|authori[sz]\w*|"
    r"citizen\w*|clearance|relocat\w*|years of|gpa|graduat\w*|degree|school|university|"
    r"major|current (company|employer|title|role)|applying for|deadlines?|timeline|"
    r"pronounc\w*|preferred)\b"
)
# One-line text fields count only when they ask for prose.
_PROSE_RE = re.compile(
    r"\b(why|describe|tell us|tell me|explain|share|example|evidence|elaborate|walk us|"
    r"in a few|sentences|paragraph|achievement|accomplishment|proud|"
    r"what (is|are|was|were|has|have|excites|interests|draws|motivates|makes)|"
    r"how (would|do|did|have|has|will) you)\b"
)


@dataclass(frozen=True)
class Field:
    label: str
    kind: str  # see TEXT_KINDS above
    required: bool
    key: str = ""  # the board's own field name, e.g. "cover_letter", "_systemfield_resume"


@dataclass
class Form:
    materials: list[str] = field(default_factory=list)  # e.g. ["Resume", "Cover Letter (optional)"]
    essays: int = 0  # required written answers


def _clean(text: str) -> str:
    return " ".join(str(text or "").split()).lower()


def _document(f: Field) -> str | None:
    """The material this field submits, if it is a document field."""
    text = f"{_clean(f.label)} {_clean(f.key).replace('_', ' ')}"
    for pattern, name, kinds in _DOCUMENTS:
        if f.kind in kinds and pattern.search(text):
            return name
    return None


def _is_link(label: str) -> bool:
    return bool(_WHERE_RE.search(label)) or (
        len(label.split()) <= 6 and bool(_LINK_RE.search(label))
    )


def _first_sentence(label: str) -> str:
    """The question itself: the rest of a long label is guidance ("Write it yourself...")."""
    return re.split(r"(?<=[?.!:])\s", label, maxsplit=1)[0]


def is_essay(f: Field) -> bool:
    """A required written answer: a long text, a short text asking for prose, or a take-home."""
    label = _first_sentence(_clean(f.label))
    if not f.required or not label:
        return False
    if _EXERCISE_RE.search(label):
        return True
    if f.kind not in TEXT_KINDS or _document(f) or _is_link(label) or _FACTUAL_RE.search(label):
        return False
    return f.kind == "long" or bool(_PROSE_RE.search(label))


def summarize(fields: list[Field]) -> Form:
    """The documents (required, or "X (optional)"; Resume is never marked optional, since
    boards that make it optional still expect one) and the number of required essays."""
    required: dict[str, bool] = {}
    essays = 0
    for f in fields:
        if name := _document(f):
            required[name] = required.get(name, False) or f.required
        elif is_essay(f):
            essays += 1
    materials = [n if req or n == "Resume" else f"{n} (optional)" for n, req in required.items()]
    return Form(materials, essays)
