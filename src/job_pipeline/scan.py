"""Scan one company: fetch postings, filter by prefs, merge duplicates, classify, drop the jobs
whose link doesn't open their posting, enrich, rank."""

from __future__ import annotations

import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Protocol

from . import (
    balance,
    benefits,
    comp,
    dedup,
    fit,
    growth,
    link_check,
    llm,
    location,
    match,
    qualify,
    rank,
    stability,
)
from .http import FetchError
from .match import excluded_level, prefilter, rule_category, rule_deadline, rule_materials
from .models import Company, Job
from .prefs import Prefs
from .sources import SEARCH_QUERIES, Source, registry

NOTHING_FOUND = "the AI found no postings on its careers site"
_LATE_LISTS = frozenset({"microsoft"})  # boards whose list keeps postings a while after they close
MAX_CANDIDATES = 250  # per company, after the title prefilter


class CultureBook(Protocol):
    """Where a company's culture score and the AI's judgement of its job security are kept
    between scans (company_book.CompanyBook)."""

    def culture_score(self, name: str) -> int | None:
        """The company's score while it is fresh, else None."""

    def record_culture(self, name: str, score: int) -> None:
        """Keep the company's score as read now."""

    def stability_signal(self, name: str) -> int | None:
        """The judgement of the company (1 or -1) while it is fresh, else None."""

    def record_stability(self, name: str, signal: int) -> None:
        """Keep the judgement of the company (1, -1 or 0) as made now."""


@dataclass
class Result:
    company: Company
    fetched: int = 0
    candidates: list[Job] = field(default_factory=list)
    matches: list[Job] = field(default_factory=list)
    error: str = ""
    notes: list[str] = field(default_factory=list)
    # What the board listed but fetch() couldn't read (sources.Listing), "" when nothing. Such a
    # scan isn't ticked as done.
    partial: str = ""
    # Postings left out, with the reason: the prefs filters (location or active
    # clearance), minimums the person doesn't meet (qualify) or a link that doesn't open the
    # posting (link_check).
    filtered: list[tuple[Job, str]] = field(default_factory=list)
    # Links of filtered postings whose job is saved all the same, through another posting of
    # its group that took its place (_promote): the job itself wasn't left out.
    replaced: set[str] = field(default_factory=set)
    # The filtered postings rated too far from the person's experience: saving them adds none,
    # but gives the row of one already saved its score (JobDB.add).
    far: list[Job] = field(default_factory=list)

    def link_left_out(self) -> list[dict]:
        """The jobs left out for their link (link_check.REASONS, never location or clearance),
        each {"title", "url", "reason"} once, in the order found, for the scan's summary and
        the Companies tab. A posting whose job another posting stood in for isn't one."""
        out: list[dict] = []
        seen: set[str] = set()
        for job, reason in self.filtered:
            if reason not in link_check.REASONS or job.url in self.replaced or job.url in seen:
                continue
            seen.add(job.url)
            out.append({"title": job.title, "url": job.url, "reason": reason})
        return out


def _judge(job: Job, prefs: Prefs) -> location.Verdict:
    """The job's own locations judged against the prefs."""
    return location.judge(
        [job.location, *job.extra_locations], prefs, job.workplace, tuple(job.countries)
    )


ACTIVE_CLEARANCE = "active clearance required"


def _clearance(job: Job) -> str:
    """The posting's clearance requirement from its own text (scan_site already set it)."""
    return job.clearance if job.source == "llm" else match.clearance_status(job.description)


def _unmet(job: Job, target: match.Target | None) -> str:
    """Why the person doesn't meet the posting's stated minimums (qualify.unmet), "" when they
    do, it states none, or no target says what level and degree they have."""
    if target is None:
        return ""
    return qualify.unmet(job.description, target.level, target.degree)


