"""job-pipeline command line."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import glob
import json
import logging
import os
import sqlite3
import sys
import time
import webbrowser
from collections import Counter
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from pathlib import Path

import yaml

from . import (
    accounts,
    agent,
    agent_fill,
    ai_usage,
    applicant,
    apply,
    boards,
    central_ai,
    discovery,
    edits,
    fill,
    forms,
    from_survey,
    gemini_agent,
    link_check,
    llm,
    manual,
    mission,
    onboarding,
    plans_agent,
    posting,
    previews,
    progress,
    prompts,
    rank,
    redact,
    references,
    router,
    service_tokens,
    survey_background,
    ui,
)
from . import prefs as prefs_file
from .agent_spend import AgentSpend
from .auth import cloudflare_access
from .auth import mailer as app_mailer
from .auth import users as app_users
from .companies import (
    attach_sources,
    load_sources,
    merge_checklist,
    merge_sources,
    parse_checklist,
    tick,
)
from .company_book import CompanyBook
from .db import CORRECTABLE, DBError, JobDB, JobNotFound, removed_message
from .file_lock import locked
from .match import prefilter, target_for_prefs
from .models import STATUSES, Company
from .prefs import Prefs, PrefsError
from .scan import Result, scan_company
from .sources import SEARCH_QUERIES, registry
from .xlsx_io import export, import_xlsx


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _print(msg: str) -> None:
    print(msg, flush=True)


def _prefs(args) -> Prefs:
    """The prefs for this command: --prefs, else JOB_PIPELINE_PREFS, else prefs.yaml if present."""
    return prefs_file.load(args.prefs, os.environ.get("JOB_PIPELINE_PREFS"), ROOT)


def _dry_run_line(job, prefs: Prefs) -> str:
    s = rank.summary(rank.record(job), prefs)
    form = f"form: {job.essays} essays" if job.form_read else "no form"
    effort = f"effort {s['effort']} ({', '.join(job.materials or ['Resume'])}; {form})"
    parts = [f"[{job.category}] {job.title}", s["where"], s["pay"], effort, job.url]
    return " — ".join(p for p in parts if p)


def _sources(args, required: bool = True) -> dict[str, dict]:
    """The boards a command reads: --sources, plus the own boards of the account it works for
    (CompanyBook.with_boards), whose survey folder is --survey, else the one the settings name,
    as they do in a run the ui starts and with --account. A missing --sources file is an error
    only when required."""
    path = Path(args.sources)
    if required and not path.exists():
        raise FileNotFoundError(f"no company sources file at {path}")
    shared = boards.read_sources(path)
    folder = getattr(args, "survey", None) or os.environ.get(apply.SURVEY_VAR, "").strip()
    return CompanyBook(Path(folder)).with_boards(shared) if folder else shared


def _survey_target(folder: str | None):
    """The job titles (with the variants an AI drafted for them) and level a --survey folder's
    answers ask for; None without --survey or before any title is answered (the scan then
    looks for the AI/ML roles)."""
    if not folder:
        return None
    store = onboarding.Onboarding(Path(folder))
    target = onboarding.target_for_answers(store.answers(), store.title_variants())
    if target is None:
        _print(f"No job titles in the setup survey at {folder} yet: scanning for AI/ML roles.")
    return target


def _survey_companies(folder: str, sources: dict[str, dict]) -> list[Company]:
    """The companies a --survey folder's answers kept ticked, each under its sources.yaml name
    when it has one, as the survey's pull saves them."""
    on_file = {name.lower(): name for name in sources}
    picked = onboarding.Onboarding(Path(folder)).selected_companies()
    names = {on_file.get(n.lower(), n): None for n in picked}  # in order, once each
    return [Company(name) for name in names]


def _background(args) -> str:
    """What the person has done, to rate jobs' fit by: from the --survey folder's answers (or
    an --account's), "" without one."""
    folder = getattr(args, "survey", None) or os.environ.get(apply.SURVEY_VAR, "").strip()
    return survey_background.for_fit(Path(folder), llm.FIT_BACKGROUND) if folder else ""


def _culture_book(args) -> CompanyBook:
    """Where a scan keeps each company's culture score and job security between scans: the
    --survey folder's companies.json, as the ui's Companies tab keeps that account's
    companies, else the same file in the runs folder, beside the AI ledger CLI scans also keep
    there."""
    return CompanyBook(Path(args.survey) if args.survey else _runs_root())


def cmd_scan(args) -> int:
    prefs = _prefs(args)  # once, here on the main thread, before anything is written
    try:
        target = _survey_target(args.survey)
    except onboarding.OnboardingError as e:
        _print(f"error: {e}")
        return 2
    if target is None and not args.survey:
        # prefs.yaml's own titles and level (any occupation, as `prefs from-survey` writes
        # them); neither: today's AI/ML search. A level alone keeps that search at the level.
        target = target_for_prefs(prefs)
    if target is not None and target.titles:  # matches rank by the titles, in their order
        prefs = replace(prefs, titles=target.titles)
    # The role the summary calls out: the survey's first title, else forward-deployed (FDE).
    titles = target.titles if target is not None else ()
    lead = titles[0] if titles else "FDE"
    if args.survey_companies:
        if not args.survey:
            _print("error: --survey-companies needs --survey (the survey's folder)")
            return 2
        sources = _sources(args)
        companies = _survey_companies(args.survey, sources)
        if not companies:
            _print(
                f"No companies picked in the setup survey at {args.survey} yet: "
                "pick them in Setup first."
            )
            return 2
        args.no_tick = True  # they came from the survey, not the checklist
        unlisted = "Not among the setup survey's companies"
    else:
        companies = parse_checklist(Path(args.companies).read_text(encoding="utf-8"))
        if not companies:
            _print(f"No '- [ ] Company' items found in {args.companies}")
            return 2
        sources = _sources(args)
        unlisted = "Not in the checklist"
    missing = attach_sources(companies, sources)

    chosen = companies
    if args.only:
        wanted = {n.lower() for n in args.only}
        chosen = [c for c in companies if c.name.lower() in wanted]
        unknown = wanted - {c.name.lower() for c in chosen}
        if unknown:
            _print(f"{unlisted}: {', '.join(sorted(unknown))}")
            return 2
    elif not args.rescan:
        chosen = [c for c in chosen if not c.checked]
    if args.category:
        chosen = [c for c in chosen if args.category.lower() in c.category.lower()]
    skipped = [c.name for c in chosen if c.name in missing]
    off = [c.name for c in chosen if c.source == "none"]
    outcomes = ScanOutcomes(args.summary, [c.name for c in chosen])
    for c in chosen:
        if c.name in missing or c.source == "none":
            outcomes.skipped(c)
    chosen = [c for c in chosen if c.name not in missing and c.source != "none"]
    if skipped:
        _print(f"No sources.yaml entry (skipped): {', '.join(skipped)}")
    if off:
        _print(f"source: none in sources.yaml (skipped): {', '.join(off)}")
    if not chosen:
        if args.survey_companies:
            _print("Nothing to scan: none of the survey's companies has a job board on file yet.")
        else:
            _print("Nothing to scan (all ticked? use --rescan or --only).")
        outcomes.write()
        return 0

    backend = None if args.llm == "none" else router.backend_for(args.llm, args.model, _ai_ledger())
    today = date.today().isoformat()
    run_dir = _runs_root() / today
    run_dir.mkdir(parents=True, exist_ok=True)

    db = None if args.dry_run else _open_db(args, backup=True)
    culture_book = _culture_book(args)
    background = _background(args) if backend is not None else ""
    # Only a scan of the survey's list checks it again before saving: the ui may have removed a
    # company since this process read it.
    saving = (
        culture_book.saving if args.survey_companies else lambda name: contextlib.nullcontext(True)
    )
    _print(f"Scanning {len(chosen)} companies with LLM={args.llm} ...")
    totals = {"companies": 0, "errors": 0, "matches": 0, "added": 0, "removed": 0}
    updated: list[int] = []
    filtered: Counter[str] = Counter()
    all_results: list[Result] = []
    try:
        with ThreadPoolExecutor(args.workers) as pool:
            futures = {
                pool.submit(
                    scan_company,
                    c,
                    backend,
                    prefs,
                    target=target,
                    culture_book=culture_book,
                    background=background,
                ): c
                for c in chosen
            }
            for fut in as_completed(futures):
                res = fut.result()
                all_results.append(res)
                c = res.company
                totals["companies"] += 1
                _write_report(run_dir, res)
                if res.error:
                    totals["errors"] += 1
                    outcomes.failed(c, res.error)
                    _print(f"  ✗ {c.name}: {res.error}")
                    continue
                totals["matches"] += len(res.matches)
                filtered.update(reason for _, reason in res.filtered)
                leads = sum(1 for j in res.matches if _is_lead(j, lead))
                _print(
                    f"  ✓ {c.name}: {res.fetched} postings, {len(res.candidates)} candidates, "
                    f"{len(res.matches)} matches"
                    + (f" ({leads} {lead})" if leads else "")
                    + (f", {len(res.filtered)} filtered" if res.filtered else "")
                    + (f" [{'; '.join(res.notes)}]" if res.notes else "")
                )
                if db is None:
                    outcomes.done(c, len(res.matches), res.link_left_out(), notes=res.notes)
                    for j in res.matches:
                        _print(f"      {_dry_run_line(j, prefs)}")
                    continue
                try:
                    with saving(c.name) as listed:
                        if listed:
                            added = db.add([*res.matches, *res.far], today)
                except (DBError, onboarding.OnboardingError, TimeoutError) as e:
                    # e.g. locked: report it, keep scanning, don't tick
                    totals["errors"] += 1
                    outcomes.failed(c, f"matches not saved: {e}")
                    _print(f"  ✗ {c.name}: matches not saved: {e}")
                    continue
                if not listed:  # removed while it was scanned: as if it hadn't been picked
                    totals["matches"] -= len(res.matches)
                    all_results.pop()
                    _print(f"  - {c.name}: no longer on the list, nothing saved")
                    continue
                totals["added"] += added.added
                totals["removed"] += added.removed
                updated.extend(added.updated)
                outcomes.done(
                    c, len(res.matches), res.link_left_out(), added.was_removed, res.notes
                )
                if not args.no_tick and not res.partial:  # the next run reads the rest
                    try:
                        tick(Path(args.companies), c.name)
                    except OSError as e:  # e.g. locked: its jobs are saved, so keep scanning
                        _print(f"warning: can't tick {c.name} in {args.companies}: {e}")
    finally:
        if db is not None:
            db.close()
        outcomes.write()

    changed = (
        f", {len(updated)} existing jobs updated ({', '.join(f'#{i}' for i in updated)})"
        if updated
        else ""
    )
    if totals["removed"]:  # postings of jobs you removed: a scan never adds them again
        n = totals["removed"]
        changed += f", {n} removed job{'' if n == 1 else 's'} left out"
    _print(
        f"\nDone: {totals['companies']} companies, {totals['matches']} matches, "
        f"{totals['added']} new jobs{changed}, {totals['errors']} errors. Reports: {run_dir}"
    )
    if filtered:
        reasons = ", ".join(f"{n} {reason}" for reason, n in filtered.most_common())
        _print(f"Filtered out {filtered.total()}: {reasons}")
    if backend is not None:
        _print(f"LLM usage: {backend.usage()}")
    leads = [j for r in all_results for j in r.matches if _is_lead(j, lead)]
    if leads:
        _print(f"\n{lead if titles else 'Forward-deployed'} roles:")
        for j in leads:
            _print(f"  {j.company}: {j.title} — {j.location} — {j.url}")
    return 0 if totals["errors"] == 0 else 1


class ScanOutcomes:
    """How each company of a scan went, for --summary: a JSON file of each one's outcome in
    the order they were chosen (name, state: "done" | "skipped" | "failed", jobs, message, as
    onboarding.outcome gives a pull's, without server paths, and left_out: the jobs a done
    scan left out for their link, scan.Result.link_left_out, and was_removed: the ids of the
    jobs it matched but skipped because the person removed them, db.AddResult.was_removed) and
    how many companies were scanned, skipped and failed. Nothing is written without a path."""

    def __init__(self, path: str | None, names: list[str]):
        self._path = Path(path) if path else None
        self._order = list(names)
        self._found: dict[str, dict] = {}

    def _keep(
        self,
        company: Company,
        state: str,
        jobs: int | None,
        message: str,
        left_out: list[dict] | None = None,
        was_removed: list[int] | None = None,
    ) -> None:
        self._found[company.name] = {
            "name": company.name,
            "state": state,
            "jobs": jobs,
            "source": (company.source or None) if state != "skipped" else None,
            "message": redact.paths(message),
            "left_out": onboarding.left_out(left_out or []),
            "was_removed": onboarding.was_removed(was_removed),
        }

    def done(
        self,
        company: Company,
        jobs: int,
        left_out: list[dict] | None = None,
        was_removed: list[int] | None = None,
        notes: Iterable[str] = (),
    ) -> None:
        message = onboarding.scan_message(jobs, notes)
        self._keep(company, "done", jobs, message, left_out, was_removed)

    def skipped(self, company: Company) -> None:
        self._keep(company, "skipped", None, "no job board on file yet")

    def failed(self, company: Company, error: str) -> None:
        self._keep(company, "failed", None, str(error) or "the scan failed")

    def write(self) -> None:
        if self._path is None:
            return
        companies = [self._found[n] for n in self._order if n in self._found]
        states = Counter(c["state"] for c in companies)
        summary = {
            "scanned": states["done"],
            "skipped": states["skipped"],
            "failed": states["failed"],
            "companies": companies,
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(summary, indent=1), encoding="utf-8")


def _is_lead(job, lead: str) -> bool:
    """Whether a match is of the role the scan summary calls out (any case)."""
    return " ".join(job.category.split()).lower() == " ".join(lead.split()).lower()


def _write_report(run_dir: Path, res: Result) -> None:
    safe = "".join(ch if ch.isalnum() else "-" for ch in res.company.name).strip("-")
    filtered = {id(j) for j, _ in res.filtered}
    data = {
        "company": res.company.name,
        "source": res.company.source,
        "fetched": res.fetched,
        "error": res.error,
        "notes": res.notes,
        "matches": [asdict(j) | {"description": j.description[:500]} for j in res.matches],
        "filtered": [
            {
                "title": j.title,
                "location": j.location,
                "extra_locations": j.extra_locations,
                "reason": reason,
                "url": j.url,
            }
            for j, reason in res.filtered
        ],
        "rejected": [
            {
                "title": j.title,
                "location": j.location,
                "level": j.level,
                "reason": j.reason,
                "url": j.url,
            }
            for j in res.candidates
            if j not in res.matches and id(j) not in filtered  # listed under "filtered"
        ],
    }
    (run_dir / f"{safe}.json").write_text(json.dumps(data, indent=1), encoding="utf-8")


def cmd_probe(args) -> int:
    src = registry().get(args.source)
    if src is None:
        _print(f"Unknown source '{args.source}'. Known: {', '.join(registry())}")
        return 2
    params = dict(kv.split("=", 1) for kv in args.params)
    missing = [k for k in src.required if k not in params]
    if missing:
        _print(f"{args.source} needs: {', '.join(src.required)}")
        return 2
    queries = [args.query] if args.query else (SEARCH_QUERIES[:3] if src.searchable else [])
    try:
        jobs = src.fetch(params, queries)
    except Exception as e:  # noqa: BLE001
        _print(f"FAIL {type(e).__name__}: {e}")
        return 1
    cands = [j for j in jobs if prefilter(j, ai_native=False)]
    _print(f"OK {len(jobs)} postings, {len(cands)} pass the AI/ML title filter")
    for j in (cands or jobs)[:10]:
        _print(f"  {j.title} — {j.location} — {j.url}")
    if src.details and (cands or jobs):
        _probe_form(src, (cands or jobs)[0], params)
    return 0


def _probe_form(src, job, params: dict) -> None:
    """Run the detail lookup on one posting and show what its application form asks for."""
    try:
        src.details(job, params)
    except Exception as e:  # noqa: BLE001
        _print(f"Form: FAIL {type(e).__name__}: {e}")
        return
    if job.form_read:
        materials = ", ".join(job.materials) or "no documents"
        _print(f"Form for {job.title}: {materials}; {job.essays} required essay(s)")
    else:
        _print(f"Form for {job.title}: not read (the description is used instead)")


def cmd_check(args) -> int:
    companies = parse_checklist(Path(args.companies).read_text(encoding="utf-8"))
    sources = load_sources(Path(args.sources))
    missing = attach_sources(companies, sources)
    reg = registry()
    bad = 0
    for c in companies:
        if c.name in missing:
            _print(f"  missing  {c.name}")
            bad += 1
        elif c.source == "none":
            _print(f"  skipped  {c.name} (source: none)")
        elif c.source != "llm" and c.source not in reg:
            _print(f"  bad-src  {c.name}: {c.source}")
            bad += 1
        elif c.source == "llm" and "careers_url" not in c.params:
            _print(f"  no-url   {c.name}")
            bad += 1
    by_src: dict[str, int] = {}
    for c in companies:
        by_src[c.source or "?"] = by_src.get(c.source or "?", 0) + 1
    _print(f"{len(companies)} companies; sources: {by_src}; problems: {bad}")
    return 1 if bad else 0


def cmd_check_prompts(args) -> int:
    """Compare each bundled prompt with the same-named one in your prompts folder, so the
    bundled fallbacks don't fall out of step with your prompt library (or the reverse)."""
    folder = Path(args.prompts_dir).expanduser() if args.prompts_dir else prompts.prompts_dir(ROOT)
    if folder is None:
        _print("error: no prompts folder set (JOB_PIPELINE_PROMPTS_DIR or PROMPTS_DIR)")
        return 2
    try:
        results = prompts.compare_bundled(folder)
    except prompts.PromptError as e:
        _print(f"error: {e}")
        return 2
    for r in results:
        _print(f"  {r.state:<15} {r.name}" + (f": {r.detail}" if r.detail else ""))
        if args.diff and r.state == "differs":
            _print(prompts.bundled_diff(r).rstrip("\n"))
    same = sum(r.state == "same" for r in results)
    adapted = sum(r.state == "adapted" for r in results)
    bad = sum(not r.ok for r in results)
    counts = [f"{same} the same"] + ([f"{adapted} adapted"] if adapted else [])
    _print(
        f"{len(results)} bundled prompts against {folder}: {', '.join(counts)}, {bad} out of step"
    )
    return 1 if bad else 0


