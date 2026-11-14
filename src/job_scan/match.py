"""Rule-based filtering: a cheap, broad prefilter before the LLM, and a fallback classifier.

The prefilter errs toward recall (the LLM removes false positives). Seniority and internship
exclusions are applied here because titles state them reliably.
"""

from __future__ import annotations

import re

from .models import Job

_AI = (
    r"\bai\b|\ba\.i\.|\bml\b|machine[- ]learning|artificial intelligence|deep learning|\bllms?\b"
    r"|gen(?:erative)?[- ]?ai|\bnlp\b|natural language|computer vision|\bmlops\b|\bagents?\b"
    r"|agentic|intelligent automation|\bai/ml\b|\bml/ai\b|neural|reinforcement learning"
    r"|foundation model|inference|applied (?:ai|ml|research|scien)"
)
_FDE = r"forward[- ]deployed|\bfde\b|deployment (?:engineer|strategist)|deployed engineer"
_AUTOMATION = r"automation"
_ENG = (
    r"engineer|developer|scientist|research|deploy|solutions?|architect|specialist"
    r"|consultant|strategist|technical staff|\bmts\b"
)
_SENIOR = (
    r"\b(?:senior|sr\.?|staff|principal|lead|leader|manager|director|head|vp|vice president"
    r"|chief|distinguished|fellow|executive)\b"
    r"|\b(?:iii|iv|v)\b|\b(?:engineer|scientist|developer)\s*(?:3|4|5)\b|\blevel\s*(?:3|4|5)\b"
)
_INTERN = (
    r"\bintern(?:ship)?s?\b|\bco-?op\b|\bapprentice|\bsummer (?:20\d\d|student)|\bphd resident"
)

AI_RE = re.compile(_AI, re.I)
FDE_RE = re.compile(_FDE, re.I)
AUTO_RE = re.compile(_AUTOMATION, re.I)
ENG_RE = re.compile(_ENG, re.I)
SENIOR_RE = re.compile(_SENIOR, re.I)
INTERN_RE = re.compile(_INTERN, re.I)


def excluded_level(title: str) -> str | None:
    """Return why a title is out of scope for an early-career search, or None if it's in."""
    if INTERN_RE.search(title):
        return "internship"
    if SENIOR_RE.search(title):
        return "senior"
    return None


def prefilter(job: Job, ai_native: bool = False) -> bool:
    """Broad title screen. AI-native companies get every engineering-type title through."""
    t = job.title
    if excluded_level(t):
        return False
    if FDE_RE.search(t) or AI_RE.search(t):
        return True
    if AUTO_RE.search(t) and ENG_RE.search(t):
        return True
    return ai_native and bool(ENG_RE.search(t))


def rule_category(title: str) -> str | None:
    """Best-effort category from the title alone (used when no LLM is available)."""
    t = title.lower()
    if FDE_RE.search(t):
        return "FDE"
    if AUTO_RE.search(t) and AI_RE.search(t):
        return "AI Automation"
    if re.search(r"applied (?:ai|ml|machine learning|scien)", t):
        return "Applied AI/ML"
    if re.search(r"machine[- ]learning|\bml\b|\bmlops\b", t) and ENG_RE.search(t):
        return "ML Engineer"
    if AI_RE.search(t) and ENG_RE.search(t):
        return "AI Engineer"
    return None


_MATERIALS = [
    (r"cover letter", "Cover Letter"),
    (r"transcript", "Transcript"),
    (r"\breferences?\b(?! to)", "References"),
    (r"portfolio|github profile|code samples?", "Portfolio"),
    (r"writing sample", "Writing Sample"),
    (r"security clearance|clearance required|active (?:ts|secret)", "Security Clearance"),
]

_DEADLINE = re.compile(
    r"(?:deadline|apply by|applications? (?:due|close|accepted until)|closing date|posting end)"
    r"[^.\n]{0,40}?(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}"
    r"|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.? \d{1,2},? \d{4})",
    re.I,
)


def rule_materials(description: str) -> list[str]:
    found = ["Resume"]
    for pattern, name in _MATERIALS:
        if re.search(pattern, description, re.I):
            found.append(name)
    return found


def rule_deadline(description: str) -> str:
    """Return the raw deadline text if the description states one, else ""."""
    m = _DEADLINE.search(description or "")
    return m.group(1) if m else ""