def _keep(
    jobs: list[Job], prefs: Prefs, res: Result, target: match.Target | None = None
) -> list[Job]:
    """The jobs the location, clearance and qualification filters keep, each judged on its own
    posting before any folding; the rest go to res.filtered with the reason."""
    kept = []
    for j in jobs:
        verdict = _judge(j, prefs)
        if not verdict.keep:
            res.filtered.append((j, verdict.reason))
        elif prefs.drop_active_clearance and _clearance(j) == "active":
            res.filtered.append((j, ACTIVE_CLEARANCE))
        elif why := _unmet(j, target):
            res.filtered.append((j, why))
        else:
            kept.append(j)
    return kept


def _own_extras(job: Job) -> list[str]:
    """The job's own extra locations: those folded in from other postings (which also sit in
    variants) are left to those postings."""
    folded = {v.get("location") for v in job.variants}
    return [x for x in job.extra_locations if x not in folded]


def _own(job: Job, prefs: Prefs) -> location.Verdict:
    """The job's own posting judged on its own fields (see _own_extras)."""
    places = [job.location, *_own_extras(job)]
    return location.judge(places, prefs, job.workplace, tuple(job.countries))


def _fold(into: Job, other: Job) -> None:
    """Record other, and every posting already folded into it, as variants of into. Each
    variant keeps its own extra locations, countries and workplace; into's own fields are left
    alone."""
    seen = {into.url, *(v["url"] for v in into.variants)}
    own = {"title": other.title, "url": other.url, "location": other.location}
    if extras := _own_extras(other):
        own["extra_locations"] = extras
    if other.countries:
        own["countries"] = list(other.countries)
    if other.workplace:
        own["workplace"] = other.workplace
    for v in (own, *other.variants):
        if v["url"] not in seen:
            seen.add(v["url"])
            into.variants.append(dict(v))


def _unplaced(job: Job) -> bool:
    """Whether the job's listed locations name no place at all ("", "2 Locations")."""
    places = [p for loc in (job.location, *job.extra_locations) for p in location.parse(loc)]
    return not any(p.city or p.region or p.country or p.remote for p in places)


def _title_key(job: Job) -> str:
    return " ".join(match.title_words(job.title))


def _buckets(jobs: list[Job]) -> list[list[Job]]:
    """Postings with the same title, in the order each title was first fetched."""
    by_title: dict[str, list[Job]] = {}
    for j in jobs:
        by_title.setdefault(_title_key(j), []).append(j)
    return list(by_title.values())


def _merge(members: list[Job], prefs: Prefs, choices: list[Job] | None = None) -> Job:
    """One row for same-title postings: the member of choices (default: all) whose own place
    judges best, ties keeping fetch order. The others' places go into its extra_locations and
    the others themselves into its variants."""
    rep = min(choices or members, key=lambda m: _own(m, prefs).sort)  # min(): first of ties
    for m in members:
        if m is rep:
            continue
        if m.location and m.location != rep.location and m.location not in rep.extra_locations:
            rep.extra_locations.append(m.location)
        _fold(rep, m)
    return rep


def group(jobs: list[Job], prefs: Prefs) -> list[Job]:
    """Merge near-duplicate postings (same dedup.group_key). Each group keeps the member whose
    own posting has the best location, then the lowest level, then the first fetched; the
    others become its variants. Groups keep the order their first member was fetched in."""
    return [rep for rep, _ in _groups(jobs, prefs)]


def _best_first(jobs: list[Job], prefs: Prefs) -> list[Job]:
    """jobs by their own place, then level; sorted() is stable, so ties keep fetch order."""
    return sorted(jobs, key=lambda m: (_own(m, prefs).sort, dedup.level(m.title)))


def _groups(jobs: list[Job], prefs: Prefs) -> list[tuple[Job, list[Job]]]:
    """group(), with each representative's group members (itself included)."""
    groups: dict[str, list[Job]] = {}
    for j in jobs:
        key = dedup.group_key(j.title, [x for x in (j.location, *j.extra_locations) if x])
        groups.setdefault(key, []).append(j)
    out = []
    for members in groups.values():
        rep = _best_first(members, prefs)[0]
        for m in members:
            if m is not rep:
                _fold(rep, m)
        out.append((rep, members))
    return out


def _text(src: Source, job: Job, params: dict) -> str:
    """The posting's description from describe(), "" when the board couldn't be asked: one
    posting that can't be read doesn't stop the company's scan."""
    try:
        return src.describe(job, params)
    except FetchError:
        return ""


