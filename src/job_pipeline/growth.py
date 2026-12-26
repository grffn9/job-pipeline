"""The career-growth signals a posting lists (mentorship, a learning budget, an early-career or
rotation program, a career ladder), as a 0-4 score.

A score of 0 means the posting lists none of them, which usually means it doesn't say, so the
growth rank key ranks it as neutral rather than last (see rank.sort_key).
"""

from __future__ import annotations

import re

from . import negation

_LEARNING = (
    r"(?:learning|education(?:al)?|professional[\s-]+development"
    r"|learning\s*(?:and|&)\s*development|L\s*&\s*D|books?|courses?|conferences?)"
)
_FUNDS = r"(?:stipends?|budgets?|allowances?|funds?|funding|reimburse\w*|credits?)"
# Each kind of growth signal, in score order, and the phrases that list it. Plain mentions of the
# words don't count: "growth-stage company", "mentor junior engineers" (mentoring others),
# "training budget" (compute) and "enrolled in a graduate program" (a requirement) say nothing
# about how the job grows the person in it.
_KINDS = {
    "mentorship": re.compile(
        r"\b(?:mentorship|mentoring|mentor|buddy)\s+programs?\b"
        r"|\b(?:dedicated|assigned|personal|onboarding|your\s+own)\s+mentors?\b"
        r"|\bpaired\s+with\s+(?:an?\s+)?(?:\w+\s+)?mentors?\b"
        r"|\b(?:be|get|being|are|is)\s+mentored\b|\bmentored\s+by\b"
        r"|\b(?:receive|get|gain|enjoy)\s+(?:\S+\s+){0,2}?(?:mentorship|mentoring)\b"
        r"|\b(?:mentorship|mentoring)\s+from\b",
        re.IGNORECASE,
    ),
    "learning": re.compile(
        rf"\b{_LEARNING}\s+{_FUNDS}"
        rf"|\b{_FUNDS}\s+for\s+(?:learning|education|courses|conferences|books|certifications"
        r"|professional\s+development)\b"
        r"|\btuition\s+(?:reimburse\w*|assistance|support|coverage)\b"
        r"|\battend(?:ing)?\s+(?:\w+\s+)?conferences\b",
        re.IGNORECASE,
    ),
    "program": re.compile(
        r"\b(?:rotational|rotation|new[\s-]+grad(?:uate)?|early[\s-]+career|apprenticeship"
        r"|residency|fellowship|leadership\s+development|graduate\s+development)\s+programs?\b"
        r"|\brotational\s+(?:roles?|tracks?|positions?)\b|\bapprenticeships?\b",
        re.IGNORECASE,
    ),
    "advancement": re.compile(
        r"\bcareer\s+(?:ladders?|paths?|pathways?|frameworks?|progression|development"
        r"|advancement|growth\s+(?:plans?|frameworks?|paths?))\b"
        r"|\b(?:engineering|job|leveling)\s+(?:ladders?|frameworks?)\b"
        r"|\bpromotion\s+(?:paths?|cycles?|process|framework)\b"
        r"|\bpaths?\s+(?:to|for)\s+(?:promotion|advancement)\b",
        re.IGNORECASE,
    ),
}
KINDS = tuple(_KINDS)
_ABSENT = negation.pattern(*_KINDS.values())
MAX_SCORE = len(KINDS)


def found(text: str | None) -> list[str]:
    """The kinds of growth signal (KINDS, in order) the text lists, less those it says it lacks."""
    offered = negation.without(_ABSENT, text)
    return [kind for kind, pattern in _KINDS.items() if pattern.search(offered)]


def score(text: str | None) -> int:
    """How many kinds of growth signal the text lists, 0 (none, or it doesn't say) to
    MAX_SCORE."""
    return len(found(text))
