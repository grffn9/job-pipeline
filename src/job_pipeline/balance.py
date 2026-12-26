"""How a posting leans on work-life balance, as a signed score: the signals for it (flexible
hours, no on-call, a four-day week, stated core hours) minus the signals against it (an on-call
rotation, required travel, "fast-paced" or "long hours" wording).

A score of 0 means no signal (or as many for as against), so the balance rank key ranks it
between postings that lean either way (see rank.sort_key). Remote and hybrid work aren't
counted: the location rank key already measures them.
"""

from __future__ import annotations

import re

from . import negation

_ON_CALL = r"on[-\s]?call"
# A negation and the space before what it negates. It stays on one line, so the "No" that answers
# one field ("Remote: No") doesn't negate the next line's.
_NOT = r"(?:no|without|zero|never|(?:not|\w+n['’]t)\s+(?:require|involve|expect))[^\S\n]+"
_TRAVEL = (
    r"(?:(?:required|extensive|frequent|significant|regular|heavy|overnight|business)\s+)?travel"
)
_WEEKENDS = (
    r"(?:nights\s+(?:and|&)\s+weekends|work(?:ing)?\s+weekends"
    r"|(?:(?:evening|night|holiday)\s+(?:or|and)\s+)?weekend\s+work)"
)
_LONG_HOURS = r"(?:(?:long|extended)\s+(?:work(?:ing)?\s+)?hours)"
_ON_CALL_WORK = rf"{_ON_CALL}(?:\s+(?:rotations?|support|duty|shifts?))?"
_THING = rf"(?:{_ON_CALL_WORK}|{_TRAVEL}|{_WEEKENDS}|{_LONG_HOURS})"
# 0%, but not the start of a range ("0% - 25%").
_NONE_PERCENT = r"0\s?%(?!\s*(?:[-–—]|to\b|up\s+to\b)\s*\d)"
# Phrases that say a thing is absent ("no on-call", "travel required: none", "0% travel"), taken
# out of the text before the signals against balance are looked for, so they don't count as the
# thing itself. The negation must sit right before the thing: "no remote work; 50% travel" and
# "not only weekdays but weekend work" still count.
_ABSENT = re.compile(
    rf"\b{_NOT}{_THING}(?:\s+n?or\s+{_THING})*\b"
    rf"|\b{_THING}\s+(?:(?:(?:is|are)\s+)?not|(?:is|are)n['’]t)\s+required\b"
    # "No" is the whole answer, not the start of "no more than 25%".
    r"|\b(?:travel|weekend\s+work)\s+(?:is\s+)?required\s*"
    rf"(?:[:?(–—-]\s*none\b|[:?]\s*no\b(?!\s+(?-i:[a-z]))|[:?(–—-]?\s*{_NONE_PERCENT})"
    rf"|\btravel\s+(?:of\s+)?(?:up\s+to\s+)?{_NONE_PERCENT}"
    r"|(?<![\d.,])0\s?%\s+travel\b",
    re.IGNORECASE,
)
# Each signal, in score order, and the phrases that state it.
_FOR = {
    "flexible": re.compile(
        r"\bflexible\s+(?:work(?:ing)?\s+)?(?:hours|schedules?)\b|\bflex[-\s]?time\b",
        re.IGNORECASE,
    ),
    "no_on_call": re.compile(
        rf"\b(?:no|without|zero)\s+{_ON_CALL}\b|\b{_ON_CALL}\s+(?:is\s+)?not\s+required\b",
        re.IGNORECASE,
    ),
    "four_day_week": re.compile(
        r"\b(?:four|4)[-\s]day\s+(?:work\s*)?weeks?\b|\b32[-\s]hour\s+(?:work\s*)?weeks?\b",
        re.IGNORECASE,
    ),
    "core_hours": re.compile(r"\bcore\s+(?:working\s+|business\s+)?hours\b", re.IGNORECASE),
}
_AGAINST = {
    "on_call": re.compile(rf"\b{_ON_CALL}\s+(?:rotations?|support|duty|shifts?)\b", re.IGNORECASE),
    "travel": re.compile(
        r"\btravel\s+(?:is\s+)?required\b|\brequired\s+travel\b"
        r"|\b(?:extensive|frequent|significant|regular|heavy)\s+travel\b"
        r"|\btravel\s+(?:of\s+)?(?:up\s+to\s+)?\d{1,3}\s?%|\b\d{1,3}\s?%\s+travel\b"
        r"|\b(?:willing(?:ness)?|able|ability)\s+to\s+travel\b",
        re.IGNORECASE,
    ),
    "pace": re.compile(
        rf"\bfast[-\s]paced?\b|\b{_LONG_HOURS}\b"
        r"|\bnights\s+(?:and|&)\s+weekends\b|\bweekend\s+work\b|\bwork(?:ing)?\s+weekends\b"
        r"|\bhigh[-\s]pressure\b",
        re.IGNORECASE,
    ),
}
# "does not offer flexible hours" is no signal for balance. "No on-call" is one, so it stays.
_NOT_OFFERED = negation.pattern(*(p for name, p in _FOR.items() if name != "no_on_call"))
FOR = tuple(_FOR)
AGAINST = tuple(_AGAINST)
MAX_SCORE = len(FOR)
MIN_SCORE = -len(AGAINST)


def found(text: str | None) -> tuple[list[str], list[str]]:
    """The signals for (FOR, in order) and against (AGAINST, in order) balance the text states."""
    text = text or ""
    present = _ABSENT.sub(" | ", text)  # the bar keeps the words either side apart
    offered = negation.without(_NOT_OFFERED, text)
    return (
        [
            name
            for name, pattern in _FOR.items()
            if pattern.search(text if name == "no_on_call" else offered)
        ],
        [name for name, pattern in _AGAINST.items() if pattern.search(present)],
    )


def score(text: str | None) -> int:
    """The signals for balance minus those against, MIN_SCORE to MAX_SCORE; 0 = no signal."""
    good, bad = found(text)
    return len(good) - len(bad)