def find_root(start: Path) -> Path:
    """The job-pipeline project folder at or above start (where .env, jobs.db and runs/ live);
    start itself when it isn't inside one."""
    for d in (start, *start.parents):
        py = d / "pyproject.toml"
        if py.is_file() and 'name = "job-pipeline"' in py.read_text(encoding="utf-8"):
            return d
    return start


ROOT = find_root(Path.cwd())
DB_TIMEOUT = 30.0  # seconds to wait for another program's write lock


def _db_path(args) -> Path:
    """--db (relative to the current folder), else JOB_PIPELINE_DB from the environment or .env
    (relative to the project), else jobs.db in the project."""
    if args.db:
        return Path(args.db)
    env = os.environ.get("JOB_PIPELINE_DB")
    return ROOT / env if env else ROOT / "jobs.db"  # an absolute env path wins over ROOT


SOURCES_VAR = "JOB_PIPELINE_SOURCES"
COMPANIES_VAR = "JOB_PIPELINE_COMPANIES"
DATA_FILES = {SOURCES_VAR: "sources.yaml", COMPANIES_VAR: "companies.md"}


def _env_file(var: str) -> Path | None:
    """The file var names, relative to the project unless absolute; None when it is unset."""
    value = (os.environ.get(var) or "").strip()
    return ROOT / Path(value).expanduser() if value else None


def _data_default(var: str) -> str:
    """The default for --sources or --companies: var from the environment or .env, else the
    file's own name in the current folder."""
    path = _env_file(var)
    return str(path) if path else DATA_FILES[var]


def _merge_data_file(var: str, target: Path, seed: Path) -> None:
    """Add the companies the project's copy has and target lacks to target, keeping everything
    target has (its comments, the boards Setup found, its ticks and its own mappings). Most
    starts find nothing to add and only read. One that does reads and merges again under the
    file's lock, so a board another process saves meanwhile (boards.Finder) is kept."""

    def merge() -> tuple[bool, str, list[str], list[str]]:
        text, repo = target.read_text(encoding="utf-8"), seed.read_text(encoding="utf-8")
        if var == SOURCES_VAR:
            merged, added, conflicts = merge_sources(text, repo)
        else:
            (merged, added), conflicts = merge_checklist(text, repo), []
        return merged != text, merged, added, conflicts

    try:
        changed, merged, added, conflicts = merge()
        if changed:
            with locked(target):
                changed, merged, added, conflicts = merge()
                if changed:
                    boards.write_file(target, merged)
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError) as e:
        _print(f"warning: can't merge {seed} into {target} ({var}): {e}")
        return
    if added:
        _print(f"Added or updated {', '.join(added)} in {target} from {seed} ({var})")
    if conflicts:
        _print(f"Kept {target}'s own mapping for {', '.join(conflicts)}, which {seed} maps "
               f"differently ({var})")  # fmt: skip


def _seed_data_files() -> None:
    """Copy the project's sources.yaml and companies.md to where JOB_PIPELINE_SOURCES and
    JOB_PIPELINE_COMPANIES point (the hosted app's data volume) when no copy is there yet. An
    existing copy, with the boards Setup found since, is never overwritten: the companies the
    project's copy has and it lacks are added to it instead (`_merge_data_file`)."""
    for var, name in DATA_FILES.items():
        target, seed = _env_file(var), ROOT / name
        if target is None or not seed.is_file():
            continue
        if target.exists():
            if target.resolve() != seed.resolve():
                _merge_data_file(var, target, seed)
            continue
        try:
            data = seed.read_bytes()
            target.parent.mkdir(parents=True, exist_ok=True)
            f = target.open("xb")  # x: another process's copy wins, never replaced
        except FileExistsError:
            continue
        except OSError as e:
            _print(f"warning: can't copy {seed} to {target} ({var}): {e}")
            continue
        try:
            with f:
                f.write(data)
        except OSError as e:  # a half-written copy would never be replaced: take it away
            target.unlink(missing_ok=True)
            _print(f"warning: can't copy {seed} to {target} ({var}): {e}")
            continue
        _print(f"Copied {seed} to {target} ({var})")


def _runs_root() -> Path:
    """Run logs and database backups: JOB_PIPELINE_RUNS (relative to the project unless absolute),
    else runs/ in the project."""
    value = (os.environ.get("JOB_PIPELINE_RUNS") or "").strip()
    return ROOT / Path(value).expanduser() if value else ROOT / "runs"


def _browser_forms_dir(runs: Path) -> Path:
    """Where the review's browser reads of application forms are kept (ui.BrowserForms)."""
    return runs / "forms"


def _ai_ledger() -> Path:
    """The AI spend and pause ledger every run of this server shares: JOB_PIPELINE_AI_LEDGER
    (relative to the project unless absolute), else ai-usage.jsonl in the runs folder. The ui
    passes it on to the runs it starts, whose own runs folders are per account."""
    value = (os.environ.get(AI_LEDGER_VAR) or "").strip()
    return ROOT / Path(value).expanduser() if value else _runs_root() / _LEDGER_FILE


def postings_folder() -> Path:
    """Where postings read a page at a time are kept between scans (posting_cache), for every
    account: JOB_PIPELINE_POSTINGS (relative to the project unless absolute), else postings/ in
    the runs folder. Runs for an account are passed it, as theirs is the account's own."""
    value = (os.environ.get(POSTINGS_VAR) or "").strip()
    return ROOT / Path(value).expanduser() if value else _runs_root() / "postings"


def _server_shared() -> dict[str, str]:
    """For a run pointed at one account's files: the files of the server's every run shares."""
    return {AI_LEDGER_VAR: str(_ai_ledger()), POSTINGS_VAR: str(postings_folder())}


POSTINGS_VAR = "JOB_PIPELINE_POSTINGS"
AI_LEDGER_VAR = "JOB_PIPELINE_AI_LEDGER"
_LEDGER_FILE = "ai-usage.jsonl"  # in a runs folder, the server's or an account's own


def _open_db(args, backup: bool = False, create: bool = True) -> JobDB:
    """Open the job database; with backup, copy it to runs/<today>/backup before writing."""
    backup_dir = _runs_root() / date.today().isoformat() / "backup" if backup else None
    return JobDB(_db_path(args), backup_dir=backup_dir, create=create, timeout=DB_TIMEOUT)


def _fmt(r: dict, prefs: Prefs | None = None, similar: int | None = None) -> str:
    """One job line; with prefs it also shows where (place and tier) and pay."""
    parts = [f"[{r['category'] or '-'}] {r['title']}", r["company"]]
    if prefs is not None:
        s = rank.summary(r, prefs)
        parts += [s["where"], s["pay"]]
    parts.append(r["url"] or "(no link)")
    line = f"{r['id']:>5}  {r['status']:<12} " + " — ".join(p for p in parts if p)
    if similar:
        line += f" · similar to #{similar}"
    if r["submitted"]:
        line += f" · submitted {r['submitted']}"
    if r.get("packet"):  # the folder `job-pipeline apply` built, inside the applications folder
        line += f" · packet {r['packet']}"
    if r.get("ai_rule"):  # apply found a rule on applicants using AI; --top passes over it
        line += " · AI rule"
    if r.get("removed"):  # you removed it (list --removed): scans leave it out
        line += f" · removed {r['removed']}"
    return line


def _ranked(args, prefs: Prefs) -> list[dict]:
    """The matching rows best first, at most --max-per-company per company."""
    with _open_db(args, create=False) as db:
        rows = db.list(
            company=args.company,
            category=args.category,
            status=args.status,
            removed=getattr(args, "removed", False),
        )
    return rank.rank_rows(rows, prefs, args.max_per_company)


def _ordered(ranked: list[dict], args) -> list[dict]:
    """Apply --order (rank or yours) to already-ranked rows."""
    return rank.in_your_order(ranked) if args.order == "yours" else ranked


def cmd_list(args) -> int:
    prefs = _prefs(args)
    ranked = _ranked(args, prefs)
    marks = rank.similar_to(ranked)
    rows = _ordered(ranked, args)
    for r in rows:
        _print(_fmt(r, prefs, marks.get(r["id"])))
    _print(f"{len(rows)} jobs")
    return 0


def cmd_check_links(args) -> int:
    """Check again that each saved job's link opens its posting, and list the ones that don't.
    Nothing is removed: `remove` takes away the ones you choose. Jobs you've started on are
    left alone."""
    with _open_db(args, create=False) as db:
        rows = [r for r in db.list(company=args.company) if link_check.checkable(r)]
    sources = _sources(args, required=False)
    _print(f"Checking the links of {len(rows)} saved jobs (ones you've started on are skipped)")

    def say(c: link_check.Checked) -> None:
        if c.problem:
            _print(f"  {'x' if c.dead else '?'} #{c.id} {c.company}: {c.title}: {c.problem}")
            _print(f"      {c.url}")

    checked = link_check.check_saved(rows, sources, done=say)
    dead = [c.id for c in checked if c.dead]
    unchecked = sum(1 for c in checked if c.problem and not c.dead)
    fine = len(checked) - len(dead) - unchecked
    _print(
        f"{len(dead)} with a dead link, {unchecked} couldn't be checked, {fine} open their postings"
    )
    if dead:
        ids = " ".join(str(i) for i in dead)
        _print(
            f"Remove the ones you don't want, e.g. `job-pipeline remove {ids}` (`restore` undoes)"
        )
    return 0


def cmd_rerate_mission(args) -> int:
    """Rate stored jobs' fit with the causes in prefs `mission` again where their score was
    judged against other causes, without a scan. Jobs whose score you corrected, or that you
    removed or have started on, are left alone."""
    causes = _prefs(args).mission
    if not causes.strip():
        _print("No causes to rate against: name them as `mission` in prefs.yaml first.")
        return 2
    if args.llm.strip().lower() == "none":
        _print("error: rerate-mission needs AI; drop --llm none")
        return 2
    backend = router.backend_for(args.llm, args.model, _ai_ledger())
    out = mission.rerate(
        lambda: _open_db(args, backup=True, create=False),
        causes,
        lambda jobs, against: llm.rate_mission(jobs, against, backend),
        apply.applications_root(ROOT),
    )
    if not out.stale:
        _print("Every job is already rated against these causes.")
        return 0
    left = out.stale - out.rated
    _print(
        f"Rated {out.rated} of {out.stale} jobs again"
        + (f"; {left} kept the old score (run this again to retry)" if left else "")
    )
    _print(f"LLM usage: {backend.usage()}")
    return 1 if left else 0


def _unmark_names(values: list[str] | None) -> list[str]:
    """The fields `update --unmark` names (repeatable, comma-separated, learned-via spelling
    allowed), in order without repeats. ValueError names any that `edited` can't hold."""
    names = [n.strip().lower().replace("-", "_") for v in values or () for n in v.split(",")]
    bad = [n or "''" for n in names if n not in CORRECTABLE]
    if bad:
        raise ValueError(f"can't un-mark {', '.join(bad)}: only {', '.join(sorted(CORRECTABLE))}")
    return list(dict.fromkeys(names))


def cmd_update(args) -> int:
    fields = {k: getattr(args, k) for k in edits.FIELDS if getattr(args, k) is not None}
    try:
        unmark = _unmark_names(args.unmark)
    except ValueError as e:
        _print(f"error: {e}")
        return 2
    if not fields and not unmark:
        _print(
            "Nothing to change: pass a field to set, e.g. --status, or --unmark; "
            "see `update --help`"
        )
        return 2
    both = [k for k in unmark if k in fields]
    if both:
        _print(f"error: can't both set and un-mark {', '.join(both)} in one command")
        return 2
    with _open_db(args, backup=True, create=False) as db:
        try:
            if fields:
                # Marking it applied records when, unless you gave the date (or '' to clear it).
                db.edit(args.id, date.today().isoformat(), **fields)
            if unmark:  # every name is checked above, so this can't fail after the edit saved
                db.unmark_edited(args.id, *unmark)
        except JobNotFound as e:
            _print(f"error: {e}")
            return 1
        row = db.get(args.id)
    _print(_fmt(row))
    if unmark:
        _print(f"Scans can update {', '.join(unmark)} on #{args.id} again")
    return 0


def cmd_remove(args) -> int:
    """Remove jobs: they leave list, export and the ui, and a scan never adds them again."""
    return _remove_or_restore(args, restore=False)


def cmd_restore(args) -> int:
    """Put removed jobs back (see `list --removed`)."""
    return _remove_or_restore(args, restore=True)


def _remove_or_restore(args, restore: bool) -> int:
    ids = list(dict.fromkeys(args.ids))
    with _open_db(args, backup=True, create=False) as db:
        try:
            for job_id in ids:  # every id is checked first: a missing one changes nothing
                db.get(job_id)
        except JobNotFound as e:
            _print(f"error: {e}")
            return 1
        today = date.today().isoformat()
        for job_id in ids:
            if restore:
                db.restore(job_id)
            else:
                db.remove(job_id, today)
    which = ", ".join(f"#{i}" for i in ids)
    if restore:
        _print(f"Restored {which}")
    else:
        them = "it" if len(ids) == 1 else "them"
        _print(f"Removed {which}: a scan won't add {them} again (`restore` puts {them} back)")
    return 0


def cmd_export(args) -> int:
    prefs = _prefs(args)
    n = export(_ordered(_ranked(args, prefs), args), Path(args.file), prefs)
    _print(f"Exported {n} jobs to {args.file}")
    return 0


def cmd_import_xlsx(args) -> int:
    """One-time move of the old Excel job log into the database."""
    workbook = Path(args.file)
    if not workbook.is_file():
        raise DBError(f"Workbook not found: {workbook}")
    with _open_db(args, backup=True) as db:
        result = import_xlsx(workbook, db, delete=args.delete)
    _print(
        f"{result.rows} rows read, {result.added} added, {result.merged} existing jobs updated "
        f"in {db.path}"
    )
    if result.removed:
        ids = " ".join(str(i) for i in result.removed)
        _print(
            f"{len(result.removed)} left out because you removed those jobs "
            f"(`job-pipeline restore {ids}` puts them back)"
        )
    for c in result.corrected:
        _print(c)
    for w in result.warnings:
        _print(f"warning: {w}")
    if result.deleted:
        _print(f"Deleted {args.file}")
    return 0


def cmd_build_commute(args) -> int:
    """Draft the commute tier table around --home with a web-browsing LLM, into the prefs file."""
    if args.llm.strip().lower() == "none":
        raise llm.LLMError(
            "build-commute looks up drive times on the web; use --llm auto, copilot or claude"
        )
    chain = router.backend_for(args.llm, args.model, _ai_ledger())
    path, _ = prefs_file.resolve_prefs_path(args.prefs, os.environ.get("JOB_PIPELINE_PREFS"), ROOT)
    if path.exists() and not args.force:  # refuse before a slow web-browsing call
        try:
            existing = prefs_file.load_prefs(path)
        except PrefsError:
            existing = None  # dump_commute below gives the precise error
        if existing is not None and existing.commute:
            raise PrefsError(f"{path.name} already has a commute table; use --force to replace it")
    tiers = llm.draft_commute(args.home, chain)
    prefs_file.dump_commute(path, args.home.strip(), tiers, args.force)
    sizes = ", ".join(f"{name}: {len(places)}" for name, places in tiers.items())
    _print(f"Commute tiers around {args.home.strip()} ({sizes}) written to {path}")
    _print(f"LLM usage: {chain.usage()}")
    return 0


def _survey_files(args) -> tuple[Path, Path, Path]:
    """The survey folder, prefs file and applicant profile `prefs from-survey` works on: an
    existing account's own (--account, which main has already checked), else --survey with
    the usual prefs file and applicant profile, or the --prefs and --applicant given."""
    if args.account:
        paths = accounts.existing(onboarding.profiles_folder(ROOT), args.account)
        return paths.onboarding, paths.prefs, paths.applicant
    folder = Path(args.survey).expanduser()
    prefs, _ = prefs_file.resolve_prefs_path(None, os.environ.get("JOB_PIPELINE_PREFS"), ROOT)
    person = applicant.profile_path(ROOT)
    if args.prefs:
        prefs = Path(args.prefs).expanduser()
    if args.applicant:
        person = Path(args.applicant).expanduser()
    return folder, prefs, person


def cmd_from_survey(args) -> int:
    """Fill the prefs file and applicant profile from the setup survey's answers, holding any
    file whose own values differ unless --force."""
    folder, prefs, person = _survey_files(args)
    store = onboarding.Onboarding(folder)
    if not store.path.exists():
        raise FileNotFoundError(f"no survey answers in {folder}: answer the setup survey first")
    if (upcoming := onboarding.next_step(store.answers())) is not None:
        _print(f"The survey isn't finished (next: {onboarding.step(upcoming)['label']}): "
               "using the answers so far")  # fmt: skip
    result = from_survey.sync(store, prefs, person, force=args.force, dry_run=args.dry_run)
    for path in (prefs, person):
        mine = [c for c in result.changes if c.path == path]
        if not mine:
            continue
        if path in result.written:
            verb = "Changed"
        elif path in result.held:
            verb = "Not changed, its own values differ:"
        else:
            verb = "Would change"
        _print(f"{verb} {path}")
        for c in mine:
            flag = "  (replaces your value)" if c.conflict else ""
            _print(f"  {c.key}: {from_survey.shown(c.old)} -> {from_survey.shown(c.new)}{flag}")
    for note in result.notes:
        _print(note)
    if not result.changes:
        _print(f"{prefs.name} and {person.name} already match the survey")
    if result.unused:
        _print(f"Not used to rank jobs yet: {', '.join(result.unused)} (kept in the survey)")
    if result.held:
        _print("Re-run with --force to replace those values with the survey's")
        return 1
    return 0


def _private_roots(args) -> tuple[Path, ...]:
    """What this command's agent shell must not read: apply.private_roots, plus the database
    and prefs its --db and --prefs name."""
    named: list[Path] = []
    if getattr(args, "db", None):
        named += apply.database_files(_db_path(args))
    if getattr(args, "prefs", None):
        named.append(Path(args.prefs).expanduser())
    return tuple(dict.fromkeys((*apply.private_roots(ROOT), *named)))


