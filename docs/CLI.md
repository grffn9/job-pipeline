# Command line

For private hosted use, follow [the Cloudflare Access deployment guide](DEPLOY.md).

```bash
uv run job-pipeline check                      # every company in companies.md has a source?
uv run job-pipeline scan                       # scan all unticked companies, add to the database
uv run job-pipeline scan --only Anthropic Palantir --dry-run   # print matches, touch nothing
uv run job-pipeline scan --category Defense --llm copilot
uv run job-pipeline scan --rescan --llm none   # regex-only, re-check ticked companies too
uv run job-pipeline probe greenhouse board=anthropic           # test one board mapping

uv run job-pipeline list --status new          # jobs best first, with ids; filter --company/--category
uv run job-pipeline list --max-per-company 3   # only each company's best 3
uv run job-pipeline list --order yours         # in the order you dragged them into in the ui
uv run job-pipeline update 12 --status applied --network "Jane (alum)"   # submitted: today
uv run job-pipeline update 12 --pay "$120k-$150k/year" --locations "Boston, MA; Remote"   # correct what a scan got wrong
uv run job-pipeline update 12 --unmark pay,locations   # let scans update fields you corrected again
uv run job-pipeline remove 12 15               # jobs you don't want: gone from list/export/ui, and scans never add them again
uv run job-pipeline list --removed             # the jobs you removed; `restore 12` puts one back
uv run job-pipeline check-links                # saved jobs whose link no longer opens the posting (removes nothing)
uv run job-pipeline rerate-mission             # after `mission` changes in prefs.yaml: rate stored jobs against the new causes, no scan
uv run job-pipeline export log.xlsx            # read-only spreadsheet copy (.xlsx or .csv), same order (`--order yours` for your dragged order)

uv run job-pipeline add                        # enter one job, guided; offers to build its packet
uv run job-pipeline add https://example.com/jobs/1 --apply   # from a link, then build the packet
uv run job-pipeline add --file links.txt       # add every link in a file, one per line

uv run job-pipeline apply 12 15                # build application packets for jobs 12 and 15
uv run job-pipeline apply --top 3 --category FDE --dry-run   # which packets would be built
uv run job-pipeline apply 12 --open            # open job 12's apply page and packet folder
uv run job-pipeline apply 12 --fill            # fill job 12's form in a browser, stop before Submit
uv run job-pipeline apply 12 15 --fill         # fill both forms in tabs of one browser
uv run job-pipeline apply 12 --agent-fill      # fill Workday/Oracle/other forms with a browser agent (experimental)
uv run job-pipeline apply 12 15 --agent-fill   # the same for several jobs, in tabs of one browser
uv run job-pipeline read-form 12               # list what job 12's form asks, read by a browser agent
uv run job-pipeline revise 12 letter --request "Warmer opening"   # have the agent change one piece of a packet
uv run job-pipeline revise 12 letter --undo                       # put back the version its last change replaced
uv run job-pipeline revise 12 letter --add     # write a piece the packet lacks that the form asks for
uv run job-pipeline revise 12 answers --add --request "Why now?"   # draft more essay questions after the answers
                                               # (--request alone is refused once the job is marked applied; --undo isn't)

uv run job-pipeline prefs build-commute --home "Burlington, VT"   # draft commute tiers (web LLM)
uv run job-pipeline prefs from-survey --account you@example.com   # prefs + applicant from the survey

uv run job-pipeline ui                         # every job and command in a web page, Apply buttons
```

`scan`, `list`, `export`, `add`, `apply`, `ui` and `prefs build-commute` take `--prefs PATH` to use
another prefs file; `export` also takes `--max-per-company`. `list` and `export` take
`--order rank|yours` (default `rank`; `yours` is the order you dragged the jobs into on the Jobs
page, with jobs not placed yet first in rank order). Download my data's workbook uses your order
once you have one.

Example output:

