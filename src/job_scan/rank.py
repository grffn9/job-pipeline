"""Rank jobs by the prefs rank keys (location, fde, comp, effort), shared by scan and list."""

from __future__ import annotations

import math
import re

from . import dedup, location
from .comp import Pay
from .db import norm, parse_date
from .models import CATEGORIES, Job
from .prefs import Prefs

# Extra work each required document costs. Resume, optional items and unknown names cost 0.
_MATERIAL_EFFORT = {
    "cover letter": 2,
    "writing sample": 2,
    "transcript": 1,
    "references": 1,
    "portfolio": 1,
}
# Extra work the application form itself costs: long multi-page forms, or a form we never saw.
_SOURCE_EFFORT = {"workday": 2, "oracle_hcm": 1, "amazon": 1, "llm": 1}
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
        "variants": [dict(v) for v in job.variants],
    }


def effort(materials: str | list[str], source: str) -> int:
    """How much work applying takes: required documents plus the application form's weight."""
    items = _MATERIAL_SPLIT_RE.split(materials) if isinstance(materials, str) else materials
    score = _SOURCE_EFFORT.get((source or "").strip().lower(), 0)
    for item in items:
        name = " ".join(str(item).split()).lower()
        if "(optional)" in name:
            continue
        score += _MATERIAL_EFFORT.get(name, 0)
    return score


def _strings(value: object) -> list[str]:
    """A stored list of strings; a lone string is one item, any other odd value none."""
    if isinstance(value, str):
        value = [value]
    elif not isinstance(value, (list, tuple)):
        return []
    return [str(x) for x in value if x]


def _locations(rec: dict) -> list[str]:
    """The row's own locations plus every folded-in variant's location."""
    variants = rec.get("variants")
    variants = [v for v in variants if isinstance(v, dict)] if isinstance(variants, list) else []
    return _strings(rec.get("locations")) + _strings([v.get("location") for v in variants])


def _verdict(rec: dict, prefs: Prefs) -> location.Verdict:
    countries = tuple(_strings(rec.get("countries")))
    return location.judge(_locations(rec), prefs, rec.get("workplace") or "", countries)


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


def sort_key(rec: dict, prefs: Prefs) -> tuple:
    """Lower is better: each prefs.rank key in order, then company, title and id."""
    parts: list = []
    for key in prefs.rank:
        if key == "location":
            parts.append(_verdict(rec, prefs).sort)
        elif key == "fde":
            parts.append(CATEGORIES.get(rec.get("category") or "", len(CATEGORIES)))
        elif key == "comp":
            pay = _pay(rec)
            band = max(int(prefs.comp_band), 1)
            parts.append((0, -int(pay.annual_min // band)) if pay else (1, 0))
        elif key == "effort":
            parts.append(effort(rec.get("materials") or "", rec.get("source") or ""))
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
    """What a listing shows: where (the winning place, or the bucket), pay and effort."""
    verdict = _verdict(rec, prefs)
    pay = _pay(rec)
    return {
        "where": verdict.reason or verdict.bucket,
        "pay": f"${int(pay.annual_min / 1000 + 0.5)}K" if pay else "",
        "effort": effort(rec.get("materials") or "", rec.get("source") or ""),
    }
