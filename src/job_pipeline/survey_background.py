"""A person's background as plain text for an AI prompt, from their setup survey's answers.

Only what says who they are professionally: education, skills, experiences and what they added
under "Anything else". What they want in a job (companies, priorities) and how to reach them are
left out, so a long company list never crowds out their work history.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from . import onboarding, resume_text

LIMIT = 8_000
SKILLS_LIMIT = 1_000  # characters of the skills line: each experience can list many
LONGEST_WORD = 100  # a longer run without spaces may be cut inside


def read(folder: Path, limit: int = LIMIT) -> str:
    """The background in one account's survey folder; "" when it has none, or none readable."""
    try:
        return from_answers(onboarding.Onboarding(folder).answers(), limit)
    except (onboarding.OnboardingError, OSError):
        return ""


def for_fit(folder: Path, limit: int) -> str:
    """The background jobs are rated against (llm.rate_fit): the survey's, with the uploaded
    resume's text when it lists no experiences. "" when there are neither, since education alone
    would make every job look out of reach."""
    try:
        experiences = _list(onboarding.Onboarding(folder).answers().get("experiences"))
    except (onboarding.OnboardingError, OSError):
        return ""
    if any(map(_experience, experiences)):
        return read(folder, limit)
    resume = resume_text.uploaded(folder)
    return cut("\n\n".join(t for t in (read(folder), resume) if t), limit) if resume else ""


def from_answers(answers: Mapping[str, object], limit: int = LIMIT) -> str:
    """The background in a survey's answers, at most limit characters: the short facts, then the
    experiences in the person's order, long ones cut to equal shares of the room left, then
    their extra notes if any room remains."""
    parts = [p for p in (_education(answers), _skills(answers)) if p]
    entries = [e for e in map(_experience, _list(answers.get("experiences"))) if e]
    if entries:
        used = sum(len(p) + 2 for p in parts) + len("Experiences:")
        room = limit - used - 2 * len(entries)
        parts.append("\n\n".join(["Experiences:", *shared(entries, room)]))
    if extra := _text(answers.get("extra")):
        parts.append(f"Also: {extra}")
    return cut("\n\n".join(parts), limit).strip()


def cut(text: str, limit: int) -> str:
    """text, or as much of it as fits in limit characters with "…" after it, ending at a whole
    word: half a figure reads as another figure. Only a run with no spaces that is most of the
    text, like a paragraph of Japanese, is cut inside, and then never within a number."""
    if len(text) <= limit:
        return text
    if limit < 1:
        return ""
    head = text[: limit - 1]
    if head and not head[-1].isspace() and not text[limit - 1].isspace():
        word = head.split()[-1]
        if len(word) > max(limit // 2, LONGEST_WORD):
            head = head.rstrip("0123456789.,")
        else:
            head = head[: -len(word)]
    return head.rstrip() + "…"


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _list(value: object) -> list:
    return value if isinstance(value, list) else []


def _education(answers: Mapping[str, object]) -> str:
    given = answers.get("education")
    given = given if isinstance(given, Mapping) else {}
    lines = [
        f"{field['label']}: {text}"
        for field in onboarding.step("education")["inputs"]
        if field["key"] != "skills" and (text := _text(given.get(field["key"])))
    ]
    return "\n".join(["Education and training:", *lines]) if lines else ""


def _skills(answers: Mapping[str, object]) -> str:
    skills = ", ".join(onboarding.skills_answered(dict(answers)))
    return f"Skills: {cut(skills, SKILLS_LIMIT)}" if skills else ""


def _experience(item: object) -> str:
    if not isinstance(item, Mapping):
        return ""
    title, about = _text(item.get("title")), _text(item.get("description"))
    skills = ", ".join(s for s in map(_text, _list(item.get("skills"))) if s)
    where = ", ".join(
        p for p in (_text(item.get("company")), onboarding.experience_dates(item)) if p
    )
    lines = [title, where, f"Skills used: {cut(skills, SKILLS_LIMIT)}" if skills else "", about]
    return "\n".join(line for line in lines if line)


def shared(texts: list[str], room: int) -> list[str]:
    """texts cut to fit room characters together: a short one stays whole, and what it doesn't
    need goes to the longer ones, each cut as cut does."""
    share = 0
    for left, size in zip(range(len(texts), 0, -1), sorted(map(len, texts)), strict=True):
        share = max(room, 0) // left
        if size > share:
            break
        room -= size
        share = size
    return [cut(t, share) for t in texts]
