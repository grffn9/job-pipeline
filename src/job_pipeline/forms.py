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

# (pattern, material name, kinds that count as submitting it). Uploads match on any mention;
# a text field only counts as a typed-in document when it is little more than the document's
# name or key ("Cover letter", cover_letter), so a prompt that mentions one is still an essay.
_DOCUMENTS = (
    (re.compile(r"\b(resume|résumé|cv)\b"), "Resume", ("file", "long", "short")),
    (re.compile(r"\bcover[ _-]?letter\b"), "Cover Letter", ("file", "long", "short")),
    (re.compile(r"\btranscript"), "Transcript", ("file",)),
    (re.compile(r"\breferences?\b"), "References", ("file", "long")),
    (re.compile(r"\bportfolio\b"), "Portfolio", ("file",)),
    (re.compile(r"\bwriting[ _-]?sample"), "Writing Sample", ("file", "long")),
)
_DOCUMENT_LABEL_WORDS = 4  # "Resume/CV", "Cover letter (optional)", "Paste your resume"
# A take-home handed in through the form is real work, when the field can carry it (not a
# yes/no "Would you complete a take-home?").
_EXERCISE_RE = re.compile(r"\b(exercise|assignment|take[- ]?home|coding challenge)\b")
_YES_NO_RE = re.compile(r"^(are|would|will|have|has|had|do|does|did|can|could|is) (you|your)\b")
_EXERCISE_KINDS = ("file", "url", "long", "short")
# A question asking for a link: short labels naming a profile or site, or "where can we find".
_LINK_RE = re.compile(
    r"\b(linked ?in|git ?hub|website|web site|url|link|links|portfolio|profile|twitter|x\.com|"
    r"scholar|blog|homepage|personal site)\b"
)
_WHERE_RE = re.compile(r"^where (can|do|should) (we|i)\b")
# Follow-ups that only apply after an earlier answer ("If yes, ...", "If you selected other").
_FOLLOW_UP_RE = re.compile(
    r"^\(optional\)|^if (yes|no|so|not|other|applicable|relevant|"
    r"you (selected|answered|checked|chose|picked|have|are|need|would need|do|did))\b"
)
# Asks for prose outright: these win over the logistics words below ("Why are you applying for
# this role?", "Describe your graduate research").
_STRONG_PROSE_RE = re.compile(
    r"\b(why|describe|explain|tell us|tell me|share|elaborate|walk us|example|evidence|"
    r"in a few (words|sentences)|sentences|paragraph)\b"
)
# Asks to explain something, not just hand it over ("share" alone may just want a link).
_EXPLAIN_RE = re.compile(r"\b(why|describe|explain|tell us|tell me|elaborate|walk us)\b")
# Facts and logistics.
_FACTUAL_RE = re.compile(
    r"\b(name|e-?mail|phone|pronouns?|address|city|location|zip|postal|salary|compensation|"
    r"pay|hear about|heard about|referr\w*|referred|start|earliest|available|availability|"
    r"notice period|visa|sponsor\w*|authori[sz]\w*|citizen\w*|clearance|relocat\w*|years of|"
    r"gpa|graduat\w*|degree|school|university|major|current (company|employer|title|role)|"
    r"applying for|deadlines?|timeline|pronounc\w*|preferred)\b"
)
# One-word answers that a long text box would never be for ("What is your English level?").
_SHORT_FACTUAL_RE = re.compile(
    r"\b(education|time ?zone|level|rate|rating|proficien\w*|fluen\w*)\b"
)
# Weaker cues that make a one-line text field an essay once it is not a logistics question.
_PROSE_RE = re.compile(
    r"\b(achievement|accomplishment|proud\w*|impressive|challenging|"
    r"what (excit\w*|interest\w*|draw\w*|motivat\w*|makes|made|inspir\w*)|"
    r"you have (built|made|created|shipped|led)|"
    r"how (would|do|did|have|has|will) you)\b"
)
_CONTRACTIONS = (
    ("what's", "what is"),
    ("how'd", "how did"),
    ("you've", "you have"),
    ("you're", "you are"),
    ("you'd", "you would"),
    ("i've", "i have"),
)


