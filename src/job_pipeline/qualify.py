"""Whether a posting's stated minimums (degree, years of experience) are ones the person meets.

Rules only, read from the posting's full text, so they also work without an AI. A posting counts
as out of reach only on clear evidence: a preferred qualification, one that experience may stand
in for ("PhD or equivalent experience") and a posting that states no minimum all pass.
"""

from __future__ import annotations

import re

# Degrees in order, as degree_level reads the person's and min_degree a posting's.
ASSOCIATE, BACHELOR, MASTER, DOCTORATE = 1, 2, 3, 4
DEGREE_TEXT = {
    ASSOCIATE: "an associate degree",
    BACHELOR: "a bachelor's degree",
    MASTER: "a master's degree",
    DOCTORATE: "a doctorate",
}
# The most years a posting may ask for at each survey level (match.LEVELS). A level left out has
# no limit. Entry takes a year past the level's own 0-2, which many early-career postings ask for.
MAX_YEARS = {"entry": 3, "mid": 5}

NEEDS_MASTER = "needs a master's degree"
NEEDS_DOCTORATE = "needs a doctorate"
NEEDS_YEARS = "asks for more years of experience"

# "Ph.D.", "M.S.", "B. Sc." without their full stops, which would otherwise end a sentence.
_DOTTED = [
    (re.compile(r"\bPh\.?\s?D\b\.?", re.I), "PhD"),
    (re.compile(r"\bM\.\s?(Sc|S|A|Eng|B\.?\s?A)\b\.?"), r"M\1"),
    (re.compile(r"\bB\.\s?(Sc|S|A|Eng)\b\.?"), r"B\1"),
    (re.compile(r"\bU\.S\.(?:A\.)?"), "US"),
]
_PRODUCTS = (
    r"(?!\s+(?:Office|SQL|Excel|Word|Teams|Azure|Project|Dynamics|Windows|Access|Visio"
    r"|Outlook|PowerPoint|SharePoint)\b)"
)
_DOCTORATE = r"(?:\b(?i:phds?|doctorates?|doctoral\s+degree)\b)"
_MASTER = (
    r"(?:\b(?i:master['’]s|masters(?=\s+(?:degree|in|or)\b)|master\s+of\s+\w+|master\s+degree"
    r"|(?:advanced|graduate|postgraduate)\s+degree)"
    rf"|\b(?:MSc?|MEng|MBA)\b{_PRODUCTS})"
)
_BACHELOR = (
    r"(?:\b(?i:bachelor|undergraduate\s+degree|college\s+degree|(?:four|4)[- ]year\s+degree)"
    r"|\b(?:BSc?|BA|BEng)\b)"
)
# A degree of no stated kind, with a higher one as the alternative ("a degree in STEM and 2 years
# of experience, or an advanced degree"): the first is a bachelor's.
_ANY_DEGREE_RE = re.compile(
    r"\b(?i:an?|university|college|technical|relevant|related)\s+(?i:degree)\b"
    rf"[^.;\n]{{0,200}}?\b(?i:or)\b[^.;\n]{{0,30}}?{_MASTER}"
)
_DOCTORATE_RE = re.compile(_DOCTORATE)
_MASTER_RE = re.compile(_MASTER)
_BACHELOR_RE = re.compile(_BACHELOR)

_UNIT_SPLIT_RE = re.compile(r"(?<=[.!?;])\s+(?=[A-Z])|\s*\n\s*")
_SOFT_RE = re.compile(
    r"\b(?:prefer\w*|a\s+(?:big\s+|strong\s+|huge\s+)?plus|nice[- ]to[- ]have|desir(?:ed|able)"
    r"|bonus|ideal(?:ly)?|advantage(?:ous)?|beneficial|an\s+asset|optional|not\s+required"
    r"|may\s+be\s+considered)\b",
    re.I,
)
# Headings, which open or close a list of preferred qualifications.
_SOFT_HEADING_RE = re.compile(
    r"\W*(?:(?:additional|other)\s+(?:(?:or|and|/)\s+)?)?"
    r"(?:preferred|nice[- ]to[- ]have|bonus|desired|desirable|ideal"
    r"|pluses|strong\s+candidates|even\s+better|extra\s+credit|what\s+(?:would|will|makes?)\b"
    r"|(?:you(?:['’]ll|\s+will|\s+may|\s+might)?\s+)?stand\s+out|it['’]s\s+a\s+plus)",
    re.I,
)
_HEADING_RE = re.compile(
    r"\W*(?:(?:minimum|basic|required|key|core|our|job|position|education)\s+)*"
    r"(?:qualifications|requirements|education|experience|responsibilities|must[- ]haves?)\W*$"
    r"|\W*(?:what\s+(?:we|you)|who\s+you|you\s+(?:may|might|will|have)|about|level\s+\d)\b",
    re.I,
)
_HEADING_LENGTH = 80

# Experience, or another degree, accepted in the degree's place.
_INSTEAD_RE = re.compile(
    r"\bequivalen\w+|\bin\s+lieu\b|\bor\s+(?:other|related|similar)\s+degree\b"
    rf"|\bor\b(?:(?!{_MASTER}|{_DOCTORATE})[^.;\n]){{0,40}}?\bexperience\b"
)
# A line that asks the reader for the degree it opens with ("Have a PhD in ..."), rather than
# one that only mentions degrees ("You'll work with PhD researchers").
_ASKS_RE = re.compile(
    r"\W*(?:(?i:you|we|must|should|currently|typically|minimum|have|has|hold|holds|holding"
    r"|possess|possesses|completed|earned|with|require|requires|required|education|degree|level"
    r"|qualifications?|a|an|the|of|at|least|either|relevant|recent|completion)\W+)*"
    rf"(?:{_DOCTORATE}|{_MASTER})(?!['’]?s?[\s-]+(?i:students?|interns?|researchers?|level|program))"
)
_REQUIRES_RE = re.compile(r"\b(?:required?|requires|must\s+have|must\s+hold|minimum)\b", re.I)
# Text one employer closes every posting with, whatever the role itself asks for.
_FOOTER_RE = re.compile(r"\W*minimum\s+education\s*:.*equivalent\s+combination\s+of", re.I)

