"""job-scan command line."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import date
from pathlib import Path

from . import llm, rank
from . import prefs as prefs_file
from .companies import attach_sources, load_sources, parse_checklist, tick
from .db import DBError, JobDB, JobNotFound
from .match import prefilter
from .models import STATUSES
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
    """The prefs for this command: --prefs, else JOB_SCAN_PREFS, else prefs.yaml if present."""
    return prefs_file.load(args.prefs, os.environ.get("JOB_SCAN_PREFS"), ROOT)


def _dry_run_line(job, prefs: Prefs) -> str:
    s = rank.summary(rank.record(job), prefs)
    form = f"form: {job.essays} essays" if job.form_read else "no form"
    effort = f"effort {s['effort']} ({', '.join(job.materials or ['Resume'])}; {form})"
    parts = [f"[{job.category}] {job.title}", s["where"], s["pay"], effort, job.url]
    return " — ".join(p for p in parts if p)


def cmd_scan(args) -> int:
    prefs = _prefs(args)  # once, here on the main thread, before anything is written
    companies = parse_checklist(Path(args.companies).read_text(encoding="utf-8"))
    if not companies:
        _print(f"No '- [ ] Company' items found in {args.companies}")
        return 2
    missing = attach_sources(companies, load_sources(Path(args.sources)))

    chosen = companies
    if args.only:
        wanted = {n.lower() for n in args.only}
        chosen = [c for c in companies if c.name.lower() in wanted]
        unknown = wanted - {c.name.lower() for c in chosen}
        if unknown:
            _print(f"Not in the checklist: {', '.join(sorted(unknown))}")
            return 2
    elif not args.rescan:
        chosen = [c for c in chosen if not c.checked]
    if args.category:
        chosen = [c for c in chosen if args.category.lower() in c.category.lower()]
    skipped = [c.name for c in chosen if c.name in missing]
    off = [c.name for c in chosen if c.source == "none"]
    chosen = [c for c in chosen if c.name not in missing and c.source != "none"]
    if skipped:
        _print(f"No sources.yaml entry (skipped): {', '.join(skipped)}")
    if off:
        _print(f"source: none in sources.yaml (skipped): {', '.join(off)}")
    if not chosen:
        _print("Nothing to scan (all ticked? use --rescan or --only).")
        return 0

    backend = None if args.llm == "none" else llm.Chain.parse(args.llm, args.model)
    today = date.today().isoformat()
    run_dir = ROOT / "runs" / today
    run_dir.mkdir(parents=True, exist_ok=True)

    db = None if args.dry_run else _open_db(args, backup=True)
    _print(f"Scanning {len(chosen)} companies with LLM={args.llm} ...")
    totals = {"companies": 0, "errors": 0, "matches": 0, "added": 0}
    updated: list[int] = []
    filtered: Counter[str] = Counter()
    all_results: list[Result] = []
    try:
        with ThreadPoolExecutor(args.workers) as pool:
            futures = {pool.submit(scan_company, c, backend, prefs): c for c in chosen}
            for fut in as_completed(futures):
                res = fut.result()
                all_results.append(res)
                c = res.company
                totals["companies"] += 1
                _write_report(run_dir, res)
                if res.error:
                    totals["errors"] += 1
                    _print(f"  ✗ {c.name}: {res.error}")
                    continue
                totals["matches"] += len(res.matches)
                filtered.update(reason for _, reason in res.filtered)
                fde = sum(1 for j in res.matches if j.category == "FDE")
                _print(
                    f"  ✓ {c.name}: {res.fetched} postings, {len(res.candidates)} candidates, "
                    f"{len(res.matches)} matches"
                    + (f" ({fde} FDE)" if fde else "")
                    + (f", {len(res.filtered)} filtered" if res.filtered else "")
                    + (f" [{'; '.join(res.notes)}]" if res.notes else "")
                )
                if db is None:
                    for j in res.matches:
                        _print(f"      {_dry_run_line(j, prefs)}")
                    continue
                try:
                    added = db.add(res.matches, today)
                    totals["added"] += added.added
                    updated.extend(added.updated)
                except DBError as e:  # e.g. locked: report it, keep scanning, don't tick
                    totals["errors"] += 1
                    _print(f"  ✗ {c.name}: matches not saved: {e}")
                    continue
                if not args.no_tick:
                    tick(Path(args.companies), c.name)
    finally:
        if db is not None:
            db.close()

    changed = (
        f", {len(updated)} existing jobs updated ({', '.join(f'#{i}' for i in updated)})"
        if updated
        else ""
    )
    _print(
        f"\nDone: {totals['companies']} companies, {totals['matches']} matches, "
        f"{totals['added']} new jobs{changed}, {totals['errors']} errors. Reports: {run_dir}"
    )
    if filtered:
        reasons = ", ".join(f"{n} {reason}" for reason, n in filtered.most_common())
        _print(f"Filtered out {filtered.total()}: {reasons}")
    if backend is not None:
        _print(f"LLM usage: {backend.usage()}")
    fdes = [j for r in all_results for j in r.matches if j.category == "FDE"]
    if fdes:
        _print("\nForward-deployed roles:")
        for j in fdes:
            _print(f"  {j.company}: {j.title} — {j.location} — {j.url}")
    return 0 if totals["errors"] == 0 else 1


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


def find_root(start: Path) -> Path:
    """The job-scan project folder at or above start (where .env, jobs.db and runs/ live);
    start itself when it isn't inside one."""
    for d in (start, *start.parents):
        py = d / "pyproject.toml"
        if py.is_file() and 'name = "job-scan"' in py.read_text(encoding="utf-8"):
            return d
    return start