def _describe(
    buckets: list[list[Job]],
    src: Source,
    params: dict,
    prefs: Prefs,
    res: Result,
    target: match.Target | None = None,
) -> tuple[list[list[Job]], set[int]]:
    """Describe, per same-title bucket, every posting whose place is still unknown (a Workday
    "2 Locations") and the posting whose own place judges best, unless it has a description
    already, then judge each again (describe() may fill the real places). A posting that is
    dropped, or that a lookup moves, leaves the next best to be described and judged on its
    own, so a dropped posting never takes the others with it. Returns the surviving buckets
    and the ids of the postings that have a description; the best-placed posting of each
    bucket is among them."""
    described: set[int] = set()

    def settled(j: Job) -> bool:
        return bool(j.description) or id(j) in described

    def wanted(b: list[Job]) -> list[Job]:
        unplaced = [m for m in b if not settled(m) and _unplaced(m)]
        best = min(b, key=lambda m: _own(m, prefs).sort)  # min(): first of ties
        return unplaced or ([] if settled(best) else [best])

    while True:
        need = [j for b in buckets for j in wanted(b)]
        if not need:
            break
        with ThreadPoolExecutor(4) as pool:
            texts = list(pool.map(lambda j: _text(src, j, params), need))
        for j, text in zip(need, texts, strict=True):
            j.description = text
            described.add(id(j))
        dropped = {id(j) for j in need} - {id(j) for j in _keep(need, prefs, res, target)}
        buckets = [[m for m in b if id(m) not in dropped] for b in buckets]
        buckets = [b for b in buckets if b]
    return buckets, {id(m) for b in buckets for m in b if settled(m)}


def snippet_for_level(desc: str) -> str:
    """Description start plus any sentences stating years of experience."""
    flat = re.sub(r"\s+", " ", desc)
    years = re.findall(r"[^.]{0,80}\b\d+\+?\s*(?:-\s*\d+\s*)?years?[^.]{0,60}", flat, re.I)
    return (flat[:250] + " … " + " … ".join(years[:2])).strip(" …")


def _places_best_first(job: Job, prefs: Prefs) -> list[str]:
    """Every place the job lists (variants included), the one that ranks it best first."""
    places = [job.location, *job.extra_locations]
    for v in job.variants:
        places += [v.get("location"), *v.get("extra_locations", [])]
    places = list(dict.fromkeys(p for p in places if p))
    best = rank.verdict(rank.record(job), prefs).best
    return [best, *(p for p in places if p != best)] if best in places else places


def _details(src: Source | None, job: Job, params: dict) -> None:
    """Materials (from the application form where the board exposes it, setting form_read and
    essays), pay and a fuller description from the source's own detail call, else its
    application form lookup. Best-effort: a failed lookup leaves the job as it was."""
    try:
        if src and src.details:
            src.details(job, params)
        elif src and src.materials:
            job.materials = src.materials(job, params) or []
    except Exception:  # noqa: BLE001 - detail lookups are best-effort
        pass


def _company_stability(
    company: str, backend, book: CultureBook | None = None, kind: str = ""
) -> Callable[[], int | None]:
    """How secure a job at company looks when a posting doesn't say, from the survey's kind of
    company for it (prefs employer_types) and the AI. A public one (government, a nonprofit, a
    university) is stable, with nothing asked. Any other takes the AI's judgement
    (llm.company_stability_answer, with the kind as a hint), or None without the AI or when it
    gives no usable answer, which unlike NO_SIGNAL says nothing of the employer. It is asked the
    first time it is wanted and remembered, so a scan judges each company once. With a book, a
    judgement it keeps that is still fresh is used instead of asking, and a new one is kept there;
    a failed or unusable answer is never kept, and an "unknown" one never counts as fresh, so the
    next scan asks again. The book is best-effort, as in _company_culture."""
    judged: list[int | None] = []

    def ask() -> int | None:
        if kind == "public":
            return stability.STABLE
        if backend is None:
            return None
        if book is not None:
            try:
                kept = book.stability_signal(company)
            except (OSError, ValueError):  # unreadable: ask, as with nothing kept
                kept = None
            if kept is not None:
                return kept
        signal = llm.company_stability_answer(company, backend, kind)
        if signal is not None and book is not None:
            try:
                book.record_stability(company, signal)
            except (OSError, ValueError):  # not kept: asked again next scan
                pass
        return signal

    def judge() -> int | None:
        if not judged:
            judged.append(ask())
        return judged[0]

    return judge