@dataclass(frozen=True)
class Field:
    label: str
    kind: str  # see TEXT_KINDS above
    required: bool
    key: str = ""  # the board's own field name, e.g. "cover_letter", "_systemfield_resume"
    # The board's help text under the question ("In 200 words or fewer"), as plain text. Not
    # used by summarize(); apply shows it to whoever writes the answer.
    description: str = ""


@dataclass
class Form:
    materials: list[str] = field(default_factory=list)  # e.g. ["Resume", "Cover Letter (optional)"]
    essays: int = 0  # required written answers


def _clean(text: str) -> str:
    text = " ".join(str(text or "").split()).lower().replace("\u2019", "'")
    for short, full in _CONTRACTIONS:
        text = text.replace(short, full)
    return text


def document(f: Field) -> str | None:
    """The material this field submits, if it is a document field."""
    label, key = _clean(f.label), _clean(f.key).replace("_", " ")
    for pattern, name, kinds in _DOCUMENTS:
        if f.kind not in kinds:
            continue
        if pattern.search(key) or (
            pattern.search(label)
            and (f.kind == "file" or len(label.split()) <= _DOCUMENT_LABEL_WORDS)
        ):
            return name
    return None


# References, as people to contact: "References", "three professional references", "Reference 1
# Name", "Referee details". Not a "reference number", a letter of reference, whether you have
# any or may be asked for them, or the references in a paper.
_REFERENCES_RE = re.compile(r"\b(?:references|referees)\b")
_ONE_REFERENCE_RE = re.compile(
    r"\b(?:professional|personal|character|work|employment|academic|first|second|third) "
    r"(?:reference|referee)\b|"
    r"\b(?:reference|referee)(?:'s)?\W{0,3}(?:\d\b|name|e-?mail|phone|telephone|contact|details|"
    r"title|company|employer|relation\w*|full name|first name|last name)|"
    r"\b(?:name|e-?mail|phone(?: number)?|title|details|relationship) (?:of|for|to) (?:your |the )?"
    r"(?:reference|referee)\b"
)
_NOT_PEOPLE_RE = re.compile(
    r"\b(?:reference|requisition) (?:number|code|id|no|letters?|checks?)\b|"
    r"\bjob references?\b|\bletters? of (?:reference|recommendation)\b|\breferences to\b|"
    r"^(?:may|can|could|should|will) we\b"
)
_CAN_YOU_GIVE_RE = re.compile(
    r"^(?:can|could|will|would) you (?:please )?(?:provide|list|give|share|name)\b"
)


def asks_references(f: Field) -> bool:
    """A field for people who can vouch for the applicant, or for one detail of one of them."""
    label = question(f.label)
    if f.kind not in ("file", "long", "short", "other") or _NOT_PEOPLE_RE.search(label):
        return False
    if _EXPLAIN_RE.search(label) or (
        _YES_NO_RE.search(label) and not _CAN_YOU_GIVE_RE.search(label)
    ):
        return False
    return bool(_REFERENCES_RE.search(label) or _ONE_REFERENCE_RE.search(label))


def is_link(label: str) -> bool:
    """A request for a URL only: "LinkedIn", "Please share your GitHub", "Where can we find...".
    A prompt that asks to explain the resource ("Describe your GitHub contributions") is not."""
    if _EXPLAIN_RE.search(label):
        return False
    return bool(_WHERE_RE.search(label)) or (
        len(label.split()) <= 6 and bool(_LINK_RE.search(label))
    )


_COUNTRY_RE = re.compile(r"\bu\.(?:s\.(?:a\.)?|k\.)")


