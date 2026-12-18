# job-pipeline

An application pipeline in two steps:

1. `job-pipeline scan` searches a list of companies' career sites for early-career AI/ML roles
   (forward-deployed engineer first, then applied AI/ML, AI engineer, ML engineer, AI automation
   and similar) and adds each new match to a SQLite job database you track applications in.
2. `job-pipeline apply` builds an application packet for the jobs you pick: an AI agent tailors
   your resume, and a cover letter when the job asks for one, from your own prompts and resume
   sources. You review the packet and submit it yourself
   ([why](#applying-job-pipeline-apply)).

Found a job yourself? [`job-pipeline add`](#adding-a-job-yourself-job-pipeline-add) puts it in the same
database and can build its packet straight away. Rather click than type?
[`job-pipeline ui`](#browsing-in-a-web-page-job-pipeline-ui) shows every job and command in a local web
page, with an Apply button per job.

How `scan` decides, per company:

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
5. **Classify** them with an LLM (`--llm auto` by default: see [AI models](#ai-models)): is it
   really a target role, what level (entry/mid kept), which category.
6. **Check each match's link** by opening it, and leave the job out when the link doesn't open
   its posting. A 200 isn't enough, since most sites send a dead link to their search page: the
   page must name the job in its title or main heading. Left out, with the reason in the
   report: `link leads nowhere`, `link opens another page`, `posting has closed` and
   `link couldn't be checked`. A page that can't be read (it rate-limits the scan, or needs
   JavaScript) counts against a job only when an AI found it; one its own job board just listed
   stays, as long as its link still points at that posting. When several postings were merged,
   the next one with a working link takes a dead one's place. Online discovery checks the jobs
   it finds the same way. Links of jobs already in the database, and of those you add yourself,
   aren't checked.
7. **Enrich** matches: required documents and essays from the job board's application form
   where it exposes one (Greenhouse, Ashby, Workable, Lever), otherwise documents guessed from
   the description; pay from the board's own data (Greenhouse's detail call, Ashby, Lever),
   otherwise from the description; the deadline only when the posting
   states one; the security-clearance requirement (rules first, the LLM only where the rules
   can't tell). With `filters.active_clearance: true`, jobs that need an active clearance at
   start are dropped.
8. **Rank and save** to the job database in your prefs' rank order. A posting already there
   (same URL, a known variant, same title, or a near-duplicate title) is folded into its row
   instead of added again. The company is ticked in `companies.md` so the next run skips it.

## Install

The same steps work on Windows, macOS and Linux.

1. **Python tooling:** install [uv](https://docs.astral.sh/uv/) (it fetches Python 3.12+ itself).
2. **The code:** clone the repo into your code folder (not a OneDrive or Google Drive folder) and
   install it:

   ```bash
   git clone https://github.com/grffn9/job-pipeline.git
   cd job-pipeline
   uv sync
   uv sync --extra fill   # optional: Playwright, for `apply --fill`
   npm ci                 # model-backends (Node 24+), which AI calls and connections go through
   ```

   [model-backends](https://github.com/grffn9/model-backends) is a Node.js package, so
   `package.json` (not `pyproject.toml`) pins it, from GitHub. A built checkout of it in your
   `dev` folder (`~/dev/model-backends`, or `C:\dev\model-backends` on Windows; or wherever
   `MODEL_BACKENDS_DIR` points) is used instead when present. Without Node or it (or with
   `JOB_PIPELINE_MODEL_BACKENDS=off`), AI calls go straight to each provider as before. Where it
   has no web search (the Claude and Gemini APIs' own search tools, a CLI's browsing tools), the
   same Node bridge makes the call, with the account's own key or sign-in.

3. **Settings:** copy `.env.example` to `.env` (`cp .env.example .env`; in PowerShell,
   `Copy-Item .env.example .env`) and put your own email in `DEV_AUTH_EMAIL`. Its defaults are
   for running on your own computer; the rest of the file (where the database, prefs, prompts,
   resume sources and packets live) is optional. `.env` is gitignored: never commit it.
4. **AI:** give it at least one of these ([how it picks](#ai-models)):
   - An API key in `.env`: `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` (free tier) or
     `OPENAI_API_KEY`. The tasks that search the web (company suggestions, commute tiers,
     careers sites) need Anthropic, OpenRouter or a signed-in CLI.
   - A signed-in command-line tool, which uses its own login and plan:
     [Claude Code](https://github.com/anthropics/claude-code) (`claude`),
     [GitHub Copilot CLI](https://github.com/github/copilot-cli) (`copilot`; VS Code's Copilot
     also puts one on the PATH), or Gemini through Antigravity's `agy` or the
     [Gemini CLI](https://github.com/google-gemini/gemini-cli) (`gemini`). Run each once in a
     terminal to sign in.

   `apply` and `apply --agent-fill` run an agent, so they need Claude Code (or, experimentally
   for `apply`, Copilot, which runs without an OS sandbox) whatever keys are set. `uv run job-pipeline models` lists which models
   can run here and why the others can't. With none at all, scan with `--llm none` (regex only).
5. **PDF export,** for `apply`'s one-page check, which job-pipeline runs itself: LibreOffice
   (`soffice`) anywhere, or Microsoft Word on Windows. Without either the check is skipped, and
   each packet's `notes.md` says so.
6. **Check it:** `uv run job-pipeline scan --dry-run --only Anthropic` prints matches without
   saving anything, and `uv run job-pipeline ui` opens the page at `http://127.0.0.1:8737/`
   ([more](#browsing-in-a-web-page-job-pipeline-ui)).

Postings are untrusted text, so scans run every LLM with no tools. Gemini runs through `agy` with
a no-tools agent, or else the Gemini CLI with a deny-all policy and an empty tool allowlist from a
throwaway folder (checked against Gemini CLI 0.70.0). A CLI too old for those options fails, and
the next LLM in the chain takes over.

### AI models

`--llm auto`, the default, works like [model-switchboard](https://github.com/grffn9/model-switchboard):
each AI task (classify, enrich, rate the mission fit, judge an employer's job security, read a pasted posting, suggest job titles
or companies, draft commute tiers, browse a careers site) goes to the best model that can run here, and to the next
best if that one fails. [`ai_models.yaml`](src/job_pipeline/ai_models.yaml) lists the models with
a 0-10 skill per task, their price and whether they can search the web. A model can run when its
CLI is installed or its key is set:

| Key in `.env` | Models | Web search |
|---|---|---|
| `ANTHROPIC_API_KEY` | Claude Opus, Sonnet and Haiku | yes |
| `GEMINI_API_KEY` | Gemini 4 Hydrogen (free tier) | no |
| `OPENAI_API_KEY` | GPT-6.1 Terra and GPT-6 Luna | no |
| `OPENROUTER_API_KEY` | the decision models below (they pick, never answer) | - |

With `OPENROUTER_API_KEY` set, a decision model picks the model for each call from the eight
best scores, as in model-switchboard: [TypeSafe Jev](https://openrouter.ai/docs/guides/community/jev)
first, then Microsoft-Decision-1.1, on OpenRouter's Decisions API (about 150 ms and $0.00006 a
decision). It reads the task, how long the prompt is and an excerpt of it (never a pasted
posting), and each candidate's cost and skill, on OpenRouter providers that don't keep data. Its
pick runs first and the rest stay fallbacks; if no decision model answers, the best score runs.
Set `router.decisionBackends: []` in your own model list to route on scores alone.

**Limits.** When a provider answers with a rate or usage limit (or an account out of credit),
that account is paused until the reset time it gives, or for an hour, and the task moves to
another account. A limit hit while searching the web pauses only that account's web searches,
since search can have its own quota (the Gemini API's free tier, for one); its plain calls keep
running. Budgets are caps you choose per account in `ai_models.yaml`: the bundled list
caps the Claude API at $20 and OpenRouter at $5 per rolling 30 days, counted from the tokens and
web searches job-pipeline's own calls use (not spend from other apps). An account at its cap is
skipped until the window rolls on. Pauses and spend go in one ledger every run on the machine
shares, the ui and the scans it starts included: `runs/ai-usage.jsonl`, or
`JOB_PIPELINE_AI_LEDGER`. It holds numbers only, never a prompt. `job-pipeline models` lists each
model, whether it can run here and why not, and each account's spend against its budgets.

Tasks that search the web (company suggestions, commute tiers, careers sites) need a model with
web search. A task no model here can do says which key to set or CLI to install. A rate limit
moves the task on to the next model; other failures stop it after three fallbacks. Use your own
list with `JOB_PIPELINE_AI_MODELS=path/to/models.yaml`, or pass an explicit chain such as
`--llm copilot,claude` to use only those CLIs in that order.

## Use

For private hosted use, follow [the Cloudflare Access deployment guide](docs/DEPLOY.md).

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
uv run job-pipeline read-form 12               # list what job 12's form asks, read by a browser agent
uv run job-pipeline revise 12 letter --request "Warmer opening"   # have the agent change one piece of a packet
uv run job-pipeline revise 12 letter --undo                       # put back the version its last change replaced
uv run job-pipeline revise 12 letter --add     # write a piece the packet lacks that the form asks for
uv run job-pipeline revise 12 answers --add --request "Why now?"   # draft more essay questions after the answers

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
application packet `apply` built. `export` adds Title Fit (the prefs `titles` entry the job
fits), Where, Pay, Workplace, Clearance, Effort, Essays (blank when the form wasn't read), Packet
and Variants columns.

The database lives in the project folder (`jobs.db`, or `JOB_PIPELINE_DB`; a relative path is
relative to the project, `--db` to the current folder). Before the first change each day
(`scan`, `add`, `update`, `apply` or `import-xlsx`) it is copied to `runs/<date>/backup/`. `list`,
`update`, `apply` and `export` never create a database, so a mistyped path is an error, not an
empty log.

Each run writes `runs/<date>/<Company>.json` with the matches, every posting the prefs
filters or the link check dropped and why, and every rejected candidate with the model's reason, so you can audit
what was filtered out.

### Browsing in a web page (job-pipeline ui)

`job-pipeline ui` serves a page on this computer (`http://127.0.0.1:8737/`, `--port` or
`APP_PORT` to change it, `--no-browser` to not open it). Every visitor signs in first: the page
opens on its sign-in screen ([Signing in](#signing-in)). It needs two lines in `.env`, which
`.env.example` already has:

```
APP_ENV=development
DEV_AUTH_EMAIL=you@example.com
```

That email is the server's owner, the account you use and the one that manages everyone else's
(see [Accounts](#accounts)); the first time, choose **Create an account** with it. Leave
`APP_HOSTNAME` and the Cloudflare settings unset: they are only for [hosting it](docs/DEPLOY.md).
If `ui` stops with "needs OWNER_EMAIL", `DEV_AUTH_EMAIL` is missing; if the browser opens your
public hostname and times out, `APP_HOSTNAME` is set.

The page has three tabs:

- **Profile**: the setup survey, one question per screen (see [below](#profile-setup)).
  Until every question is answered or skipped it is the only tab: Jobs, Companies and Download
  my data don't show at all, since there is nothing in them yet.
- **Jobs**: the job database as a spreadsheet, in your rank order like `list`, with every
  stored property as a column (status, category, title fit, where, pay, effort, benefits,
  culture, growth, mission, balance, job security, materials, essays, locations, variants, notes,
  …). Click a header to sort (Title fit sorts by your job title order, Where by how well the
  place suits you, Pay by its annual USD minimum, Culture by its score), filter by any text or by
  status, and hide jobs your prefs filter out. Right-click a column's header to hide it, move it
  left or right, show a hidden column again or reset the columns; or drag a header onto another to
  swap the two. The columns you hide and their order are kept with your account (so on any
  computer) until Reset columns puts them back. Click a cell to read all of
  it in the bar above
  the grid; the arrow keys move between cells. Jobs the prefs filter out are greyed, and jobs
  similar to a better one start with ≈. Put the rows in your own order by dragging a row by its
  number: drop it on the top or bottom half of another row to go above or below it, or hold
  Shift as you drop to swap the two. Alt+↑ and Alt+↓ swap the selected cell's row with the one
  above or below. Your order is saved with your jobs (moving a row of a sorted table keeps that
  sort as your order), jobs found later show above the ones you placed, and **Back to rank
  order** forgets it.
- **Companies**: the companies your profile picked, each with how it stands (scanned, with
  the jobs its last scan found; no job board found; scan failed; scanning; unchecked), its
  jobs, type and why it was suggested. Untick a company to skip it in scans and hide its jobs
  from Jobs (nothing is deleted; tick it again to bring them back), **Rescan** one now, add
  notes, **Add company** (it is ticked and scanned, its job board found first when none is on
  file), or **Remove** one for good: it leaves your list with its notes, and its jobs you
  haven't acted on (still `new`, no packet) are deleted after a backup; jobs you built,
  applied to or moved on stay. Companies that only appear in your stored jobs (added by hand,
  imported, or scanned from the command line) follow at the bottom as "Not on your list", where
  you can add notes, add them to your list in one click, or remove their untouched jobs. The list is the same one the Profile's Companies question edits.

When the profile is set up, the selected companies are scanned in the background and the matching
postings appear in Jobs when it finishes. **Scan checked companies** on the Companies tab runs them again.
Use **Add job** for a posting you found yourself. The table is where you track progress, as
`job-pipeline update` does: change a job's status in its Status cell (a built-in, or add and
reuse a custom label), and double-click a Submitted, Network, Interview or Notes cell (or select
it and press Enter) to edit it in place: Enter saves, Escape cancels, and a date that can't be
read is refused with nothing saved.

When a scan got a job wrong or didn't pull something, correct it the same way: the position,
company, link, pay (typed as you'd write it, such as `$120,000–$150,000/year`), category, level,
workplace, clearance, deadline, locations, countries, essays and the benefits, culture, growth,
mission, balance and job-security scores. Fields with set answers open a dropdown, and Materials
opens a checklist of documents, each with an "optional" tick. What the table works out from them
(rank, where, effort, title fit, similar to, filtered out) follows the change, and a later scan
never undoes a correction, even one you cleared. Corrected cells are marked with a corner marker
and a "Corrected by you" tooltip; right-click one (or select it and press **Let scans update
this again**) to clear that mark so future scans can fill or merge the field again. What identifies the job and what job-pipeline
records itself stay read-only: its ID, board job ID, source, found date, variants, classifier
reason, form read, packet and AI rule. Marking a job `applied` fills in today as its submitted date
when it has none, and a `ready` job has a **Mark applied** button next to **Review** for when you
have submitted it. The day's first edit backs up the account's database to
`runs/<date>/backup/` first.

Every row ends with a **×** (Remove) button for a job you don't want. It asks first, then takes
the job off the table, and no scan adds it again: the job stays in the database marked removed,
so a rescan that finds the same posting, a repost at a new link or a level variant of it leaves
it out. A job you have started on can be removed as well, and the dialog says so; its packet's
files stay, but `apply` won't build it again until you restore it. To remove several at once,
tick their rows and press **Remove selected**: one confirm lists them all. After a removal the
toast offers **Undo**, and **Removed jobs (N)** in the toolbar lists every job you removed with a
**Restore** button that puts it back as it was. Outside the page, `job-pipeline list --removed`
shows them and `job-pipeline restore <id>` puts one back; adding it again with **Add job** does
too.

A rescan never replaces anything on a job you have started on (one whose status is no longer
`new`, or whose packet is built): your status, packet, notes and dates stay, and so do the
materials its packet was built for. It may still add a new posting or place for the role, or
fill in a field the row has no value for.

`job-pipeline update` takes the same corrections as flags, one per field the table lets you
fix: `--title`, `--company`, `--url`, `--pay`, `--category`, `--level`, `--workplace`,
`--clearance`, `--deadline`, `--materials` (`"Resume, Cover Letter (optional)"`), `--essays`,
`--locations` (`"Boston, MA; Remote"`), `--countries` (`"US; CA"`), `--benefits`, `--culture`,
`--growth`, `--mission`, `--balance`, `--stability` and `--learned-via`; `--help` lists what
each accepts, and `''` clears one. Values are read as the table reads them, so a bad one prints
the same error and saves nothing, even from other flags in the same command.

`--unmark FIELD` is the table's **Let scans update this again**: it clears the corrected mark
from the fields you name (repeat it, or separate them with commas, as in `--unmark pay,title`)
so the next scan can fill or merge them again; their values stay until one does. It can go with
other flags in one command, though not with a flag that sets the same field, and a name it can't
un-mark (such as `notes` or `status`, which scans never change) prints the fields it can and
saves nothing.

Each `new` job has an **Apply** button; tick several and **Apply to selected** builds the ticked
jobs that can be built in one run. A `ready` job has **Rebuild** instead, which builds its packet again
(`job-pipeline apply <id> --rebuild`: the packet it has now moves to `old-N/` in its folder).
Either asks first in a dialog that names the jobs and lets you tick, for that run alone, whether
to write cover letters the posting marks optional (`--optional-letters`) and draft the form's
essay answers (`--essays`); they start ticked as `ui` was started. It then runs
`job-pipeline apply <ids>` in the background exactly as you would, one run at a time in the order
asked, with the page's `--llm`, `--model`, `--timeout` and `--sources`, and the account's own
database and prefs (the agent is headless: `--interactive` needs a terminal, and `--force` is
terminal-only too). While it builds, the job's row says what it is doing ("Reading the posting",
"Tailoring your resume", "Writing your cover letter", …), and the job turns `ready` when its
packet is built.

When the AI needs details only you know (the questions the resume and cover letter prompts ask,
or the stories the essay answers rest on), the build stops and the row shows **Answer
questions**. Press it to answer them in a dialog: answer what you can and leave the rest blank,
or skip them. The build then runs the AI again with your answers and finishes. A build waits 30
minutes for answers, then goes on without them and says so in the review.

**Review** opens a built packet over the page: what to check before you submit (notes.md's
list), and the resume, cover letter and essay answers to read one at a time. Under each, ask the
AI to change it in your own words ("Lead with the agents project"): it revises that document
alone (`job-pipeline revise <id> resume|letter|answers --request "..."`), checks it as a build
does, and the review shows the new version. Each revision keeps the version it replaced in the
packet's `old-revisions/` folder (the last 10 for each piece; the oldest is deleted when an
11th is kept): **Undo last change** puts it back (and notes the undo in notes.md), one change
at a time, as does `job-pipeline revise <id> resume|letter|answers --undo`; a rebuild moves those versions aside with the last packet, and
the review's zip and Download my data leave them out. If you open the application and find it
asks for something the packet doesn't have (the build couldn't read the form, say, and wrote
only a resume), **Found another application requirement?** in the review has the AI write it:
pick the cover letter (optionally saying what the form asks of it), the essay answers (paste the
form's questions, one per line, or with each one's help text under it and a blank line between
them) or the resume, and the review shows it once it's written and checked as a build would
(`job-pipeline revise <id> letter --add`). A piece added by mistake shows **Remove this cover
letter** (or resume, or essay answers): it asks first, deletes that piece with any changes made to
it, and notes the removal in notes.md; a piece the build wrote never offers it. When the packet
already has essay answers and the form asks more, pick **More essay questions** and paste them:
the AI drafts them after the answers already there, which stay as they were, with each new one's
length against its limit (`job-pipeline revise <id> answers --add --request "..."`), and **Undo
last change** takes them back off. Neither works while a run is working on the packet.
**Check the form again**, in the same section, reads the job's application form from its board
once more (no agent, nothing filled in or sent) and marks what it asks for that the packet lacks,
with the essay questions and their help text filled in for you to check. For a packet with essay
answers it compares the form's required essays with the questions answers.md answers, marks
**More essay questions** with only the unanswered ones filled in, and says when every one is
answered. It never fills in more than one add takes (2000 characters): when the questions run
longer, it fills in the first ones and names the rest, to add with a second check once those are
written. A help text line starts "Help text:", which keeps a lone question's help text with it.
A form only a browser can read says so, and you pick what it asks for yourself. On a server that
runs the browser agent (`JOB_PIPELINE_BROWSER_AGENT=on`, with Claude Code and `npx` on PATH and a
browser Playwright can start), it then offers **Read it in a browser**: a run, queued and logged
like the others, in which the agent reads the form in a headless browser (`job-pipeline read-form
<id>`, a few minutes, nothing filled in or sent), after which the same check marks what that read
found. The server says at start whether it is on; the Docker image has no browser for Playwright,
so it is off there. Essays are never drafted for a posting with a rule on applicants using AI, and
a rule the form shows is recorded on the job.
**Download for submission** downloads the pieces in one zip, and each piece
and the packet's other files (notes, posting) download on their own. The review links the job's
apply page; nothing opens on the computer running the server. Each run's output is
saved in `runs/<date>/ui/`. Ctrl+C in the terminal stops the page and any packet it is building.

Run locally, the page only answers requests to `127.0.0.1` or `localhost` on its own port (hosted,
only to `APP_HOSTNAME`), and only the page
itself can start a build: it carries a secret token made each time `ui` starts, and requests
from other sites are refused. Job titles and notes come from scraped postings and are always
shown as text. The page reads the database and prefs again each time it loads, so Refresh
shows changes made in a terminal meanwhile. Viewing it never creates a database: a new
account starts on Profile with no jobs, and its database is made by its first scan or added job.

#### Accounts

Every email that signs in ([Signing in](#signing-in)) is its own account, whether with the
page's own sign-in or, hosted, Cloudflare Access ([the deployment guide](docs/DEPLOY.md)). Each has its own folder, `profiles/<account>/` (or under
`JOB_PIPELINE_PROFILES`), with its job database, prefs, survey answers and uploads, packets,
applicant and browser profile, and run logs, and its own apply queue and scan. Nobody sees or
changes another account's jobs, runs or packets.

Every account is the same, yours included: none of them uses the `--db`, prefs or
`applications/` the command line uses. To start an account with the jobs and packets you
already have, copy them in once with `job-pipeline import-account EMAIL` (it reads `--db` or
`JOB_PIPELINE_DB`, the applications folder and the prefs file, and refuses an account that
already has jobs or packets; the originals are left as they are).

**Download my data**, on the **Data** page (in the profile picture's menu at the top right, once
the profile is set up), gives the signed-in account a zip of its own data:
`jobs.xlsx` (its jobs, as `export` writes them), `removed-jobs.xlsx` (the jobs it removed, when
there are any), `survey/` (its answers, uploads and company
notes) and
`packets/` (every packet's files). When someone is taken out of `ALLOWED_EMAILS` (or their sign-in
is turned off on the Account page), delete their folder with `job-pipeline remove-account EMAIL`:
it asks you to type the email again, refuses an email still in `ALLOWED_EMAILS` or one that can
still sign in to the page (and removes a turned-off sign-in with the folder), and never removes `OWNER_EMAIL`'s account (locally,
`DEV_AUTH_EMAIL`'s). Both commands take `--token NAME` instead of `EMAIL` for a Cloudflare Access
service token's account (removing one is refused while `ALLOWED_SERVICE_TOKENS` lists it).

To look at or fix an account's jobs from a terminal, give a command `--account EMAIL`:
`list`, `update`, `export`, `scan`, `apply`, `add`, `import-xlsx`, `prefs build-commute` and
`prefs from-survey` then
work on that account's database, prefs, packets, applicant and browser profile and run logs
instead of the command line's own, and `apply` builds from its own `resume/`, else its Setup uploads. It
can't be combined with `--db` or `--prefs`, an account's `scan` looks for its survey's job titles
(as the page's Scan does; add `--survey-companies` to scan its Setup companies, as the page does,
instead of the checklist) and never ticks the shared `companies.md`, and an email that hasn't signed in yet is refused, with nothing made.
`job-pipeline accounts` lists every account folder with its email (once it has signed in since
this was added), job count and last activity.

Each account brings its own AI. Apply, scan's AI classifier and the survey's AI drafts run on
the AI an account connects in its Profile (below), and online discovery, Interview Prep and
packet generation never use anything else: without it they answer 409
`{"error": ..., "code": "ai_setup_required"}`. The server's own keys and claude or copilot login
are lent to nobody by default, not even the owner; to lend them, opt in with
`JOB_PIPELINE_WEB_HOST_AI=1` (then its owner, `OWNER_EMAIL`, or `DEV_AUTH_EMAIL` locally) or by
listing the accounts in `AI_ALLOWED_EMAILS` (`*`: everyone signed in). Until an account connects its AI it
can still fill in its profile, add companies and jobs themselves, scan with the regex prefilter
only, and track statuses; its Apply buttons stay off.

Because every account's runs share that login and the machine, the server runs at most
`JOB_PIPELINE_MAX_RUNS` apply and scan processes at once (default 1); the rest wait in their
own account's queue and show as queued. A build waiting for the person's answers to its
questions doesn't count: it gives its slot back meanwhile and, once answered, waits its turn
for one again ("Waiting for a free slot"). `JOB_PIPELINE_DAILY_APPLY_LIMIT` optionally caps the
application packets each account may start building per day; past it the page says how many
are left. A list gives some accounts caps of their own: `10,friend@example.com=3` caps everyone
at 10 and friend@example.com at 3 (`friend@example.com=3` alone caps only that account, and `=0`
turns Apply off for one). A value that isn't a cap list stops `job-pipeline ui` at start. Each
run's start and end, account, jobs and exit code are appended to the usage ledger
(`JOB_PIPELINE_AI_LEDGER`), next to the AI spend. `job-pipeline usage` reads them back: each
account's apply runs, packets, revisions and scans today and over the last 7 and 30 days, then
the runs that failed (a non-zero exit code, or none) and those with no end recorded. Once the
ledger passes 2 MB, entries older than 31 days are dropped, run entries included, so the report
reaches back about a month.

With `JOB_PIPELINE_SECRET_KEY` set (make one with `job-pipeline secret-key`), any account can
connect its own AI in its Profile tab. While an account has no AI, the Profile opens with a
**Connect your AI to get started** panel above the questions; once it has some, the panel sits
under them. It offers:

| Provider | Connects with | Builds packets | Searches the web |
| --- | --- | --- | --- |
| Claude Pro or Max | **Sign in to Claude**: Claude Code's own sign-in, in a terminal on the card | yes | yes |
| Anthropic | an API key | yes | yes |
| OpenRouter | **Connect with OpenRouter** (sign in, OAuth with PKCE), or a key | yes, through OpenRouter | yes, through its web plugin |
| GitHub Copilot | **Sign in with GitHub** (a device code), or a fine-grained token | yes, with the copilot agent | yes |
| OpenAI | an API key | no | no |
| Google Gemini | an API key | no | yes |

Its Apply runs, AI-checked scans and survey drafts then use only the AI it connected, none of the
server's AI logins or keys, with their spend and limit pauses in the account's own
`runs/ai-usage.jsonl`. With several connected, each task goes to the best of them
(`--llm auto`). A packet is built by the first of these it has: its Claude plan (Claude Code in
its own folder), its Anthropic key (Claude Code), OpenRouter (Claude Code through OpenRouter's
Anthropic-compatible endpoint), or its Copilot plan (the copilot agent).

The plans run through their providers' own CLIs, as each provider allows:

- **Claude Pro or Max.** Anthropic lets a platform host the unmodified Claude Code binary for
  people who sign in to it with their own plan, but no app may collect, store or relay Claude.ai
  credentials itself ([Claude Code legal and compliance](https://code.claude.com/docs/en/legal-and-compliance)).
  So Sign in to Claude runs `claude auth login` in a pseudo-terminal with `CLAUDE_CONFIG_DIR` set
  to the account's own folder (`claude-login/`), shows the page what Claude Code prints, and types
  what the person types into it. Claude Code keeps the sign-in there; job-pipeline never reads it,
  and the account's runs point `CLAUDE_CONFIG_DIR` at it with none of the server's sign-ins. Your
  server must run on macOS or Linux, and hosting Claude Code this way means accepting Anthropic's
  Commercial Terms. Pro and Max limits assume ordinary individual use, and the plan's limits are
  shared with the person's own Claude use.
- **GitHub Copilot.** GitHub documents apps signing each user in to their own Copilot plan. Sign
  in with GitHub runs GitHub's device flow through your GitHub App (`GITHUB_APP_CLIENT_ID`, see
  `.env.example`): the person types a code at github.com/login/device, and the token GitHub
  gives is kept encrypted and handed to the `copilot` CLI as `COPILOT_GITHUB_TOKEN`, refreshed
  when it expires if `GITHUB_APP_CLIENT_SECRET` is set. Without an app, a fine-grained token
  with the Copilot Requests permission can be pasted instead.

Google (Gemini CLI and Antigravity), OpenAI (ChatGPT plans through Codex) and xAI (SuperGrok)
don't let other apps use their plan sign-ins, so they connect with API keys.

Connect with OpenRouter sends the browser to OpenRouter's sign-in, which comes back to the page
(through the same sign-in as every request: Cloudflare Access, or the page's own, whose sign-in
page carries the code on to the app) with a one-time code; the server
exchanges it, with the verifier it kept for that sign-in, for a key OpenRouter makes for this
app, which the person can see and revoke in their OpenRouter settings. The keys are encrypted
at rest in the account's folder (`ai-keys.enc`; an `ai-key.enc` from before is read as its
Anthropic key), never sent back to the page, and deleted from disk when the account disconnects
them. The Apply agent gets only the key it signs in with, in its environment, never as a file in
its packet folder.

Saving a key first checks it with its provider by a request that bills no tokens (listing its
models, or reading an OpenRouter key's limits): a key the provider refuses (such as a revoked or
mistyped key) isn't saved, and the panel says why, as it does for a key pasted under the wrong
provider. When the provider can't be reached (offline, a timeout, a busy API) the key is saved
anyway and the page says it couldn't be checked. Once a key is saved, the same panel sets a
monthly spending cap in US dollars, or no cap, which applies to each connected provider. Until
the account sets one, each keeps the model list's limit for its account (`accounts.<name>.limits`
in `src/job_pipeline/ai_models.yaml`, $20 a month for `claude-api` and `openrouter`); once set,
the account's cap replaces those limits on its scans' AI checks and its survey drafts, pulls and
rescans, counted against its own ledger. Apply runs are billed to the key directly by Claude
Code and don't count toward the cap. The cap is kept in the account's folder (`ai-cap.json`),
apart from the keys, and stays when they are replaced or removed.

#### Signing in

The page opens on its sign-in screen. Who signs people in is `AUTH_PROVIDER` in `.env`:

- `app` (the default on your own computer, `APP_ENV=development`): accounts of the page's own,
  with an email and a password. The screen has **Sign in**, **Create an account** and **Use a
  reset code**; a browser stays signed in for 30 days, or until **Sign out** in the profile
  picture's menu, and signing in again opens the same account and its jobs. The owner
  (`OWNER_EMAIL`, or `DEV_AUTH_EMAIL` locally) creates their own account first: locally with no
  code, hosted with the one-time link the server prints at start. Anyone else needs an invite
  code from the owner to create an account. `SIGN_UP=open` is no longer supported.
- `cloudflare` (the default anywhere else): Cloudflare Access signs you in before the page
  opens (an invited email and a one-time PIN; see [the deployment guide](docs/DEPLOY.md)), and
  the page has no sign-in screen of its own. With `APP_ENV=development` and `DEV_AUTH_EMAIL`, its
  development sign-in signs you in as that email with no screen at all, as before.

**Account**, in the profile picture's menu with `app`, shows who is signed in, signs out, and
changes your password (your other browsers are signed out then). For the owner it also has
**People**: everyone's account, status and last sign-in, **Make an invite code** for an email,
**Reset password** (a reset code for someone who forgot theirs), **Turn sign-in off** (signs them
out at once, until turned back on) and **Remove sign-in**. The page sends no email: hand each
code over yourself, as the code or as the link it comes with; each works once, for 7 days. After
5 failed tries in 15 minutes an email waits before it may try again.

From a terminal, `job-pipeline users` lists the accounts, `job-pipeline users invite EMAIL`
makes an invite code, and `job-pipeline users reset EMAIL` a reset code, which is also how the
owner gets back in after forgetting their own password. The accounts live in `users.db` in the
profiles folder: passwords as salted scrypt hashes, and sessions and codes as hashes only.
Removing a sign-in keeps the account's files; `job-pipeline remove-account EMAIL` deletes those.

#### Profile setup

An account with no profile yet opens on the **Profile** tab, which walks through the survey
below. Once it is complete, the same tab shows your answers to edit.

Profile asks one question per screen. Next saves the screen's answer and moves on; Back goes to
the one before. A finished profile is a page of your answers instead: Edit opens one answer in
place with Save and Cancel, and the questions are never walked through again. The questions, in
order:

1. **About you**: full name, contact email, and where you live: city, state (a US state name
   becomes its code) and optional ZIP. Saving it drafts commute tiers around your home in the
   background (`draft_commute`, a browsing AI); until they arrive, or if no AI can browse, your
   home alone is the nearest tier. A home that matches `prefs.yaml`'s keeps its tiers. This
   screen and the summary say whether the tiers are drafting, ready (with each tier's size) or
   failed (with why), and **Try again** drafts them again without changing any answer.
2. **Education**: college or university, major(s), and optional degree and graduation date.
3. **Field or industry**: pick any number, or add your own.
4. **Job titles**: suggestions follow the fields you picked: a built-in list for each listed
   field, and titles an AI drafts (once, no web) for a field you added; add any title. Then put
   the titles you picked in order (drag them, or use the arrows), the one you want most first:
   the job title fit priority ranks jobs by this order.
5. **Company types**: drag large, mid-size, scale-up, startup, small, and public-sector or
   nonprofit employers into your order, and switch off any you're not interested in (at least
   one stays on).
6. **Companies**: choose how many employers to ask for (1 to 100, 100 unless you change it;
   fewer is quicker and costs less), then an AI drafts that many that hire those titles in
   those fields, split across the company types you left on by your ranking (with all six on
   and 100 asked for, the first gets about 29, the last 5; a type you switched off gets none),
   leaning toward employers near your home (through the same [AI models](#ai-models) as
   `scan`; it may browse, job boards such as LinkedIn and Indeed included, to see who is hiring).
   Each company keeps its type and its own careers-site link; a LinkedIn, Indeed or other job
   board link is never kept, and `scan` drops any posting on one. Untick any, tick them again,
   add your own, or ask again after changing an answer it was drafted from or the number to
   ask for (the number is saved with your answers). If no AI answers,
   you can still add companies yourself.
7. **Experiences**: jobs, internships, projects, research and anything else you'd put on a
   resume, one card each: a title, what you did, and optional links (web links only) and files
   that show it (documents, .pptx, .png or .jpg, up to 10 MB each, at most 10 links and 10 files
   per experience). It starts with one card; **Add another experience** adds more (up to 25).
   A file is uploaded when you pick it and kept beside your other uploads; one you remove is
   deleted when you save. Your tailored resumes and cover letters are to be written from these.
   Asked in turn, but a survey finished before it was added stays finished.
8. **Resume style**: optionally upload a resume whose style to copy (.docx, .pdf, .doc, .odt,
   .rtf, .md or .txt, up to 10 MB): a style guide only, for its layout, fonts, section order and
   tone. Skip it to use a standard layout; your resumes are then written from your experiences
   alone, and Apply asks you to add experiences in Profile if there are none.
9. **Cover letter style**: optionally upload a cover letter whose style to copy, or skip it to
   use a standard style.
10. **Links**: LinkedIn, portfolio, GitHub and website, all optional.
11. **Relocation**: whether you'd move for the right job.
12. **Workplace**: remote, hybrid and/or on-site.
13. **Experience**: internship, entry, mid, senior, or lead.
14. **Work authorization**: authorized to work, and need for sponsorship, or leave either to
    answer on each form (the same answers `applicant.yaml` takes).
15. **Anything else**: free text, such as a clearance, languages or companies to avoid.
16. **Causes**: optional free text naming the causes you want your work to serve, such as
    climate, public health or education. The survey counts as finished without it (it was added
    later, so a survey finished before it stays finished), and you can answer it any time.
17. **Priorities**: drag pay, location, benefits, career growth, work-life balance, mission,
    job security, team and culture, and job title fit into your order. A priorities answer
    saved before job title fit was asked keeps its order, with job title fit last.

While you rank your priorities, the companies you kept are scanned in the background and their
matching postings are added to the job table; each company's row shows how many jobs it added,
or why it was skipped or failed. The scan looks for your job titles (in any word order, at your
experience level) instead of the AI/ML roles, and the AI classifier judges each posting against
them; AI/ML titles also keep the broader AI/ML title screen. The page's Scan does the same for
the companies you kept, each through its `sources.yaml` board, never the server's `companies.md`
(`job-pipeline scan --survey profiles/<account>/onboarding --survey-companies`): a company with
no board yet is skipped and one that fails doesn't stop the rest. When it finishes, the Companies
tab says how many companies it scanned, skipped and failed, names each skipped or failed one with
the reason, and updates each company's Status (`scan --summary PATH` writes the same as JSON).
Before you pick companies in Setup the page asks you to. With no job titles answered, a scan
looks for the AI/ML roles as before. Your pay, location, benefits,
career growth, work-life balance, team and culture, mission, job security, and job title fit
priorities
determine the supported ranking keys. Packets started from the page are built from your
Profile, with your other answers as prompt context. Each resume is written from your experiences
(the bundled `profile-resume` prompt): the ones that fit the posting are picked and rewritten,
with their links and attached files as evidence, and each one's bullets are written with the
`resume-bullets` prompt, aimed at the posting. The uploaded resume is used only for style
(layout, fonts, section order, tone and length): a `.docx` is the layout each resume keeps, and
another format is styled after in a standard layout. A survey finished before experiences were
asked has none, so its resumes are tailored from the uploaded resume's content instead. With the
resume upload skipped, each resume is written from your experiences in a standard layout, with
your name, contact and education from the Profile. Each
cover letter is written from your experiences too (the bundled `profile-cover-letter` prompt),
picking the two or three that best fit the job (from your resume when no experiences are saved),
and takes only its style from your cover letter upload: its layout, tone and length, never what
it says. If you skipped the upload, no style is drafted and no extra run is made: each letter
uses the prompt's standard style (a `cover_letter.docx` an earlier version drafted for you is
still followed as your style guide until you upload your own: the Profile page downloads it,
skipping the question again keeps it, and "Use a standard style instead" discards it). An
account's own `resume/` folder
(`profiles/<account>/resume/`), when it exists, wins over the uploads. Companies still need a
matching `sources.yaml` entry to be scanned.

Before a company is scanned in that pull, its job board is looked up: in `sources.yaml`, or,
for a company it doesn't list and an account that may use AI (the server's login or its own
key), by a browsing AI (`find_board`) that finds the careers site's applicant tracking system.
A board it proposes is checked the way `job-pipeline probe` checks one (it must answer with
postings; a careers site the AI reads instead needs a public link) and only then appended to
`sources.yaml` with a `# Found in Setup` comment, and the company to `companies.md` under
`### Added in Setup`, and scanned. Each company's row on the priorities screen says which board
was found and how many jobs it gave, or why none was found.

Finishing the survey also fills in that account's `prefs.yaml` and `applicant.yaml` (and saving
any answer after that, or commute tiers drafted later, updates them):

- `prefs.yaml`: `home` from your basics, `commute` from the tiers drafted around it, `titles`
  from your job titles in your order, and `rank` from your priorities: pay is `comp`, location
  and commute is `location`, benefits is `benefits`, career growth is `growth`, work-life
  balance is `balance`, team and culture is `culture`, mission and impact is `mission`, job
  security is `stability`, job title fit is `title`, company size is `size`, in your order,
  ahead of whatever the file already ranks (`fde` by default). `company_types` gets your company
  types in your order, and `employer_types` the kind each listed company was drafted as. `filters.workplace` gets the ways of working you picked, so
  jobs known to be only another kind are filtered out, and `mission` gets the causes you named
  (a blank answer leaves the file's own).
- `applicant.yaml`: your name (first word as `first_name`, the rest as `last_name`), email, the
  links you gave, the work-authorization questions you answered yes or no, and `relocate` when
  you said whether you'd move (not when you picked "Not sure").

Every other key and comment in those files stays. A value you wrote yourself that your answers
would change is kept, and that file is left as it is; the summary says which values (old → new)
and offers **Use my answers instead**, which replaces them in your own files and re-ranks the
Jobs table. Values the survey wrote earlier are updated freely. To do the same from the command
line:

```sh
uv run job-pipeline prefs from-survey --account you@example.com --dry-run   # what would change
uv run job-pipeline prefs from-survey --account you@example.com --force     # replace your values too
uv run job-pipeline prefs from-survey --survey path/to/onboarding --prefs prefs.yaml
```

`--account` uses that account's own survey, prefs and applicant profile (`--email` still works
as its older spelling) and, like the other commands' `--account`, refuses an account that hasn't
signed in yet and can't be combined with `--prefs` or `--applicant`; `--survey` reads a survey folder into the prefs file and
applicant profile you name (by default `JOB_PIPELINE_PREFS` / `prefs.yaml` and
`JOB_PIPELINE_APPLICANT` / `applicant.yaml`). It exits 1 when a file was held.

Each answer is checked by the server and saved in the signed-in account's own folder, as
`profiles/<account>/onboarding/answers.json` (the profiles folder is `JOB_PIPELINE_PROFILES` when
set; `<account>` is a hash of the email), with uploads beside it as `resume.<ext>` and
`cover_letter.<ext>`. No other account reads them, and the profiles folder is gitignored.
Reloading the page picks up where you left off.

### Adding a job yourself (job-pipeline add)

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
  as the packet's `job_description.md`, and `apply` keeps it.
- **Job boards.** A Greenhouse, Lever, Ashby or Workable posting link is read from that board,
  with no `sources.yaml` entry needed. Its title and location become the draft's defaults, and
  `apply` also reads its application form for essay questions and AI rules. A company-site link with `gh_jid` in it gets the same at `apply` when
  the company has a Greenhouse board in `sources.yaml`. Any other link, or a board that can't be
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

### Applying (job-pipeline apply)

`apply` does everything up to the Submit button; you click it. No job board lets an applicant
submit through an API: Greenhouse, Lever, Ashby, Workable, SmartRecruiters and Eightfold only
take applications through endpoints authorized with the employer's own key, and Workday, Amazon
and Oracle need an account on each employer's site. Every hosted form also runs bot checks
(reCAPTCHA, hCaptcha, Turnstile or similar) that a program must not try to get past.

Pick jobs by id (`apply 12 15`, ids before flags) or take the best-ranked `new` ones
(`apply --top 3`, with `list`'s `--company`, `--category` and `--max-per-company`; jobs your
prefs filter out, jobs marked "similar to" a better one and, unless `--force`, jobs skipped for
an AI rule are passed over). For each job, one at a time:

1. **Re-read the posting** from its board (through `sources.yaml`, or `--sources`), else from
   the posting's page, into `applications/<id>_<Company>_<Role>/job_description.md`. When it
   can't be read, that file is a stub: paste the posting into it and run `apply` again. On a
   rerun job-pipeline refreshes its own unedited copy and keeps one you edited or pasted.
2. **Check the application's rules.** A posting or form question that asks applicants not to
   use AI, or points to an AI policy for candidates, skips the job (`--force` builds it anyway
   and flags it). The check reads both your copy of `job_description.md` and the fresh posting.
   A skipped job stays `new` with the rule recorded on it: `list` and `export` show it ("AI
   rule"), and `--top` passes over it (saying how many) unless you add `--force`. `apply <id>`
   checks the posting again and clears the mark once the rule is gone. Boards whose form
   job-pipeline can't read (Workday, `llm` and others) are noted as unchecked.
3. **Tailor the resume** with your resume prompt and, when the form (or the stored materials)
   requires a cover letter, **write the letter** with your letter prompt and the tailored
   resume. Optional letters are written with `--optional-letters`.
   With `--essays`, the letter prompt then runs once more in its questions mode on the form's
   required essay questions (label and help text), and the drafts go to `answers.md` (see
   below). A posting with a rule on applicants using AI never gets drafted answers, even with
   `--force`.
4. **Check the result and mark the job `ready`**, with its packet folder recorded, only when
   each .docx (and, with `--essays`, the answers) was written in this run and opens as a Word
   file. Otherwise the job stays `new` and its folder is kept, with the agent's logs in `.work/`.

A packet holds the resume (`First_Last_Resume.docx`, named after you from `applicant.yaml`, else
your Profile's name), the cover letter (`First_Last_Cover_Letter.docx`) when one was written,
`answers.md` with `--essays`,
`job_description.md`, and `notes.md`: the apply link, what to upload, the form's essay
questions, and what to review first, such as `[placeholders]` left in the letter or answers,
answers over their limit, questions the agent would have asked and requirements the documents
don't cover. `answers.md` has each question with its help text, its draft ready to copy, and
the draft's length counted against any word or character limit the question states. Without
`--essays` you write the answers yourself. Earlier outputs move to `old-N/` before a rebuild. Then submit it and record it with `update <id> --status applied` (the submitted date
defaults to today).

A packet built before your name was known has its documents named after the packet
(`3_Google_SoftwareEngineerII_Resume.docx`). Opening its review renames them after you, and
`job-pipeline rename-documents [id ...]` does the same for every built packet (or the ones
named) from the terminal, without running the agent. The versions the review's Undo keeps and
the `.checked.json` record are renamed with them. A document open in Word, or a name another
file in the packet already has, leaves that packet as it was and says why.

When only the essay run fails (a timeout, an agent error, no answers saved), the resume and
letter that passed their checks stay in the packet folder, and `job-pipeline apply <id>
--essays-only` drafts just the answers for them, without running the resume and letter again.
It works on a `ready` packet too, moving only its last `answers.md` and `notes.md` to `old-N/`.
It reuses only the documents the job's last build checked (recorded in the packet's
`.checked.json`), never one left from an older attempt; it re-reads the posting, so the AI-rule
check, `notes.md` and `answers.md` come out as in a full `--essays` build. Packets built before
this record existed need `--rebuild --essays` once.

The prompts are your own: `apply.resume_prompt` and `apply.letter_prompt` in prefs (default
`tailor-resume` and `cover-letter`; a packet built from the setup survey runs `profile-resume`
while `apply.resume_prompt` is left at its default), found in `JOB_PIPELINE_PROMPTS_DIR` (or `PROMPTS_DIR`) the same
way a prompt-library MCP server finds them (Markdown files, by frontmatter `name` or file name,
spaces as `-`), with `{{name}}` filled in with the packet name. A prompts folder that is set but
missing is an error, and so is a `<prompt name>.md` there that can't be read. A folder without
one of the prompts, or no folder at all, falls back to the generic one shipped with job-pipeline,
and the run says which file it used. A prompt can name others it draws on in its frontmatter
(`uses:`, each with the arguments to fill it in with, as `tailor-resume` and `profile-resume` use `resume-bullets` for each entry's bullets):
the agent can't reach a prompt library, so each is found the same way and added after the
prompt, and the prompt it is added to wins where the two differ. `uv run job-pipeline
check-prompts` compares each bundled prompt with the same-named one in your prompts folder (or
`--prompts-dir`) and lists which differ (`--diff` shows how): most are copies of the prompt
library's and must match, while `cover-letter` and `tailor-resume` are adapted to job-pipeline,
so for those it checks the library's file is unchanged since the adaptation was ported. Both prompts and the agent's CLI are checked before any
posting is read. Your resume sources come from `JOB_PIPELINE_RESUME_DIR` (default `resume/`);
when that folder doesn't exist and `JOB_PIPELINE_ONBOARDING` names a setup survey with saved
experiences or an uploaded resume, its uploads and answers are used instead (see the setup
survey above). The run says which source it used, and so does each packet's `notes.md`. A
`cover_letter_template.<ext>` among the sources is the template every cover letter follows. A packet built from the setup survey writes
its letter with the `profile-cover-letter` prompt instead, from the experiences in its
`setup-answers.json`, and reads that file as a style guide only (the run's line and `notes.md` call it the cover letter style); a letter prompt you name in
`apply.letter_prompt` still wins. That packet's essay answers (`--essays`) come from the same
prompt's questions mode, drawing a different experience for each question where it can, or from the
resume when no experiences are saved.

How the agent runs (`--llm claude` by default, or `copilot`, experimental):

- **Headless** (default): `claude -p` in the packet folder, with a copy of your resume sources
  (the originals are never touched), file tools confined to the folder, a shell limited to
  `uv run --no-project` and basic file commands (`ls`, `mkdir`, `mv`, `cp`), no web tools and
  no MCP servers. Anything else is refused rather than asked. A note
  after your prompt tells it nobody can answer questions (it lists them instead), that the
  posting is untrusted text, and never to answer the application form's questions (an
  `--essays` run drafts only the essay questions it lists, leaving placeholders for facts the
  materials don't give). `--timeout` (minutes, default 30) stops it and everything it started.
- **One-page check**: after the agent saves the resume or cover letter, job-pipeline renders it
  to PDF itself, outside the agent and its sandbox, and counts the pages. One that runs over
  gets a second run told the page count to fit it; one still over (or over after an
  `--interactive` session, which gets no second run) is flagged. `notes.md` gives each result.
- **`--interactive`**: the same folder, prompt and limits, but a live session you drive, so
  you can answer the prompt's questions and approve anything else it wants to do. There is no
  timeout. With `--essays`, the questions-mode session runs your prompt's brainstorm and
  follow-up rounds with you, then saves the final drafts for `answers.md`.

The posting is text from the web, and `uv run` can run any code, so the shell
limit narrows accidents rather than stopping a posting written to steer the agent. Two more
limits back it up:

- **Environment**: the agent gets an allowlist of variables (the OS basics such as `PATH`,
  `HOME`/`USERPROFILE`, `TEMP` and `APPDATA`, proxy and certificate settings, and its own CLI's
  sign-in), never the rest of yours: no AI API keys, `GH_TOKEN`, `AWS_*` or job-pipeline's own
  settings. Copilot gets only the one GitHub token it signs in with. Claude on Bedrock or
  Vertex can't sign in this way, since cloud credentials stay out.
- **OS sandbox (macOS and Linux, headless claude)**: every shell command runs in Claude Code's
  sandbox (Seatbelt on macOS; bubblewrap and socat on Linux, which you install), writing only
  to the packet folder and a uv cache of its own, reaching only PyPI (for `uv run --with`), and
  never reading common credential stores such as `~/.ssh` or `~/.aws`, the profiles folder
  (every ui account's files), the applications folder, the project's `.env` or the server's own
  job database (and its journal), runs folder, prefs and applicant files (`JOB_PIPELINE_DB`,
  `JOB_PIPELINE_RUNS`, `JOB_PIPELINE_PREFS`, `JOB_PIPELINE_APPLICANT`, else `jobs.db`, `runs/`,
  `prefs.yaml` and `applicant.yaml`, plus any `--db` or `--prefs` given; a ui account's run is
  kept from both its own and the server's): of those it reads only the packet it is building.
  `JOB_PIPELINE_PRIVATE` adds more paths, separated like `PATH`. On Linux bubblewrap can only
  hide a file that exists when the run starts, so one of those files first written during the
  run (a database journal, say) stays readable, while a new file inside a denied folder stays
  hidden. If it can't start, the run stops rather than going ahead without it: on Linux, apply checks bubblewrap first and
  says why. The container runs it too, under the repo's own seccomp profile
  ([docs/DEPLOY.md](docs/DEPLOY.md)). LibreOffice can't start inside it, which is one reason
  the one-page check runs outside the agent.
  `JOB_PIPELINE_AGENT_SANDBOX=off` turns it off. There is no sandbox on Windows, for
  `--interactive` sessions (you approve what runs) or for Copilot.

**Copilot runs without an OS sandbox, on every platform.** Its file and shell rules and the
environment allowlist are all that confine it: no web tool, a shell limited to the same command
names, and only its GitHub token. Copilot's shell rules match a command's first word, so its
`uv` rule allows any `uv` command, and a `uv run` script can read any file you can (the
profiles folder, other packets, `~/.ssh`) and reach any site. That is why it stays experimental:
build with Copilot only from postings you trust, or use claude. Its confinement hasn't been
checked yet by the live spikes in
[tests/test_live_agent_confinement.py](tests/test_live_agent_confinement.py), which start
claude or copilot just as `apply` does and try reading a private file and fetching a URL every
way they can:

```bash
JOB_PIPELINE_LIVE_AGENT=1 uv run python -m pytest tests/test_live_agent_confinement.py -s -k copilot
```

Review each packet before you send it. Word's PDF export can hang when run unattended: the
check gives up after 2 minutes and ends the hidden Word it started (a Word you already had open
is left alone). Each packet takes minutes and uses your Claude (or Copilot) plan.

`--dry-run` lists the jobs, packet names, prompt files, cover letters and skips without reading
postings, running an agent or writing anything, and exits 2 on a prompt or agent problem the
real run would stop on. A job an earlier build or `--agent-fill` found a rule on applicants
using AI for shows as skipped unless `--force` (the real run reads the posting again, so a rule
taken down since doesn't stop it). `--open` opens a job's apply page and packet folder, after building it
or straight away when it is already `ready` (`--rebuild` builds a `ready` job again). Only an
`http://` or `https://` link reaches the browser: any other stored link (a file path, say, from
an imported workbook) is skipped with a note, and just the folder opens.

### Filling the form (apply --fill)

`apply 12 --fill` opens job 12's hosted application form in a visible browser, types in your
details and the packet, and stops before Submit. It works on Greenhouse, Lever, Ashby and
Workable forms, the ones job-pipeline reads with each field's own key; for any other board use
`--open`. Like `--open`, it builds a `new` job's packet first and fills a `ready` one straight
away. Several jobs (`apply 12 15 --fill`, `apply --top 3 --fill`) are built first, then each
job's form opens in its own tab of one browser and is filled in turn; a job that fails to build
or is on another board is reported and skipped.

Setup, once: `uv sync --extra fill` (Playwright is an optional extra; with pip,
`pip install 'job-pipeline[fill]'`). It uses Chrome, else Edge, else Playwright's own Chromium
(`uv run playwright install chromium`); `JOB_PIPELINE_BROWSER` (`chrome`, `msedge` or `chromium`)
picks one. The browser runs on its own profile in `browser-profile/` (or
`JOB_PIPELINE_BROWSER_PROFILE`), so a board you sign in to stays signed in there and your everyday
browser is never touched.

Your details go in `applicant.yaml` in the project (or `JOB_PIPELINE_APPLICANT`), which is
gitignored. Only what you state is filled:

```yaml
first_name: Ada
last_name: Lovelace
preferred_name: Ada          # optional
email: ada@example.com
phone: "+1 802 555 0100"     # quoted
links:                       # any of linkedin, github, website, portfolio, twitter
  linkedin: https://www.linkedin.com/in/your-name
  github: https://github.com/your-name
location: Burlington, VT     # optional: where you live now, as you'd type it on a form
current_company: Acme        # optional
work_authorization:          # optional: leave one out to answer it yourself on each form
  authorized: yes            # legally authorized to work in the job's country
  sponsorship: no            # will need visa sponsorship, now or later
relocate: yes                # optional: willing to relocate for the job
```

What it fills:

- Name, email, phone and links, by the board's own field keys (Greenhouse `first_name`, Lever
  `name` and `urls[LinkedIn]`, Ashby `_systemfield_name`, Workable `firstname`, ...) and, for a
  board's custom questions, by label ("LinkedIn Profile", "Phone Number").
- Your `location` in Lever's and Ashby's location fields and in questions about where you live
  now ("Where are you currently located?", "What is the address from which you plan on
  working?"), and your `current_company` in Lever's `org` and "Current company" questions. In a
  location autocomplete it picks the first suggestion that starts with what it typed, and leaves
  the field (and says so) when none does. Questions about where you'd like to work are left.
- The packet's resume, and its cover letter where the form has a cover-letter upload.
- A yes/no question on work authorization or on sponsorship, only with the answer your profile
  states. One that asks "authorized to work without the need for sponsorship?" is answered yes
  only when you are authorized and won't need sponsorship, and left when either answer is
  missing; other questions that ask both at once are left. The answers are for the job's
  country: check them on each form.
- A yes/no "willing to relocate?" question, only when your profile states `relocate`. Questions
  about relocation assistance or where you live now are left for you.

What it never does:

- Click Submit. While it fills, the page can't submit the form at all. You submit, after
  checking every field.
- Touch EEO, demographic or voluntary self-identification questions.
- Answer legal or attestation questions (certifications, agreements, consents, policies,
  background checks), essays, or anything your profile doesn't state. It lists the required
  ones for you at the end; `--essays` drafts are in the packet's `answers.md`.
- Get past a CAPTCHA, bot check, sign-in, account creation or verification code. When one
  shows, before or during the fill, it stops there and hands the browser to you.

Then it prints what it filled and what's left on each form and waits, once, until you close the
browser. A blocker on one tab stops only that tab. Record each application with
`update <id> --status applied`. It exits 0 when every job's form was filled without a blocker,
1 when a page stopped one or a job couldn't be built or filled, and 2 on a setup problem (no
profile, Playwright or browser).

### Browser agent fill (apply --agent-fill)

> [!WARNING]
> **Experimental feature**: `apply --agent-fill` runs an autonomous browser agent on live career
> sites. While strictly locked down, browser agents can misread complex form layouts, misplace
> text in non-standard inputs, or get stuck on unexpected page updates. Always review every filled
> field in the visible browser before clicking Submit.

Workday, Oracle Recruiting, SmartRecruiters, Eightfold, and `source: llm` jobs have no API from
which job-pipeline can read the application form. For these boards, scripted fill (`--fill`) cannot
operate, and the initial scan flags them as "application form not read".

`apply <id> --agent-fill` uses a locked-down browser agent (Claude Code with a Playwright MCP
server attached to a visible browser) to read and fill these application forms:

```bash
uv run job-pipeline apply 12 --agent-fill
```

How it works:
1. **Reads the form first**: The agent opens the job's application page in a visible browser and
   extracts the form questions, fields, and page text. This allows the AI-rule check to run on the
   form questions (skipping the job unless `--force`), and lets `--essays` draft required essay
   answers into `answers.md`. On a `ready` packet whose form the build couldn't read, a rule found
   now stops the fill and is recorded on the job, so `list`, the ui and `export` show
   `AI rule`.
2. **Builds the packet**: If the job is new, its application packet (tailored resume, optional
   letter, and essay drafts) is built using the discovered form details.
3. **Fills from the packet and profile**: The agent fills contact details, uploads the packet's
   resume (and cover letter where asked), and enters drafted essay answers.
4. **Hands over for submission**: The agent never submits the application. The visible browser
   remains open for you to verify the answers, complete any remaining fields, and submit.

**Signing in and verification checks**: When the agent stops on a sign-in, account step, CAPTCHA,
or verification code (a Workday or Oracle tenant account, say) and you ran `apply` in a terminal,
it opens the form in a browser on the same browser profile the agent uses (`browser-profile/`,
or `JOB_PIPELINE_BROWSER_PROFILE`) and waits. Complete that step yourself in that browser, then
press Enter in the terminal: the browser closes and the agent runs again from the same profile,
signed in, and carries on reading or filling the form. Type `q` and Enter to stop instead. It
hands over at most three times per fill. The agent itself never signs in, creates an account or
solves a check, and still stops before Submit. Opening that browser needs Playwright
(`uv sync --extra fill`); a run with no terminal (from a pipe or the ui) stops as before.

**Agent lockdown & safety constraints**:
- **Strict MCP configuration**: Runs Claude Code with `--strict-mcp-config` loading only the
  Playwright MCP server (`@playwright/mcp`).
- **Tool restriction**: Built-in tools are disabled (`--tools ""`). Only safe Playwright browser
  tools (`browser_navigate`, `browser_snapshot`, `browser_click`, `browser_type`, `browser_fill`,
  `browser_file_upload`, etc.) are allowed.
- **Execution denied**: `browser_evaluate` and run-code tools (`Bash`, `PowerShell`, `REPL`) are
  explicitly denied.
- **`dontAsk` permission mode**: Any off-allowlist tool call is denied immediately.
- **Fill-only rules**: The agent fills exclusively from `applicant.yaml` and the packet files.
- **No EEO or demographic answers**: Voluntary self-identification, demographic, diversity, or
  EEO questions (race, gender, veteran status, disability, pronouns) are never touched.
- **No legal or attestation answers**: Certifications of truthfulness, arbitration agreements,
  privacy consents, and background check authorizations are left for the person.
- **Stops on blockers**: Stops immediately on sign-in / login / account creation (such as Workday
  per-tenant accounts), CAPTCHAs, bot checks, or verification codes. Account creation and CAPTCHA
  solving are never attempted: in a terminal you complete the step yourself and press Enter to
  resume.

### Preferences (prefs.yaml)

Optional. Without a prefs file nothing is filtered and jobs rank FDE first. The file is
`--prefs PATH` (relative to the current folder), else `JOB_PIPELINE_PREFS` (relative to the
project), else `prefs.yaml` in the project; a file named by `--prefs` or `JOB_PIPELINE_PREFS` must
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
  workplace: [remote, hybrid]   # drop jobs known to be only other ways of working (empty: no filter)
rank: [location, fde, comp, effort]   # default: [fde]
titles: [Research Engineer, AI Engineer]   # job titles you want, most wanted first (for `title`)
company_types: [startup, midsize, large]   # kinds of company you want, most first (for `size`)
employer_types: {Acme AI: startup, Fidelity: large}   # each employer's kind of company
comp_band: 10000           # pay in the same $10K band counts as equal
mission: climate and clean energy; public health   # causes the mission rank key judges against
apply:                     # prompts `job-pipeline apply` runs, by name (these are the defaults)
  resume_prompt: tailor-resume
  letter_prompt: cover-letter
```

Quote each place in a `[ ]` list, or put one per line: YAML splits `[Burlington, VT]` at the
comma.

`filters.workplace` lists the ways of working you want: any of `remote`, `hybrid` and `onsite`
(`on-site` and `in office` work too). A job's workplace is known when its board says so or its
location does ("Remote - US", "Hybrid - Boston, MA", "Boston, MA (On-site)"); the board's field
wins, and a place marked both hybrid and onsite counts as hybrid. A job is dropped only when
every one of its places is known and none is one you want; a job whose workplace isn't known is
kept.

`rank` orders jobs by each key in turn, then by company, title and id:

- `location`: remote first, then the commute tiers in order (a hybrid-only tier counts only
  when the job is hybrid; onsite it comes after unknown places), then unknown places, then
  anywhere else. A job's best place counts, its variants' places included.
- `fde`: category order (FDE, Applied AI/ML, AI Engineer, ML Engineer, AI Automation, Similar).
  With `titles` (the setup survey's job titles), jobs classified as one of them come first, in
  the titles' order, ahead of those categories.
- `comp`: higher base pay first, compared in `comp_band` steps; unknown or non-USD pay last.
  When a posting lists several ranges, the one for its best place counts, else the lowest.
- `effort`: less work to apply first. A cover letter or writing sample costs 2; a transcript,
  references or portfolio 1; each required essay on the application form 1 (at most 4 in
  all); a Workday form 2; an Oracle, Amazon or unseen (`llm` or `add`) form 1. Essays are counted
  only where the form was read: required long-text answers and short ones that ask for prose
  ("Why us?", "Describe a project"), plus take-home submissions. Names, links, yes/no and
  logistics questions don't count.
- `benefits`: postings that list more kinds of benefit first: a retirement plan (401(k),
  403(b), pension), health coverage (medical, dental, vision) and paid time off (PTO, paid
  holidays, parental leave), one point each. A posting that lists none usually just doesn't
  say, so it ranks in the middle, with the postings that list two kinds, not last.
- `culture`: postings that show a better team and culture first. Postings rarely say anything
  concrete about it, so the AI reads each description while it enriches a scan (or reads a
  posting for `add`): good signs (mentorship or an onboarding plan, how the team works
  together, a sustainable pace, inclusion backed by specifics), ordinary or mixed, or warning
  signs ("work hard, play hard", "like a family", always on call, long hours). A scanned
  posting that says nothing takes its company's score instead: once per company per scan, and
  only when one of its matches needs it, the AI reads the company's own careers and about pages
  on the same scale (the `company_culture` task; never review sites). The posting's own score
  always wins. A job with no signal from either, or one scanned with the AI off
  (`--llm none`), has no culture signal and ranks with the ordinary ones, not last.
- `growth`: postings that list more career-growth signals first: mentorship (a mentorship
  program, a dedicated mentor), a learning budget (learning or conference stipend, tuition
  reimbursement), an early-career program (new grad, rotational, residency, apprenticeship) and
  a career ladder (career path, promotion cycles), one point each. Mentoring others,
  "growth-stage company" or a growth team don't count. A posting that lists none ranks in the
  middle (between 2 and 3 points), not last.
- `mission`: jobs whose company and work best fit the causes in `mission` first. While
  scanning (and for a job you add yourself), an AI (the `mission` task of `--llm auto`) rates each match 1-5: 5 serves those
  causes directly, 3 is neutral or unrelated, 1 works against them. A job with no rating (no
  `mission` text, `--llm none`, or an AI that couldn't answer) ranks as neutral (3), not last.
- `balance`: postings that lean toward work-life balance first: a point for each of flexible
  hours or schedules, no on-call, a four-day (or 32-hour) week and stated core hours, less a
  point for each of an on-call rotation, required travel (including "up to N%" or "willing to
  travel") and "fast-paced", "long hours" or "nights and weekends" wording. A posting that says
  nothing either way (or as much each way) scores 0 and ranks between those leaning for and
  against, not last. Remote and hybrid work don't count here: `location` already ranks them.
- `stability`: stable jobs first and temporary ones last. A contract, temporary, fixed-term or
  seasonal role (in its title or posting) is temporary. A permanent or tenure-track role, a
  civil service post, or an employer whose name marks it as public (a university or college, a
  city, state or government department, a national laboratory) is stable; a temporary role at
  one is still temporary. When a posting says neither and the AI is on, an AI (the `stability`
  task of `--llm auto`, once per company per scan) judges the employer from what is widely
  known about it: stable for a large or long-established company or a public employer with no
  recent large layoffs, temporary-like (`-1`) for an early-stage startup, recent layoffs or
  financial trouble. A posting's own signal always wins. Postings with no signal either way
  (and every such posting with `--llm none`) rank in the middle, not last.
- `title`: jobs whose title fits a higher entry in `titles` first, then jobs that fit none. A
  job fits the title the AI classifier matched it to (its category, when scanned for your
  survey's titles) and the first title whose every word is in the posting's title, in any
  order ("Engineer, Machine Learning" fits Machine Learning Engineer), whichever you want
  more. With no `titles`, every job ties and the next key decides.
- `size`: jobs at the kind of company you want more first, in the order of `company_types`
  (any of `large`, `midsize`, `growth` for scale-ups, `startup`, `small` and `public` for
  government, nonprofits and universities). `employer_types` gives each employer's kind; the
  survey fills both from your company types and the kind the AI drafted each company as. A
  company of a kind left out of `company_types` ranks last; one with no kind (a company you
  typed in) ranks in the middle, not last. With no `company_types`, every job ties.

Changing prefs re-orders `list` and `export` straight away, without a rescan. Filters apply
while scanning and never remove stored jobs. After changing filters, `scan --rescan` refreshes
stored jobs' pay/workplace/clearance/benefits/culture/growth/mission/balance/stability (filling in
the ones a row
doesn't have yet; culture, mission and the employer's job security only with the AI on). After
you change `mission`, it also rates stored jobs again against the new causes: each rating
remembers the causes it was judged against (spacing and case aside), so one against the same
causes is kept. Clearing `mission` leaves stored ratings as they are, and a rating you
corrected, or one on a job you have started on, is never replaced.

`prefs build-commute --home "City, ST"` has a web-browsing LLM (`--llm auto`, or copilot or claude) look up the
towns within about 35 (A), 35-60 (B) and 60-90 (C) minutes' weekday drive, and writes `home`
and `commute` into the prefs file, keeping every other key and its comments. It refuses to
replace an existing commute table unless you pass `--force`, and writes nothing when the
answer doesn't validate. Check the tiers by hand afterwards.

### The job database

One `jobs` table. Scans fill in the posting; you record progress with `job-pipeline update`.

| Field | Value |
| --- | --- |
| `id` | stable id shown by `list`, used by `update` |
| `title`, `company`, `url` | from the posting |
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
| `mission_causes` | a short hash of the `mission` causes that rating was judged against (empty = unknown), so a rescan after they change rates the job again |
| `balance` | how the posting leans on work-life balance, -3 to 4: signals for it (flexible hours, no on-call, four-day week, core hours) minus those against (on-call rotation, required travel, fast-paced or long hours) (0 = no signal) |
| `stability` | job security: `1` stable (permanent role or public employer, or an employer the AI judged stable), `-1` temporary (contract, temporary, fixed-term or seasonal, or an employer the AI judged risky), `0` no signal |
| `variants` | postings folded into this job: title, link and location each, plus their own countries and workplace when known |
| `status` | `new`, `ready` (packet built, waiting for you to submit), `applied`, `interviewing`, `offer` or `rejected` |
| `packet` | the application packet's folder name inside the applications folder, set by `apply` |
| `removed` | the day you removed the job (`remove`, or the ui's Remove button); empty while it shows. Scans leave removed jobs out |
| `submitted`, `network`, `interview`, `notes` | yours to fill in (`--status applied` sets `submitted` to today when it's empty) |

A database from an older job-pipeline is upgraded the first time a command writes to it: it
gains the columns added since, blank or 0 until a scan or `apply` fills them (`scan --rescan`
fills the scores of older rows). The old file is copied first to `runs/<date>/backup/` as
`jobs-<hash>-v<N>.db`: the database's name, a short hash of its path, and the version it had.
Rescanning a job whose form wasn't read before fills
`form_read` and `essays`, and replaces the guessed `materials` of rows the scanner added, unless
you have started on the job.

### Moving from the Excel log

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
- A row the scanner already added is filled in rather than duplicated. If both have a value,
  the database keeps its own and the workbook's goes to the notes. Repeated rows stay separate.

Status is `interviewing` if a row has an interview date, `applied` if it has a submitted date
(or `Yes`), else `new`. Re-running adds nothing. `--delete` removes the workbook only when
every value of every row is in the database and nothing was left unread. Otherwise it keeps
the workbook and lists why (for example another sheet, or a formula Excel never calculated).

## Files

- `companies.md` — the checklist of companies, grouped by heading (or `JOB_PIPELINE_COMPANIES`).
- `sources.yaml` — how to fetch each company: `source` plus its parameters, `ai_native`, and
  for `source: llm` a `careers_url` and `hint`. Add a company by adding it to both; confirm the
  mapping with `job-pipeline probe`. Or `JOB_PIPELINE_SOURCES`; a relative path for either is
  relative to the project, and a missing copy there starts as a copy of the project's own file.
- `prefs.yaml` — your home, commute tiers, filters, rank order and apply prompts (optional, see
  [Preferences](#preferences-prefsyaml)).
- `resume/` — your resume sources for `apply` (a `template.docx` layout and Markdown files with
  your experience, courses and profile), or `JOB_PIPELINE_RESUME_DIR`.
- `applications/` — the packets `apply` builds, one folder per job (gitignored), or
  `JOB_PIPELINE_APPLICATIONS`.
- `applicant.yaml` — your details for `apply --fill` (gitignored, see
  [Filling the form](#filling-the-form-apply---fill)), or `JOB_PIPELINE_APPLICANT`.
- `browser-profile/` — the browser profile `apply --fill` uses (gitignored), or
  `JOB_PIPELINE_BROWSER_PROFILE`.
- `profiles/` — each `job-pipeline ui` account's folder (gitignored, see [Accounts](#accounts)),
  or `JOB_PIPELINE_PROFILES`.
- `runs/` — run logs and pre-scan database backups, or `JOB_PIPELINE_RUNS`.

## Develop

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

The browser tests (the `job-pipeline ui` page in `tests/test_ui.py`, and `apply --fill` in
`tests/test_fill_browser.py`) run in the same `uv run pytest`. They drive headless Chrome, else
Edge, else Playwright's own Chromium, and are skipped when none of them starts. Playwright comes
with `uv sync`; with neither Chrome nor Edge installed, add Chromium once:

```bash
uv run playwright install chromium
```

Each browser test has a time limit (`BROWSER_TIMEOUT` in `tests/conftest.py`, through
pytest-timeout), so one that hangs fails instead of stalling the suite. Windows has no alarm
signal, so there the limit ends the whole run and prints each thread's stack.

The Word export (`pages.py`) is tested without Word: its PowerShell script is pinned, and
`subprocess.run` is replaced. To open the real Word once, on a Windows machine that has it,
set `JOB_PIPELINE_REAL_WORD=1` and run `uv run pytest tests/test_pages.py`.