ROOT = find_root(Path.cwd())
DB_TIMEOUT = 30.0  # seconds to wait for another program's write lock


def _db_path(args) -> Path:
    """--db (relative to the current folder), else JOB_SCAN_DB from the environment or .env
    (relative to the project), else jobs.db in the project."""
    if args.db:
        return Path(args.db)
    env = os.environ.get("JOB_SCAN_DB")
    return ROOT / env if env else ROOT / "jobs.db"  # an absolute env path wins over ROOT


def _open_db(args, backup: bool = False, create: bool = True) -> JobDB:
    """Open the job database; with backup, copy it to runs/<today>/backup before writing."""
    backup_dir = ROOT / "runs" / date.today().isoformat() / "backup" if backup else None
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
    if r.get("packet"):  # the folder `job-scan apply` built, inside the applications folder
        line += f" · packet {r['packet']}"
    return line


def _ranked(args, prefs: Prefs) -> list[dict]:
    """The matching rows best first, at most --max-per-company per company."""
    with _open_db(args, create=False) as db:
        rows = db.list(company=args.company, category=args.category, status=args.status)
    return rank.rank_rows(rows, prefs, args.max_per_company)


def cmd_list(args) -> int:
    prefs = _prefs(args)
    rows = _ranked(args, prefs)
    marks = rank.similar_to(rows)
    for r in rows:
        _print(_fmt(r, prefs, marks.get(r["id"])))
    _print(f"{len(rows)} jobs")
    return 0


def cmd_update(args) -> int:
    fields = {
        k: getattr(args, k)
        for k in ("status", "submitted", "network", "interview", "notes")
        if getattr(args, k) is not None
    }
    if not fields:
        _print("Nothing to change: pass --status, --submitted, --network, --interview or --notes")
        return 2
    with _open_db(args, backup=True, create=False) as db:
        try:
            # Marking it applied records when, unless you gave the date (or '' to clear it).
            if fields.get("status") == "applied" and args.submitted is None:
                if not db.get(args.id)["submitted"]:
                    fields["submitted"] = date.today().isoformat()
            db.update(args.id, **fields)
        except JobNotFound as e:
            _print(f"error: {e}")
            return 1
        row = db.get(args.id)
    _print(_fmt(row))
    return 0


def cmd_export(args) -> int:
    prefs = _prefs(args)
    n = export(_ranked(args, prefs), Path(args.file), prefs)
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
    for w in result.warnings:
        _print(f"warning: {w}")
    if result.deleted:
        _print(f"Deleted {args.file}")
    return 0


def cmd_build_commute(args) -> int:
    """Draft the commute tier table around --home with a web-browsing LLM, into the prefs file."""
    if args.llm.strip().lower() == "none":
        raise llm.LLMError(
            "build-commute looks up drive times on the web; use --llm with copilot or claude"
        )
    chain = llm.Chain.parse(args.llm, args.model)
    path, _ = prefs_file.resolve_prefs_path(args.prefs, os.environ.get("JOB_SCAN_PREFS"), ROOT)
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