def _server_private() -> dict[str, str]:
    """For a run pointed at one account's files: the server's own private_roots, which that
    run's JOB_PIPELINE_DB and the rest no longer name, kept from its agent's shell."""
    return {apply.PRIVATE_VAR: os.pathsep.join(str(p) for p in apply.private_roots(ROOT))}


def _apply_setup(args, prefs: Prefs, spec: agent.AgentSpec) -> dict:
    """apply.build's keyword arguments, the same for every job (and apply.revise's). With
    --progress (a run the ui started), the build reports to that folder and asks there."""
    resume_dir = apply.resume_root(ROOT)
    folder = getattr(args, "progress", None)
    return {
        "prefs": prefs,
        "applications": apply.applications_root(ROOT),
        "resume_dir": resume_dir,
        "survey": apply.survey_source(resume_dir),
        "references": apply.saved_references(),
        "person": apply.applicant_name(ROOT),
        "prompts_dir": prompts.prompts_dir(ROOT),
        # on the account's own key, the agent's spend goes in its ledger, toward its cap
        "runner": apply.Runner(_private_roots(args), AgentSpend.for_run(_ai_ledger())),
        "opts": apply.Options(
            spec,
            interactive=getattr(args, "interactive", False),
            optional_letters=getattr(args, "optional_letters", False),
            force=getattr(args, "force", False),
            essays=getattr(args, "essays", False),
            essays_only=getattr(args, "essays_only", False),
            rebuild=getattr(args, "rebuild", False),
            resume_links=apply.resume_links(),
            agent_fill=getattr(args, "agent_fill", False),
            # --agent-fill's form read during the build: the fill step's browser and profile
            browser_channel=os.environ.get("JOB_PIPELINE_BROWSER") or None,
            browser_profile=fill.profile_dir(ROOT),
            browser_forms=_browser_forms_dir(_runs_root()),
            timeout=args.timeout * 60,
            progress=progress.FileProgress(Path(folder)) if folder else None,
        ),
    }


def _over_cap(setup: dict) -> str:
    """Why no job may start now: the account's own key is over its spending cap, which its
    agent's spend counts toward (agent_spend); "" when it isn't, or the run isn't on it."""
    spend = getattr(setup["runner"], "spend", None)
    return spend.blocked() if spend is not None else ""


def _undo_revision(args) -> int:
    """`revise --undo`: apply.undo on one piece of a built packet, which needs no agent."""
    with _open_db(args, create=False) as db:
        try:
            row = db.get(args.id)
        except JobNotFound as e:
            _print(f"error: {e}")
            return 1
    out = apply.undo(row, args.piece, applications=apply.applications_root(ROOT))
    if out.status != "undone":
        _print(f"  ✗ {_label(row)}: {out.message}")
        return 1
    _print(f"Put back the earlier {apply.REVISABLE[args.piece]} of {_label(row)}")
    for flag in out.flags:
        _print(f"  - {flag}")
    return 0


def cmd_revise(args) -> int:
    """Change one piece of a built packet (resume, cover letter, essay answers or references) as
    asked, or with --add write one it lacks that the application form asks for: what the page's
    review starts. With --undo, put back the version its last change replaced."""
    if args.undo:
        if args.add or args.request:
            _print("--undo goes on its own: leave out --request and --add")
            return 2
        return _undo_revision(args)
    if not args.add and not (args.request or "").strip():
        _print(
            "Say what to change with --request, write a missing piece with --add, or put back "
            "the last version with --undo"
        )
        return 2
    spec = agent.parse(args.llm, args.model)
    setup = _apply_setup(args, _prefs(args), spec)
    if setup["survey"] is None and not setup["resume_dir"].is_dir():
        _print(f"error: {_no_resume(setup['resume_dir'])}")
        return 2
    with _open_db(args, create=False) as db:
        try:
            row = db.get(args.id)
        except JobNotFound as e:
            _print(f"error: {e}")
            return 1
        if why := _over_cap(setup):
            if setup["opts"].progress is not None:
                setup["opts"].progress.finished(row["id"], "failed", why)
            _print(f"  ✗ {_label(row)}: {why}")
            return 1
        try:
            with agent.hangup_interrupts():
                if args.add:
                    out = apply.add(db, row, args.piece, args.request or "", **setup)
                else:
                    out = apply.revise(db, row, args.piece, args.request, **setup)
        except KeyboardInterrupt:
            _print("Stopped.")
            return 130
    reporter = setup["opts"].progress
    if reporter is not None:
        reporter.finished(row["id"], out.status, out.message)
    if out.status not in ("revised", "added"):
        _print(f"  ✗ {_label(row)}: {out.message}")
        return 1
    label = apply.REVISABLE[args.piece]
    if args.add and args.piece == "answers":
        _print(f"Added the essay questions to {apply.ANSWERS} of {_label(row)}")
    elif args.add:
        _print(f"Added the {label} to {_label(row)}")
    else:
        _print(f"Revised the {label} of {_label(row)}")
    for flag in out.flags:
        _print(f"  - {flag}")
    return 0


def cmd_read_form(args) -> int:
    """Read a job's application form with the browser agent (Claude Code + Playwright MCP),
    for a form its board can't serve: show what it asks, or keep it at --out for the page's
    review (its browser read). A rule on applicants using AI found there is recorded on the
    job, as a build records it. Nothing is filled in or sent."""
    try:
        spec = agent.parse("claude", args.model)
        agent._exe("claude")
    except llm.LLMError as e:
        _print(f"error: {e}")
        return 2
    reporter = progress.FileProgress(Path(args.progress)) if args.progress else None

    def failed(label: str, why: str) -> int:
        if reporter is not None:
            reporter.finished(args.id, "failed", why)
        _print(f"  ✗ {label}: {why}")
        return 1

    with _open_db(args, create=False) as db:
        try:
            row = db.get(args.id)
        except JobNotFound as e:
            _print(f"error: {e}")
            return 1
        label = _label(row)
        on_file = _sources(args, required=False)
        url = posting.apply_url(row, posting.lookup(on_file, row.get("company") or ""))
        if not url:
            return failed(label, "the job has no link to its application form")
        if reporter is not None:
            reporter.step(args.id, "Reading the application form in a browser")
        _print(f"  ↗ {label}: reading {url} with the browser agent (Claude Code + Playwright MCP)")
        stamp = f"{datetime.now():%H%M%S}"
        log_dir = _runs_root() / date.today().isoformat() / f"read-form-{args.id}-{stamp}"
        logs = f"    What the agent was told and said is in {log_dir / 'agent_read'}"
        try:
            with agent.hangup_interrupts():
                fields, page_text, blocker = agent_fill.read_form(
                    url,
                    spec,
                    log_dir=log_dir,
                    browser_channel=os.environ.get("JOB_PIPELINE_BROWSER") or None,
                    user_data_dir=fill.profile_dir(ROOT),
                    timeout=args.timeout * 60,
                    visible=not args.headless,
                    # on the account's own key, toward its cap, which never stops a read
                    spend=AgentSpend.for_run(_ai_ledger()),
                )
        except KeyboardInterrupt:
            _print("Stopped.")
            return 130
        except agent_fill.ReadFailed as e:
            _print(logs)
            return failed(label, str(e))
        except (llm.LLMError, OSError) as e:
            return failed(label, f"the browser agent couldn't run: {e}")
        if blocker or not fields:
            _print(logs)
        if blocker:
            return failed(label, f"the browser agent stopped at {blocker}")
        if not fields:
            return failed(label, "the browser agent found no form fields on the page")
        rule = apply.ai_rule(page_text, [(f.label, f.description) for f in fields]) or ""
        if rule and not row.get("ai_rule"):
            db.set_ai_rule(args.id, rule)
        if posting.apply_link(row):  # no scan reads that form
            asked = forms.summarize(fields)
            db.set_form(args.id, asked.materials, asked.essays)
    if args.out:
        agent_fill.save_form(Path(args.out), fields, url=url, rule=rule, text=page_text)
    else:
        for f in fields:
            need = "required" if f.required else "optional"
            about = f": {f.description}" if f.description else ""
            _print(f"  - {f.label} ({f.kind}, {need}){about}")
    count = f"{len(fields)} field{'s' if len(fields) != 1 else ''}"
    if reporter is not None:
        reporter.finished(args.id, "read", f"Read the application form: {count}")
    _print(f"Read the application form of {label}: {count}")
    if rule:
        _print(f'  - the posting has a rule on applicants using AI: "{rule}"')
    return 0


def cmd_rename_documents(args) -> int:
    """Name the resume and cover letter of packets built before the applicant's name was known
    after the applicant, without running the agent (the review does it as it opens, too)."""
    person = apply.applicant_name(ROOT)
    if not apply.file_stem(person):
        _print(
            "error: there's no applicant name to name the documents after: set first_name and "
            f"last_name in {applicant.profile_path(ROOT)}, or finish the setup survey"
        )
        return 2
    applications = apply.applications_root(ROOT)
    with _open_db(args, create=False) as db:
        try:
            rows = [db.get(i) for i in dict.fromkeys(args.ids)]
        except JobNotFound as e:
            _print(f"error: {e}")
            return 1
        if not args.ids:
            rows = db.list() + db.list(removed=True)
    rows = [r for r in rows if r.get("packet")]
    counts = dict.fromkeys(("renamed", "unchanged", "left"), 0)
    for row in rows:
        out = apply.rename_documents(row, applications=applications, person=person)
        if out.status == "renamed":
            _print(f"  ✓ {_label(row)}: {', '.join(out.files)}")
            counts["renamed"] += 1
        elif out.status == "unchanged":
            counts["unchanged"] += 1
        else:
            _print(f"  ✗ {_label(row)}: {out.message}")
            counts["left"] += 1
    plural = "" if counts["renamed"] == 1 else "s"
    _print(
        f"Renamed the documents of {counts['renamed']} packet{plural}; "
        f"{counts['unchanged']} already named after you; {counts['left']} left as they were"
    )
    return 1 if counts["left"] else 0


def cmd_apply(args) -> int:
    """Build application packets for the jobs picked by id or with --top."""
    if bool(args.ids) == (args.top is not None):
        _print("Pick jobs by id or with --top N, not both: `apply 12 15` or `apply --top 3`")
        return 2
    if args.ids and (args.company or args.category or args.max_per_company):
        _print("--company, --category and --max-per-company pick jobs for --top, not ids")
        return 2
    if args.essays_only and args.rebuild:
        _print(
            "--essays-only keeps the resume and letter, --rebuild writes them again: use one "
            "(`--rebuild --essays` builds everything)"
        )
        return 2
    if args.essays_only and args.top is not None:
        _print("--essays-only redrafts the essays of jobs you name: give ids, e.g. `apply 12`")
        return 2
    spec = agent.parse(args.llm, args.model)
    person = None
    if getattr(args, "fill", False) or getattr(args, "agent_fill", False):
        if problem := _fill_problem(args):
            _print(problem)
            return 2
        if getattr(args, "agent_fill", False):
            if spec.name != "claude":
                _print(
                    f"error: --agent-fill runs Claude Code with Playwright MCP, not '{spec.name}'"
                )
                return 2
            try:
                agent._exe("claude")
            except llm.LLMError as e:
                _print(f"error: {e}")
                return 2
        try:
            fill.check()
        except fill.FillError as e:
            _print(f"error: {e}")
            return 2
        try:
            person = applicant.load(applicant.profile_path(ROOT))  # before any packet is built
        except applicant.ApplicantError as e:
            _print(f"error: {e}")
            return 2
    prefs = _prefs(args)
    setup = _apply_setup(args, prefs, spec)
    with _open_db(args, backup=not args.dry_run, create=False) as db:
        rows = []
        for job_id in dict.fromkeys(args.ids):
            try:
                row = db.get(job_id)
            except JobNotFound as e:
                _print(f"error: {e}")
                return 1
            if row["removed"]:
                _print(f"error: {removed_message(job_id)}")
                return 1
            rows.append(row)
        if args.top is not None:
            rows = _top(db, args, prefs)
            if not rows:
                _print("No new jobs to apply to.")
                return 0
        return _build_packets(db, rows, args, setup, person)


def _fill_problem(args) -> str:
    """Why these apply arguments can't fill, or ""."""
    if getattr(args, "fill", False) and getattr(args, "agent_fill", False):
        return "use --fill or --agent-fill, not both"
    flag = "--agent-fill" if getattr(args, "agent_fill", False) else "--fill"
    if args.open:
        return f"{flag} opens the job's form itself: use {flag} or --open, not both"
    if args.dry_run:
        return f"{flag} doesn't work with --dry-run: run --dry-run first, then {flag}"
    return ""


def _several_agent_fills(args) -> bool:
    """Whether --agent-fill was asked for several jobs (or --top): then one skipped or failed
    makes the exit code 1."""
    several = args.top is not None or len(set(args.ids)) > 1
    return bool(getattr(args, "agent_fill", False)) and several


def _top(db: JobDB, args, prefs: Prefs) -> list[dict]:
    """The best-ranked --top new jobs, passing over jobs the prefs filter out, jobs similar to
    a better one, jobs past --max-per-company and (unless --force) jobs apply skipped for a
    rule on applicants using AI. A pick skipped later is not replaced."""
    rows = db.list(args.company, args.category, status="new")
    if not args.force and (ruled := sum(1 for r in rows if r["ai_rule"])):
        jobs = "job whose posting has" if ruled == 1 else "jobs whose postings have"
        them = "it" if ruled == 1 else "them"
        _print(
            f"Passed over {ruled} new {jobs} a rule on applicants using AI: "
            f"--force builds {them} anyway."
        )
        rows = [r for r in rows if not r["ai_rule"]]
    ranked = rank.rank_rows(rows, prefs)
    kept = [r for r in ranked if rank.verdict(r, prefs).keep]
    similar = rank.similar_to(kept)
    kept = [r for r in kept if r["id"] not in similar]
    picks = rank.rank_rows(kept, prefs, args.max_per_company)[: args.top]
    chosen = {r["id"] for r in picks}
    last = max(i for i, r in enumerate(ranked) if r["id"] in chosen) if picks else -1
    if len(picks) < args.top:
        last = len(ranked) - 1  # every job left was passed over
    if passed := sum(1 for r in ranked[: last + 1] if r["id"] not in chosen):
        jobs = "job" if passed == 1 else "jobs"
        _print(
            f"Passed over {passed} new {jobs}: filtered out by your prefs, similar to a better "
            "one, or past --max-per-company."
        )
    return picks


def _plan(row: dict, args, applications: Path) -> tuple[str, str]:
    """What apply does with one job: ("build"|"open"|"fill"|"agent_fill"|"skip", why skipped)."""
    status = row["status"]
    is_fill = getattr(args, "fill", False)
    is_agent_fill = getattr(args, "agent_fill", False)
    if status == "ready" and not (args.rebuild or getattr(args, "essays_only", False)):
        packet = apply.packet_for(row)
        has_packet = row.get("packet") and (applications / packet).is_dir()
        if (args.open or is_fill or is_agent_fill) and has_packet:
            if is_agent_fill:
                return "agent_fill", ""
            return ("fill" if is_fill else "open"), ""
        if args.open or is_fill or is_agent_fill:
            return "skip", "already ready, but its packet folder isn't there: --rebuild builds it"
        return (
            "skip",
            f"already ready (packet {packet}): --rebuild builds it again, --open opens it",
        )
    if status not in ("new", "ready"):
        return "skip", f"status is {status}"
    return "build", ""


def _label(row: dict) -> str:
    return f"#{row['id']} {row['company']} — {row['title']}"


def _agent_line(opts: apply.Options) -> str:
    spec = opts.agent
    name = f"{spec.name}:{spec.model}" if spec.model else spec.name
    if opts.interactive:
        return f"{name} (interactive)"
    return f"{name} (headless, {(opts.timeout or 0) / 60:g} min timeout)"


def _where(prompt: prompts.Prompt) -> str:
    """Where a prompt came from, as apply's opening lines say it."""
    return f"bundled ({prompt.path})" if prompt.bundled else str(prompt.path)


def _preflight(setup: dict) -> tuple[list[str], str]:
    """Find and fill in both prompts and find the agent's CLI once, before any posting is read
    or agent run, so a mistake stops the run up front instead of failing every job after its
    posting was fetched. The lines naming each prompt's file, and the problem ("" if none)."""
    prefs, opts = setup["prefs"], setup["opts"]
    lines = []
    try:
        resume = apply.resume_prompt(prefs, setup["survey"])
        letter = apply.letter_prompt(prefs, setup["survey"])
        for kind, name in (("Resume", resume), ("Letter", letter)):
            found = prompts.find(name, setup["prompts_dir"])
            lines.append(f"{kind} prompt: {found.name} — {_where(found)}")
            try:
                prompts.render(found, {"name": "x"})  # what apply.build gives it
            except prompts.PromptError as e:
                raise prompts.PromptError(
                    f"{found.path}: {e} (apply fills in only {{{{name}}}})"
                ) from e
            # and the prompts it uses, found and filled in as the build does
            _, used = prompts.compose(found, {"name": "x"}, setup["prompts_dir"])
            lines += [f"  uses {p.name} — {_where(p)}" for p in used]
        if opts.interactive:
            agent.interactive_argv(opts.agent, apply.INTERACTIVE_LINE)
        elif opts.agent.name == plans_agent.NAME:
            agent.check_own_key(opts.agent)
            plans_agent.check()
        elif opts.agent.name == gemini_agent.NAME:
            gemini_agent.check()
        else:
            agent.headless_argv(opts.agent)
    except (prompts.PromptError, llm.LLMError) as e:
        return lines, str(e)
    return lines, ""


def _no_resume(resume_dir: Path) -> str:
    """Why apply has nothing to build from: no resume folder, and no survey experiences or
    resume upload either."""
    if os.environ.get(apply.SURVEY_VAR, "").strip():  # a run for a ui account
        return (
            "nothing to write your resume from: add your experiences in Profile (or upload a "
            f"resume there, or add your files to {resume_dir})"
        )
    return f"resume folder not found: {resume_dir} (set JOB_PIPELINE_RESUME_DIR)"