_WORDS = {
    w: n
    for n, w in enumerate(
        ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"), start=1
    )
}
_N = rf"(?:\d{{1,2}}|{'|'.join(_WORDS)})"
_YEARS_RE = re.compile(
    rf"(?<![\d.,$-])\b({_N})\s*(?:\(\d+\)\s*)?\+?\s*(?:(?:-|–|—|\bto\b)\s*{_N}\s*\+?\s*)?"
    r"(?:or\s+more\s+)?(?:years?|yrs?)\b",
    re.I,
)
_EXPERIENCE_RE = re.compile(r"\bexperience\b|\bexp\b", re.I)
# Years that are the company's, a span of time or a most, never the least asked of the reader.
_OTHER_YEARS_RE = re.compile(
    r"\b(?:we|we['’]ve|our|us|founded|history|last|past|next|within|every|up\s+to|less\s+than"
    r"|fewer\s+than|no\s+more\s+than|at\s+most|maximum|global\s+leader)\b[^.;\n]*$",
    re.I,
)
_MOST_ASKED = 15  # years: more is a company's age
_LEVEL_HEADING_RE = re.compile(r"^\W*level\s+\d\b", re.I | re.M)


def _normalise(text: str) -> str:
    for pattern, plain in _DOTTED:
        text = pattern.sub(plain, text)
    return text


def degree_level(text: str) -> int:
    """The highest degree the person's own answer names ("B.S.", "Master of Science"), 0 when it
    names none this knows (a license, a certificate, blank), which rules no posting out."""
    t = _normalise(text or "")
    if _DOCTORATE_RE.search(t) or re.search(r"\b(?:J\.?D|M\.?D)\b|\bdoctor\b", t):
        return DOCTORATE
    if _MASTER_RE.search(t) or re.search(r"\bmasters?\b", t, re.I):
        return MASTER
    if _BACHELOR_RE.search(t) or re.search(r"\b(?:bsc?|ba|beng|bba|bfa)\b", t, re.I):
        return BACHELOR
    return ASSOCIATE if re.search(r"\bassociate|\bA\.?[AS]\b", t, re.I) else 0


def _required(text: str) -> list[str]:
    """The posting's sentences and lines, less those that are only preferred."""
    out, soft = [], False
    for unit in _UNIT_SPLIT_RE.split(_normalise(text or "")):
        unit = unit.strip()
        if not unit:
            continue
        says = _DOCTORATE_RE.search(unit) or _MASTER_RE.search(unit) or _YEARS_RE.search(unit)
        if len(unit) <= _HEADING_LENGTH and not says:
            if _SOFT_HEADING_RE.match(unit):
                soft = True
                continue
            if _HEADING_RE.match(unit) or unit.endswith(":"):
                soft = False
        if not soft and not _SOFT_RE.search(unit):
            out.append(unit)
    return out


def min_degree(text: str) -> int:
    """The lowest degree the posting accepts: MASTER or DOCTORATE when it plainly asks for one,
    0 when a bachelor's or experience will do, or it doesn't say."""
    asked = []
    for unit in _required(text):
        if _FOOTER_RE.match(unit):
            continue
        if _BACHELOR_RE.search(unit) or _ANY_DEGREE_RE.search(unit):
            return 0
        master = _MASTER_RE.search(unit)
        if not master and not _DOCTORATE_RE.search(unit):
            continue
        if not _ASKS_RE.match(unit) and not _REQUIRES_RE.search(unit):
            continue
        if _INSTEAD_RE.search(unit):
            return 0
        asked.append(MASTER if master else DOCTORATE)
    return min(asked, default=0)


def min_years(text: str) -> int:
    """The fewest years of experience the posting asks for, 0 when it states none. Of several
    requirements the largest counts; of alternatives in one line ("2+ years, or a master's and
    0+"), and of a posting open at several levels, the smallest."""
    asked = []
    for unit in _required(text):
        if not _EXPERIENCE_RE.search(unit):
            continue
        found = []
        for m in _YEARS_RE.finditer(unit):
            n = _WORDS.get(m.group(1).lower()) or int(m.group(1))
            if n <= _MOST_ASKED and not _OTHER_YEARS_RE.search(unit[: m.start()]):
                found.append(n)
        if found:
            asked.append(min(found))
    if not asked:
        return 0
    return min(asked) if len(_LEVEL_HEADING_RE.findall(text)) > 1 else max(asked)


def unmet(text: str, level: str = "", degree: str = "") -> str:
    """Why a person at this level (a match.LEVELS value) whose highest degree is this doesn't
    meet the posting's minimums, "" when they do or nothing shows otherwise. A level or degree
    left blank, or one this can't read, is not checked."""
    has = degree_level(degree)
    if has and has < (needs := min_degree(text)):
        return NEEDS_MASTER if needs == MASTER else NEEDS_DOCTORATE
    most = MAX_YEARS.get(level)
    return NEEDS_YEARS if most is not None and min_years(text) > most else ""
