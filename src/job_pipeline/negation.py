"""Takes the things a posting says it does not have ("no 401(k)", "does not include health
insurance or paid time off") out of its text, so the rank keys that look for them don't count
them (benefits, growth, balance, stability).

Only a thing the negation itself names is taken out: "no cap on bonuses, health insurance
included", "no 401(k) vesting period" and "not only health insurance" all keep their benefits.
"""

from __future__ import annotations

import re

# Spaces on one line, so a "No" that answers one field doesn't negate the next line. The limits
# here and on a list's length keep odd text (a page of spaces) from being slow to read.
_S = r"[^\S\n]{1,5}+"
_NOT = r"(?:not|never|cannot|\w+n['’]t)"
# "does not include", "aren't eligible for", "do not currently offer"
_VERB = (
    rf"\b{_NOT}{_S}(?:(?:currently|yet|typically|generally|be){_S}){{0,3}}"
    rf"(?:include|offer|provide|have|feature|receive|get|earn|accrue|come{_S}with"
    rf"|(?:eligible|qualify){_S}for|eligible{_S}to{_S}receive|entitled{_S}to|part{_S}of){_S}"
)
_BARE = rf"\b(?:no|without|neither|{_NOT}(?:{_S}an?)?){_S}"
# Words that may stand between the negation and the thing without changing what is negated.
_FILL = (
    rf"(?:(?:any|an?|the|our|formal|official|structured|dedicated|traditional|standard|full"
    rf"|company|employer|(?:company|employer)[- ](?:paid|sponsored)|paid|group){_S}){{0,4}}"
)
# After the thing, these make the negation about them: "no health insurance premiums".
_ABOUT = (
    r"(?![-\s]+(?:premiums?|deductibles?|co-?pays?|costs?|fees?|contributions?|match\w*|vesting"
    r"|wait\w*|periods?|limits?|caps?|maximums?|minimums?|accruals?|blackouts?|restrictions?"
    r"|requirements?|eligibility|approvals?|until)\b)"
)
# Words that end the negated list: the rest is about something else, or stated after all.
_BREAK = (
    r"(?:and|n?or|but|yet|plus|just|only|merely|simply|we|you|with|on|for|to|of|in|as|is|are"
    r"|required|needed|necessary)"
)


def pattern(*things: re.Pattern[str]) -> re.Pattern[str]:
    """What without() takes out of a text: the phrases that say any of the things (each a
    pattern) is absent."""
    known = "(?:" + "|".join(thing.pattern for thing in things) + ")"
    thing = rf"{_FILL}{known}(?!\w){_ABOUT}"
    # Atomic groups keep a long list from being read over and over.
    word = rf"(?!{known}|{_BREAK}\b)[\w'’()-]+"
    # A listed thing may be one the caller doesn't look for ("health insurance, bonuses or PTO").
    part = rf"(?>{thing}|{word}(?:{_S}{word}){{0,2}})"
    last = rf"(?:{thing}|{word})"
    comma = r"[^\S\n]{0,5}+,[^\S\n]{0,5}+"
    or_list = rf"{part}(?:{comma}{part}){{0,9}}(?:{comma}|{_S})n?or{_S}{last}"
    # ", and" after a single thing starts a new clause: "we do not offer equity, and PTO is ...".
    and_list = (
        rf"{part}(?:(?:{comma}{part}){{1,9}},?)?{_S}and{_S}{last}"
        rf"(?!{_S}(?:is|are|starts?|begins?|included)\b)"
    )
    absent = rf"{_S}(?:currently{_S})?(?:included|offered|provided|available)\b(?!{_S}until\b)"
    return re.compile(
        rf"{_VERB}(?:{or_list}|{and_list}|{thing})"
        rf"|{_BARE}(?:{or_list}|{thing})"
        rf"|{known}(?:{_S}is{_S}not|{_S}isn['’]t){absent}"
        rf"|{known}(?:(?:{comma}{known}){{0,3}},?{_S}(?:and|or){_S}{known})?"
        rf"(?:{_S}are{_S}not|{_S}aren['’]t){absent}",
        re.IGNORECASE,
    )


def without(absent: re.Pattern[str], text: str | None) -> str:
    """The text less what absent (from pattern()) matches."""
    return absent.sub(" | ", text or "")  # the bar keeps the words either side apart