def _fill(
    matches: list[Job],
    src: Source | None,
    params: dict,
    backend,
    causes: str = "",
    company_stability: Callable[[], int | None] | None = None,
    background: str = "",
) -> None:
    """Details (the application form where the board has one), rule-based materials/deadline/
    clearance, pay, the benefits, growth and balance scores, the stability signal (from the
    posting, else company_stability's judgement of the employer; stability_from says which), whether
    the posting's full text was there to score (text_read), with a background the AI's fit
    score, LLM enrichment and, with causes (prefs mission), the AI's mission score, in place.
    Nothing more is asked of the AI about a job whose fit is too far."""
    own = [j for j in matches if j.source != "llm"]  # scan_site already filled the rest
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda j: _details(src, j, params), own))
    for j in own:
        if j.form_read:  # the board's own form: no guessing from the description
            j.materials = j.materials or ["Resume"]
        else:
            j.materials = j.materials or rule_materials(j.description)
        j.deadline = j.deadline or rule_deadline(j.description)
        j.clearance = match.clearance_status(j.description)
    for j in matches:
        j.text_read = bool(j.description.strip()) and not j.summary_only
        if not j.pays:
            j.pays = comp.parse_pay(j.description)
        j.benefits = j.benefits or benefits.score(j.description)
        j.growth = j.growth or growth.score(j.description)
        j.balance = j.balance or balance.score(j.description)
        j.stability = j.stability or stability.score(j.title, j.description, j.company)
        j.stability_from = stability.POSTING if stability.read(j.stability) else ""
    if backend is not None and background:
        llm.rate_fit(matches, background, backend)
        matches = [j for j in matches if not fit.too_far(j.fit)]
        own = [j for j in own if not fit.too_far(j.fit)]
    unsure = [j for j in matches if not stability.read(j.stability)]
    if company_stability is not None and unsure:  # the posting says nothing: ask of the company
        signal = company_stability()
        if signal is not None:
            for j in unsure:
                j.stability, j.stability_from = signal, stability.EMPLOYER
    if backend is not None and own:
        llm.enrich(own, backend)  # also settles clearance the rules left "unclear"
    if backend is not None and causes and matches:
        llm.rate_mission(matches, causes, backend)


def _company_culture(
    matches: list[Job], company: Company, backend, book: CultureBook | None = None
) -> None:
    """Give the matches whose postings showed nothing of their team and culture (0) the score
    the company's own pages show, asked at most once per company per scan and only when one
    needs it. A posting's own score always wins. With a book, a score it keeps that is still
    fresh is used instead of asking, and a new answer is kept there; a failed or unusable
    answer is never kept (it counts as 0 this scan and is asked again next scan). The book is
    best-effort: one that can't be read or written only means the AI is asked."""
    todo = [j for j in matches if not j.culture]
    if not todo:
        return
    score = None
    if book is not None:
        try:
            score = book.culture_score(company.name)
        except (OSError, ValueError):  # unreadable: ask, as with nothing kept
            score = None
    if score is None:
        careers = company.params.get("careers_url", "")
        score = llm.company_culture_answer(company.name, backend, careers)
        if score is not None and book is not None:
            try:
                book.record_culture(company.name, score)
            except (OSError, ValueError):  # not kept: asked again next scan
                pass
    for j in todo:
        j.culture = score or 0


def _copy(job: Job) -> Job:
    """job as fetched and described, with list fields of its own (merging mutates them)."""
    return replace(
        job,
        extra_locations=list(job.extra_locations),
        variants=[dict(v) for v in job.variants],
        countries=list(job.countries),
        pays=list(job.pays),
        materials=list(job.materials),
    )


