"""Rank jobs by the prefs rank keys (location, fde, comp, effort, benefits, culture, growth,
mission, fit, balance, stability, title, size), shared by scan and list. Titles and experience
levels come from the person's prefs for any occupation, not just AI/ML or early-career roles."""

from __future__ import annotations

import math
import re

from . import balance, benefits, culture, dedup, fit, growth, llm, location, stability
from .comp import Pay
from .db import norm, parse_date
from .match import ACCEPTED_LEVELS, Target
from .models import Job, category_priority
from .prefs import COMPANY_TYPE_LABELS, Prefs

# Extra work each required document costs. Resume, optional items and unknown names cost 0.
_MATERIAL_EFFORT = {
    "cover letter": 2,
    "writing sample": 2,
    "transcript": 1,
    "references": 1,
    "portfolio": 1,
}
# Extra work the application form itself costs: long multi-page forms, or a form we never saw.
_SOURCE_EFFORT = {"workday": 2, "oracle_hcm": 1, "amazon": 1, "ibm": 1, "llm": 1, "manual": 1}
# Each required essay on a read application form costs 1, up to this much in all.
MAX_ESSAY_EFFORT = 4
# Where a job with no benefits signal (score 0: the posting lists none) ranks: midway between the
# scores a posting can earn (1 to benefits.MAX_SCORE, so 2: it ties with postings that list two
# kinds), so silence neither helps nor sinks it.
NEUTRAL_BENEFITS = (1 + benefits.MAX_SCORE) / 2
# The same for a job with no career-growth signal (growth.score 0).
NEUTRAL_GROWTH = (1 + growth.MAX_SCORE) / 2
# Where a job with no mission signal (0: no causes, no AI, or it couldn't say) ranks: midway
# between the scores the AI gives (1 to llm.MISSION_MAX), the score of a neutral fit.
NEUTRAL_MISSION = (1 + llm.MISSION_MAX) / 2
# Stored lists are ", "-joined; hand-entered workbook cells may use ";" or one item per line.
_MATERIAL_SPLIT_RE = re.compile(r"[,;\n]")


def record(job: Job) -> dict:
    """A scanned job as the row dict JobDB.list() returns (no id), so scan and list rank alike."""
    deadline = parse_date(job.deadline)
    return {
        "title": job.title,
        "company": job.company,
        "url": job.url.strip(),
        "company_key": norm(job.company),
        "title_key": norm(job.title),
        "deadline": deadline.isoformat() if deadline else None,
        "materials": ", ".join(job.materials or ["Resume"]),
        "form_read": job.form_read,
        "essays": job.essays,
        "category": job.category,
        "level": job.level,
        "locations": [x for x in (job.location, *job.extra_locations) if x],
        "reason": job.reason,
        "source": job.source,
        "job_id": job.job_id,
        "workplace": job.workplace,
        "countries": list(job.countries),
        "pay": job.pay.to_dict() if job.pay else None,
        "clearance": job.clearance,
        "benefits": job.benefits,
        "culture": job.culture,
        "growth": job.growth,
        "mission": job.mission,
        "fit": job.fit,
        "balance": job.balance,
        "stability": job.stability,
        "variants": [dict(v) for v in job.variants],
    }


def effort(materials: str | list[str], source: str, essays: object = 0) -> int:
    """How much work applying takes: required documents, the application form's weight and
    the form's required essays (+1 each, at most MAX_ESSAY_EFFORT)."""
    items = _MATERIAL_SPLIT_RE.split(materials) if isinstance(materials, str) else materials
    score = _SOURCE_EFFORT.get((source or "").strip().lower(), 0)
    score += min(max(_int(essays), 0), MAX_ESSAY_EFFORT)
    for item in items:
        name = " ".join(str(item).split()).lower()
        if "(optional)" in name:
            continue
        score += _MATERIAL_EFFORT.get(name, 0)
    return score


