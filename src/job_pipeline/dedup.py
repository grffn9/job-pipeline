"""Duplicate detection for job titles.

``group_key`` ("key A") is a high-precision canonical title: postings that share it (within one
company) are the same role and are merged. ``similar`` ("key B") is looser and only marks
postings as related; it never hides one. ``level`` orders the members of a group.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

_DASHES = re.compile(r"[\u2010-\u2015\u2212\ufe58\ufe63\uff0d\ufffd]")
# Amazon "【Class of 2028／Full-Time】" / "[Class of 2027]" tags.
_CLASS_OF = re.compile(r"\u3010[^\u3011]*\u3011|\[[^\]]*class of[^\]]*\]", re.I)
# A dash separates segments when it touches whitespace or precedes an acronym ("Engineer-AI/ML");
# "Text-to-Speech" and "2026-27" stay whole. Parentheticals and brackets become segments.
_SPLIT = re.compile(r"[,;|:()\[\]]|\s+-+\s*|-+\s+|-+(?=[A-Z]{2})")
_ABBREVIATIONS = [
    (re.compile(p), r)
    for p, r in [
        (r"\bsde\b", "software development engineer"),
        (r"\bswe\b", "software engineer"),
        (r"\bmle\b", "machine learning engineer"),
        (r"\bfde\b", "forward deployed engineer"),
        (r"\bsoftware dev\b", "software development"),
        (r"\bml\b", "machine learning"),
        (r"\bgen ?ai\b", "generative ai"),
        (r"\b(engineer|scientist|developer)s\b", r"\1"),
        (r"&", " and "),
    ]
]
_ROLE = r"engineer|scientist|developer|researcher|analyst|consultant|strategist|architect"
# Level tokens dropped from the key: I/II anywhere, 1-4 after a role noun, "level N".
_LEVEL = re.compile(r"\b(?:i|ii)\b|\blevel (?:\d+|i{1,3}|iv)\b")
_ROLE_NUMBER = re.compile(rf"\b({_ROLE}) [1-4]\b")
_LANGUAGE = re.compile(r"^(?:[a-z]+ ){1,3}speaking$")
_LOCATION_SPLIT = re.compile(r"[,;|/()\[\]]|\s+-+\s+|\s+or\s+|\s{2,}", re.I)


_ACCENTS = re.compile(r"[\u0300-\u036f]")  # Latin combining diacritics ("São" -> "Sao")
_NON_WORD = re.compile(r"[^\w+#]+|_")  # keeps letters of any script, digits, C++ and C#


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFC", _ACCENTS.sub("", unicodedata.normalize("NFKD", text)))
    return " ".join(_NON_WORD.sub(" ", text.lower()).split())


def _raw_segments(title: str) -> list[str]:
    """Normalised title segments in order, abbreviations expanded, levels still present."""
    title = _CLASS_OF.sub(" ", unicodedata.normalize("NFKC", title))
    out = []
    for seg in _SPLIT.split(_DASHES.sub("-", title)):
        seg = seg.lower()
        for pattern, repl in _ABBREVIATIONS:
            seg = pattern.sub(repl, seg)
        out.append(_norm(seg))
    return out


def _segments(title: str) -> list[str]:
    """Title segments with level tokens and language variants removed."""
    out = []
    for seg in _raw_segments(title):
        seg = _norm(_LEVEL.sub(" ", _ROLE_NUMBER.sub(r"\1", seg)))
        if seg and not _LANGUAGE.match(seg):
            out.append(seg)
    return out


def _places(locations: Iterable[str]) -> set[str]:
    """Normalised place names (each comma/paren/slash part) from a job's location strings."""
    return {_norm(p) for loc in locations for p in _LOCATION_SPLIT.split(loc or "")} - {""}


def _canonical(title: str, locations: Iterable[str] = ()) -> list[str]:
    """Base segment plus team segments, without places, repeats or redundant segments."""
    segs = _segments(title)
    if not segs:
        return []
    base, places = segs[0], _places(locations)
    team: list[str] = []
    for seg in segs[1:]:
        if seg != base and seg not in places and seg not in team:
            team.append(seg)
    # Drop a team segment whose words all appear in another one ("Neuron Inference, Inference").
    words = [set(s.split()) for s in team]
    team = [s for i, s in enumerate(team) if not any(words[i] < w for w in words)]
    return [base, *team]


def group_key(title: str, locations: Iterable[str] = ()) -> str:
    """Canonical title for exact-duplicate grouping; pass the job's own location strings."""
    return " ".join(_canonical(title, locations)) or _norm(title)


_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4}
_LEVEL_NUMBER = re.compile(rf"\blevel (\d+|i{{1,3}}|iv)\b|\b(?:{_ROLE}) (\d)\b|\b(i{{1,3}}|iv)\b")
_ENTRY = re.compile(r"\b(?:associate|new grad(?:uate)?|junior|jr|entry level|early career)\b")


def level(title: str) -> int:
    """Seniority level stated in a title: 0 unlabelled, 1 for I/1/Associate/New Grad, 2 for II...

    Used to prefer the lowest level as a group's head.
    """
    text = " | ".join(_raw_segments(title))
    m = _LEVEL_NUMBER.search(text)
    if m:
        value = next(g for g in m.groups() if g)
        return _ROMAN.get(value) or int(value)
    return 1 if _ENTRY.search(text) else 0


# Words that say nothing about which team a posting belongs to. "services", "science" and
# "generative" are deliberately absent: dropping them merges "AI Security" with "AWS Security
# Services" and "Prime Video - Ads Science" with "Prime Video - Generative AI".
_GENERIC = frozenset(
    "ai machine learning agentic llm llms software engineer engineering development developer "
    "aws amazon team teams applied solutions technology tech and the of for a an in on with to "
    # Level words rank postings (see level()); they say nothing about the team.
    "at new grad graduate associate junior jr entry level early career".split()
)
_JACCARD = 0.6


def _team_tokens(segments: list[str]) -> set[str]:
    # Numbers of four or more digits are req ids or years ("New Grad - 6129"), not team names.
    words = {w for seg in segments[1:] for w in seg.split()}
    return {w for w in words - _GENERIC if not (w.isdigit() and len(w) >= 4)}


def similar(a: str, b: str) -> bool:
    """Looser "key B": same base role and mostly the same team words. Marks, never merges.

    True when the base roles (text before the first comma, dash or parenthesis) match and the
    team words, minus generic ones, have Jaccard >= 0.6, or one set contains the other and the
    smaller has at least two words. Titles whose location-free group keys are equal are always
    similar; places are not dropped here, so "AI Engineer - Paris" is not similar to "AI Engineer".
    """
    ca, cb = _canonical(a), _canonical(b)
    if not ca or not cb or ca[0] != cb[0]:
        return False
    if ca == cb:
        return True
    ta, tb = _team_tokens(ca), _team_tokens(cb)
    if not ta or not tb:
        return False
    if (ta <= tb or tb <= ta) and min(len(ta), len(tb)) >= 2:
        return True
    return len(ta & tb) / len(ta | tb) >= _JACCARD
