"""job-scan command line."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import date
from pathlib import Path

from . import llm
from .companies import attach_sources, load_sources, parse_checklist, tick
from .db import DBError, JobDB, JobNotFound
from .match import prefilter
from .models import STATUSES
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


def cmd_scan(args) -> int:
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
    all_results: list[Result] = []
    try:
        with ThreadPoolExecutor(args.workers) as pool:
            futures = {pool.submit(scan_company, c, backend): c for c in chosen}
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
                fde = sum(1 for j in res.matches if j.category == "FDE")
                _print(
                    f"  ✓ {c.name}: {res.fetched} postings, {len(res.candidates)} candidates, "
                    f"{len(res.matches)} matches"
                    + (f" ({fde} FDE)" if fde else "")
                    + (f" [{'; '.join(res.notes)}]" if res.notes else "")
                )
                if db is None:
                    for j in res.matches:
                        _print(f"      [{j.category}] {j.title} — {j.location} — {j.url}")
                    continue
                try:
                    totals["added"] += db.add(res.matches, today).added
                except DBError as e:  # e.g. locked: report it, keep scanning, don't tick
                    totals["errors"] += 1
                    _print(f"  ✗ {c.name}: matches not saved: {e}")
                    continue
                if not args.no_tick:
                    tick(Path(args.companies), c.name)
    finally:
        if db is not None:
            db.close()

    _print(
        f"\nDone: {totals['companies']} companies, {totals['matches']} matches, "
        f"{totals['added']} new jobs, {totals['errors']} errors. Reports: {run_dir}"
    )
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
    data = {
        "company": res.company.name,
        "source": res.company.source,
        "fetched": res.fetched,
        "error": res.error,
        "notes": res.notes,
        "matches": [asdict(j) | {"description": j.description[:500]} for j in res.matches],
        "rejected": [
            {
                "title": j.title,
                "location": j.location,
                "level": j.level,
                "reason": j.reason,
                "url": j.url,
            }
            for j in res.candidates
            if j not in res.matches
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
    return 0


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


def _fmt(r: dict) -> str:
    when = f" · submitted {r['submitted']}" if r["submitted"] else ""
    return (
        f"{r['id']:>5}  {r['status']:<12} [{r['category'] or '-'}] {r['title']} — "
        f"{r['company']} — {r['url'] or '(no link)'}{when}"
    )


def cmd_list(args) -> int:
    with _open_db(args, create=False) as db:
        rows = db.list(company=args.company, category=args.category, status=args.status)
    for r in rows:
        _print(_fmt(r))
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
            db.update(args.id, **fields)
        except JobNotFound as e:
            _print(f"error: {e}")
            return 1
        row = next(r for r in db.list() if r["id"] == args.id)
    _print(_fmt(row))
    return 0


def cmd_export(args) -> int:
    with _open_db(args, create=False) as db:
        rows = db.list(company=args.company, category=args.category, status=args.status)
    n = export(rows, Path(args.file))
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


DB_HELP = "job database (default: JOB_SCAN_DB from .env, else jobs.db)"


def _filters(p: argparse.ArgumentParser) -> None:
    p.add_argument("--company", help="company name contains this text")
    p.add_argument("--category", help="category contains this text, e.g. FDE")
    p.add_argument("--status", choices=STATUSES)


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
    s.set_defaults(func=cmd_scan)

    pr = sub.add_parser("probe", help="test one source, e.g. probe greenhouse board=anthropic")
    pr.add_argument("source")
    pr.add_argument("params", nargs="*", metavar="key=value")
    pr.add_argument("--query")
    pr.set_defaults(func=cmd_probe)

    ls = sub.add_parser("list", help="show jobs in the database, FDE first")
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
