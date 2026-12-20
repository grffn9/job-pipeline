"""How a posting describes its team and culture, as a 0-3 score the AI reads (llm.enrich).

Postings rarely say anything concrete about culture, so no phrase list can score it: the AI reads
each description and answers on this scale. 0 means no signal (the posting says nothing about the
team or culture, the AI was off, or its answer was unusable), so the culture rank key ranks it as
ordinary rather than last (see rank.sort_key). A posting with no signal takes its company's score
when the company's own careers or about pages show one (llm.company_culture); the posting's
own score always wins. The company's score is kept with when it was read (company_book's
companies.json) and asked again only once it is COMPANY_KEEP_DAYS old.
"""

from __future__ import annotations

# Each score the AI can give, and how it is shown (the UI's Culture column and the export).
LABELS = {1: "warning signs", 2: "ordinary", 3: "good signs"}
MAX_SCORE = max(LABELS)
NEUTRAL = 2  # where no signal ranks: with the ordinary postings, neither helped nor sunk
# A company's own culture score is reused this long before the AI reads its pages again.
COMPANY_KEEP_DAYS = 30

ASK = (
    "- culture: what the posting shows about the team and its culture: 3 for concrete good "
    "signs (mentorship or a real onboarding plan, how the team works together, a sustainable "
    'pace, inclusion backed by specifics), 2 for ordinary or mixed, 1 for warning signs ("work '
    'hard, play hard", "like a family", always on call, long hours or constant pressure), 0 '
    "if it says nothing about them (stock values or equal-opportunity text counts as nothing).\n"
)

COMPANY_ASK = (
    "- culture: what the company's own pages show about how its teams work and its culture: 3 "
    "for concrete good signs (a named mentorship or onboarding program, how teams work "
    "together, a sustainable pace, inclusion backed by specifics such as programs or "
    'numbers), 2 for ordinary or mixed, 1 for warning signs ("work hard, play hard", "like a '
    'family", always on, long hours or constant pressure), 0 if the pages say nothing '
    "concrete (stock values, slogans or equal-opportunity text count as nothing).\n"
)


def parse(value: object) -> int | None:
    """The AI's culture answer as a score on the scale, None for anything off it."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        value = int(value) if value.isascii() and value.isdigit() else None
    return value if isinstance(value, int) and 0 <= value <= MAX_SCORE else None


def read(value: object) -> int:
    """The AI's culture answer as a score, 0 (no signal) for anything off the scale."""
    score = parse(value)
    return 0 if score is None else score


def label(score: object) -> str:
    """How a stored score is shown: "" for no signal or an odd value."""
    return LABELS.get(score, "") if isinstance(score, int) and not isinstance(score, bool) else ""