DB_HELP = "job database (default: JOB_SCAN_DB from .env, else jobs.db)"
PREFS_HELP = "prefs file (default: JOB_SCAN_PREFS from .env, else prefs.yaml if present)"


def _positive(text: str) -> int:
    n = int(text)
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more, not {n}")
    return n


def _filters(p: argparse.ArgumentParser) -> None:
    p.add_argument("--company", help="company name contains this text")
    p.add_argument("--category", help="category contains this text, e.g. FDE")
    p.add_argument("--status", choices=STATUSES)
    p.add_argument(
        "--max-per-company", type=_positive, metavar="N", help="only the best N jobs per company"
    )
    p.add_argument("--prefs", help=PREFS_HELP)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="job-scan", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="scan companies and add matches to the job database")
    s.add_argument("--companies", default="companies.md")
    s.add_argument("--sources", default="sources.yaml")
    s.add_argument("--db", help=DB_HELP)
    s.add_argument("--only", nargs="+", metavar="NAME", help="scan just these companies")
    s.add_argument("--category", help="scan companies whose heading contains this text")
    s.add_argument(
        "--llm",
        default=llm.DEFAULT_CHAIN,
        help="LLM fallback order, comma-separated, each optionally name:model "
        f"(default {llm.DEFAULT_CHAIN}; models {llm.DEFAULT_MODELS}), or 'none' for regex only",
    )
    s.add_argument("--model", help="model for the first LLM in the chain")
    s.add_argument("--workers", type=int, default=4)
    s.add_argument("--rescan", action="store_true", help="include companies already ticked")
    s.add_argument("--dry-run", action="store_true", help="print matches; don't touch the database")
    s.add_argument("--no-tick", action="store_true", help="don't tick companies in the checklist")
    s.add_argument("--prefs", help=PREFS_HELP)
    s.set_defaults(func=cmd_scan)

    pr = sub.add_parser("probe", help="test one source, e.g. probe greenhouse board=anthropic")
    pr.add_argument("source")
    pr.add_argument("params", nargs="*", metavar="key=value")
    pr.add_argument("--query")
    pr.set_defaults(func=cmd_probe)

    ls = sub.add_parser("list", help="show jobs in the database, best first (see prefs.yaml)")
    _filters(ls)
    ls.add_argument("--db", help=DB_HELP)
    ls.set_defaults(func=cmd_list)

    u = sub.add_parser("update", help="record progress on one job, e.g. update 12 --status applied")
    u.add_argument("id", type=int, help="job id from `job-scan list`")
    u.add_argument("--status", help=f"one of: {', '.join(STATUSES)}")
    u.add_argument("--submitted", metavar="DATE", help="date you applied (YYYY-MM-DD); '' clears")
    u.add_argument("--network", help="who you know there, or Yes/No")
    u.add_argument("--interview", metavar="DATE", help="interview date (YYYY-MM-DD); '' clears")
    u.add_argument("--notes")
    u.add_argument("--db", help=DB_HELP)
    u.set_defaults(func=cmd_update)

    e = sub.add_parser("export", help="write jobs to a .xlsx or .csv file (a read-only copy)")
    e.add_argument("file")
    _filters(e)
    e.add_argument("--db", help=DB_HELP)
    e.set_defaults(func=cmd_export)

    im = sub.add_parser("import-xlsx", help="one-time import of the old Excel job log")
    im.add_argument("file")
    im.add_argument(
        "--delete",
        action="store_true",
        help="delete the workbook after checking every row made it into the database",
    )
    im.add_argument("--db", help=DB_HELP)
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
        default=llm.DEFAULT_CHAIN,
        help=f"LLM fallback order (default {llm.DEFAULT_CHAIN}); needs copilot or claude",
    )
    bc.add_argument("--model", help="model for the first LLM in the chain")
    bc.add_argument("--prefs", help=PREFS_HELP)
    bc.set_defaults(func=cmd_build_commute)

    c = sub.add_parser("check", help="check every checklist company has a usable source")
    c.add_argument("--companies", default="companies.md")
    c.add_argument("--sources", default="sources.yaml")
    c.set_defaults(func=cmd_check)
    return p


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    load_env(ROOT / ".env")
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (FileNotFoundError, ValueError, llm.LLMError, DBError, sqlite3.Error) as e:
        _print(f"error: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