def _link_problem(job: Job) -> str:
    """Why job's link can't be trusted ("" when it can). A job from a board's own listing was
    there a moment ago; one the AI found by browsing has only its link to go by. A Workday
    or Apple posting whose text the scan has read needs no check, and another request only
    brings a rate limit closer: Workday's page is an empty shell filled by the same API that
    just gave the text, and Apple's is the very page the text came from.
    One with no text from a board that lists closed postings too (_LATE_LISTS) may be closed, so
    its page must name it."""
    if job.source in ("workday", "apple") and job.description.strip():
        return ""
    closed = job.source in _LATE_LISTS and not job.description.strip()
    return link_check.problem(job, listed=job.source != "llm" and not closed)


def _promote(
    rep: Job,
    why: str,
    members: list[Job],
    src: Source | None,
    params: dict,
    backend,
    prefs: Prefs,
    res: Result,
    company_stability: Callable[[], int | None] | None = None,
    target: match.Target | None = None,
    background: str = "",
) -> Job | None:
    """rep can't be the row, for the reason why: its link doesn't open its posting, or it needs
    an active clearance or a qualification that only its details showed. Drop it,
    and make the next best member of its group (fresh copies of the postings as merged) the
    row, once its own link is checked, filled the same way and judged on its own text. The
    rest become the new row's variants.
    None when no member will do."""
    first = len(res.filtered)
    res.filtered.append((rep, why))
    others = [m for m in members if m.url != rep.url]
    for alt in _best_first(others, prefs):
        if problem := _link_problem(alt):
            res.filtered.append((alt, problem))
            others = [m for m in others if m is not alt]
            continue
        alt.category, alt.level, alt.reason = rep.category, rep.level, rep.reason
        if src is not None and src.describe and not alt.description:
            alt.description = _text(src, alt, params)  # only the best one was described
        _fill([alt], src, params, backend, prefs.mission, company_stability, background)
        needs = (
            ACTIVE_CLEARANCE if prefs.drop_active_clearance and alt.clearance == "active" else ""
        )
        if needs := needs or _unmet(alt, target):
            res.filtered.append((alt, needs))
            others = [m for m in others if m is not alt]
            continue
        if fit.too_far(alt.fit):  # the same job elsewhere: the others would be too
            res.filtered.append((alt, fit.TOO_FAR))
            res.far.append(alt)
            return None
        for m in others:
            if m is alt:
                continue
            same_title = _title_key(m) == _title_key(alt)
            if same_title and m.location and m.location != alt.location:
                if m.location not in alt.extra_locations:
                    alt.extra_locations.append(m.location)
            _fold(alt, m)
        res.replaced.update(j.url for j, _ in res.filtered[first:])
        return alt
    return None


def _level_ok(job: Job, target: match.Target | None) -> bool:
    """Whether a careers-site posting's title is at a level the search wants."""
    if target is None:
        return not excluded_level(job.title)
    return not excluded_level(job.title, target.level or "any", target.within(job.title))


def _rule_matches(cands: list[Job], target: match.Target | None) -> list[Job]:
    """The candidates the title rules alone accept, with category and level set."""
    out = []
    for j in cands:
        if target is None:
            found = (cat, "unknown") if (cat := rule_category(j.title)) else None
        else:
            found = target.rule_match(j.title)
        if found:
            j.category, j.level = found
            out.append(j)
    return out


