"""How secure a job looks from its posting and employer: STABLE, TEMPORARY or NO_SIGNAL.

A contract, temporary, fixed-term or seasonal role counts against it. A permanent or
tenure-track role, a civil service post, or an employer whose name marks it as public (a
university, a city or state department, a national laboratory) counts for it. A temporary role
counts as temporary even at a public employer. Most postings say neither, so NO_SIGNAL ranks in
the middle, not last (see rank.sort_key). For those postings a scan takes an employer whose kind
(prefs employer_types) is public as stable and asks the AI about any other
(llm.company_stability_answer); its judgement is kept with when it was made (company_book's
companies.json) and asked again only once it is COMPANY_KEEP_DAYS old.
"""

from __future__ import annotations

import re

from . import negation

STABLE = 1
NO_SIGNAL = 0
TEMPORARY = -1
# Where a job's signal came from (Job.stability_from): its posting or its employer.
POSTING = "posting"
EMPLOYER = "employer"
# The AI's judgement of an employer is reused this long before it is asked again.
COMPANY_KEEP_DAYS = 30
_LABELS = {STABLE: "Stable", TEMPORARY: "Temporary"}

_TEMP_WORD = r"(?:contract|temporary|temp|fixed[- ]term|limited[- ]term|term[- ]limited|seasonal)"
# A title word that makes the role itself temporary. "Contract" also names work on contracts
# (Contract Manager, Smart Contract Engineer) and products about them ("Engineer, Contract
# Intelligence"), so those don't count. "Contract Automation Engineer" may be a temporary one.
_TEMP_TITLE = re.compile(
    r"(?<!smart )\b(?:contract(?:or)?|temporary|temp|fixed[- ]term|seasonal)\b"
    r"(?!\s+(?:manag|admin|special|analy|negotiat|review|attorney|lawyer|officer|counsel|"
    r"compliance|lifecycle|(?:intelligence|automation|platforms?|products?|tools)\s*(?:$|[,(/|–—-])))",
    re.IGNORECASE,
)
_ROLE = (
    r"(?:position|role|job|assignment|basis|employee|employment|opportunity|contract|hire"
    r"|engagement|worker)s?"
)
# Phrases in a posting that say the role is temporary. Plain mentions ("government contracts",
# "our contract work") don't count: an employment noun must follow, or the type must be stated.
_TEMP_TEXT = re.compile(
    rf"\b{_TEMP_WORD}\s+{_ROLE}\b"
    r"|\b(?:contract|temp)[- ]to[- ](?:hire|perm\w*)\b"
    r"|\b\d+[- ]?(?:months?|weeks?|years?)\s+(?:contract|assignment|engagement)\b"
    rf"|\b(?:employment|job|position|worker)\s+type\s*:?\s*{_TEMP_WORD}\b"
    r"|\bcorp[- ]to[- ]corp\b|\b1099\s+contract",
    re.IGNORECASE,
)
# Phrases taken out of the text before _TEMP_TEXT is looked for. The negation must sit right before
# the wording and on its line, so "no remote work; contract role" and "not only a contract role"
# still count.
_NOT_TEMP = re.compile(
    rf"\b(?:no|not\s+an?)[^\S\n]+(?:{_TEMP_WORD}\s+n?or\s+)*(?:{_TEMP_TEXT.pattern})"
    # A customer's contract the work supports, not the role's own ("a 6-month contract role").
    r"|\bsupport(?:s|ing)?\s+(?:an?|the|our|this)\s+(?:new\s+)?"
    rf"\d+[- ]?(?:months?|years?)\s+contract\b(?!\s+{_ROLE}\b)"
    # One the employer won ("we just won a new 5-year contract"), not one a hire is awarded.
    r"|(?<!\bbe )\b(?:win|won|winning|awarded|secured|landed|signed)\s+(?:an?|the|our|this)\s+"
    rf"(?:[\w$-]+[^\S\n]+){{0,2}}\d+[- ]?(?:months?|years?)\s+contract\b(?!\s+{_ROLE}\b)"
    # Workers the role is in charge of, not the role itself.
    r"|\b(?:manag|overs|supervis|lead|coordinat)(?:e|es|ee|ees|eeing|ing|s)?[^\S\n]+"
    rf"(?:[\w-]+[^\S\n]+){{0,3}}?{_TEMP_WORD}\s+(?:workers|employees|hires)\b",
    re.IGNORECASE,
)
_STABLE_TEXT = re.compile(
    r"(?<!\bnon[- ])\bpermanent\s*,?\s*(?:full[- ]time\s+)?(?:position|role|job|employee|employment"
    r"|hire|opportunity|appointment)s?\b"
    r"|\bfull[- ]time\s*,?\s*permanent\b|\btenure[- ]track\b|\btenured\b|\bcivil\s+service\b"
    r"|\bpublic\s+service\s+loan\s+forgiveness\b|\bPSLF\b"
    r"|\bpublic\s+employees?'?\s+retirement\b|\bstate\s+(?:teachers'?\s+)?retirement\s+system\b",
    re.IGNORECASE,
)
_NOT_STABLE = negation.pattern(_STABLE_TEXT)
# Employer names that mark a public employer: universities, colleges, schools and government.
_PUBLIC_NAME = re.compile(
    r"\b(?:university|college|school\s+district|public\s+schools|department\s+of|state\s+of"
    r"|city\s+of|county\s+of|town\s+of|commonwealth\s+of|federal\s+reserve"
    r"|national\s+laborator(?:y|ies))\b",
    re.IGNORECASE,
)


def score(title: str | None, text: str | None, company: str | None = None) -> int:
    """TEMPORARY if the title or posting text says the role is temporary, else STABLE if the
    posting says it is permanent or the company name marks a public employer, else NO_SIGNAL."""
    stated = _NOT_TEMP.sub(" | ", text or "")  # the bar keeps the words either side apart
    if _TEMP_TITLE.search(title or "") or _TEMP_TEXT.search(stated):
        return TEMPORARY
    if _STABLE_TEXT.search(negation.without(_NOT_STABLE, text)) or _PUBLIC_NAME.search(
        company or ""
    ):
        return STABLE
    return NO_SIGNAL


def read(value: object) -> int:
    """A stored signal as STABLE, TEMPORARY or NO_SIGNAL: other numbers (or number text) read as
    their sign, anything else as no signal."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return NO_SIGNAL
    try:
        n = int(value)
    except ValueError:
        return NO_SIGNAL
    return (n > 0) - (n < 0)


def label(value: object) -> str:
    """The signal as a word: "Stable", "Temporary", or "" for no signal."""
    return _LABELS.get(read(value), "")