def _tidy(label: str) -> str:
    """label tidied and lowercased. "U.S." loses its periods, which would end a sentence."""
    return _COUNTRY_RE.sub(lambda m: m[0].replace(".", ""), _clean(label))


def sentences(label: str) -> list[str]:
    """Every sentence of a label, tidied and lowercased for matching."""
    text = re.sub(r"\b([ei])\.([ge])\.", r"\1\2", _tidy(label))  # "e.g." ends no sentence
    return re.split(r"(?<=[?.!:])\s", text)


def question(label: str) -> str:
    """A label's question, tidied and lowercased for matching: its first sentence, as the rest
    of a long label is guidance ("Write it yourself...")."""
    return re.split(r"(?<=[?.!:])\s", _tidy(label), maxsplit=1)[0]


def is_essay(f: Field) -> bool:
    """A required written answer: a long text, a short text asking for prose, or a take-home."""
    label = question(f.label)
    if not f.required or not label:
        return False
    if _FOLLOW_UP_RE.search(label):  # only for applicants who gave a certain earlier answer
        return False
    if f.kind in _EXERCISE_KINDS and _EXERCISE_RE.search(label) and not _YES_NO_RE.search(label):
        return True
    if f.kind not in TEXT_KINDS or document(f) or is_link(label) or asks_references(f):
        return False
    if _STRONG_PROSE_RE.search(label):  # "Can you describe a time...?" is still prose
        return True
    if _YES_NO_RE.search(label):  # "Do you have Python experience?" in a text box
        return False
    if _FACTUAL_RE.search(label) or (f.kind == "short" and _SHORT_FACTUAL_RE.search(label)):
        return False
    return f.kind == "long" or bool(_PROSE_RE.search(label))


_NUMBER = r"\d{1,3}(?:,\d{3})+|\d+"
_UNIT = r"(words?|characters?|chars?)\b"
# "200 words", "a 250-word answer", "150-200 words", "1,000 characters", "500 chars max".
_LIMIT_RE = re.compile(
    rf"(?<![\w,])({_NUMBER})(?:\s*(?:-|–|to)\s*({_NUMBER}))?[\s-]*{_UNIT}", re.IGNORECASE
)
# The unit first: "Character limit: 500", "word limit of 300".
_UNIT_FIRST_RE = re.compile(
    rf"\b{_UNIT}\s*(?:limit|count|max(?:imum)?)\b\W*(?:(?:of|is)\W*)?({_NUMBER})", re.IGNORECASE
)
_MINIMUM_RE = re.compile(
    r"\b(?:at\s+least|minimum(?:\s+of)?|min\.?|no\s+(?:fewer|less)\s+than)\s*$", re.IGNORECASE
)


def answer_limit(f: Field) -> tuple[int, str] | None:
    """The question's length limit from its label or help text, as (number, "words" or
    "characters"): the top of a range, never a minimum ("at least 50 words"). None if it
    states none."""
    text = " ".join(f"{f.label} {f.description}".split())
    found = []
    for m in _LIMIT_RE.finditer(text):
        if not _MINIMUM_RE.search(text[: m.start()]):
            found.append((m.start(), m[2] or m[1], m[3]))
    found += [(m.start(), m[2], m[1]) for m in _UNIT_FIRST_RE.finditer(text)]
    if not found:
        return None
    _, number, unit = min(found)
    return int(number.replace(",", "")), "words" if unit.lower().startswith("w") else "characters"


def summarize(fields: list[Field]) -> Form:
    """The documents (required, or "X (optional)"; Resume is never marked optional, since
    boards that make it optional still expect one) and the number of required essays."""
    required: dict[str, bool] = {}
    essays = 0
    for f in fields:
        if name := document(f):
            required[name] = required.get(name, False) or f.required
        elif is_essay(f):
            essays += 1
        elif asks_references(f):
            required["References"] = required.get("References", False) or f.required
    materials = [n if req or n == "Resume" else f"{n} (optional)" for n, req in required.items()]
    return Form(materials, essays)