```
Scanning 1 companies with LLM=auto ...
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
one at the same company (it is only marked, never hidden), and `· packet <folder>` a job whose
application packet `apply` built. `export` adds Where, Pay, Workplace, Clearance, Effort, Essays (blank when the form wasn't read), Packet
and Variants columns. An Excel cell holds at most 32,767 characters: a longer text in an .xlsx ends
with a note saying it was cut, and all of it is in a second sheet, Full text, in parts beside the
job's ID, position and company.

The database lives in the project folder (`jobs.db`, or `JOB_PIPELINE_DB`; a relative path is
relative to the project, `--db` to the current folder). Before the first change each day
(`scan`, `add`, `update`, `apply` or `import-xlsx`) it is copied to `runs/<date>/backup/`. `list`,
`update`, `apply` and `export` never create a database, so a mistyped path is an error, not an
empty log.

Each run writes `runs/<date>/<Company>.json` with the matches, every posting the prefs
filters or the link check dropped and why, and every rejected candidate with the model's reason, so you can audit
what was filtered out.

## Adding a job yourself (job-pipeline add)

`job-pipeline add` walks you through one job:

```
$ uv run job-pipeline add
Link (or Enter to paste the posting): https://example.com/jobs/123
Reading the posting...
Company [Example AI]:
Title [Applied AI Engineer]:
Location (optional) [Boston, MA]:
Category (optional) [Applied AI/ML]:
Saved as job #128: ...
Build application packet now? [Y/n]:
```

- **Posting.** It reads the link. If the page can't be read, is too short or isn't a posting
  (many career sites need JavaScript), it asks you to paste the posting and end with a line
  saying `END`. Press Enter to skip it, or use `--posting-file PATH`. A pasted posting is saved
  as the packet's `job_description.md`, and `apply` keeps it, also after you correct the job's
  title or company.
- **Job boards.** A Greenhouse, Lever, Ashby or Workable posting link is read from that board,
  with no `sources.yaml` entry needed. Its title and location become the draft's defaults, and
  `apply` also reads its application form for essay questions and AI rules. A company-site link with `gh_jid` or
  `ashby_jid` in it gets the same at `apply` when the company has a Greenhouse or Ashby board in
  `sources.yaml`. Any other link, or a board that can't be
  read, uses the page as above.
- **Details.** An AI step drafts the company, title, location, category, workplace, pay,
  deadline, materials and clearance, and you confirm the first four with Enter or type over them.
  The rule-based parsers win where they can tell, as in a scan. Any category text is fine, so
  this works for roles outside AI/ML. `--llm` picks the AI (default `auto`, or `copilot,claude`); this step
  uses only models with no tools beyond web search (the APIs, and those two CLIs, whose no-tools
  mode is built in), because a posting is untrusted text.
  With `--llm none`, or if the AI fails, you type the details yourself.
- **Mission.** With causes in prefs `mission` and the AI on, the same AI rates the job's fit with
  them 1-5, as a scan does (for the `mission` rank key). The page's Add job does this too, from
  the company and title, once the job is saved. With no causes, `--llm none` or an AI that
  couldn't answer, the job is saved unrated and ranks as neutral.
- **Fit.** With `--account EMAIL`, or `JOB_PIPELINE_ONBOARDING` naming a setup survey's folder,
  the AI rates your chance of an interview 1-5 against its experiences, from the posting's text.
  A low score never keeps out a job you add.
- **Culture.** When the AI is on and the posting says nothing of its team and culture, the job
  takes its company's score, read from the company's own pages and kept for 30 days, as in a scan.
- **No filters.** You picked this job, so the title, level and location filters don't apply.
- **Duplicates.** The same link, or the same company and title, shows the job already saved
  instead of adding another. A merely similar title is a new job.
- **Packet.** It asks before building. `--apply` builds without asking, `--no-apply` doesn't
  build, and `--agent`, `--interactive`, `--force`, `--optional-letters`, `--essays`, `--timeout`
  and `--open` work as they do for `apply`. You still review and submit the application yourself.

Pass `--company`, `--title`, `--location` and `--category` to skip those questions. Without a
terminal (in a script), a missing company or title is an error and nothing is saved.

`add --file links.txt` adds one link per line (blank lines and `#` comments are skipped). Nobody
confirms these drafts, so each saved job is printed: check them with `list --status new`. A link
that fails is reported and the rest still run, and the command then exits 1. Packets are built
only with `--apply`.

## The job database