def _int(value: object) -> int:
    """A stored count; anything that is not a whole number reads as 0."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return int(value is True)
    try:
        return int(value)
    except ValueError:
        return 0


def _score(rec: dict, key: str, top: int) -> int:
    """The row's stored 0-top score under key, 0 meaning no signal; odd values read as 0 and
    scores past the top as the top."""
    value = rec.get(key)
    if isinstance(value, bool):
        return 0
    return min(max(_int(value), 0), top)


def _balance(rec: dict) -> int:
    """The row's stored balance score, balance.MIN_SCORE to MAX_SCORE (0 = no signal, which ranks
    between the jobs leaning either way); odd values read as 0 and ones past a limit as it."""
    value = rec.get("balance")
    if isinstance(value, bool):
        return 0
    return min(max(_int(value), balance.MIN_SCORE), balance.MAX_SCORE)


def _effort(rec: dict) -> int:
    return effort(rec.get("materials") or "", rec.get("source") or "", rec.get("essays"))


def _strings(value: object) -> list[str]:
    """A stored list of strings; a lone string is one item, any other odd value none."""
    if isinstance(value, str):
        value = [value]
    elif not isinstance(value, (list, tuple)):
        return []
    return [str(x) for x in value if x]


def _variants(rec: dict) -> list[dict]:
    variants = rec.get("variants")
    return [v for v in variants if isinstance(v, dict)] if isinstance(variants, list) else []


def _postings(rec: dict) -> list[tuple[list[str], str, tuple[str, ...]]]:
    """(locations, workplace, countries) of the row's own posting and of each folded-in one.

    Each posting keeps its own structured fields, so one posting's single country never places
    another's "Remote". Extra locations that only came from a folded posting are judged with
    that posting, not with the row's own fields."""
    variants = _variants(rec)
    folded = {
        x
        for v in variants
        for x in _strings([v.get("location"), *_strings(v.get("extra_locations"))])
    }
    locations = _strings(rec.get("locations"))
    own = locations[:1] + [x for x in locations[1:] if x not in folded]
    out = [(own, str(rec.get("workplace") or ""), tuple(_strings(rec.get("countries"))))]
    for v in variants:
        place = _strings([v.get("location"), *_strings(v.get("extra_locations"))])
        if place:
            out.append((place, str(v.get("workplace") or ""), tuple(_strings(v.get("countries")))))
    return out


def places(rec: dict) -> list[tuple[str, str]]:
    """(place, workplace) for every place the row's own posting and its folded-in ones list,
    each place once (the first posting that lists it wins), in that order."""
    out: dict[str, str] = {}
    for locs, workplace, _ in _postings(rec):
        for loc in locs:
            out.setdefault(loc, workplace)
    return list(out.items())


def verdict(rec: dict, prefs: Prefs) -> location.Verdict:
    """The best location verdict across the row's own posting and its folded-in variants;
    when none keeps the row, the row's own verdict (with its drop reason)."""
    verdicts = [location.judge(locs, prefs, w, c) for locs, w, c in _postings(rec)]
    kept = [v for v in verdicts if v.keep]
    return min(kept, key=lambda v: v.sort) if kept else verdicts[0]  # ties: own posting first


def _pay(rec: dict) -> Pay | None:
    """The row's USD pay, or None when unknown, in another currency or unreadable."""
    data = rec.get("pay")
    if not isinstance(data, dict):
        return None
    try:
        pay = Pay.from_dict(data)
    except (KeyError, TypeError, ValueError):
        return None
    if str(pay.currency or "").strip().upper() != "USD" or not math.isfinite(pay.annual_min):
        return None
    return pay


def title_fit(rec: dict, titles: tuple[str, ...]) -> int:
    """Which of titles (most wanted first) the row fits, as its index; len(titles) for none.

    A row fits the title the AI classified it as (its category names one of titles) and the
    first title whose every word is in the posting's title, whichever is wanted more."""
    by_name = {t.lower(): i for i, t in enumerate(titles)}
    fits = [by_name.get(str(rec.get("category") or "").strip().lower(), len(titles))]
    if hit := Target(titles).title_match(str(rec.get("title") or "")):
        fits.append(titles.index(hit))
    return min(fits)


def level_fit(rec: dict, prefs: Prefs) -> int:
    """How well the row's classified level (intern, entry, mid, senior, lead) fits
    prefs.experience_level, lower is better: 0 a level it accepts, 1 a level not known, 2 any
    other. No experience_level, or "any": every row ties, whatever the occupation or level."""
    wanted = prefs.experience_level
    if not wanted or wanted == "any":
        return 0
    level = str(rec.get("level") or "").strip().lower()
    if level in ACCEPTED_LEVELS.get(wanted, ()):
        return 0
    return 1 if level in ("", "unknown") else 2


def size_fit(rec: dict, prefs: Prefs) -> float:
    """Where the row's employer's kind of company sits in prefs.company_types, as its index
    (lower is wanted more): a kind left out after every kind wanted, and an employer of
    unknown kind in the middle, so not knowing neither helps nor sinks it. No company_types:
    every row ties."""
    kinds = prefs.company_types
    kind = prefs.type_of(str(rec.get("company") or ""))
    if not kind:
        return (len(kinds) - 1) / 2 if kinds else 0
    return kinds.index(kind) if kind in kinds else len(kinds)