def _build_packets(
    db: JobDB, rows: list[dict], args, setup: dict, person: applicant.Applicant | None = None
) -> int:
    """Build (or open, or fill with person's profile) each planned job's packet."""
    applications, resume_dir = setup["applications"], setup["resume_dir"]
    plan = [(row, *_plan(row, args, applications)) for row in rows]
    todo = sum(1 for _, action, _ in plan if action == "build")
    packets = "packet" if todo == 1 else "packets"
    where = f"with {_agent_line(setup['opts'])} in {applications}"
    if args.dry_run:
        would = sum(1 for r, a, _ in plan if a == "build" and not _dry_rule(r, setup["opts"]))
        packets = "packet" if would == 1 else "packets"
        _print(f"Dry run: would build {would} {packets} {where}")
        return _dry_run(plan, todo, setup)
    sources: dict[str, dict] = {}
    if todo:
        prompt_lines, problem = _preflight(setup)
        if problem:
            _print(f"error: {problem}")
            return 2
        if setup["survey"] is None and not resume_dir.is_dir():
            _print(f"error: {_no_resume(resume_dir)}")
            return 2
        sources = _sources(args)
        _print(f"Building {todo} {packets} {where}")
        for line in prompt_lines:
            _print(line)
        _print(apply.sources_line(resume_dir, setup["survey"]))
    elif person is not None:
        sources = _sources(args)
    # Headless, a hangup or kill at any point (a posting being read, between runs) ends the run
    # like Ctrl+C. Not interactive: the agent shares the terminal, and Ctrl+C is meant for it.
    interactive = setup["opts"].interactive
    try:
        with contextlib.nullcontext() if interactive else agent.hangup_interrupts():
            return _run_plan(db, plan, args, setup, sources, person)
    except KeyboardInterrupt:  # the agent's process tree is killed, the packet's lock removed
        _print("Stopped.")
        return 130


def _run_plan(
    db: JobDB,
    plan: list,
    args,
    setup: dict,
    sources: dict,
    person: applicant.Applicant | None = None,
) -> int:
    applications = setup["applications"]
    reporter = setup["opts"].progress or progress.Progress()
    counts: Counter[str] = Counter()
    filled = 0  # the fill's exit code
    is_fill = person is not None and getattr(args, "fill", False)
    tabs: list[fill.Tab] = []  # --fill: every form, filled in one browser once all are built
    several = person is not None and _several_agent_fills(args)
    agent_jobs: list[tuple[dict, Path, dict | None]] = []  # --agent-fill: the same
    unfilled = 0  # --fill or several: jobs skipped, failed or not fillable

    def to_fill(row: dict, folder: Path, entry: dict | None) -> None:
        nonlocal unfilled
        assert person is not None  # is_fill
        if tab := _fill_tab(row, folder, entry, person):
            tabs.append(tab)
        else:
            unfilled += 1

    for row, action, why in plan:
        entry = posting.lookup(sources, row["company"])
        if action == "skip":
            counts["skipped"] += 1
            unfilled += 1
            reporter.finished(row["id"], "skipped", why)
            _print(f"  - {_label(row)}: {why}")
            continue
        if action == "open":
            counts["opened"] += 1
            _print(f"  ↗ {_label(row)}: opened {apply.packet_for(row)}")
            _open_packet(row, applications / apply.packet_for(row))
            continue
        if action == "fill" and is_fill:
            to_fill(row, applications / apply.packet_for(row), entry)
            continue
        if action == "agent_fill":
            agent_jobs.append((row, applications / apply.packet_for(row), entry))
            continue
        if why := _over_cap(setup):  # the jobs before it spent the cap: start no more
            out = apply.Outcome(row["id"], "failed", apply.packet_for(row), why)
        else:
            out = apply.build(db, row, entry, **setup)
        counts[out.status] += 1
        reporter.finished(row["id"], out.status, out.message)
        _print(_outcome_line(row, out))
        if reporter.server_gone:
            _print("  The ui server that started this run stopped: not building the rest.")
            break
        if out.status == "built" and args.open:
            _open_packet(row, applications / out.packet)
        if out.status == "built" and is_fill:
            to_fill(row, applications / out.packet, entry)
        elif out.status == "built" and person is not None:  # --agent-fill
            agent_jobs.append((row, applications / out.packet, entry))
        elif is_fill or several:
            unfilled += 1
    if tabs:
        filled = _fill(tabs)
    if agent_jobs and person is not None:
        spend = getattr(setup["runner"], "spend", None)
        filled = _agent_fill_all(db, agent_jobs, person, setup["opts"].agent, spend)
    if (is_fill or several) and unfilled and not filled:
        filled = 1
    opened = f", {counts['opened']} opened" if counts["opened"] else ""
    _print(
        f"Done: {counts['built']} built, {counts['failed']} failed, {counts['skipped']} skipped"
        f"{opened}. Review each packet's notes.md, submit it yourself, then run "
        "`job-pipeline update <id> --status applied`."
    )
    return 1 if counts["failed"] else filled


def _picked_references(folder: Path) -> str:
    """The references a packet gives, as they go in a form ("" for none)."""
    path = folder / apply.REFERENCES
    return references.paste_text(apply.read_plain(path)) if apply.plain_file(path) else ""


def _fill_tab(
    row: dict, folder: Path, entry: dict | None, person: applicant.Applicant
) -> fill.Tab | None:
    """The job's hosted form and what to fill into it from its packet, or None (said why) when
    it can't be filled: another board, or no resume in the packet."""
    label = _label(row)
    b = posting.form_board(row, entry)
    if b is None or b.source.apply_page is None:
        on = (b.source.name if b else row.get("source")) or "an unknown board"
        _print(
            f"  - {label}: --fill works on Greenhouse, Lever, Ashby and Workable forms, and "
            f"this job is on {on}: use --open to open its apply page"
        )
        return None
    resume = folder / apply.piece_file(folder, "resume")
    if not apply.plain_file(resume):
        _print(f"  - {label}: {resume.name} isn't in its packet: --rebuild builds it")
        return None
    letter = folder / apply.piece_file(folder, "letter")
    fields = posting.form(b)
    plan = fill.plan(
        b.source.name,
        fields,
        person,
        resume,
        letter if apply.plain_file(letter) else None,
        references=_picked_references(folder),
    )
    url = b.source.apply_page(b.params, b.job.job_id)
    notes = []
    if fields is None:
        notes.append(
            "    The form couldn't be read first, so only the board's standard fields are tried."
        )
    if apply.plain_file(folder / apply.ANSWERS):
        notes.append(f"    Essay drafts to paste in: {folder / apply.ANSWERS}")
    if apply.plain_file(folder / apply.REFERENCES):
        notes.append(f"    References picked for this job: {folder / apply.REFERENCES}")
    return fill.Tab(url, plan, f"  ↗ {label}: filling {url} in a browser", tuple(notes))


def _fill(tabs: list[fill.Tab]) -> int:
    """Fill each tab's form in its own tab of one browser and hand it over: 0 when every
    planned step ran on every form, 1 when a page stopped one, 2 when no browser starts."""
    try:
        results = fill.run(
            tabs,
            profile_dir=fill.profile_dir(ROOT),
            channel=os.environ.get("JOB_PIPELINE_BROWSER") or None,
            say=_print,
        )
    except fill.FillError as e:
        _print(f"error: {e}")
        return 2
    return 1 if any(r.stopped for r in results) else 0


@dataclass
class _AgentForm:
    """A job's form for the browser agent to fill, from its packet folder; handed counts the
    blockers handed to the person so far, and resumed is the one they cleared last, for the
    agent's prompt."""

    row: dict
    folder: Path
    url: str
    resume: Path
    letter: Path | None
    answers: str
    handed: int = 0
    resumed: str | None = None
    references: str = ""

    @property
    def label(self) -> str:
        return _label(self.row)

    def cleared(self, blocker: str, browser: fill.Shared | None = None) -> bool:
        """The agent stopped on blocker: True once the person cleared it (in browser, else one
        opened for it) and wants it run again."""
        _print(f"  - {self.label}: stopped by {blocker}")
        if (
            blocker.startswith("timed out") or blocker in agent_fill.NOT_CLEARABLE
        ):  # not something the person can clear
            return False
        if not _clear_blocker(self.row["id"], self.url, blocker, self.handed, browser):
            return False
        self.handed += 1
        self.resumed = blocker
        _print(f"  ↗ {self.label}: resuming the browser agent")
        return True


def _agent_browser() -> dict:
    """The browser and profile the browser agent runs in (agent_fill's keyword arguments)."""
    return {
        "browser_channel": os.environ.get("JOB_PIPELINE_BROWSER") or None,
        "user_data_dir": fill.profile_dir(ROOT),
    }


def _agent_form(
    db: JobDB,
    row: dict,
    folder: Path,
    entry: dict | None,
    spec: agent.AgentSpec,
    spend: AgentSpend | None = None,
) -> _AgentForm | None:
    """The job's form, ready for the agent to fill, or None (said why). A form the build
    couldn't read is read first, and a rule on applicants using AI found there stops the fill
    and is recorded on the job, so `list`, the ui and `export` show why."""
    label = _label(row)
    resume = folder / apply.piece_file(folder, "resume")
    if not apply.plain_file(resume):
        _print(f"  - {label}: {resume.name} isn't in its packet: --rebuild builds it")
        return None
    letter = folder / apply.piece_file(folder, "letter")
    answers_file = folder / apply.ANSWERS
    answers = answers_file.read_text(encoding="utf-8") if apply.plain_file(answers_file) else ""

    url = posting.apply_url(row, entry)
    if not url:
        _print(f"  - {label}: no apply URL found for this job")
        return None

    form = _AgentForm(
        row,
        folder,
        url,
        resume,
        letter if apply.plain_file(letter) else None,
        answers,
        references=_picked_references(folder),
    )

    notes_file = folder / apply.NOTES
    notes_text = notes_file.read_text(encoding="utf-8") if apply.plain_file(notes_file) else ""
    if "The application form wasn't read" in notes_text:
        saved = agent_fill.saved_read(_browser_forms_dir(_runs_root()) / f"{row['id']}.json", url)
        if saved is not None:
            _print(
                f"  - {label}: using the browser's read of its form, {saved.read:%Y-%m-%d %H:%M}"
            )
        else:
            _print(f"  ↗ {label}: reading {url} with browser agent first")
        while saved is None:
            fields, page_text, blocker = agent_fill.read_form(
                url,
                spec,
                log_dir=folder / ".work" / "agent_read",
                resumed=form.resumed,
                spend=spend,
                **_agent_browser(),
            )
            if not blocker:
                break
            if not form.cleared(blocker):
                return None
        if saved is not None:
            fields, page_text = saved.fields, saved.text
        rule = apply.ai_rule(page_text, [(f.label, f.description) for f in fields])
        rule = rule or (saved.rule if saved is not None else "")
        if rule:
            try:
                db.set_ai_rule(row["id"], rule)
                saved = "recorded on the job, so `list` and the ui show it"
            except DBError as e:
                saved = f"couldn't record it: {e}"
            _print(
                f'  - {label}: the posting has a rule on applicants using AI: "{rule}" ({saved})'
            )
            return None
    return form


def _say_blocked(label: str, browser: fill.Shared) -> None:
    """Tell the person what the browser's block on submitting stopped during the agent's run,
    and of any tab it is still on in."""
    if n := browser.blocked:
        _print(
            f"  ! {label}: the browser blocked {n} {'try' if n == 1 else 'tries'} to submit a "
            "form while the agent worked. Check the form with care before you Submit it."
        )
    if n := browser.still_blocked:
        _print(
            f"  ! Submitting is still blocked in {n} {'tab' if n == 1 else 'tabs'}: if Submit "
            "does nothing there, reload the page and fill it again."
        )


def _agent_report(form: _AgentForm, output: str) -> None:
    """Show the person the agent's report of a fill, as plain text, or where it is when long.
    Every line is marked: a web page may have shaped it, so none may pass for one of ours."""
    lines = agent_fill.report_lines(output)
    if not lines:
        return
    whose = "The agent's own account, not checked against the form"
    if len(lines) <= agent_fill.REPORT_LINES:
        _print(f"    {whose}:")
        for line in lines:
            _print(f"    | {line}".rstrip())
        return
    path = form.folder / ".work" / "agent_fill" / agent_fill.REPORT_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{whose}:\n\n" + "\n".join(lines) + "\n", encoding="utf-8")
    _print(f"    {whose}, is long: read it in {path}")


def _agent_fill_form(
    form: _AgentForm,
    person: applicant.Applicant,
    spec: agent.AgentSpec,
    browser: fill.Shared,
    spend: AgentSpend | None = None,
) -> int:
    """Have the agent fill form in a tab of browser: 0 when it was filled cleanly."""
    _print(
        f"  ↗ {form.label}: filling {form.url} with browser agent (Claude Code + Playwright MCP)"
    )
    _print(
        "    Submitting a form is blocked in that browser, for you too, until the agent is done."
    )
    if form.answers:
        _print(f"    Essay drafts to paste in: {form.folder / apply.ANSWERS}")
    while True:
        try:
            with browser.no_submit():
                res = agent_fill.run_agent_fill(
                    form.url,
                    person,
                    form.resume,
                    letter=form.letter,
                    answers=form.answers,
                    spec=spec,
                    log_dir=form.folder / ".work",
                    resumed=form.resumed,
                    spend=spend,
                    **_agent_browser(),
                    endpoint=browser.endpoint,
                    idle=browser.listen,
                    references=form.references,
                )
        finally:
            _say_blocked(form.label, browser)
        _agent_report(form, res.output)
        if not res.stopped:
            break
        if not form.cleared(res.stopped, browser):
            return 1
    if res.resume in (agent_fill.NOT_ATTACHED, agent_fill.UNKNOWN):
        why = (
            "couldn't attach the resume"
            if res.resume == agent_fill.NOT_ATTACHED
            else "didn't say whether the resume is attached"
        )
        _print(
            f"  ✗ {form.label}: not ready to submit, the browser agent {why}. Check the form's "
            f"resume field, and attach it yourself if it's empty: {form.resume}"
        )
        return 1
    if not res.success:
        _print(f"  ✗ {form.label}: browser agent did not complete cleanly")
        return 1

    _print(f"  ✓ {form.label}: filled in visible browser, ready for review and submit")
    if res.resume == agent_fill.NO_RESUME_FIELD:
        _print("    The agent found no resume field on this form: check that none is waiting.")
    return 0


def _agent_fill_all(
    db: JobDB,
    jobs: list[tuple[dict, Path, dict | None]],
    person: applicant.Applicant,
    spec: agent.AgentSpec,
    spend: AgentSpend | None = None,
) -> int:
    """Fill each job's form with the browser agent, one after another, in tabs of one browser,
    then leave it to the person until they close it: a browser the agent starts itself closes
    as its run ends, and the filled form with it. The forms the builds couldn't read are read
    first, in a browser of their own, since the shared one holds the profile while it is open.
    A job that can't be filled is reported and the rest go on: 0 when every form was filled
    cleanly, 2 when no browser starts, else 1. Each run's cost is kept in spend."""
    forms = []
    for row, folder, entry in jobs:
        try:
            form = _agent_form(db, row, folder, entry, spec, spend)
        except (llm.LLMError, OSError) as e:
            _print(f"  ✗ {_label(row)}: {e}")
            continue
        if form is not None:
            forms.append(form)
    if not forms:
        return 1
    clean = 0
    where = _agent_browser()
    try:
        with fill.shared(
            profile_dir=where["user_data_dir"], channel=where["browser_channel"]
        ) as browser:
            for form in forms:
                try:
                    clean += _agent_fill_form(form, person, spec, browser, spend) == 0
                except (llm.LLMError, OSError, fill.FillError) as e:
                    _print(f"  ✗ {form.label}: {e}")
            _print(
                ("Each form is in its own tab: check" if len(forms) > 1 else "Check")
                + " every field, then Submit it yourself. Close the browser when you're done."
            )
            browser.wait()
    except fill.FillError as e:
        _print(f"error: {e}")
        return 2
    return 0 if clean == len(jobs) else 1


def _terminal() -> bool:
    """Whether someone is at a terminal to answer: a run the ui started, or a piped one, has
    no one to wait for."""
    return sys.stdin is not None and sys.stdin.isatty()


def _clear_blocker(
    job_id: int, url: str, blocker: str, handed: int, browser: fill.Shared | None = None
) -> bool:
    """After --agent-fill stopped on blocker (handed times already this fill): in a terminal,
    open the form in a browser on the agent's profile (a tab of browser when given) for the
    person to clear it themselves, and True when they want the agent run again. The agent never
    clears one."""
    if handed >= agent_fill.MAX_HANDOVERS:
        _print(
            f"    It stopped there {handed + 1} times: finish the form yourself in a browser, "
            "then Submit it yourself."
        )
        return False
    if not _terminal():
        _print(
            f"    Run `job-pipeline apply {job_id} --agent-fill` in a terminal to complete that "
            "step yourself and resume the fill there."
        )
        return False

    def open_browser(u: str, until: Callable) -> None:
        if browser is not None:
            browser.show(u, until)
            return
        where = _agent_browser()
        fill.hold(
            u, profile_dir=where["user_data_dir"], channel=where["browser_channel"], until=until
        )

    try:
        return agent_fill.wait_for_person(
            url,
            blocker,
            open_browser,
            ask=input,
            say=_print,
        )
    except fill.FillError as e:
        _print(f"error: {e}")
        return False


def _outcome_line(row: dict, out: apply.Outcome) -> str:
    """One line per job. A built job's flags are counted, not listed: on a real posting they
    run to thousands of characters, and notes.md has them in full."""
    if out.status == "failed":
        return f"  ✗ {_label(row)}: {out.message}"
    if out.status == "skipped":
        return f"  - {_label(row)}: {out.message}"
    made = ["cover letter"] if any("_Cover_Letter" in f for f in out.files) else []
    if n := out.drafted:
        made.append(f"{n} essay {'answer' if n == 1 else 'answers'}")
    line = f"  ✓ {_label(row)} -> {out.packet}" + (f" ({', '.join(made)})" if made else "")
    if n := len(out.flags):
        line += f" · review {n} {'item' if n == 1 else 'items'} in {apply.NOTES}"
    return line


def _open_packet(row: dict, folder: Path) -> None:
    """Open the apply page and packet folder; a desktop that can't is no reason to stop."""
    try:
        skipped = apply.open_packet(apply.apply_page(row), folder)
    except OSError as e:
        _print(f"    couldn't open {folder}: {e}")
        return
    if skipped:
        _print(f"    skipped its link, not a web page: {skipped!r}")