One `jobs` table. Scans fill in the posting; you record progress with `job-pipeline update`.

| Field | Value |
| --- | --- |
| `id` | stable id shown by `list`, used by `update` |
| `title`, `company`, `url` | from the posting |
| `original_url` | the link the job had before you first corrected `url` (empty = never corrected, or corrected before this was kept), so a scan that finds the posting under it still knows the job |
| `apply_url` | the link where you apply, when it isn't the posting's page (`update <id> --apply-url LINK`; empty = apply through the posting). `form_read`, `essays` and the form's `materials` are then that page's, read by `apply` or `read-form`, and a scan leaves them alone |
| `learned_via` | `Company careers site` for scanned jobs, `Manual entry` for jobs from `add` |
| `deadline` | stated deadline (YYYY-MM-DD), else empty (`N/A` in exports) |
| `materials` | e.g. `Resume, Cover Letter`: from the application form when it was read, else guessed from the description |
| `form_read`, `essays` | whether the board's application form was read, and how many essays it requires |
| `category`, `level`, `reason` | the classifier's verdict (FDE, Applied AI/ML, …) |
| `locations`, `source`, `job_id`, `scan_date` | where, which job board, its id, when found |
| `workplace` | `remote`, `hybrid` or `onsite`; empty when the posting doesn't say |
| `countries` | ISO country codes the job board states for this job's own posting, e.g. `["US"]` |
| `pay` | the base pay range that counts for ranking: min, max, currency, interval, equity |
| `clearance` | `active` (needed at start), `obtainable`, `none` or `unclear` |
| `benefits` | how many kinds of benefit the posting lists, 0-3: retirement plan, health coverage, paid time off (0 = none listed) |
| `culture` | what the AI read of the team and culture, 0-3: 3 good signs, 2 ordinary, 1 warning signs (0 = no signal: the posting says nothing, or the AI was off) |
| `growth` | how many kinds of career-growth signal the posting lists, 0-4: mentorship, learning budget, early-career program, career ladder (0 = none listed) |
| `mission` | how well the company and the work fit your `mission` causes, 1-5 as the AI rated it (0 = not rated) |
| `fit` | how likely your experience is to get you an interview, 1-5 as the AI rated it (0 = not rated) |
| `fit_profile` | a short hash of the background that rating was judged against, so a rescan rates the job again after it changes |
| `mission_causes` | a short hash of the `mission` causes that rating was judged against (empty = unknown), so the job is rated again after they change; one ending `-no-posting` was rated from the company and title alone, and a rescan rates it from the posting |
| `balance` | how the posting leans on work-life balance, -3 to 4: signals for it (flexible hours, no on-call, four-day week, core hours) minus those against (on-call rotation, required travel, fast-paced or long hours) (0 = no signal) |
| `stability` | job security: `1` stable (permanent role or public employer, or an employer the AI judged stable), `-1` temporary (contract, temporary, fixed-term or seasonal, or an employer the AI judged risky), `0` no signal |
| `stability_from` | where that signal came from: `posting` or `employer` (empty = no signal, or stored before this was kept) |
| `variants` | postings folded into this job: title, link and location each, plus their own countries and workplace when known |
| `status` | `new`, `ready` (packet built, waiting for you to submit), `applied`, `interviewing`, `offer` or `rejected` |
| `packet` | the application packet's folder name inside the applications folder, set by `apply` |
| `posting_folder` | the folder there that holds a posting saved before any build (by `add`, or a stub `apply` left for you to paste into), so correcting `title` or `company` doesn't lose it; the first build uses that folder |
| `removed` | the day you removed the job (`remove`, or the ui's Remove button); empty while it shows. Scans leave removed jobs out |
| `submitted`, `network`, `interview`, `notes` | yours to fill in (`--status applied` sets `submitted` to today when it's empty) |

A database from an older job-pipeline is upgraded the first time a command writes to it: it
gains the columns added since, blank or 0 until a scan or `apply` fills them (`scan --rescan`
fills the scores of older rows, and corrects `balance` and `stability` as
[PREFERENCES.md](PREFERENCES.md) describes). The old file is copied first to `runs/<date>/backup/` as
`jobs-<hash>-v<N>.db`: the database's name, a short hash of its path, and the version it had.
Rescanning a job whose form wasn't read before fills
`form_read` and `essays`, and replaces the guessed `materials` of rows the scanner added, unless
you have started on the job.

A scan checks a job's link before saving it, but a saved link can die later, and a rescan leaves
the old row as it was. `job-pipeline check-links` checks each saved job's link again
(`--company` for some of them, `--account` for a ui account's): its board is asked first whether
it still lists the posting, then the link itself is opened, a few seconds apart on the same site
(Workday blocks quick runs of requests). It lists the dead ones (`x`) with the reason, and those
whose page couldn't be read or whose board didn't answer (`?`, which may still be fine), and removes nothing: `remove` the
ones you choose. Jobs you have started on are left out.

## Moving from the Excel log

Run once, with the workbook closed in Excel:

```bash
uv run job-pipeline import-xlsx "path/to/Job Search Log.xlsx"            # copy every row in
uv run job-pipeline import-xlsx "path/to/Job Search Log.xlsx" --delete   # ...then delete it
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
- A comment on a header cell belongs to no job, so it isn't imported: the import warns about it, and
  `--delete` keeps the workbook.
- A row the scanner already added is filled in rather than duplicated. If both have a value,
  the database keeps its own and the workbook's goes to the notes. Repeated rows stay separate.

Status is `interviewing` if a row has an interview date, `applied` if it has a submitted date
(or `Yes`), else `new`. Re-running adds nothing, even after you remove a job or correct its title,
company or link:

- A job you removed stays removed, as it does when a scan finds it again. The import says how many
  rows it left out and the `restore` command that puts them back; any new values in those rows are
  kept with the removed job.
- A row is taken to be a job you corrected when it has that job's link (or the link it had before
  you corrected it) and differs only in a title or company you corrected. The import names each
  row it matched that way, since your old title isn't kept to check against, and how to import it
  as a job of its own if it is one. Another title under the same link is otherwise a job of its
  own, so two jobs that share a board's page both import.

`--delete` removes the workbook only when every value of every row is in the database, nothing was
left unread and no row was matched to a job whose title or company you corrected. Otherwise it
keeps the workbook and lists why (for example another sheet, or a formula Excel never calculated).

## Files

- `companies.md` — the checklist of companies, grouped by heading (or `JOB_PIPELINE_COMPANIES`).
- `sources.yaml` — how to fetch each company: `source` plus its parameters, `ai_native`, and
  for `source: llm` a `careers_url` and `hint`. An `ashby` company whose `jobs.ashbyhq.com` pages
  are off can take a `job_link`: the link its own careers site gives a posting, with `{id}` where
  the posting's id goes. Without one, jobs keep the link the board gives. Add a company by adding it to both; confirm the
  mapping with `job-pipeline probe`. Or `JOB_PIPELINE_SOURCES`; a relative path for either is
  relative to the project, and a missing copy there starts as a copy of the project's own file.
- `prefs.yaml` — your home, commute tiers, filters, rank order and apply prompts (optional, see
  [Preferences](PREFERENCES.md#preferences-prefsyaml)).
- `resume/` — your resume sources for `apply` (a `template.docx` layout and Markdown files with
  your experience, courses and profile), or `JOB_PIPELINE_RESUME_DIR`.
- `applications/` — the packets `apply` builds, one folder per job (gitignored), or
  `JOB_PIPELINE_APPLICATIONS`.
- `applicant.yaml` — your details for `apply --fill` (gitignored, see
  [Filling the form](APPLY.md#filling-the-form-apply---fill)), or `JOB_PIPELINE_APPLICANT`.
- `browser-profile/` — the browser profile `apply --fill` uses (gitignored), or
  `JOB_PIPELINE_BROWSER_PROFILE`.
- `profiles/` — each `job-pipeline ui` account's folder (gitignored, see [Accounts](WEB.md#accounts)),
  or `JOB_PIPELINE_PROFILES`.
- `runs/` — run logs and pre-scan database backups, or `JOB_PIPELINE_RUNS`. Its `postings/` keeps
  the public postings scans share, or `JOB_PIPELINE_POSTINGS`.
