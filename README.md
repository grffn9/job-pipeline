# job-scan

Scans a list of companies' career sites for early-career AI/ML roles (forward-deployed
engineer first, then applied AI/ML, AI engineer, ML engineer, AI automation and similar) and
appends each new match to an Excel job search log.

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
5. **Append** to the log, skipping anything already there (same URL, or same company + title),
   copying the existing rows' formatting, then sort this run's rows FDE-first. The company is
   ticked in `companies.md` so the next run skips it.

## Install

Needs [uv](https://docs.astral.sh/uv/) and, for LLM mode, one logged-in CLI:
`claude` (Claude Code), `copilot` (GitHub Copilot CLI) or `gemini` (Gemini CLI).

```bash
uv sync
cp .env.example .env   # then set JOB_SCAN_LOG to your workbook
```

## Use

```bash
uv run job-scan check                      # every company in companies.md has a source?
uv run job-scan scan                       # scan all unticked companies, append to the log
uv run job-scan scan --only Anthropic Palantir --dry-run   # print matches, touch nothing
uv run job-scan scan --category Defense --llm copilot
uv run job-scan scan --rescan --llm none   # regex-only, re-check ticked companies too
uv run job-scan probe greenhouse board=anthropic           # test one board mapping
```

Example output:

```
Scanning 1 companies with LLM=claude ...
  ✓ Palantir: 302 postings, 81 candidates, 6 matches (4 FDE)
Done: 1 companies, 6 matches, 6 new rows, 0 errors. Reports: runs/2026-11-14
```

Close the workbook in Excel before a run: Excel locks the file. If it's locked mid-run, rows
are kept in memory and saved after the next company; if it is still locked at the end, the
run's matches go to `runs/<date>/unsaved.json`. The workbook is backed up to
`runs/<date>/backup/` before the first write of each day.

Each run writes `runs/<date>/<Company>.json` with the matches and every rejected candidate
and the model's reason, so you can audit what was filtered out.

### Columns written

| Column | Value |
| --- | --- |
| Position, Company, Link to Application | from the posting (link is clickable) |
| How did you learn about this position? | `Company careers site` |
| Deadline | stated deadline as a date, else `N/A` |
| Materials Needed to apply | e.g. `Resume, Cover Letter` |
| Additional Notes | category (★ FDE), locations, why it matched, scan date |

Date submitted, Network? and Date of interview are left for you.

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
