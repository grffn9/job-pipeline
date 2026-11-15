# job-scan

Scans a list of companies' career sites for early-career AI/ML roles (forward-deployed
engineer first, then applied AI/ML, AI engineer, ML engineer, AI automation and similar) and
adds each new match to a SQLite job database you track applications in.

How it decides, per company:

1. **Fetch** every posting from the company's public job-board API (Greenhouse, Lever, Ashby,
   Workday, SmartRecruiters, Workable, Eightfold, Oracle Recruiting Cloud, Amazon). Big boards are
   searched with AI/ML keywords instead of listed in full. Companies with no public API
   (Google, Apple, Meta, …) are browsed by an AI agent (`source: llm`).
2. **Prefilter** titles with broad regexes (AI/ML/FDE terms; drops senior, staff, lead,
   manager, intern and co-op titles). At AI-native companies every engineering title passes.
3. **Classify** the survivors with an LLM (`--llm claude` by default): is it really a target
   role, what level (entry/mid kept), which category.
4. **Enrich** matches: required materials from the application form where the ATS exposes it
   (Greenhouse), otherwise from the description; deadline only when the posting states one.
5. **Save** to the job database, skipping anything already there (same URL, or same company +
   title). The company is ticked in `companies.md` so the next run skips it.

## Install

Needs [uv](https://docs.astral.sh/uv/) and, for LLM mode, one logged-in CLI:
`claude` (Claude Code), `copilot` (GitHub Copilot CLI) or `gemini` (Gemini CLI).

```bash
uv sync
cp .env.example .env   # optional: JOB_SCAN_DB sets where the database lives (default jobs.db)
```

## Use

```bash
uv run job-scan check                      # every company in companies.md has a source?
uv run job-scan scan                       # scan all unticked companies, add to the database
uv run job-scan scan --only Anthropic Palantir --dry-run   # print matches, touch nothing
uv run job-scan scan --category Defense --llm copilot
uv run job-scan scan --rescan --llm none   # regex-only, re-check ticked companies too
uv run job-scan probe greenhouse board=anthropic           # test one board mapping

uv run job-scan list --status new          # jobs FDE-first, with ids; filter --company/--category
uv run job-scan update 12 --status applied --submitted 2026-11-20 --network "Jane (alum)"
uv run job-scan export log.xlsx            # read-only spreadsheet copy (.xlsx or .csv)
```

Example output:

```
Scanning 1 companies with LLM=claude ...
  ✓ Palantir: 302 postings, 81 candidates, 6 matches (4 FDE)
Done: 1 companies, 6 matches, 6 new jobs, 0 errors. Reports: runs/2026-11-14
```

The database is copied to `runs/<date>/backup/` before the first scan of each day.

Each run writes `runs/<date>/<Company>.json` with the matches and every rejected candidate
and the model's reason, so you can audit what was filtered out.

### The job database

One `jobs` table. Scans fill in the posting; you record progress with `job-scan update`.

| Field | Value |
| --- | --- |
| `id` | stable id shown by `list`, used by `update` |
| `title`, `company`, `url` | from the posting |
| `learned_via` | `Company careers site` for scanned jobs |
| `deadline` | stated deadline (YYYY-MM-DD), else empty (`N/A` in exports) |
| `materials` | e.g. `Resume, Cover Letter` |
| `category`, `level`, `reason` | the classifier's verdict (FDE, Applied AI/ML, …) |
| `locations`, `source`, `job_id`, `scan_date` | where, which job board, its id, when found |
| `status` | `new`, `applied`, `interviewing`, `offer` or `rejected` |
| `submitted`, `network`, `interview`, `notes` | yours to fill in |

### Moving from the Excel log

Run once, with the workbook closed in Excel:

```bash
uv run job-scan import-xlsx "C:\path	o\Job Search Log.xlsx"            # copy every row in
uv run job-scan import-xlsx "C:\path	o\Job Search Log.xlsx" --delete   # ...then delete it
```

Every row is copied, including Date submitted, Network?, Date of interview and Additional
Notes (kept as written). Status is `interviewing` if a row has an interview date, `applied` if
it has a submitted date, else `new`. Re-running adds nothing. `--delete` removes the workbook
only after checking every row is in the database.

## Files

- `companies.md` — the checklist of companies, grouped by heading.
- `sources.yaml` — how to fetch each company: `source` plus its parameters, `ai_native`, and
  for `source: llm` a `careers_url` and `hint`. Add a company by adding it to both; confirm the
  mapping with `job-scan probe`.

## Develop

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
```
