# job-scan

Scans a list of companies' career sites for early-career AI/ML roles (forward-deployed
engineer first, then applied AI/ML, AI engineer, ML engineer, AI automation and similar) and
adds each new match to a SQLite job database you track applications in.

How it decides, per company:

1. **Fetch** every posting from the company's public job-board API (Greenhouse, Lever, Ashby,
   Workday, SmartRecruiters, Workable, Eightfold, Oracle Recruiting Cloud, Amazon). Big boards are
   searched with AI/ML keywords instead of listed in full. Companies with no public API
   (Google, Apple, Meta, …) are browsed by an AI agent (`source: llm`). Workplace (remote,
   hybrid, onsite), countries and pay come from the board's own fields when it has them.
2. **Prefilter** titles with broad regexes (AI/ML/FDE terms; drops senior, staff, lead,
   manager, intern and co-op titles). At AI-native companies every engineering title passes.
3. **Filter by location** (only with a [prefs file](#preferences-prefsyaml)): a posting is
   dropped only on positive evidence that none of its places suit you, for example every place
   is outside `filters.countries`. An unknown place always keeps it. A Workday "3 Locations" is
   looked up first and judged again once the real places are known.
4. **Merge duplicates.** Postings with the same title become one job with extra locations,
   kept by the posting with the best location (so its link and pay match where it ranks); a
   posting dropped after its lookup never takes the others with it.
   Near-duplicates (the same role with a level, place or team suffix, such as
   "ML Engineer II - NYC" and "ML Engineer - Boston") become one job too: the member with the
   best location wins, then the lowest level, then the first listed, and the others are kept as
   its variants. Only these jobs go on to the LLM, so merging never adds LLM calls.
5. **Classify** them with an LLM (`--llm copilot,gemini,claude` by default, each tried in
   turn): is it really a target role, what level (entry/mid kept), which category.
6. **Enrich** matches: required documents and essays from the job board's application form
   where it exposes one (Greenhouse, Ashby, Workable, Lever), otherwise documents guessed from
   the description; pay from the board's own data (Greenhouse's detail call, Ashby, Lever),
   otherwise from the description; the deadline only when the posting
   states one; the security-clearance requirement (rules first, the LLM only where the rules
   can't tell). With `filters.active_clearance: true`, jobs that need an active clearance at
   start are dropped.
7. **Rank and save** to the job database in your prefs' rank order. A posting already there
   (same URL, a known variant, same title, or a near-duplicate title) is folded into its row
   instead of added again. The company is ticked in `companies.md` so the next run skips it.

## Install

Needs [uv](https://docs.astral.sh/uv/) and, for LLM mode, one logged-in CLI:
`claude` (Claude Code), `copilot` (GitHub Copilot CLI) or `gemini` (Gemini CLI).

```bash
uv sync
cp .env.example .env   # optional: JOB_SCAN_DB and JOB_SCAN_PREFS say where the database and prefs live
```

## Use

```bash
uv run job-scan check                      # every company in companies.md has a source?
uv run job-scan scan                       # scan all unticked companies, add to the database
uv run job-scan scan --only Anthropic Palantir --dry-run   # print matches, touch nothing
uv run job-scan scan --category Defense --llm copilot
uv run job-scan scan --rescan --llm none   # regex-only, re-check ticked companies too
uv run job-scan probe greenhouse board=anthropic           # test one board mapping

uv run job-scan list --status new          # jobs best first, with ids; filter --company/--category
uv run job-scan list --max-per-company 3   # only each company's best 3
uv run job-scan update 12 --status applied --submitted 2026-11-20 --network "Jane (alum)"
uv run job-scan export log.xlsx            # read-only spreadsheet copy (.xlsx or .csv), same order

uv run job-scan prefs build-commute --home "Burlington, VT"   # draft commute tiers (web LLM)
```

`scan`, `list`, `export` and `prefs build-commute` take `--prefs PATH` to use another prefs
file; `export` also takes `--max-per-company`.

Example output:

```
Scanning 1 companies with LLM=copilot,gemini,claude ...
  ✓ Palantir: 302 postings, 81 candidates, 6 matches (4 FDE), 12 filtered

Done: 1 companies, 6 matches, 5 new jobs, 1 existing jobs updated (#41), 0 errors. Reports: runs/2026-11-14
Filtered out 12: 11 no location in US, 1 active clearance required
```

`--dry-run` prints each match as
`[category] title — where — pay — effort N (materials; form: K essays | no form) — link`. `list` prints

```
   12  new          [FDE] Title — Company — Burlington, VT (A) — $150K — https://…
   15  new          [FDE] Title, Team — Company — remote (US) — https://… · similar to #12
```

where "where" is the place that ranks the job best and its commute tier (or `remote`,
`unknown`, `other`), and `· similar to #12` marks a job whose title is close to a better-ranked
one at the same company (it is only marked, never hidden). `export` adds Where, Pay,
Workplace, Clearance, Effort, Essays (blank when the form wasn't read) and Variants columns.

The database lives in the project folder (`jobs.db`, or `JOB_SCAN_DB`; a relative path is
relative to the project, `--db` to the current folder). Before the first change each day
(`scan`, `update` or `import-xlsx`) it is copied to `runs/<date>/backup/`. `list`, `update` and
`export` never create a database, so a mistyped path is an error, not an empty log.

Each run writes `runs/<date>/<Company>.json` with the matches, every posting the prefs
filters dropped and why, and every rejected candidate with the model's reason, so you can audit
what was filtered out.

### Preferences (prefs.yaml)

Optional. Without a prefs file nothing is filtered and jobs rank FDE first. The file is
`--prefs PATH` (relative to the current folder), else `JOB_SCAN_PREFS` (relative to the
project), else `prefs.yaml` in the project; a file named by `--prefs` or `JOB_SCAN_PREFS` must
exist. A mistyped key, or a place not written as `City, ST`, is an error that names the problem.

```yaml
home: Burlington, VT
commute:                   # drive-time tiers, best first; each place in one tier only
  A:
    - Burlington, VT
    - South Burlington, VT
  B: ['Montpelier, VT']
  C: ['Plattsburgh, NY']
hybrid_only: [C]           # tiers that count only when the job is hybrid or remote
remote_from: [US]          # countries a remote job may be based in (empty: anywhere)
filters:
  countries: [US]          # drop jobs with no place in these countries (empty: no filter)
  active_clearance: true   # drop jobs that need an active security clearance at start
rank: [location, fde, comp, effort]   # default: [fde]
comp_band: 10000           # pay in the same $10K band counts as equal
```

Quote each place in a `[ ]` list, or put one per line: YAML splits `[Burlington, VT]` at the
comma.

`rank` orders jobs by each key in turn, then by company, title and id:

- `location`: remote first, then the commute tiers in order (a hybrid-only tier counts only
  when the job is hybrid; onsite it comes after unknown places), then unknown places, then
  anywhere else. A job's best place counts, its variants' places included.
- `fde`: category order (FDE, Applied AI/ML, AI Engineer, ML Engineer, AI Automation, Similar).
- `comp`: higher base pay first, compared in `comp_band` steps; unknown or non-USD pay last.
  When a posting lists several ranges, the one for its best place counts, else the lowest.
- `effort`: less work to apply first. A cover letter or writing sample costs 2; a transcript,
  references or portfolio 1; each required essay on the application form 1 (at most 4 in
  all); a Workday form 2; an Oracle, Amazon or unseen (`llm`) form 1. Essays are counted
  only where the form was read: required long-text answers and short ones that ask for prose
  ("Why us?", "Describe a project"), plus take-home submissions. Names, links, yes/no and
  logistics questions don't count.

Changing prefs re-orders `list` and `export` straight away, without a rescan. Filters apply
while scanning and never remove stored jobs. After changing filters, `scan --rescan` refreshes
stored jobs' pay/workplace/clearance (filling in the ones a row doesn't have yet).

`prefs build-commute --home "City, ST"` has a web-browsing LLM (copilot or claude) look up the
towns within about 35 (A), 35-60 (B) and 60-90 (C) minutes' weekday drive, and writes `home`
and `commute` into the prefs file, keeping every other key and its comments. It refuses to
replace an existing commute table unless you pass `--force`, and writes nothing when the
answer doesn't validate. Check the tiers by hand afterwards.

### The job database

One `jobs` table. Scans fill in the posting; you record progress with `job-scan update`.

| Field | Value |
| --- | --- |
| `id` | stable id shown by `list`, used by `update` |
| `title`, `company`, `url` | from the posting |
| `learned_via` | `Company careers site` for scanned jobs |
| `deadline` | stated deadline (YYYY-MM-DD), else empty (`N/A` in exports) |
| `materials` | e.g. `Resume, Cover Letter`: from the application form when it was read, else guessed from the description |
| `form_read`, `essays` | whether the board's application form was read, and how many essays it requires |
| `category`, `level`, `reason` | the classifier's verdict (FDE, Applied AI/ML, …) |
| `locations`, `source`, `job_id`, `scan_date` | where, which job board, its id, when found |
| `workplace` | `remote`, `hybrid` or `onsite`; empty when the posting doesn't say |
| `countries` | ISO country codes the job board states for this job's own posting, e.g. `["US"]` |
| `pay` | the base pay range that counts for ranking: min, max, currency, interval, equity |
| `clearance` | `active` (needed at start), `obtainable`, `none` or `unclear` |
| `variants` | postings folded into this job: title, link and location each, plus their own countries and workplace when known |
| `status` | `new`, `applied`, `interviewing`, `offer` or `rejected` |
| `submitted`, `network`, `interview`, `notes` | yours to fill in |

An older database is upgraded the first time a command writes to it (v1 lacks the
workplace/pay/clearance/variants fields, v2 the form fields), and a `-v1` or `-v2` copy is
kept in `runs/<date>/backup/` first. Rescanning a job whose form wasn't read before fills
`form_read` and `essays`, and replaces the guessed `materials` of rows the scanner added.

### Moving from the Excel log

Run once, with the workbook closed in Excel:

```bash
uv run job-scan import-xlsx "path/to/Job Search Log.xlsx"            # copy every row in
uv run job-scan import-xlsx "path/to/Job Search Log.xlsx" --delete   # ...then delete it
```

Nothing in the workbook is dropped:

- Every sheet whose first columns are Position, Company, Link to Application is imported, and
  columns are matched by their header, so moved or added columns are fine.
- Values with no field of their own are added to the job's notes as `Header: value`: an extra
  column like Salary, text such as `Rolling` in a date column, the time of a date-time, the
  label on a link, every other hyperlink in the row (`Position link: …`) and cell comments
  (`Company comment: …`).
- Merged cells, formula results and links stored as hyperlinks are read as Excel shows them.
- Charts, images, shapes and pivot tables can't be imported, and cell colours and other
  formatting aren't kept. A workbook with any of the first four is never deleted.
- A row the scanner already added is filled in rather than duplicated. If both have a value,
  the database keeps its own and the workbook's goes to the notes. Repeated rows stay separate.

Status is `interviewing` if a row has an interview date, `applied` if it has a submitted date
(or `Yes`), else `new`. Re-running adds nothing. `--delete` removes the workbook only when
every value of every row is in the database and nothing was left unread. Otherwise it keeps
the workbook and lists why (for example another sheet, or a formula Excel never calculated).

## Files

- `companies.md` — the checklist of companies, grouped by heading.
- `sources.yaml` — how to fetch each company: `source` plus its parameters, `ai_native`, and
  for `source: llm` a `careers_url` and `hint`. Add a company by adding it to both; confirm the
  mapping with `job-scan probe`.
- `prefs.yaml` — your home, commute tiers, filters and rank order (optional, see
  [Preferences](#preferences-prefsyaml)).

## Develop

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
```