def scan_company(
    company: Company,
    backend: llm.Chain | None,
    prefs: Prefs | None = None,
    target: match.Target | None = None,
    culture_book: CultureBook | None = None,
    background: str = "",
) -> Result:
    """Fetch, filter, merge, classify and enrich one company's postings. Without prefs nothing
    is filtered and matches rank FDE first. Without a target (the setup survey's job titles and
    level) it looks for AI/ML and forward-deployed roles at entry or mid level. culture_book
    keeps the company's culture score and job security between scans (_company_culture,
    _company_stability); without the AI it is neither read nor written.
    background is what the person has done (survey_background.for_fit): with the AI, each match
    is rated against it and one too far from it is left out."""
    prefs = prefs or Prefs()
    res = Result(company)
    try:
        src: Source | None = None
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
                target=target,
            )
            for j in jobs:
                j.company = company.name
            res.fetched = len(jobs)
            if not jobs:  # not the same as a site with no openings
                res.notes.append(NOTHING_FOUND)
            cands = [j for j in jobs if _level_ok(j, target)]
        else:
            src = registry().get(company.source)
            if src is None:
                res.error = f"unknown source '{company.source}'"
                return res
            missing = [k for k in src.required if k not in company.params]
            if missing:
                res.error = f"sources.yaml entry missing {missing}"
                return res
            queries = SEARCH_QUERIES if target is None else target.queries(SEARCH_QUERIES)
            queries = queries if src.searchable else []
            jobs = src.fetch(company.params, queries)
            res.partial = getattr(jobs, "partial", "")
            if res.partial:
                res.notes.append(res.partial)
            for j in jobs:
                j.company = company.name
            res.fetched = len(jobs)
            cands = [j for j in jobs if prefilter(j, company.ai_native, target)]
        buckets = _buckets(_keep(cands, prefs, res, target))
        if len(buckets) > MAX_CANDIDATES:
            res.notes.append(f"{len(buckets)} candidates, kept the first {MAX_CANDIDATES}")
            buckets = buckets[:MAX_CANDIDATES]
        if src is not None and src.describe:
            buckets, settled = _describe(buckets, src, company.params, prefs, res, target)
        else:
            settled = {id(m) for b in buckets for m in b}
        # Copies of every posting before merging, in case a row's clearance (known only after
        # its details) needs another member of its group to take its place.
        copies = {id(m): _copy(m) for b in buckets for m in b}
        merged: list[Job] = []
        bucket_of: dict[int, list[Job]] = {}
        for b in buckets:
            # Keep a described posting, so the row classified is one whose text we read.
            rep = _merge(b, prefs, [m for m in b if id(m) in settled] or None)
            merged.append(rep)
            bucket_of[id(rep)] = b
        members: dict[int, list[Job]] = {}
        cands = []
        for rep, grouped in _groups(merged, prefs):
            cands.append(rep)
            members[id(rep)] = [copies[id(m)] for g in grouped for m in bucket_of[id(g)]]
        res.candidates = cands

        if backend is not None:
            originals = {id(j): j.description for j in cands}
            for j in cands:  # classify on the parts that show role and level
                j.description = snippet_for_level(j.description)
            matches = llm.classify(cands, backend, target=target)
            for j in cands:
                j.description = originals[id(j)]
        else:
            matches = _rule_matches(cands, target)

        with ThreadPoolExecutor(4) as pool:
            problems = dict(zip(map(id, matches), pool.map(_link_problem, matches), strict=True))
        kind = prefs.type_of(company.name)
        judge = _company_stability(company.name, backend, culture_book, kind)
        opens = [j for j in matches if not problems[id(j)]]
        _fill(opens, src, company.params, backend, prefs.mission, judge, background)

        kept_matches = []
        for j in matches:
            why = problems[id(j)]
            if not why and prefs.drop_active_clearance and j.clearance == "active":
                why = ACTIVE_CLEARANCE
            why = why or _unmet(j, target)  # its details may hold a fuller description
            if why:
                group_members = members.get(id(j), [])
                j = _promote(
                    j, why, group_members, src, company.params, backend, prefs, res, judge, target,
                    background,
                )  # fmt: skip
                if j is None:
                    continue
            elif fit.too_far(j.fit):
                res.filtered.append((j, fit.TOO_FAR))
                res.far.append(j)
                continue
            j.pay = comp.choose(j.pays, _places_best_first(j, prefs))
            kept_matches.append(j)
        if backend is not None:
            _company_culture(kept_matches, company, backend, culture_book)
        kept_matches.sort(key=lambda j: rank.sort_key(rank.record(j), prefs))
        res.matches = kept_matches
    except Exception as e:  # noqa: BLE001 - one company failing must not stop the run
        res.error = f"{type(e).__name__}: {e}"
    return res
