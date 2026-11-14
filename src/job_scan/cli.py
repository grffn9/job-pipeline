"""job-scan command line."""

from __future__ import annotations

import argparse
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import date
from pathlib import Path

from . import llm
from .companies import attach_sources, load_sources, parse_checklist, tick
from .joblog import JobLog, LogError, LogLocked
from .match import prefilter
from .models import CATEGORIES, Job
from .scan import Result, scan_company
from .sources import SEARCH_QUERIES, registry

ROOT = Path.cwd()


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

    log_path = None
    if not args.dry_run:
        log_path = _log_path(args)
        if log_path is None:
            return 2
        try:
            JobLog(log_path)  # fail fast on a missing file or wrong layout
        except LogLocked as e:
            _print(f"note: {e} Matches are queued and written once it's closed.")
        except LogError as e:
            _print(f"error: {e}")
            return 2

    _print(f"Scanning {len(chosen)} companies with LLM={args.llm} ...")
    pending: list[Job] = []
    run_priority: dict[str, int] = {}
    totals = {"companies": 0, "errors": 0, "matches": 0, "added": 0}
    all_results: list[Result] = []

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
            if log_path is None:
                for j in res.matches:
                    _print(f"      [{j.category}] {j.title} — {j.location} — {j.url}")
                continue
            for j in res.matches:
                run_priority.setdefault(j.url, j.priority)
            pending.extend(res.matches)
            n, pending = flush(log_path, pending, run_priority, today, run_dir)
            totals["added"] += n
            if pending:
                _print(f"    ({len(pending)} rows queued: log is open in another program)")
            if not args.no_tick:
                tick(Path(args.companies), c.name)

    if pending:
        unsaved = run_dir / "unsaved.json"
        unsaved.write_text(json.dumps([asdict(j) for j in pending], indent=1), "utf-8")
        _print(
            f"\nThe log stayed locked: {len(pending)} rows saved to {unsaved}. Close Excel, then "
            f'run: uv run job-scan add "{unsaved}"'
        )

    _print(
        f"\nDone: {totals['companies']} companies, {totals['matches']} matches, "
        f"{totals['added']} new rows, {totals['errors']} errors. Reports: {run_dir}"
    )
    if backend is not None:
        _print(f"LLM usage: {backend.usage()}")
    fdes = [j for r in all_results for j in r.matches if j.category == "FDE"]
    if fdes:
        _print("\nForward-deployed roles:")
        for j in fdes:
            _print(f"  {j.company}: {j.title} — {j.location} — {j.url}")
    return 0 if totals["errors"] == 0 else 1


def _log_path(args) -> Path | None:
    log_path = args.log or os.environ.get("JOB_SCAN_LOG")
    if not log_path:
        _print("No log given: pass --log PATH or set JOB_SCAN_LOG in .env")
        return None
    return Path(log_path)


def flush(
    log_path: Path, pending: list[Job], run_priority: dict[str, int], today: str, run_dir: Path
) -> tuple[int, list[Job]]:
    """Open the log fresh, append pending rows, sort this run's rows FDE-first, save.

    Re-opening on every flush means edits made in Excel between flushes are never overwritten.
    Returns (rows written, jobs still pending because the file is locked).
    """
    try:
        log = JobLog(log_path)
        n = log.append(pending, today)
        log.sort_run_rows(
            lambda vals: (
                run_priority.get(str(vals[2]), len(CATEGORIES)),
                str(vals[1]),
                str(vals[0]),
            ),
            set(run_priority),
        )
        log.save(backup_dir=run_dir / "backup")
    except LogLocked:
        return 0, pending
    return n, []


def cmd_add(args) -> int:
    """Append jobs from an unsaved.json left by a run whose log was locked."""
    log_path = _log_path(args)
    if log_path is None:
        return 2
    data = json.loads(Path(args.file).read_text(encoding="utf-8"))
    jobs = [Job(**d) for d in data]
    prio = {j.url: j.priority for j in jobs}
    run_dir = Path(args.file).parent
    try:
        n, left = flush(log_path, jobs, prio, date.today().isoformat(), run_dir)
    except LogError as e:
        _print(f"error: {e}")
        return 2
    if left:
        _print("error: the log is still open in another program; close it and retry")
        return 1
    _print(f"Added {n} rows ({len(jobs) - n} were already in the log).")
    return 0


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


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="job-scan", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="scan companies and append matches to the log")
    s.add_argument("--companies", default="companies.md")
    s.add_argument("--sources", default="sources.yaml")
    s.add_argument("--log", help="xlsx log (default: JOB_SCAN_LOG from .env)")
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
    s.add_argument("--dry-run", action="store_true", help="print matches; don't touch the log")
    s.add_argument("--no-tick", action="store_true", help="don't tick companies in the checklist")
    s.set_defaults(func=cmd_scan)

    pr = sub.add_parser("probe", help="test one source, e.g. probe greenhouse board=anthropic")
    pr.add_argument("source")
    pr.add_argument("params", nargs="*", metavar="key=value")
    pr.add_argument("--query")
    pr.set_defaults(func=cmd_probe)

    a = sub.add_parser("add", help="append rows from a run's unsaved.json to the log")
    a.add_argument("file")
    a.add_argument("--log", help="xlsx log (default: JOB_SCAN_LOG from .env)")
    a.set_defaults(func=cmd_add)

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
    except (FileNotFoundError, ValueError, llm.LLMError) as e:
        _print(f"error: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
