"""The benefits a posting lists (retirement plan, health coverage, paid time off), as a 0-3 score.

A score of 0 means the posting lists none of them, which usually means it doesn't say, so the
benefits rank key ranks it as neutral rather than last (see rank.sort_key).
"""

from __future__ import annotations

import re

from . import negation

_HEALTH_WORD = r"(?:health\s?care|health|medical|dental|vision)"
_LIST_SEP = r"\s*(?:,|/|&|\band\b)\s*"
# Each kind of benefit, in score order, and the phrases that list it. Plain mentions of the words
# ("healthcare software", "vision team") don't count: a benefit noun or a second benefit must
# follow.
_KINDS = {
    "retirement": re.compile(
        r"\b40[13]\s*\(\s*[kb]\s*\)|\b40[13][kb]\b|\bpension\b"
        r"|\bretirement\s+(?:savings|plans?|benefits?|accounts?|contributions?|match\w*)\b",
        re.IGNORECASE,
    ),
    "health": re.compile(
        rf"\b{_HEALTH_WORD}(?:{_LIST_SEP}{_HEALTH_WORD}){{0,9}}\s+(?:insurance|coverage|benefits?|plans?)\b"
        rf"|\b(?:medical|dental|vision){_LIST_SEP}(?:dental|vision|medical)\b",
        re.IGNORECASE,
    ),
    "pto": re.compile(
        r"\bPTO\b|\bpaid\s+(?:time\s+off|vacation|holidays?|leave|sick)"
        r"|\b(?:unlimited|generous|flexible)\s+(?:time\s+off|vacation|PTO)\b"
        r"|\bvacation\s+(?:days|time|policy)\b|\b(?:parental|maternity|paternity)\s+leave\b",
        re.IGNORECASE,
    ),
}
KINDS = tuple(_KINDS)
_ABSENT = negation.pattern(*_KINDS.values())
MAX_SCORE = len(KINDS)


def found(text: str | None) -> list[str]:
    """The kinds of benefit (KINDS, in order) the text lists, less those it says it lacks."""
    offered = negation.without(_ABSENT, text)
    return [kind for kind, pattern in _KINDS.items() if pattern.search(offered)]


def score(text: str | None) -> int:
    """How many kinds of benefit the text lists, 0 (none, or it doesn't say) to MAX_SCORE."""
    return len(found(text))