def _dry_letter(materials: str, optional_letters: bool) -> str:
    """The dry run's cover-letter column, from the stored materials."""
    need = apply.letter_need(materials)
    if need != "optional":
        return need
    if optional_letters:
        return "optional, will be written"
    return "optional, not written (add --optional-letters)"


def _dry_rule(row: dict, opts: apply.Options) -> str:
    """Why the dry run expects a build to skip a job for the AI rule apply recorded on it last
    time ("" when it builds). The build reads the posting again, so a rule taken down since
    doesn't stop it."""
    if not (rule := row.get("ai_rule")):
        return ""
    had = f'last checked, the posting had a rule on applicants using AI ("{rule}")'
    if opts.essays_only:
        return f"skipped: {had}, and essays are never drafted under one"
    return "" if opts.force else f"skipped unless --force: {had}"


def _dry_essays(row: dict, essays: bool) -> str:
    """The dry run's essays part ("" for none), from the form the database stored: with
    --essays how many answers would be drafted, without it a hint when the form has some."""
    n = row.get("essays", 0) if row.get("form_read") else 0
    if row.get("ai_rule"):  # built only with --force, and essays are never drafted then
        return "; essays: not drafted under its AI rule" if essays else ""
    if essays:
        if not row.get("form_read"):
            return "; essays: form not read"
        return f"; essays: {n} to draft" if n else "; essays: none on the form"
    if not n:
        return ""
    some, them = ("essays", "them") if n > 1 else ("essay", "it")
    return f"; {n} {some} on the form: add --essays to draft {them}"


def _dry_run(plan: list, todo: int, setup: dict) -> int:
    """Say what apply would do, from the database alone: no posting is read, no agent run,
    nothing written or opened. A problem the real run would stop on is still exit 2 (only
    when something would be built: opening a ready packet needs no prompts or agent)."""
    prompt_lines, problem = _preflight(setup) if todo else ([], "")
    for line in prompt_lines:
        _print(line)
    if problem:
        _print(f"error: {problem}")
    if todo and setup["survey"] is None and not setup["resume_dir"].is_dir():
        problem = _no_resume(setup["resume_dir"])
        _print(problem[0].upper() + problem[1:])
    elif todo:
        _print(apply.sources_line(setup["resume_dir"], setup["survey"]))
    optional_letters, essays = setup["opts"].optional_letters, setup["opts"].essays
    for row, action, why in plan:
        if action == "build" and (ruled := _dry_rule(row, setup["opts"])):
            _print(f"  - {_label(row)}: {ruled}")
        elif action == "build" and setup["opts"].essays_only:
            packet = apply.packet_for(row)
            _print(f"  {_label(row)} -> {packet} (essays only, reusing its documents)")
        elif action == "build":
            letter = _dry_letter(row["materials"], optional_letters) + _dry_essays(row, essays)
            line = f"  {_label(row)} -> {apply.packet_for(row)} (cover letter: {letter})"
            if rule := row.get("ai_rule"):  # only with --force: _dry_rule skips it otherwise
                line += f' · --force builds it despite its rule on applicants using AI ("{rule}")'
            _print(line)
        elif action == "open":
            _print(f"  {_label(row)}: would open its packet {apply.packet_for(row)}")
        else:
            _print(f"  - {_label(row)}: {why}")
    rule = ", and an AI rule there skips the essay drafts" if essays else ""
    _print(
        "The application form and AI-rule checks run only when building, so a packet may "
        f"still be skipped or get a cover letter{rule}."
    )
    return 2 if problem else 0


def _known(args, link: str) -> dict | None:
    """The saved job with this link, without creating a database just to look."""
    if not _db_path(args).is_file():
        return None
    with _open_db(args, create=False) as db:
        return db.find_exact(link, "", "")


def _already_saved(row: dict, prefs: Prefs) -> int:
    _print(f"Already saved as job #{row['id']}: {_fmt(row, prefs)}")
    _print(f"Build its packet with `job-pipeline apply {row['id']}`.")
    return 0


def _wants_packet(args) -> bool:
    """--apply or --no-apply, else your answer; nobody at the terminal means not now."""
    if args.apply is not None:
        return args.apply
    if not manual.interactive():
        return False
    try:
        return manual.ask_yes("Build application packet now?")
    except KeyboardInterrupt:  # the job is saved: Ctrl+C here only declines the build
        _print("")
        return False


def _save_posting(db: JobDB, row: dict, text: str, setup: dict, *, fetched: bool) -> None:
    """Save an added job's posting and record its folder, so a later correction of the title or
    company still finds it."""
    path = apply.save_posting(row, text, setup["applications"], fetched=fetched)
    db.set_posting_folder(row["id"], path.parent.name)


def _add_link(
    db: JobDB, link: str, args, setup: dict, backend, listings: posting.Listings, causes: str
) -> tuple[str, dict | None]:
    """Add one link of a batch, rated against causes (prefs mission): ("added", its row),
    ("known", None) or ("failed", None)."""
    shown = llm.one_line(link)
    try:
        link = manual.clean_link(link)
        if (row := db.find_exact(link, "", "")) is not None:
            _print(f"  = {shown}: already saved as job #{row['id']}")
            return "known", None
        entry = manual.from_link(link, backend, listings)
    except manual.EntryError as e:
        _print(f"  ✗ {shown}: {e}")
        return "failed", None
    if args.category:
        entry.job.category = llm.one_line(args.category)
    manual.rate_mission(entry.job, entry.text, causes, backend)
    manual.rate_fit(entry.job, entry.text, _background(args), backend)
    manual.fill_culture(entry.job, backend, _culture_book(args))
    job_id, added = db.add_manual(entry.job, date.today().isoformat())
    row = db.get(job_id)
    if not added:
        _print(f"  = {shown}: already saved as job #{job_id}")
        return "known", None
    try:
        _save_posting(db, row, entry.text, setup, fetched=True)
    except OSError as e:
        _print(f"  ✗ {_label(row)}: saved, but its posting couldn't be: {e}")
        return "failed", None
    _print(f"  ✓ {_label(row)}: {link}")
    return "added", row


def _add_batch(args, setup: dict, backend, causes: str) -> int:
    """Add every link in --file, each rated against causes (prefs mission). Nobody confirms
    these drafts, so each is printed."""
    one_job = (args.link, args.company, args.title, args.location, args.posting_file)
    if any(one_job):
        _print("error: --file adds many jobs: a link, --company, --title, --location and "
               "--posting-file are for one job")  # fmt: skip
        return 2
    if backend is None:
        _print("error: --file needs AI to read each posting; drop --llm none")
        return 2
    links = manual.read_links_file(Path(args.file))
    counts: Counter[str] = Counter()
    rows: list[dict] = []
    listings = posting.Listings()
    with _open_db(args, backup=True) as db:
        try:
            for link in links:
                result, row = _add_link(db, link, args, setup, backend, listings, causes)
                counts[result] += 1
                rows += [row] if row else []
        except KeyboardInterrupt:
            _print(f"Stopped: {counts['added']} added before that.")
            return 130
        _print(
            f"Done: {counts['added']} added, {counts['known']} already saved, "
            f"{counts['failed']} failed. Check them with `job-pipeline list --status new`."
        )
        built = _build_packets(db, rows, args, setup) if args.apply and rows else 0
    return built or (1 if counts["failed"] else 0)


def cmd_add(args) -> int:
    """Enter one job by hand, or a file of links, rate its fit with your causes (prefs mission)
    when the AI is on, save it and offer to build its packet."""
    spec = agent.parse(args.agent)
    prefs = _prefs(args)
    setup = _apply_setup(args, prefs, spec)  # a bad setting stops here, before any typing
    backend = llm.posting_chain(args.llm, args.model, ledger=_ai_ledger())
    if args.file:
        return _add_batch(args, setup, backend, prefs.mission)
    text = manual.read_posting_file(Path(args.posting_file)) if args.posting_file else ""
    given = manual.Given(
        args.link or "", args.company or "", args.title or "", args.location or "",
        args.category or "", text,
    )  # fmt: skip
    try:
        entry = manual.enter(given, backend, _print, lambda link: _known(args, link))
    except KeyboardInterrupt:
        _print("\nStopped: nothing saved.")
        return 130
    if entry.existing is not None:
        return _already_saved(entry.existing, prefs)
    manual.rate_mission(entry.job, entry.text, prefs.mission, backend)  # after your corrections
    if entry.text:  # a job typed in without its posting asks the AI nothing more
        manual.rate_fit(entry.job, entry.text, _background(args), backend)
        manual.fill_culture(entry.job, backend, _culture_book(args))
    with _open_db(args, backup=True) as db:
        job_id, added = db.add_manual(entry.job, date.today().isoformat())
        row = db.get(job_id)
        if not added:
            return _already_saved(row, prefs)
        _print(f"Saved as job #{job_id}: {_fmt(row, prefs)}")
        if entry.text:
            try:
                _save_posting(db, row, entry.text, setup, fetched=entry.fetched)
            except OSError as e:
                _print(f"error: job #{job_id} is saved, but its posting couldn't be: {e}")
                return 1
        if not _wants_packet(args):
            _print(f"Build its packet later with `job-pipeline apply {job_id}`.")
            return 0
        return _build_packets(db, [row], args, setup)


def _ui_apply_args(args, db_path: Path, prefs: Path) -> list[str]:
    """The flags each apply run the page starts gets after its ids: the account's database and
    prefs and these settings, with paths made absolute."""
    out = ["--db", str(db_path), "--sources", str(Path(args.sources).resolve()), "--llm", args.llm]
    if args.model:
        out += ["--model", args.model]
    out += ["--timeout", f"{args.timeout:g}"]
    if args.optional_letters:
        out.append("--optional-letters")
    if args.essays:
        out.append("--essays")
    return out + ["--prefs", str(prefs)]


def _ui_revise_args(args, db_path: Path, prefs: Path) -> list[str]:
    """The flags each revision the page's review starts gets after its id, piece and request:
    the apply flags that don't shape a build (no --essays or --optional-letters)."""
    drop = ("--essays", "--optional-letters")
    return [a for a in _ui_apply_args(args, db_path, prefs) if a not in drop]


def _ui_form_args(args, db_path: Path) -> list[str]:
    """The flags each browser read of a form the page's review starts gets after its id,
    --out and --headless: the account's database, sources.yaml, and the ui's model when its
    agent is claude (the browser agent always is)."""
    out = ["--db", str(db_path), "--sources", str(Path(args.sources).resolve())]
    spec = agent.parse(args.llm, args.model)
    return out + (["--model", spec.model] if spec.name == "claude" and spec.model else [])


def _browser_forms_line(why: str | None) -> str:
    """What the server says at start about reading forms in a browser from the review."""
    if why is None:
        return "Browser form reads: on (the review reads forms its board can't serve)"
    return f"Browser form reads: off ({why}; see {agent_fill.BROWSER_AGENT_VAR} in .env.example)"


MAX_RUNS_VAR = "JOB_PIPELINE_MAX_RUNS"
DAILY_APPLY_VAR = "JOB_PIPELINE_DAILY_APPLY_LIMIT"


def _env_count(name: str) -> int | None:
    """A whole number of at least 1 from the environment; None when unset or empty."""
    value = (os.environ.get(name) or "").strip()
    if not value:
        return None
    if not (value.isascii() and value.isdigit()) or int(value) < 1:
        raise ValueError(f"{name} must be a whole number of at least 1, not {value!r}")
    return int(value)


@dataclass
class _UILimits:
    """What every account's runs share: the agent processes at once, the usage ledger and
    each account's daily cap on packets."""

    slots: ui.Slots
    ledger: ai_usage.Ledger
    daily: ui.DailyCaps = dataclasses.field(default_factory=ui.DailyCaps)


def _daily_caps() -> ui.DailyCaps:
    """Each account's cap on packets per day from JOB_PIPELINE_DAILY_APPLY_LIMIT; ValueError
    for a value that isn't one."""
    return ui.DailyCaps.parse(os.environ.get(DAILY_APPLY_VAR) or "", DAILY_APPLY_VAR)


def _ui_limits() -> _UILimits:
    return _UILimits(
        slots=ui.Slots(_env_count(MAX_RUNS_VAR) or 1),
        ledger=ai_usage.Ledger(_ai_ledger()),
        daily=_daily_caps(),
    )


def _limits_line(limits: _UILimits) -> str:
    """What the server says at start about how many agent runs go at once."""
    line = f"Apply and scan runs: at most {limits.slots.limit} at once across accounts"
    daily, own = limits.daily.default, len(limits.daily.accounts)
    if daily:
        line += f"; at most {daily} packets per account per day"
    if own:
        line += f"{',' if daily else ';'} {own} account{'s' if own != 1 else ''} with its own cap"
    return line + f" (set {MAX_RUNS_VAR}, {DAILY_APPLY_VAR})"


def _with_flag(argv: list[str], flag: str, value: str) -> list[str]:
    """argv with flag's value set to value (added when argv has no flag)."""
    out = list(argv)
    if flag in out and out.index(flag) + 1 < len(out):
        out[out.index(flag) + 1] = value
    else:
        out += [flag, value]
    return out


def _on_own_key(run_args: list[str], signed_in: str = "") -> list[str]:
    """A ui run's arguments on the account's own AI: its apply agent is the one that AI signs
    in (signed_in, accounts.Credential.agent_provider): copilot on a Copilot plan, codex on an
    OpenAI key, gemini on a Gemini key, plans on the server owner's own plans, else claude (the
    server's copilot would sign in as the server)."""
    if not run_args or run_args[0] not in ("apply", "revise") or "--llm" not in run_args:
        return run_args
    own = {"copilot": "copilot", "openai": "codex", "gemini": "gemini", "plans": "plans"}
    target = own.get(signed_in, "claude")
    spec = run_args[run_args.index("--llm") + 1]
    if agent.parse(spec).name == target:
        return run_args
    argv = _with_flag(run_args, "--llm", target)
    if "--model" in argv:  # the model was for the other agent
        at = argv.index("--model")
        del argv[at : at + 2]
    return argv