def sort_key(rec: dict, prefs: Prefs) -> tuple:
    """Lower is better: each prefs.rank key in order, then company, title and id."""
    parts: list = []
    for key in prefs.rank:
        if key == "location":
            parts.append(verdict(rec, prefs).sort)
        elif key == "fde":
            parts.append(category_priority(rec.get("category") or "", prefs.titles))
        elif key == "comp":
            pay = _pay(rec)
            band = max(int(prefs.comp_band), 1)
            parts.append((0, -int(pay.annual_min // band)) if pay else (1, 0))
        elif key == "effort":
            parts.append(_effort(rec))
        elif key == "benefits":
            parts.append(-(_score(rec, "benefits", benefits.MAX_SCORE) or NEUTRAL_BENEFITS))
        elif key == "culture":  # no signal (0) ranks with the ordinary postings
            parts.append(-(culture.read(rec.get("culture")) or culture.NEUTRAL))
        elif key == "growth":
            parts.append(-(_score(rec, "growth", growth.MAX_SCORE) or NEUTRAL_GROWTH))
        elif key == "mission":
            parts.append(-(_score(rec, "mission", llm.MISSION_MAX) or NEUTRAL_MISSION))
        elif key == "fit":
            parts.append(-(_score(rec, "fit", fit.TOP) or fit.NEUTRAL))
        elif key == "balance":
            parts.append(-_balance(rec))
        elif key == "stability":  # stable first, temporary last, no signal between
            parts.append(-stability.read(rec.get("stability")))
        elif key == "title":  # no titles: every row ties; then the level asked for, if any
            parts.append(title_fit(rec, prefs.titles))
        elif key == "size":
            parts.append(size_fit(rec, prefs))
    if prefs.experience_level not in ("", "any"):
        parts.append(level_fit(rec, prefs))  # only breaks ties across every rank key
    title_key = rec.get("title_key") or norm(rec.get("title"))
    return (*parts, _company(rec), title_key, rec.get("id") or 0)


def _company(rec: dict) -> str:
    return rec.get("company_key") or norm(rec.get("company"))


def rank_rows(rows: list[dict], prefs: Prefs, max_per_company: int | None = None) -> list[dict]:
    """rows best first; with max_per_company, only the best N of each company (any case)."""
    ranked = sorted(rows, key=lambda r: sort_key(r, prefs))
    if max_per_company is None:
        return ranked
    seen: dict[str, int] = {}
    kept = []
    for rec in ranked:
        company = _company(rec)
        seen[company] = seen.get(company, 0) + 1
        if seen[company] <= max_per_company:
            kept.append(rec)
    return kept


def _position_key(rec: dict) -> tuple[bool, int]:
    value = rec.get("position")
    pos = value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0
    return (pos > 0, pos)


def in_your_order(ranked: list[dict]) -> list[dict]:
    """ranked (best first) in the order the person dragged the jobs into (each row's position,
    1 first; 0 = not placed yet): unplaced jobs first in rank order, then the placed ones by
    position. With none placed, that is rank order (matches inYourOrder in app.js)."""
    return sorted(ranked, key=_position_key)


def similar_to(rows: list[dict]) -> dict[int, int]:
    """Row id -> id of the first earlier row (in the given, ranked order) at the same company
    whose title dedup.similar() matches. It only marks: no row is hidden. Rows without an id
    are skipped."""
    earlier: dict[str, list[dict]] = {}
    marks: dict[int, int] = {}
    for rec in rows:
        if not rec.get("id"):
            continue
        before = earlier.setdefault(_company(rec), [])
        title = rec.get("title") or ""
        match = next((b for b in before if dedup.similar(b.get("title") or "", title)), None)
        if match is not None:
            marks[rec["id"]] = match["id"]
        before.append(rec)
    return marks


def summary(rec: dict, prefs: Prefs) -> dict:
    """What a listing shows: where (the winning place, or the bucket), pay, effort, the prefs
    title the job fits ("" for none) and the employer's kind of company in short ("" when
    unknown)."""
    best = verdict(rec, prefs)
    pay = _pay(rec)
    index = title_fit(rec, prefs.titles)
    return {
        "where": best.reason or best.bucket,
        "pay": f"${int(pay.annual_min / 1000 + 0.5)}K" if pay else "",
        "effort": _effort(rec),
        "title_fit": prefs.titles[index] if index < len(prefs.titles) else "",
        "size": COMPANY_TYPE_LABELS.get(prefs.type_of(str(rec.get("company") or "")), ""),
    }
