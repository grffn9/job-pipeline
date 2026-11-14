"""Scan one company: fetch postings, filter, classify, enrich."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from . import llm
from .match import excluded_level, prefilter, rule_category, rule_deadline, rule_materials
from .models import Company, Job
from .sources import SEARCH_QUERIES, registry

MAX_CANDIDATES = 250  # per company, after the title prefilter


@dataclass
class Result:
    company: Company
    fetched: int = 0
    candidates: list[Job] = field(default_factory=list)
    matches: list[Job] = field(default_factory=list)
    error: str = ""
    notes: list[str] = field(default_factory=list)


def collapse(jobs: list[Job]) -> list[Job]:
    """One row per (title) per company; other locations go into extra_locations."""
    by_title: dict[str, Job] = {}
    for j in jobs:
        k = re.sub(r"\W+", " ", j.title.lower()).strip()
        if k in by_title:
            first = by_title[k]
            if (
                j.location
                and j.location != first.location
                and j.location not in first.extra_locations
            ):
                first.extra_locations.append(j.location)
        else:
            by_title[k] = j
    return list(by_title.values())


def snippet_for_level(desc: str) -> str:
    """Description start plus any sentences stating years of experience."""
    flat = re.sub(r"\s+", " ", desc)
    years = re.findall(r"[^.]{0,80}\b\d+\+?\s*(?:-\s*\d+\s*)?years?[^.]{0,60}", flat, re.I)
    return (flat[:250] + " … " + " … ".join(years[:2])).strip(" …")


def scan_company(company: Company, backend: llm.Chain | None) -> Result:
    res = Result(company)
    try:
        if company.source == "llm":
            if backend is None:
                res.error = (
                    "needs an LLM (careers site has no public job API); skipped with --llm none"
                )
                return res
            jobs = llm.scan_site(
                company.name,
                company.params.get("careers_url", ""),
                backend,
                hint=company.params.get("hint", ""),
            )
            for j in jobs:
                j.company = company.name
            res.fetched = len(jobs)
            cands = [j for j in jobs if not excluded_level(j.title)]
        else:
            src = registry().get(company.source)
            if src is None:
                res.error = f"unknown source '{company.source}'"
                return res
            missing = [k for k in src.required if k not in company.params]
            if missing:
                res.error = f"sources.yaml entry missing {missing}"
                return res
            queries = SEARCH_QUERIES if src.searchable else []
            jobs = src.fetch(company.params, queries)
            for j in jobs:
                j.company = company.name
            res.fetched = len(jobs)
            cands = [j for j in jobs if prefilter(j, company.ai_native)]
        cands = collapse(cands)
        if len(cands) > MAX_CANDIDATES:
            res.notes.append(f"{len(cands)} candidates, kept the first {MAX_CANDIDATES}")
            cands = cands[:MAX_CANDIDATES]
        res.candidates = cands

        if company.source != "llm":
            src = registry()[company.source]
            if src.describe:
                need = [j for j in cands if not j.description]
                with ThreadPoolExecutor(4) as pool:
                    for j, text in zip(
                        need, pool.map(lambda j: src.describe(j, company.params), need), strict=True
                    ):
                        j.description = text

        if backend is not None:
            originals = {id(j): j.description for j in cands}
            for j in cands:  # classify on the parts that show role and level
                j.description = snippet_for_level(j.description)
            matches = llm.classify(cands, backend)
            for j in cands:
                j.description = originals[id(j)]
        else:
            matches = []
            for j in cands:
                cat = rule_category(j.title)
                if cat:
                    j.category, j.level = cat, "unknown"
                    matches.append(j)

        src = registry().get(company.source)
        for j in matches:
            if j.source != "llm":
                form = None
                if src and src.materials:
                    try:
                        form = src.materials(j, company.params)
                    except Exception:  # noqa: BLE001 - form lookup is best-effort
                        form = None
                j.materials = form or rule_materials(j.description)
                j.deadline = j.deadline or rule_deadline(j.description)
        if backend is not None and matches:
            llm.enrich([j for j in matches if j.source != "llm"], backend)
        matches.sort(key=lambda j: (j.priority, j.title))
        res.matches = matches
    except Exception as e:  # noqa: BLE001 - one company failing must not stop the run
        res.error = f"{type(e).__name__}: {e}"
    return res