def _ui_workspace(
    args,
    paths: accounts.Paths,
    ai: bool,
    credential: accounts.Credential,
    find_board: Callable[..., dict] | None = None,
    limits: _UILimits | None = None,
    account: str = "",
) -> ui.Workspace:
    """One account's Workspace: its database, prefs, survey, packets and runs, every run
    pointed at its own files. With its own AI key saved its runs, drafts, pulls and rescans
    use that key and
    none of the server's AI, and keep their spend and pauses in its own ledger; else with ai
    they use the server's, and without either its scans classify with the regex prefilter
    alone and its pull has no AI agent find a board sources.yaml lacks (find_board does,
    given the company, its survey careers link and the account's own AI or None). Either way
    its runs wait for the server's slots in limits and are recorded under account in the
    server's ledger."""
    limits = limits or _ui_limits()
    usage = ui.Usage(limits.ledger, account, limits.daily.for_account(account))
    paths.prepare()
    store = onboarding.Onboarding(paths.onboarding)

    def careers(company: str) -> str:
        """The careers link the survey has for this company, a hint for the agent."""
        for c in store.answers().get("companies") or []:
            if isinstance(c, dict) and str(c.get("name", "")).lower() == company.lower():
                return str(c.get("careers") or "")
        return ""

    # one ledger for the server, whose own files its runs' agents can't read
    env = paths.environ() | _server_shared() | _server_private()
    env |= service_tokens.BLANK
    own_ledger = paths.runs / _LEDGER_FILE

    def launch_from_ui(run_args: list[str], log: Path) -> int:
        # apply builds from the account's own resume/ if it has one, else its Setup uploads
        environ = dict(env)
        if credential.saved():  # read at each launch: the key may be saved or removed since
            among = accounts.BROWSER_AGENTS if run_args[0] == "read-form" else accounts.AGENT_ORDER
            environ |= credential.environ(among) | {AI_LEDGER_VAR: str(own_ledger)}
            signed_in = environ[llm.OWN_AGENT_VAR]
            if not signed_in and run_args[0] in ("apply", "revise", "read-form"):
                profile = credential.profile()
                if profile and profile["error"]:  # what its agent needs may be connected there
                    raise central_ai.ProfileUnreachable()
            run_args = _on_own_key(run_args, signed_in)
        elif not ai:  # no AI of its own, and the owner lent it none: none of the server's
            environ |= dict.fromkeys((*accounts.SERVER_AI_VARS, *accounts.GITHUB_TOKEN_VARS), "")
            if run_args and run_args[0] == "scan":
                run_args = _with_flag(run_args, "--llm", "none")
        try:
            return ui.launch(run_args, log, cwd=Path.cwd(), environ=environ)
        finally:  # a run that was killed couldn't clean up after its agent
            if run_args[:1] != ["scan"]:  # which may end while a build is writing its logs
                agent.clean_logs(paths.applications, paths.runs, os.environ | environ)

    def over_cap() -> str:
        """Why an apply or revise run on the account's own key may not start: the key is over
        its spending cap, which its agent's spend counts toward (agent_spend); "" when it isn't,
        or its packet agent isn't on a key. A credential that can't be read is the run's to
        report."""
        if not credential.saved():
            return ""
        try:
            environ = credential.environ()
        except accounts.CredentialError:
            return ""
        spend = AgentSpend.for_run(own_ledger, environ)
        return spend.blocked() if spend is not None else ""

    def own_ai() -> router.Router | None:
        """The AI the account connected itself, from its encrypted credentials in its own
        folder (llm.user_backend, the entry point discovery, interview prep and packets share),
        which its survey drafts, pulls and rescans use too; None when it has none and was lent
        the server's, llm.AISetupRequired when it wasn't: what it had may be gone since the
        caller checked. llm.AIUnreachable when its profile can't be read to know."""
        try:
            return llm.user_backend(paths.folder, credential=credential, ledger=own_ledger)
        except llm.AIUnreachable:
            raise
        except llm.AISetupRequired:
            if ai:
                return None
            raise

    def discovery_ai() -> router.Router:
        """Discovery's AI: the account's own, never the server's (llm.AISetupRequired)."""
        return llm.user_backend(paths.folder, credential=credential, ledger=own_ledger)

    scan_args = ["scan", "--db", str(paths.db), "--sources", str(Path(args.sources).resolve()),
                 "--llm", llm.DEFAULT_LLM, "--no-tick"]  # fmt: skip
    # The ui's --llm and --model pick the Apply agent; a scan routes each AI task itself.
    scan_args += ["--prefs", str(paths.prefs)]
    # the survey's job titles, once answered, at the companies it kept, never the server's list
    scan_args += ["--survey", str(paths.onboarding), "--survey-companies"]
    log_dir = paths.runs / date.today().isoformat() / "ui"

    def scan_for_survey(company: Company) -> Result:
        """One of the survey's companies scanned for its job titles and level, ranked by its
        answers, as the ui ranks the job table. It classifies as the account's scan runs do:
        on its own key (spending in its own ledger), else the server's AI, else the regex
        prefilter alone."""
        answers = store.answers()
        prefs = onboarding.prefs_for_answers(
            prefs_file.load_prefs(paths.prefs), answers, store.commute()
        )
        try:
            backend = own_ai() or router.backend_for(llm.DEFAULT_LLM, None, _ai_ledger())
        except llm.AIUnreachable:
            raise
        except llm.AISetupRequired:
            backend = None
        target = onboarding.target_for_answers(answers, store.title_variants())
        # the account's companies.json keeps each company's culture score and job security
        background = survey_background.for_fit(paths.onboarding, llm.FIT_BACKGROUND)
        return scan_company(
            company, backend, prefs, target=target, culture_book=book, background=background
        )

    def save(matches: list) -> list[int]:
        """Save a scan's matches; the ids of the removed jobs among them, which it skipped."""
        with JobDB(paths.db, create=True, timeout=DB_TIMEOUT) as db:
            return db.add(matches, date.today().isoformat()).was_removed

    sources = Path(args.sources).resolve()
    own_companies = paths.onboarding / "companies.md"
    book = CompanyBook(paths.onboarding, survey=store)  # per-account notes, scans, and boards
    own_sources = book.own_sources  # boards its rescans find, under profiles/

    def base_sources() -> dict:
        """The server's sources.yaml, which the pull's Finder appends boards to: read as the
        Finder reads it, so its save can't replace the file mid-read."""
        return boards.read_sources(sources)

    def on_file() -> dict:
        """sources.yaml plus this account's own boards (never shared across accounts)."""
        return book.with_boards(base_sources())

    def propose(company: str, link: str) -> dict:
        return find_board(company, link, own_ai())

    def read_form(row: dict) -> list | None:
        """The job's application form read again from its board (the review's Check the form
        again), through sources.yaml as it is now. No agent: a form only a browser can read
        stays unread."""
        return posting.read_form(row, posting.lookup(on_file(), row.get("company") or ""))

    finder = boards.Finder(
        sources,
        Path(args.companies).resolve(),
        propose if find_board else None,
        careers=careers,
        can_propose=lambda: ai or credential.saved(),
    )
    rescan_finder = boards.Finder(
        own_sources,
        own_companies,
        propose if find_board else None,
        careers=careers,
        can_propose=lambda: ai or credential.saved(),
    )

    def own_boards_first(find: onboarding.Fetch) -> onboarding.Fetch:
        """find, asked only for a company with no board in on_file(): a Finder reads just the
        file it saves to, so alone it would look an account's own board up again."""

        def look_up(company: str) -> dict:
            current = on_file()
            if company.lower() in {k.lower() for k in current}:
                return onboarding.board_finder(current)(company)
            return find(company)

        return look_up

    fetch = onboarding.board_scanner(
        on_file, scan_for_survey, save, find=own_boards_first(finder), saving=book.saving
    )
    rescan_fetch = onboarding.board_scanner(
        on_file, scan_for_survey, save, find=own_boards_first(rescan_finder), saving=book.saving
    )
    pull = onboarding.Pull(
        fetch,
        on_done=book.keep_scan,
        wanted=book.wanted,
        saved=paths.folder / onboarding.PULL_FILE,  # not the survey's, which a download zips
    )
    pull.resume()  # one a restart cut short carries on
    rescans = ui.CompanyScans(
        rescan_fetch,
        slots=limits.slots,
        usage=usage,
        on_done=book.keep_scan,
        saved=paths.folder / ui.RESCANS_FILE,
    )
    rescans.resume(book.wanted)  # as the pull does
    discovery_run = ui.DiscoveryRun(
        lambda create=False: JobDB(paths.db, create=create, timeout=DB_TIMEOUT),
        lambda: prefs_file.load_prefs(paths.prefs),
        store,
        sources=on_file,
        fetch_page=lambda: discovery._DEFAULT_PAGE_FETCH,
        slots=limits.slots,
        usage=usage,
        backups=lambda: paths.runs,
        ai=discovery_ai,
    )
    browser_forms = None
    if agent_fill.unavailable() is None:  # outside every packet folder, as previews are
        browser_forms = ui.BrowserForms(
            _browser_forms_dir(paths.runs), _ui_form_args(args, paths.db)
        )
    return ui.Workspace(
        open_db=lambda create=False: JobDB(paths.db, create=create, timeout=DB_TIMEOUT),
        prefs=lambda: prefs_file.load_prefs(paths.prefs),
        applications=paths.applications,
        apply_args=_ui_apply_args(args, paths.db, paths.prefs),
        revise_args=_ui_revise_args(args, paths.db, paths.prefs),
        runs=ui.Runs(launch_from_ui, log_dir, slots=limits.slots, usage=usage, over_cap=over_cap),
        onboarding=store,
        pull=pull,
        database=str(paths.db),
        scan_run=ui.ScanRun(
            launch_from_ui,
            log_dir,
            scan_args,
            slots=limits.slots,
            usage=usage,
            on_done=book.keep_scan,  # the Companies tab's Status for each company
        ),
        ai=ai,
        credential=credential,
        backups=paths.runs,  # as `update --account` backs up: <runs>/<today>/backup
        own_ai=own_ai,
        folder=paths.folder,  # the Interview Prep section's stages, interviews and prep
        own_cap_defaults=router.own_default_caps(),
        prefs_path=paths.prefs,
        applicant_path=paths.applicant,
        book=book,
        company_scans=rescans,
        previews=previews.Previews(paths.runs / "previews"),  # outside every packet folder
        person=lambda: apply.applicant_name(ROOT, env),  # its applicant profile, else survey
        read_form=read_form,
        browser_forms=browser_forms,
        sources=on_file,
        discovery_fetch_page=discovery._DEFAULT_PAGE_FETCH,
        discovery=discovery_run,
    )


@dataclass(frozen=True)
class _SignIn:
    """Who signs people in to `job-pipeline ui`: Cloudflare Access (access) or the server's own
    accounts (users), and the local developer's email (the AI policy's stand-in)."""

    access: cloudflare_access.Settings | None = None
    users: app_users.UserStore | None = None
    local_owner: bool = False  # the owner makes their account without a code
    mailer: app_mailer.Mailer | None = None  # emails codes, when a mail server is set
    development_email: str | None = None


def _sign_in(profiles: Path) -> _SignIn:
    """AUTH_PROVIDER's sign-in, from the environment. RuntimeError for a setting that can't
    work: a missing Cloudflare setting, or the server's own accounts with no owner or with half
    a mail server."""
    if app_users.provider() == app_users.CLOUDFLARE:
        access = cloudflare_access.settings()
        return _SignIn(access=access, development_email=access.development_email)
    owner = accounts.owner()
    if not owner:
        raise RuntimeError(
            f"{app_users.PROVIDER_VAR}=app needs {accounts.OWNER_VAR}: the email of the account "
            "that manages the others"
        )
    local = os.environ.get("APP_ENV") == "development"
    mailer = app_mailer.from_env()
    store = app_users.UserStore(
        Path(profiles) / app_users.FILE, owner, open_sign_up=app_users.open_sign_up()
    )
    developer = owner if local else None
    return _SignIn(users=store, local_owner=local, development_email=developer, mailer=mailer)


def _sign_in_lines(sign_in: _SignIn, url: str) -> list[str]:
    """What the server says at start about signing in, with the owner's one-time setup link
    while the owner has no account on a server that isn't this computer."""
    store = sign_in.users
    if store is None:
        return []
    lines = [
        f"Sign-in: accounts of its own "
        f"(people need an invite code from the owner to create an account; owner {store.owner})"
    ]
    if sign_in.mailer is not None:
        lines.append(f"Email: invite and reset links go out through {sign_in.mailer.host}")
    if not sign_in.local_owner and (code := store.owner_setup_code()):
        lines.append(
            f"Owner setup: create {store.owner}'s account at {url}signin#invite={code} "
            "(works once, for 7 days; a restart makes a new one)"
        )
    return lines


def _ai_line(policy: accounts.Policy, host_ai: bool = True) -> str:
    """What the server says at start about who uses its AI login."""
    if not host_ai:
        return (
            "AI: every account uses only the AI it connects (to lend this server's, set "
            f"{llm.HOST_AI_VAR}=1 or {accounts.AI_VAR})"
        )
    if policy.ai_users is None:
        return "AI: every signed-in account may use the server's AI login"
    who = ", ".join(sorted(policy.ai_users)) or "nobody"
    return f"AI: {who} (others: set {accounts.AI_VAR})"


def _own_keys_line(secret: bool) -> str:
    """What the server says at start about accounts' own AI keys."""
    if secret:
        names = ", ".join(p.label for p in accounts.PROVIDERS.values())
        return f"Own AI: every account may connect their own AI in its Profile ({names})"
    return f"Own AI: off (set {accounts.SECRET_VAR}; make one with `job-pipeline secret-key`)"


def _profiles_line(access: bool) -> str:
    """What the server says at start about people's AI profiles in the portal."""
    if access:
        return "AI profiles: on (an account's own AI is the one its person set up in the portal)"
    return "AI profiles: off (only Cloudflare Access sign-in verifies whose email it is)"


# What the page's runs wrote in an account's runs folder, whose errors an earlier version kept
# whole: the reasons its AI was paused, each run's output, its progress and a scan's summary.
_RUN_RECORDS = (_LEDGER_FILE, "*/ui/*.log", f"*/ui/*/{progress.STATUS}", "*/ui/*.summary.json")


def _clean_saved(profiles: Path, ledger: Path) -> None:
    """Take AI keys out of what the server's ledger and each account's folder still hold from
    before: failures and run records saved by a version that kept a provider's words whole, and
    the logs of runs that were killed. For when the server starts, with no run going. Nothing in
    one account's folder keeps the others from being cleaned, or the server from starting: it
    starts no file after redact.START_SECONDS. What the pages and the export show comes first in
    every account, and the agents' logs, which can be big, last."""
    until = time.monotonic() + redact.START_SECONDS
    keys = redact.env_keys(os.environ)

    def book(folder: Path) -> CompanyBook:
        survey = onboarding.Onboarding(folder / "onboarding")
        return CompanyBook(survey.folder, survey=survey)

    def server_ledger(folder: Path) -> None:
        redact.clean_files(folder, [glob.escape(ledger.name)], keys, until, whole=True)

    steps = (
        lambda folder: onboarding.Onboarding(folder / "onboarding").clean_saved(),
        lambda folder: book(folder).clean_saved(),
        lambda folder: redact.clean_files(folder, [onboarding.PULL_FILE], keys, until, whole=True),
        lambda folder: redact.clean_files(folder / "runs", _RUN_RECORDS, keys, until, whole=True),
        lambda folder: agent.clean_logs(folder / "applications", folder / "runs", until=until),
    )
    log = logging.getLogger(__name__)
    folders = sorted(p for p in profiles.iterdir() if p.is_dir()) if profiles.is_dir() else []
    work = [(server_ledger, ledger.parent), *((clean, f) for clean in steps for f in folders)]
    for clean, folder in work:
        if time.monotonic() > until:
            log.warning(
                "stopped cleaning after %d seconds, at %s: some accounts' files may still name an "
                "AI key", redact.START_SECONDS, folder.name,
            )  # fmt: skip
            break
        try:
            clean(folder)
        except Exception as e:  # noqa: BLE001 - a damaged file can raise anything
            log.warning("couldn't clean %s: %s", folder.name, type(e).__name__)


def cmd_ui(args) -> int:
    """Serve the page with the job table and an Apply button per job, each signed-in account
    on its own files."""
    profiles = onboarding.profiles_folder(ROOT)
    try:
        sign_in = _sign_in(profiles)
    except RuntimeError as e:
        _print(f"error: {e}")
        return 2
    access_settings = sign_in.access
    if access_settings is not None and access_settings.bypass:
        _print("WARNING: Cloudflare Access development bypass is enabled")
    agent.parse(args.llm, args.model)  # a setting apply would refuse stops here
    policy = accounts.policy(development_email=sign_in.development_email)
    host_ai = llm.host_ai_opted_in()  # off by default: every account brings its own AI
    try:
        secret = accounts.credential(profiles).available()  # a bad secret stops here
        limits = _ui_limits()
    except (accounts.CredentialError, ValueError) as e:
        _print(f"error: {e}")
        return 2
    _clean_saved(profiles, _ai_ledger())
    # The survey's answers are the person's own, not scraped text. Drafting companies and
    # commute tiers and finding job boards may browse; job titles and their variants need no
    # web. Each goes to
    # the best model here, or to the account's own AI (own_ai) when it has its own key.
    chain = router.Router.load(ledger=_ai_ledger())
    settings = boards.board_settings()

    def find_board(company: str, careers: str, own_ai=None) -> dict:
        return llm.find_board(company, settings, own_ai or chain, careers=careers)

    ai_profiles = central_ai.profiles()
    # Elsewhere an email is only claimed (the page's own accounts) or assumed (the development
    # bypass): it must not open that person's AI.
    access = access_settings is not None and not access_settings.bypass
    verified = ai_profiles if access else None

    def build(user: dict) -> ui.Workspace:
        paths = accounts.own_paths(profiles, user)
        cred = central_ai.credential(paths.folder, user.get("email"), verified)
        # The server's own AI (its keys and CLI logins) only when the owner opted in.
        ai = host_ai and policy.may_use_ai(user)
        who = accounts.identity(user)
        return _ui_workspace(args, paths, ai, cred, find_board, limits, who)

    types = dict(onboarding.COMPANY_TYPES)

    def suggest(basis: dict, own_ai=None) -> list[dict]:
        count = basis.get("count", onboarding.SUGGEST_TOTAL)  # only as many as they asked for
        mix = onboarding.company_mix(basis["company_types"], count)
        return llm.suggest_companies(
            basis["fields"],
            basis["titles"],
            own_ai or chain,
            limit=count,
            company_types=[(value, types.get(value, value), n) for value, n in mix],
            home=basis["home"],
            listed=basis.get("listed", ()),  # the Companies tab's Find more companies
        )

    app = ui.App(
        workspace_for=ui.Workspaces(
            build, folder=lambda user: accounts.own_paths(profiles, user).folder
        ),
        suggest=suggest,
        suggest_titles=lambda fields, own_ai=None: llm.suggest_titles(fields, own_ai or chain),
        classify_company=lambda name, own_ai=None: llm.classify_company(
            name, list(onboarding.COMPANY_TYPES), own_ai or chain
        ),
        draft_commute=lambda home, own_ai=None: llm.draft_commute(home, own_ai or chain),
        draft_variants=lambda titles, own_ai=None: llm.title_variants(titles, own_ai or chain),
        rate_mission=lambda jobs, causes, own_ai=None: llm.rate_mission(
            jobs, causes, own_ai or chain
        ),
        hostname=os.environ.get("APP_HOSTNAME", "").strip() or None,
        bind_host=os.environ.get("APP_HOST", ui.HOST),
        access=cloudflare_access.Verifier(access_settings) if access_settings else None,
        users=sign_in.users,
        local_owner=sign_in.local_owner,
        mailer=sign_in.mailer,
    )
    try:
        server = ui.serve(app, args.port)
    except OSError as e:
        _print(f"error: can't serve on {ui.HOST}:{args.port}: {e} (pick another with --port)")
        return 2
    with server:
        _print(f"job-pipeline ui at {server.url} — Ctrl+C stops it, and any packet it is building")
        for line in _sign_in_lines(sign_in, server.url):
            _print(line)
        _print(_ai_line(policy, host_ai))
        if not verified:
            _print(_own_keys_line(secret))
        if ai_profiles is not None:
            _print(_profiles_line(access))
        _print(_limits_line(limits))
        _print(_browser_forms_line(agent_fill.unavailable()))
        if not args.no_browser and os.environ.get("APP_ENV") == "development":
            webbrowser.open(server.url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            _print("Stopped.")
    return 0


def cmd_secret_key(args) -> int:
    """Print a new secret for JOB_PIPELINE_SECRET_KEY, which encrypts accounts' own AI keys."""
    from cryptography.fernet import Fernet

    print(Fernet.generate_key().decode("ascii"))
    return 0


def cmd_models(args) -> int:
    """List the AI models --llm auto may use, whether each can run here and why not, and
    each account's spend against the budgets in the model list."""
    r = router.Router.load(ledger=_ai_ledger())
    rows = r.status()
    width = max(len(row["id"]) for row in rows)
    for row in rows:
        state = row["why"] or "ready"
        budgets = f"  [{'; '.join(row['budgets'])}]" if row["budgets"] else ""
        _print(f"{'+' if row['ready'] else '-'} {row['id']:<{width}}  {state}{budgets}")
    deciders = [d.id for d in r.deciders if not d.missing()]
    _print(f"Decision models: {', '.join(deciders) or 'none (set OPENROUTER_API_KEY)'}")
    _print(f"Ledger: {_ai_ledger()}")
    return 0


USAGE_WINDOWS = (("last 7 days", 7), ("last 30 days", 30))


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _usage_counts(counts: ai_usage.RunCounts, cap: int | None = None) -> str:
    packets = _plural(counts.packets, "packet") + (f" of {cap}" if cap is not None else "")
    parts = [f"{_plural(counts.apply, 'apply run')} ({packets})"]
    if counts.revise:
        parts.append(_plural(counts.revise, "revision"))
    parts.append(_plural(counts.scan, "scan"))
    if counts.failed:
        parts.append(f"{counts.failed} failed")
    if counts.unfinished:
        parts.append(f"{counts.unfinished} unfinished")
    return ", ".join(parts)


def _usage_run(run: ai_usage.Run) -> str:
    when = datetime.fromtimestamp(run.started).strftime("%Y-%m-%d %H:%M")
    what = f"jobs {', '.join(map(str, run.jobs))}" if run.jobs else ", ".join(run.companies)
    line = f"  {when}  {run.account}  {run.what}  {what}"
    if run.unfinished:
        return line
    return line + ("  no exit code" if run.code is None else f"  exit code {run.code}")


def _usage_lines(ledger: ai_usage.Ledger, caps: ui.DailyCaps) -> list[str]:
    """Each account's ui runs today (since local midnight) and over the last 7 and 30 days,
    with its daily cap on packets, then the failed and unfinished runs of the last 30 days."""
    now = ledger.clock()
    days = max(n for _, n in USAGE_WINDOWS)
    runs = ledger.runs(since=now - days * 86400)
    if not runs:
        return [f"No ui apply or scan runs in the last {days} days."]
    midnight = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    windows = [("today", midnight.timestamp())]
    windows += [(label, now - n * 86400) for label, n in USAGE_WINDOWS]
    lines = []
    for account in sorted({r.account for r in runs}):
        mine = [r for r in runs if r.account == account]
        lines.append(account)
        for label, since in windows:
            counts = ai_usage.RunCounts.of([r for r in mine if r.started >= since])
            cap = caps.for_account(account) if label == "today" else None
            lines.append(f"  {label}: {_usage_counts(counts, cap)}")
    for title, picked in (
        (f"Failed runs in the last {days} days:", [r for r in runs if r.failed]),
        ("Unfinished runs (still running, or the server stopped before they ended):",
         [r for r in runs if r.unfinished]),
    ):  # fmt: skip
        if picked:
            lines += ["", title, *map(_usage_run, picked)]
    return lines


def cmd_usage(args) -> int:
    """Print each ui account's apply and scan runs and packets from the server's ledger."""
    caps = _daily_caps()  # a bad value stops here, as it would stop the ui
    ledger_path = _ai_ledger()
    for line in _usage_lines(ai_usage.Ledger(ledger_path), caps):
        _print(line)
    _print(f"Ledger: {ledger_path} (run entries are kept about 31 days)")
    return 0


TOKEN_ACCOUNT_HELP = (
    "instead of EMAIL: the common name of the Cloudflare Access service token whose account "
    "this is, exactly as Access gives it"
)
ACCOUNT_NAME_HELP = (
    "give the account's sign-in email, or --token NAME for a service token's account"
)


def _named_account(args) -> dict[str, str] | None:
    """The signed-in identity an account command names: EMAIL, else --token's service token
    common name (kept as typed: Access compares it exactly). None, with the error printed, for
    neither, both, or an EMAIL that isn't one."""
    email = (args.email or "").strip().lower()
    token = args.token.strip() if args.token is not None else None
    if args.email is not None and token is not None:
        _print(f"error: give EMAIL or --token, not both: {ACCOUNT_NAME_HELP}")
        return None
    if token is not None:
        if not token:
            _print(f"error: --token needs the service token's common name: {ACCOUNT_NAME_HELP}")
            return None
        return {"common_name": token}
    if "@" not in email:
        what = f"{args.email!r} isn't an email" if args.email is not None else "no account given"
        _print(f"error: {what}: {ACCOUNT_NAME_HELP}")
        return None
    return {"email": email}


def cmd_import_account(args) -> int:
    """Copy this setup's job database, packets and prefs into one ui account, once."""
    user = _named_account(args)
    if user is None:
        return 2
    paths = accounts.own_paths(onboarding.profiles_folder(ROOT), user)
    name = paths.identity
    prefs, _ = prefs_file.resolve_prefs_path(args.prefs, os.environ.get("JOB_PIPELINE_PREFS"), ROOT)
    try:
        copied = accounts.import_files(paths, _db_path(args), apply.applications_root(ROOT), prefs)
    except accounts.AccountError as e:
        _print(f"error: {e}")
        return 1
    _print(f"Copied into {name}'s account ({paths.folder}): {', '.join(copied)}.")
    _print("The originals are untouched; delete them once the account looks right.")
    return 0


def cmd_remove_account(args) -> int:
    """Delete the folder of a ui account that may no longer sign in, once confirmed; never the
    owner's own. A service token's account (--token) is never the owner's, so it needs no
    OWNER_EMAIL; it is refused while ALLOWED_SERVICE_TOKENS still lists the token."""
    user = _named_account(args)
    if user is None:
        return 2
    paths = accounts.own_paths(onboarding.profiles_folder(ROOT), user)
    name = paths.identity  # the email, or the token's name
    if "email" in user:
        owner = accounts.owner()
        if owner is None:
            _print(
                f"error: set {accounts.OWNER_VAR} in .env to your own sign-in email first, so "
                "your own account can't be removed by mistake"
            )
            return 2
        if name == owner:
            _print(f"error: {name} is your own account ({accounts.OWNER_VAR}); it is never removed")
            return 1
        still, listed_in = accounts.may_sign_in(name), accounts.SIGN_IN_VAR
    else:
        still, listed_in = accounts.token_may_sign_in(name), accounts.TOKEN_SIGN_IN_VAR
    if still:
        _print(
            f"error: {name} is still in {listed_in}: take it out there and from the Access "
            "policy, restart the app, then remove the account"
        )
        return 1
    profiles = onboarding.profiles_folder(ROOT)
    store = None
    if "email" in user and (Path(profiles) / app_users.FILE).is_file():
        store = app_users.UserStore(Path(profiles) / app_users.FILE, accounts.owner() or "")
        if store.signs_in(name):
            _print(
                f"error: {name} can still sign in to the page: Turn sign-in off (or Remove "
                "sign-in) in People on the Account page first"
            )
            return 1
    if not paths.folder.is_dir():
        _print(f"error: {name} has no account folder at {paths.folder}")
        return 1
    held = accounts.contents(paths)
    _print(f"{name}'s account folder: {paths.folder}")
    _print(f"It holds: {', '.join(held) if held else 'no jobs, packets or survey answers'}.")
    if not args.yes:
        try:
            typed = input(f"This can't be undone. Type {name} to delete it: ")
        except EOFError:
            typed = ""
        typed = typed.strip()
        if (typed.lower() if "email" in user else typed) != name:
            _print("Nothing was deleted.")
            return 1
    try:
        accounts.remove_files(paths)
    except accounts.AccountError as e:
        _print(f"error: {e}")
        return 1
    if store is not None and store.signs_in(name) is not None:
        store.remove(name)  # turned off: so it can't be turned back on into an empty folder
    _print(f"Deleted {name}'s account and all of its files.")
    return 0


def cmd_users(args) -> int:
    """The ui's own sign-ins (AUTH_PROVIDER=app): list them, or make an invite or reset code
    for one email, to hand over yourself."""
    profiles = onboarding.profiles_folder(ROOT)
    store = app_users.UserStore(Path(profiles) / app_users.FILE, accounts.owner() or "")
    try:
        if args.users_cmd == "invite":
            code = store.invite(args.email)
            _print(f"Invite code for {args.email}: {code}")
            _print(f"Or send the link: <the page's address>/signin#invite={code}")
            _print("It works once, for 7 days.")
            return 0
        if args.users_cmd == "reset":
            code = store.reset_code(args.email)
            _print(f"Reset code for {args.email}: {code}")
            _print(f"Or send the link: <the page's address>/signin#reset={code}")
            _print("It works once, for 7 days; their other sessions end when they use it.")
            return 0
    except app_users.SignInError as e:
        _print(f"error: {e}")
        return 2
    listed = store.listing()
    rows = listed["users"]
    if not rows:
        _print(f"No accounts in {store.path}")
    width = max((len(u["email"]) for u in rows), default=0)
    for u in rows:
        state = "turned off" if u["disabled"] else "active"
        role = "  (owner)" if u["owner"] else ""
        last = u["last_sign_in"] or "never"
        _print(f"{u['email']:<{width}}  {u['name']}  {state}  last signed in {last}{role}")
    if rows:
        _print(f"{len(rows)} account{'s' if len(rows) != 1 else ''} in {store.path}")
    for invite in listed["invites"]:
        _print(f"Invited, not yet signed up: {invite['email']} (until {invite['expires']})")
    return 0


def cmd_accounts(args) -> int:
    """List the ui's accounts: whose each folder is, its jobs and when it was last used."""
    profiles = onboarding.profiles_folder(ROOT)
    rows = accounts.listing(profiles)
    if not rows:
        _print(f"No accounts in {profiles}")
        return 0
    width = max(len(r.identity or NOT_RECORDED) for r in rows)
    for r in rows:
        jobs = "no database" if r.jobs is None else f"{r.jobs} job{'s' if r.jobs != 1 else ''}"
        when = r.last_active.strftime("%Y-%m-%d %H:%M") if r.last_active else "never"
        _print(f"{r.identity or NOT_RECORDED:<{width}}  {jobs:<11}  last active {when}  "
               f"{r.folder.name}")  # fmt: skip
    _print(f"{len(rows)} account{'s' if len(rows) != 1 else ''} in {profiles}")
    return 0


NOT_RECORDED = "(not recorded)"  # a folder from before account.json, not used since


def _account_environ(args) -> dict[str, str]:
    """The settings that point this command at the --account's own files, as the ui's runs for
    it get them: its database, prefs, packets, applicant profile, browser profile and runs, the
    server's one AI ledger, for building packets its own resume/ else its Setup uploads, and for
    a scan its survey's job titles and the shared checklist left unticked. AccountError for an
    account with no folder, or with --db or --prefs given too."""
    if getattr(args, "db", None) or getattr(args, "prefs", None):
        raise accounts.AccountError(
            "--account uses the account's own database and prefs: drop --db and --prefs"
        )
    if getattr(args, "applicant", None):  # prefs from-survey
        raise accounts.AccountError(
            "--account uses the account's own applicant profile: drop --applicant"
        )
    paths = accounts.existing(onboarding.profiles_folder(ROOT), args.account)
    # before RUNS and the rest point elsewhere
    env = paths.environ() | _server_shared() | _server_private()
    if args.cmd == "scan":  # as the ui scans for it
        args.no_tick = True  # companies.md is the server's, shared by every account
        args.survey = args.survey or str(paths.onboarding)  # its survey's job titles
    elif args.cmd == "add":  # where the account's scans keep each company's culture score
        args.survey = str(paths.onboarding)
    return env


@contextlib.contextmanager
def _environ(values: dict[str, str]):
    """os.environ with values set, put back as it was afterwards."""
    before = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for k, v in before.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


ACCOUNT_HELP = (
    "work on this `job-pipeline ui` account's own files (its sign-in email); "
    "`job-pipeline accounts` lists them"
)


def _account_flag(p: argparse.ArgumentParser) -> None:
    p.add_argument("--account", metavar="EMAIL", help=ACCOUNT_HELP)


TRACKED_FLAGS = ("status", "submitted", "network", "interview", "notes")  # spelled out in update


def _correction_help(key: str, field: edits.Field) -> str:
    """Help for an `update` flag that corrects a scanned field (edits.read reads its value)."""
    if key == "apply_url":
        return "the link where you apply, when it isn't the posting's page; '' clears it"
    spec = edits.spec(key) or {}
    if field.kind in ("choice", "multi"):
        hint = "one of: " + ", ".join(o for o in spec["options"] if o)
        if field.kind == "multi":
            hint = "documents, comma-separated, e.g. 'Resume, Cover Letter (optional)'; " + hint
    elif field.kind == "int":
        hint = f"a whole number from {field.low} to {field.high}"
    elif "placeholder" in spec:
        hint = f"e.g. {spec['placeholder']}"
    else:
        hint = "text"
    return f"correct the job's {key.replace('_', ' ')} ({hint}); '' clears it"


DB_HELP = "job database (default: JOB_PIPELINE_DB from .env, else jobs.db)"
PREFS_HELP = "prefs file (default: JOB_PIPELINE_PREFS from .env, else prefs.yaml if present)"
COMPANIES_HELP = (
    "the company checklist (default: JOB_PIPELINE_COMPANIES from .env, else companies.md)"
)
SOURCES_HELP = "company sources (default: JOB_PIPELINE_SOURCES from .env, else sources.yaml)"


def _positive(text: str) -> int:
    n = int(text)
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more, not {n}")
    return n


def _port(text: str) -> int:
    try:
        n = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a port number: {text!r}") from None
    if not 0 <= n <= 65535:
        raise argparse.ArgumentTypeError(f"must be 0 to 65535, not {n}")
    return n


def _minutes(text: str) -> float:
    try:
        n = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number of minutes: {text!r}") from None
    if not (0 < n < float("inf")):
        raise argparse.ArgumentTypeError(f"must be more than 0 minutes, not {text}")
    return n


def _packet_flags(p: argparse.ArgumentParser) -> None:
    """The flags that shape a packet build, for `apply` and `add`."""
    p.add_argument(
        "--timeout",
        type=_minutes,
        default=30.0,
        metavar="MIN",
        help="minutes each headless agent run may take (default 30)",
    )
    p.add_argument(
        "--interactive",
        action="store_true",
        help="drive the agent yourself in this terminal, so it can ask you questions",
    )
    p.add_argument(
        "--optional-letters", action="store_true", help="write cover letters marked optional too"
    )
    p.add_argument(
        "--force", action="store_true", help="build even when the posting has a rule on using AI"
    )
    p.add_argument(
        "--essays",
        action="store_true",
        help="draft answers to the form's required essay questions into answers.md "
        "(never for a posting with a rule on using AI)",
    )


def _progress_flag(p: argparse.ArgumentParser) -> None:
    """--progress DIR: where a run the ui started reports what it is doing and asks the
    person its agent's questions (progress.py). Not for the terminal, so not in --help."""
    p.add_argument("--progress", metavar="DIR", help=argparse.SUPPRESS)


def _filters(p: argparse.ArgumentParser) -> None:
    p.add_argument("--company", help="company name contains this text")
    p.add_argument("--category", help="category contains this text, e.g. FDE")
    p.add_argument("--status", choices=STATUSES, help="only jobs with this status")
    p.add_argument(
        "--max-per-company", type=_positive, metavar="N", help="only the best N jobs per company"
    )
    p.add_argument("--prefs", help=PREFS_HELP)


def _order_flag(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--order",
        choices=("rank", "yours"),
        default="rank",
        help="rank: best first (default); yours: the order you dragged the jobs into in the ui",
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="job-pipeline", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="scan companies and add matches to the job database")
    s.add_argument("--companies", default=_data_default(COMPANIES_VAR), help=COMPANIES_HELP)
    s.add_argument("--sources", default=_data_default(SOURCES_VAR), help=SOURCES_HELP)
    s.add_argument("--db", help=DB_HELP)
    s.add_argument("--only", nargs="+", metavar="NAME", help="scan just these companies")
    s.add_argument("--category", help="scan companies whose heading contains this text")
    s.add_argument(
        "--llm",
        default=llm.DEFAULT_LLM,
        help="'auto' (default) sends each task to the best model set up here (see "
        "ai_models.yaml); or a CLI fallback order, comma-separated, each optionally name:model "
        f"(e.g. {llm.DEFAULT_CHAIN}; models {llm.DEFAULT_MODELS}); or 'none' for regex only",
    )
    s.add_argument("--model", help="model for the first LLM in an --llm chain")
    s.add_argument("--workers", type=int, default=4, help="companies scanned at once")
    s.add_argument("--rescan", action="store_true", help="include companies already ticked")
    s.add_argument("--dry-run", action="store_true", help="print matches; don't touch the database")
    s.add_argument("--no-tick", action="store_true", help="don't tick companies in the checklist")
    s.add_argument("--prefs", help=PREFS_HELP)
    s.add_argument(
        "--account",
        metavar="EMAIL",
        help=ACCOUNT_HELP + "; it never ticks the shared checklist",
    )
    s.add_argument(
        "--survey",
        metavar="FOLDER",
        help="a ui account's setup survey folder (holding answers.json): look for its job "
        "titles at its experience level instead of the AI/ML and forward-deployed roles",
    )
    s.add_argument(
        "--survey-companies",
        action="store_true",
        help="scan the companies the --survey kept ticked in Setup instead of the --companies "
        "checklist (which is left unticked)",
    )
    s.add_argument(
        "--summary",
        metavar="PATH",
        help="also write how each company went (scanned, skipped for having no job board, or "
        "failed, with the reason) to this JSON file",
    )
    s.set_defaults(func=cmd_scan)

    pr = sub.add_parser("probe", help="test one source, e.g. probe greenhouse board=anthropic")
    pr.add_argument("source", help="a job board source, e.g. greenhouse, lever, workday")
    pr.add_argument(
        "params", nargs="*", metavar="key=value", help="the source's parameters, e.g. board=acme"
    )
    pr.add_argument("--query", help="search for this instead of the default AI/ML keywords")
    pr.set_defaults(func=cmd_probe)

    ls = sub.add_parser("list", help="show jobs in the database, best first (see prefs.yaml)")
    _filters(ls)
    _order_flag(ls)
    ls.add_argument(
        "--removed", action="store_true", help="only the jobs you removed (`restore` puts one back)"
    )
    ls.add_argument("--db", help=DB_HELP)
    _account_flag(ls)
    ls.set_defaults(func=cmd_list)

    cl = sub.add_parser(
        "check-links",
        help="check that each saved job's link still opens its posting (removes nothing)",
    )
    cl.add_argument("--company", help="company name contains this text")
    cl.add_argument("--sources", default=_data_default(SOURCES_VAR), help=SOURCES_HELP)
    cl.add_argument("--db", help=DB_HELP)
    _account_flag(cl)
    cl.set_defaults(func=cmd_check_links)

    rr = sub.add_parser(
        "rerate-mission",
        help="rate stored jobs' mission fit again after your causes (prefs mission) change, "
        "without a scan",
    )
    rr.add_argument("--llm", default=llm.DEFAULT_LLM, help="as for scan (default: auto)")
    rr.add_argument("--model", help="model for the first LLM in an --llm chain")
    rr.add_argument("--db", help=DB_HELP)
    rr.add_argument("--prefs", help=PREFS_HELP)
    _account_flag(rr)
    rr.set_defaults(func=cmd_rerate_mission)

    rm = sub.add_parser(
        "remove", help="remove jobs you don't want, e.g. remove 12: scans never add them again"
    )
    rm.add_argument(
        "ids", type=int, nargs="+", metavar="id", help="job id from `job-pipeline list`"
    )
    rm.add_argument("--db", help=DB_HELP)
    _account_flag(rm)
    rm.set_defaults(func=cmd_remove)

    rs = sub.add_parser("restore", help="put removed jobs back, e.g. restore 12")
    rs.add_argument(
        "ids", type=int, nargs="+", metavar="id", help="job id from `job-pipeline list --removed`"
    )
    rs.add_argument("--db", help=DB_HELP)
    _account_flag(rs)
    rs.set_defaults(func=cmd_restore)

    u = sub.add_parser("update", help="record progress on one job, e.g. update 12 --status applied")
    u.add_argument("id", type=int, help="job id from `job-pipeline list`")
    u.add_argument("--status", help=f"one of: {', '.join(STATUSES)}")
    u.add_argument(
        "--submitted",
        metavar="DATE",
        help="date you applied (YYYY-MM-DD; --status applied fills in today when it's empty); "
        "'' clears",
    )
    u.add_argument("--network", help="who you know there, or Yes/No")
    u.add_argument("--interview", metavar="DATE", help="interview date (YYYY-MM-DD); '' clears")
    u.add_argument("--notes", help="your notes on the job (replaces them)")
    for key, field in edits.FIELDS.items():
        if key not in TRACKED_FLAGS:
            u.add_argument(f"--{key.replace('_', '-')}", help=_correction_help(key, field))
    u.add_argument(
        "--unmark",
        action="append",
        metavar="FIELD",
        help="let scans update a field you corrected again (its value stays until one does); "
        "repeat it or separate fields with commas, e.g. --unmark pay,title",
    )
    u.add_argument("--db", help=DB_HELP)
    _account_flag(u)
    u.set_defaults(func=cmd_update)

    a = sub.add_parser(
        "apply",
        help="build application packets (tailored resume, cover letter, notes) for jobs",
        description="Build an application packet for each job: re-read its posting, have an "
        "agent tailor your resume (and a cover letter when one is asked for) with your prompts, "
        "and mark it ready for you to review and submit. Give ids first, then flags.",
    )
    a.add_argument(
        "ids", nargs="*", type=int, metavar="ID", help="job ids from `job-pipeline list`"
    )
    a.add_argument("--top", type=_positive, metavar="N", help="the best-ranked N new jobs")
    a.add_argument("--company", help="with --top: company name contains this text")
    a.add_argument("--category", help="with --top: category contains this text, e.g. FDE")
    a.add_argument(
        "--max-per-company", type=_positive, metavar="N", help="with --top: at most N per company"
    )
    a.add_argument(
        "--llm",
        default="claude",
        help="the agent: claude (default) or copilot (experimental), optionally name:model",
    )
    a.add_argument("--model", help="model for the agent")
    _packet_flags(a)
    a.add_argument("--rebuild", action="store_true", help="build packets of ready jobs again")
    a.add_argument(
        "--essays-only",
        action="store_true",
        help="draft just the essay answers again, for the resume and letter the job's last "
        "build checked (after a failed --essays run, or for a ready packet)",
    )
    a.add_argument(
        "--open", action="store_true", help="open each job's apply page and packet folder"
    )
    a.add_argument(
        "--fill",
        action="store_true",
        help="then fill each job's Greenhouse, Lever, Ashby or Workable form, in its own tab of "
        "one browser, from applicant.yaml and the packet, stopping before Submit (needs the "
        "fill extra)",
    )
    a.add_argument(
        "--agent-fill",
        action="store_true",
        help="fill unreadable forms (Workday, Oracle, SmartRecruiters, Eightfold, llm) "
        "with a locked-down browser agent (Claude Code + Playwright MCP) from applicant.yaml "
        "and the packet, stopping before Submit, one after another in tabs of one browser that "
        "stays open for you; needs the fill extra (experimental)",
    )
    a.add_argument(
        "--dry-run",
        action="store_true",
        help="show the jobs, packets and prompts; read, run and write nothing",
    )
    a.add_argument("--db", help=DB_HELP)
    a.add_argument("--prefs", help=PREFS_HELP)
    a.add_argument("--sources", default=_data_default(SOURCES_VAR), help=SOURCES_HELP)
    _progress_flag(a)
    _account_flag(a)
    a.set_defaults(func=cmd_apply)

    rv = sub.add_parser(
        "revise",
        help="change one piece of a built packet (its resume, say) as you ask",
        description="Have the agent change a built packet's resume, cover letter, essay "
        "answers or references as you ask, keeping the rest, and check it as a build does.",
    )
    rv.add_argument("id", type=int, metavar="ID", help="a job id with a built packet")
    rv.add_argument("piece", choices=sorted(apply.REVISABLE), help="what to change")
    rv.add_argument(
        "--request",
        help="what to change, in your words; with --add, what the form asks for it (for the "
        "essay answers, the questions, separated by blank lines)",
    )
    rv.add_argument(
        "--add", action="store_true",
        help="write a piece the packet doesn't have yet, because the application form asks for "
        "it; for answers the packet has, draft more questions after them",
    )  # fmt: skip
    rv.add_argument(
        "--undo", action="store_true",
        help="instead, put back the version the last change replaced (one change at a time)",
    )  # fmt: skip
    rv.add_argument("--llm", default="claude", help="the agent: claude (default) or copilot")
    rv.add_argument("--model", help="model for the agent")
    rv.add_argument(
        "--timeout", type=_minutes, default=30.0, metavar="MIN",
        help="minutes the agent run may take (default 30)",
    )  # fmt: skip
    rv.add_argument("--db", help=DB_HELP)
    rv.add_argument("--prefs", help=PREFS_HELP)
    rv.add_argument("--sources", default=_data_default(SOURCES_VAR), help=SOURCES_HELP)
    _progress_flag(rv)
    _account_flag(rv)
    rv.set_defaults(func=cmd_revise)

    rf = sub.add_parser(
        "read-form",
        help="read a job's application form with a browser agent (for boards whose form "
        "can't be read otherwise)",
        description="Have a locked-down browser agent (Claude Code + Playwright MCP) read the "
        "job's application form and list what it asks. Nothing is filled in or sent.",
    )
    rf.add_argument("id", type=int, metavar="ID", help="a job id from `job-pipeline list`")
    rf.add_argument("--out", metavar="FILE", help="keep what it read in this JSON file")
    rf.add_argument("--headless", action="store_true", help="run the browser without a window")
    rf.add_argument("--model", help="model for the agent")
    rf.add_argument(
        "--timeout", type=_minutes, default=5.0, metavar="MIN",
        help="minutes the read may take (default 5)",
    )  # fmt: skip
    rf.add_argument("--db", help=DB_HELP)
    rf.add_argument("--sources", default=_data_default(SOURCES_VAR), help=SOURCES_HELP)
    _progress_flag(rf)
    _account_flag(rf)
    rf.set_defaults(func=cmd_read_form)

    rn = sub.add_parser(
        "rename-documents",
        help="name built packets' resumes and cover letters after you, without a rebuild",
        description="Rename the resume and cover letter of packets built before your name was "
        "known (<packet>_Resume.docx) to First_Last_Resume.docx, as builds now name them, "
        "with their kept versions, so review, undo and --essays-only keep working. A document "
        "open in Word, or a name already taken, leaves that packet as it was.",
    )
    rn.add_argument(
        "ids", type=int, nargs="*", metavar="id", help="job ids (default: every built packet)"
    )
    rn.add_argument("--db", help=DB_HELP)
    _account_flag(rn)
    rn.set_defaults(func=cmd_rename_documents)

    ad = sub.add_parser(
        "add",
        help="enter one job by hand, or a file of links, and offer to build its packet",
        description="Add a job you found yourself: give its link or paste its posting, confirm "
        "the details an AI step drafts, and optionally build its application packet.",
    )
    ad.add_argument("link", nargs="?", metavar="LINK", help="the job's web link")
    ad.add_argument("--company", help="the company (skips that question)")
    ad.add_argument("--title", help="the job title (skips that question)")
    ad.add_argument("--location", help="where the job is, e.g. 'Boston, MA' (skips that question)")
    ad.add_argument("--category", help="any label for the kind of role")
    ad.add_argument("--posting-file", metavar="PATH", help="a text file with the posting")
    ad.add_argument("--file", metavar="PATH", help="add every link in this file, one per line")
    ad.add_argument(
        "--apply",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="build the packet after saving, or don't (default: ask)",
    )
    ad.add_argument(
        "--llm",
        default=llm.DEFAULT_LLM,
        help=f"AI that drafts the details: 'auto' (default), {llm.POSTING_CHAIN}, or 'none'",
    )
    ad.add_argument("--model", help="model for the first LLM in an --llm chain")
    ad.add_argument(
        "--agent", default="claude", help="the agent that builds a packet: claude or copilot"
    )
    _packet_flags(ad)
    ad.add_argument(
        "--open", action="store_true", help="open the job's apply page and packet folder"
    )
    ad.add_argument("--db", help=DB_HELP)
    ad.add_argument("--prefs", help=PREFS_HELP)
    ad.add_argument("--sources", default=_data_default(SOURCES_VAR), help=SOURCES_HELP)
    _account_flag(ad)
    ad.set_defaults(
        func=cmd_add, rebuild=False, essays_only=False, dry_run=False, fill=False, survey=None
    )

    e = sub.add_parser("export", help="write jobs to a .xlsx or .csv file (a read-only copy)")
    e.add_argument("file", help="the file to write: .xlsx or .csv")
    _filters(e)
    _order_flag(e)
    e.add_argument("--db", help=DB_HELP)
    _account_flag(e)
    e.set_defaults(func=cmd_export)

    im = sub.add_parser("import-xlsx", help="one-time import of the old Excel job log")
    im.add_argument("file", help="the Excel job log (.xlsx)")
    im.add_argument(
        "--delete",
        action="store_true",
        help="delete the workbook after checking every row made it into the database",
    )
    im.add_argument("--db", help=DB_HELP)
    _account_flag(im)
    im.set_defaults(func=cmd_import_xlsx)

    pf = sub.add_parser("prefs", help="manage your prefs file")
    pfs = pf.add_subparsers(dest="prefs_cmd", required=True)
    bc = pfs.add_parser(
        "build-commute", help="draft the commute tiers around your home with a web-browsing LLM"
    )
    bc.add_argument("--home", required=True, help="your town, e.g. 'Arden, ME'")
    bc.add_argument("--force", action="store_true", help="replace an existing commute table")
    bc.add_argument(
        "--llm",
        default=llm.DEFAULT_LLM,
        help="'auto' (default) or a CLI fallback order with copilot or claude",
    )
    bc.add_argument("--model", help="model for the first LLM in an --llm chain")
    bc.add_argument("--prefs", help=PREFS_HELP)
    _account_flag(bc)
    bc.set_defaults(func=cmd_build_commute)
    fs = pfs.add_parser(
        "from-survey",
        help="fill your prefs and applicant profile from the setup survey's answers",
        description="Set home, commute tiers and rank in the prefs file, and name, email, links "
        "and work authorization in the applicant profile, from the ui's setup survey. Other "
        "keys and comments stay; a file whose own values differ is left alone unless --force.",
    )
    where = fs.add_mutually_exclusive_group(required=True)
    where.add_argument(
        "--account", "--email", dest="account", metavar="EMAIL",
        help=ACCOUNT_HELP + " (--email is its older spelling)",
    )  # fmt: skip
    where.add_argument("--survey", help="the survey's folder (the one holding answers.json)")
    fs.add_argument(
        "--prefs",
        help="with --survey: prefs file to fill (default: JOB_PIPELINE_PREFS or prefs.yaml)",
    )
    fs.add_argument(
        "--applicant",
        help="with --survey: applicant profile to fill (default: JOB_PIPELINE_APPLICANT "
        "or applicant.yaml)",
    )
    fs.add_argument("--force", action="store_true", help="replace values that differ")
    fs.add_argument("--dry-run", action="store_true", help="show the changes, write nothing")
    fs.set_defaults(func=cmd_from_survey)

    w = sub.add_parser(
        "ui",
        help="serve each account its own jobs and profile in a web page, with Apply buttons",
        description="Serve the page: each signed-in account's own job table with every "
        "property, best first, and its profile. Apply builds a new job's packet with "
        "`job-pipeline apply` in the background, one at a time; Open shows a built packet.",
    )
    w.add_argument(
        "--port",
        type=_port,
        default=int(os.environ.get("APP_PORT", ui.DEFAULT_PORT)),
        help=f"default {ui.DEFAULT_PORT}; 0: any",
    )
    w.add_argument("--no-browser", action="store_true", help="don't open the page in a browser")
    w.add_argument(
        "--llm", default="claude", help="the agent Apply runs: claude (default) or copilot"
    )
    w.add_argument("--model", help="model for the agent")
    w.add_argument(
        "--timeout",
        type=_minutes,
        default=30.0,
        metavar="MIN",
        help="minutes each agent run may take (default 30)",
    )
    w.add_argument(
        "--optional-letters", action="store_true", help="write cover letters marked optional too"
    )
    w.add_argument(
        "--essays",
        action="store_true",
        help="draft answers to the form's required essay questions into answers.md",
    )
    w.add_argument("--companies", default=_data_default(COMPANIES_VAR), help=COMPANIES_HELP)
    w.add_argument("--sources", default=_data_default(SOURCES_VAR), help=SOURCES_HELP)
    w.set_defaults(func=cmd_ui)

    ia = sub.add_parser(
        "import-account",
        help="copy this setup's job database, packets and prefs into one ui account",
        description="Copy the job database (--db), the applications folder and the prefs file "
        "into the `job-pipeline ui` account that signs in with EMAIL (or the service token "
        "--token names), so it starts with them. Run it once, before that account has jobs "
        "(removed ones count), packets or interview prep of its own; the originals are "
        "left as they are.",
    )
    ia.add_argument("email", metavar="EMAIL", nargs="?", help="the account's sign-in email")
    ia.add_argument("--token", metavar="NAME", help=TOKEN_ACCOUNT_HELP)
    ia.add_argument("--db", help=DB_HELP)
    ia.add_argument("--prefs", help=PREFS_HELP)
    ia.set_defaults(func=cmd_import_account)

    ra = sub.add_parser(
        "remove-account",
        help="delete the files of a ui account that may no longer sign in",
        description="Delete the `job-pipeline ui` account that signed in with EMAIL: its whole "
        "folder, with its job database, prefs, survey answers and uploads, packets and run "
        "logs. Run it after taking EMAIL out of ALLOWED_EMAILS (or, with --token, the "
        "service token out of ALLOWED_SERVICE_TOKENS). It asks you to type the email (or token "
        "name) again, and never removes OWNER_EMAIL's own account.",
    )
    ra.add_argument("email", metavar="EMAIL", nargs="?", help="the account's sign-in email")
    ra.add_argument("--token", metavar="NAME", help=TOKEN_ACCOUNT_HELP)
    ra.add_argument("--yes", action="store_true", help="don't ask to confirm")
    ra.set_defaults(func=cmd_remove_account)

    ac = sub.add_parser(
        "accounts",
        help="list the ui's accounts: each one's email, job count and last activity",
    )
    ac.set_defaults(func=cmd_accounts)

    us = sub.add_parser(
        "users",
        help="list the ui's own sign-ins, or make an invite or reset code for one email",
        description="With AUTH_PROVIDER=app, `job-pipeline ui` has accounts of its own, kept "
        "in users.db in the profiles folder. List them (the default), or make the code that "
        "lets EMAIL create its account (invite) or set a new password (reset). Hand the code "
        "over yourself: this command sends no email. The owner does the same from the Account "
        "page, which can email the link when a mail server is set (SMTP_HOST).",
    )
    uss = us.add_subparsers(dest="users_cmd")
    uss.add_parser("list", help="every account, its status and last sign-in, and open invites")
    for name, text in (
        ("invite", "make an invite code for EMAIL to create its account with"),
        ("reset", "make a reset code for EMAIL's account to set a new password with"),
    ):
        one = uss.add_parser(name, help=text)
        one.add_argument("email", metavar="EMAIL")
    us.set_defaults(func=cmd_users, users_cmd="list")

    sk = sub.add_parser(
        "secret-key",
        help=f"print a new {accounts.SECRET_VAR} for the ui accounts' own AI keys",
        description=f"Print a new secret to put in .env as {accounts.SECRET_VAR}: `job-pipeline "
        "ui` encrypts each account's own AI key with it. Changing it later means every account "
        "saves its key again.",
    )
    sk.set_defaults(func=cmd_secret_key)

    mo = sub.add_parser(
        "models", help="list the AI models --llm auto may use and whether each can run here"
    )
    mo.set_defaults(func=cmd_models)

    us = sub.add_parser(
        "usage",
        help="list each ui account's apply and scan runs and packets, and the failed ones",
        description="Count each ui account's apply runs and the packets they built, its "
        "revisions and its scans, today and over the last 7 and 30 days, from the usage ledger "
        f"({AI_LEDGER_VAR}), then list the runs that failed and those with no end recorded. "
        "The ledger keeps run entries about 31 days.",
    )
    us.set_defaults(func=cmd_usage)

    c = sub.add_parser("check", help="check every checklist company has a usable source")
    c.add_argument("--companies", default=_data_default(COMPANIES_VAR), help=COMPANIES_HELP)
    c.add_argument("--sources", default=_data_default(SOURCES_VAR), help=SOURCES_HELP)
    c.set_defaults(func=cmd_check)

    cp = sub.add_parser(
        "check-prompts",
        help="check the bundled prompts match your prompt library's copies",
        description="Compare each prompt shipped with job-pipeline with the same-named one in "
        "your prompts folder: copies must match, and an adapted prompt's library file must be "
        "unchanged since it was ported. Changes nothing.",
    )
    cp.add_argument(
        "--prompts-dir",
        help="your prompts folder (default: JOB_PIPELINE_PROMPTS_DIR, else PROMPTS_DIR)",
    )
    cp.add_argument("--diff", action="store_true", help="show how each differing copy differs")
    cp.set_defaults(func=cmd_check_prompts)
    return p


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    load_env(ROOT / ".env")
    args = build_parser().parse_args(argv)
    _seed_data_files()  # before any command reads them
    env: dict[str, str] = {}
    if getattr(args, "account", None):
        try:
            env = _account_environ(args)
        except accounts.AccountError as e:
            _print(f"error: {e}")
            return 2
    try:
        with _environ(env):
            return args.func(args)
    except (FileNotFoundError, ValueError, llm.LLMError, DBError, sqlite3.Error) as e:
        _print(f"error: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
