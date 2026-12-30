# The web page (job-pipeline ui)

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
`APP_HOSTNAME` and the Cloudflare settings unset: they are only for [hosting it](DEPLOY.md).
If `ui` stops with "needs OWNER_EMAIL", `DEV_AUTH_EMAIL` is missing; if the browser opens your
public hostname and times out, `APP_HOSTNAME` is set.

The page has three tabs:

- **Profile**: the setup survey, one question per screen (see [below](#profile-setup)).
  Until every question is answered or skipped it is the only tab: Jobs, Companies and Download
  my data don't show at all, since there is nothing in them yet.
- **Jobs**: the job database as a spreadsheet, in your rank order like `list`, with every
  stored property as a column (status, category, where, pay, effort, benefits,
  culture, growth, mission, fit, balance, job security, materials, essays, locations, variants, notes,
  …). Click a header to sort (Where sorts by how well the
  place suits you, Pay by its annual USD minimum, Culture by its score; the sort is kept with your account, so a refresh or
  another computer shows the same one), filter by any text or by
  status, and hide jobs your prefs filter out. Right-click a column's header to hide it, move it
  left or right, show a hidden column again or reset the columns; or drag a header onto the left or
  right half of another to put its column on that side; the others move over and keep their order.
  Resize the table as in a spreadsheet: drag the right edge of a column's header
  (Apply's too) to make it narrower or wider, or double-click that edge to fit its contents; a
  column's menu has Fit to contents and Column width… as well. Drag the bottom edge of a row's
  number to change its height (on a touch screen, where the move buttons fill that cell, the line
  under its tick box), and its text wraps onto the lines that fit; dragging a ticked row
  resizes every ticked row, a double-click puts the standard height back, and Alt+Shift+↑ and
  Alt+Shift+↓ resize the selected cell's row. The columns you hide, their order and the sizes you
  set are kept with your account (so on any computer); Reset columns puts the columns back, widths
  included. Click a cell to read all of
  it in the bar above
  the grid; the arrow keys move between cells, and Enter edits the selected cell or, on a focused
  link, follows it. Jobs the prefs filter out are greyed, and jobs
  similar to a better one start with ≈. Put the rows in your own order by dragging a row by its
  number: drop it on the top or bottom half of another row to go above or below it, or hold
  Shift as you drop to swap the two. Alt+↑ and Alt+↓ swap the selected cell's row with the one
  above or below. Your order is saved with your jobs (moving a row of a sorted table keeps that
  sort as your order), jobs found later show above the ones you placed, and **Back to rank
  order** forgets it. If a move can't be saved, the rows go back to the last order that was.
- **Companies**: the companies your profile picked, by name, each with how it stands (scanned, with
  the jobs its last scan found; no job board found; scan failed; scanning; unchecked), its
  jobs, type and why it was suggested. Untick a company to skip it in scans and hide its jobs
  from Jobs (nothing is deleted; tick it again to bring them back), **Rescan** one now, add
  notes, **Add company** (it is ticked and scanned, its job board found first when none is on
  file), or **Remove** one for good: it leaves your list with its notes, and its jobs you
  haven't acted on (still `new`, with no packet, stage, interview, notes, contact, submitted
  date or corrected field) are deleted after a backup, along with any practice questions saved
  for them; jobs you built, applied to, noted, corrected, added a contact or submitted date to,
  or track in Interview Prep stay. Unticking or removing a company also drops its rescan if that
  is still queued, the setup pull skips it if its turn hasn't come, and a scan already running
  for a removed one saves nothing. Companies that only appear in your stored jobs (added by hand,
  imported, or scanned from the command line) follow at the bottom as "Not on your list", where
  you can add notes, add them to your list in one click, or remove their untouched jobs. The list is the same one the Profile's Companies question edits.
  **Find more companies** asks the AI for as many as you choose (1 to 100) that aren't on this page
  yet, from your profile's fields, job titles, company types and home. Nothing is added until you
  press Add: untick the ones you don't want, and the rest join your list ticked and are scanned.
  Searching again looks past the ones already found, which stay listed until you add them or the
  server restarts. The list holds at most 200 companies.
  Drag the right edge of a column's header to make the column narrower or wider, or double-click it
  to fit its contents; from the keyboard, Tab to the edge and press ← or → to resize it, Enter to
  fit it. These widths are kept with your account, apart from the Jobs table's.
  When a scan finds no job board, **Add job board link** under the company's Status takes the page
  that lists its open jobs (its careers site, or its page on Greenhouse, Lever, Workday and the
  like) and scans it right away; the company's notes and jobs stay. A company whose scan failed
  offers the same, to correct the link.
  A scan leaves out a job whose link doesn't open its posting; under its Status each company
  says how many its last scan left out, by reason (the link leads nowhere, opens another page,
  the posting has closed, or the link couldn't be checked: some sites turn scans away, so those
  jobs may still be open). Press it to see each one's title, link and reason, and **Add anyway**
  to open Add job with it filled in. A job you add that way drops off the list.

When the profile is set up, the selected companies are scanned in the background and the matching
postings appear in Jobs when it finishes. **Scan checked companies** on the Companies tab runs them again.
Use **Add job** for a posting you found yourself; its link must be to a public site (the server
never fetches a private or local address, nor follows a redirect to one). The table is where you track progress, as
`job-pipeline update` does: change a job's status in its Status cell (a built-in, or add and
reuse a custom label), and double-click a Submitted, Network, Interview or Notes cell (or select
it and press Enter) to edit it in place: Enter saves, Escape cancels, and a date that can't be
read is refused with nothing saved.

When a scan got a job wrong or didn't pull something, correct it the same way: the position,
company, link, pay (typed as you'd write it, such as `$120,000–$150,000/year` or `$2,000/week`), category, level,
workplace, clearance, deadline, locations, countries, essays and the benefits, culture, growth,
mission, balance and job-security scores. Fields with set answers open a dropdown, and Materials
opens a checklist of documents, each with an "optional" tick. What the table works out from them
(rank, where, effort, similar to, filtered out) follows the change, and a later scan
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
**Restore** button that puts it back as it was; tick several and press **Restore selected** to
put them back together. A second removal while an Undo still shows replaces it, and its toast
says which jobs are now in Removed jobs. Outside the page, `job-pipeline list --removed`
shows them and `job-pipeline restore <id>` puts one back; adding it again with **Add job** does
too.

**Check links** at the top of Jobs checks again that each saved job's link still opens its posting,
since a posting can close after the scan that found it. It runs in the background, a few seconds
apart on each site, and lists the links that are dead, each with the reason (it leads nowhere,
opens another page, or the posting has closed), apart from the ones it couldn't check (the page
couldn't be read or the company's job board didn't answer, so the job may still be open: open the
link to see). Nothing goes unless you
press a job's **Remove**, which works like the table's, Undo included. Jobs you have started on
are never checked or listed.

A rescan never replaces anything on a job you have started on (one whose status is no longer
`new`, whose packet is built, or that has a stage, an interview or notes): your status, packet, notes and dates stay, and so do the
materials its packet was built for. It may still add a new posting or place for the role, or
fill in a field the row has no value for.

`job-pipeline update` takes the same corrections as flags, one per field the table lets you
fix: `--title`, `--company`, `--url`, `--pay`, `--category`, `--level`, `--workplace`,
`--clearance`, `--deadline`, `--materials` (`"Resume, Cover Letter (optional)"`), `--essays`,
`--locations` (`"Boston, MA; Remote"`), `--countries` (`"US; CA"`), `--benefits`, `--culture`,
`--growth`, `--mission`, `--fit`, `--balance`, `--stability` and `--learned-via`; `--help` lists what
each accepts, and `''` clears one. Values are read as the table reads them, so a bad one prints
the same error and saves nothing, even from other flags in the same command. A link must be to
the company's own careers site or ATS board: one to LinkedIn, Indeed or another job board is
refused.

`--unmark FIELD` is the table's **Let scans update this again**: it clears the corrected mark
from the fields you name (repeat it, or separate them with commas, as in `--unmark pay,title`)
so the next scan can fill or merge them again; their values stay until one does. It can go with
other flags in one command, though not with a flag that sets the same field, and a name it can't
un-mark (such as `notes` or `status`, which scans never change) prints the fields it can and
saves nothing.

Each `new` job has an **Apply** button; tick several and **Apply to selected** builds the ticked
jobs that can be built in one run. A `ready` job has **Rebuild** instead, which builds its packet again
(`job-pipeline apply <id> --rebuild`: the packet it has now moves to `old-N/` in its folder); tick
several and **Rebuild N jobs** does them in one run. Its dialog also offers **Only redraft the
essays** (`--essays-only`), which keeps the packet's resume and letter.
Either asks first in a dialog that names the jobs and lets you tick, for that run alone, whether
to write cover letters the posting marks optional (`--optional-letters`) and draft the form's
essay answers (`--essays`); they start ticked as `ui` was started. It shows only the options the
jobs' application forms leave to choose: no letter option when the form has no cover letter field
(or requires one, which is always written), and no essay options when it has no required essay
question. A form that hasn't been read may ask for either, so both show for it, as they do for a
link you paste in the dialog; for several jobs, an option shows when any of them has it. It then runs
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
list), and the resume, cover letter, essay answers and references to read one at a time (with
the references document, when the form takes them as a file, which changes with them). Under each, ask the
AI to change it in your own words ("Lead with the agents project"): it revises that document
alone (`job-pipeline revise <id> resume|letter|answers|references --request "..."`), checks it as a build
does (blanks left to fill; for essay answers also one over its limit or left without a draft), and
the review shows the new version. Each revision keeps the version it replaced in the
packet's `old-revisions/` folder (the last 10 for each piece; the oldest is deleted when an
11th is kept): **Undo last change** puts it back (and notes the undo in notes.md), one change
at a time, as does `job-pipeline revise <id> resume|letter|answers|references --undo`; a rebuild moves those versions aside with the last packet, and
the review's zip and Download my data leave them out. If you open the application and find it
asks for something the packet doesn't have (the build couldn't read the form, say, and wrote
only a resume), **Found another application requirement?** in the review has the AI write it:
pick the cover letter (optionally saying what the form asks of it), the essay answers (paste the
form's questions, one per line, with any help text on the line under its question, starting
"Help text:") or the resume, and the review shows it once it's written and checked as a build would
(`job-pipeline revise <id> letter --add`). A piece added by mistake shows **Remove this cover
letter** (or resume, or essay answers): it asks first, deletes that piece with any changes made to
it, and notes the removal in notes.md; a piece the build wrote never offers it, and one kept from
before the add stays in `old-revisions/` for `--undo`. When the packet
already has essay answers and the form asks more, pick **More essay questions** and paste them:
the AI drafts them after the answers already there, which stay as they were and whose stories it is
told not to repeat, with each new one's length against its limit (`job-pipeline revise <id> answers
--add --request "..."`), and **Undo last change** takes them back off. Neither works while a run is working on the packet.
The review's own packet builder (build or tailor the packet, revise a piece, answer your questions)
keeps the versions it replaces the same way and also waits for a run on the packet, as approving it
does; approving covers only the version the review shows, so a packet that changed since is not
approved and the review shows the new version to read first. For a job you
have marked applied, or moved further on, the builder and **Revise with AI** change none of the
packet's documents and say so, also when you mark it while the AI is still working on a change.
**Undo last change** still works, to take back an earlier one.
To edit a resume or cover letter yourself, download it from the review, change it in Word, and
choose the .docx under **Edited it yourself?**. It replaces the saved version, keeping your
formatting and the packet's file name, and the review shows its new PDF and says how many pages it
runs to. What the review lists to check about that document's blanks and page length is then the new
file's; everything else on the list stays. The version it replaced goes to `old-revisions/`, so
**Undo last change** puts it back, with what the list said of it, and an approved packet needs approving again. Nothing is replaced when the file won't convert to a PDF
or takes a picture, text or template from outside itself, or while a run is on the packet; the
section is hidden for a job you have marked applied.
The AI builder writes for the job's posting: the one saved in the packet, else the one it reads again from the
job's link, and when neither can be read it says so and writes nothing.
Its **Revise
packet** rebuilds a resume or cover letter from its text, so the document's formatting is replaced
(the page says so first), while **Revise with AI** edits the document itself. The text of the
page header is kept, and changed only when your notes ask for it; a header it can't keep (page
numbers, or one that changes between sections) is refused and the document stays as it is.

**Applying somewhere other than the posting**: some postings send you to another page to apply (an
Airtable or Google form, say). Paste that link in the Apply (or Rebuild) dialog's **Where you
apply** box, or in the job's **Apply link** column, and it is the form everything is prepared for:
the run reads it first, then writes the resume, the cover letter if that form asks for one, and
its essay answers (ticked for you when you add a link). A link on a job board job-pipeline knows
is read from the board; any other is read by the browser agent described below, when the server
runs it, and that read is used again for a day. If the form can't be read (it needs a sign-in, or the
server has no browser agent) the packet is still built from the posting, and the page says to check the
form yourself. The posting's own page stays the job's **Link**, and the packet is still tailored to it.
**Open the apply page** opens the apply link, and you submit there yourself, then press **Mark applied**.

The review leaves out what the form is known not to ask for: no cover letter to add or revise, and
no essay answers or questions of your own, unless the packet already has that piece. If a scan
misread the form, **Check the form again** brings them back; adding a cover letter to the job's
**Materials** cell does too, for the letter.

**Check the form again**, in the same section, reads the job's application form from its board
once more (no agent, nothing filled in or sent) and marks what it asks for that the packet lacks,
with the essay questions and their help text filled in for you to check. For a packet with essay
answers it compares the form's required essays with the questions answers.md answers, marks
**More essay questions** with only the unanswered ones filled in, and says when every one is
answered. It never fills in more than one add takes (2000 characters): when the questions run
longer, it fills in the first ones and names the rest, to add with a second check once those are
written. The add reads your own paste the same way: each line is a question, except one that starts
"Help text:" or only states a length limit ("In 200 words or fewer."), which stays with the
question above it. With a blank line between questions, everything under a question's first line is
its help text.
A form only a browser can read says so, and you pick what it asks for yourself. On a server that
runs the browser agent (`JOB_PIPELINE_BROWSER_AGENT=on`, with Claude Code and Playwright MCP, or
`npx` to fetch it, on PATH and a browser Playwright can start), it then offers **Read it in a
browser**: a run, queued and logged like the others, in which the agent reads the form in a
headless browser on the account's own browser profile (`job-pipeline read-form <id>`, a few
minutes, nothing filled in or sent), after which the same check marks what that read found. What
the agent was told and answered, also for a read that failed, is kept in
`runs/<date>/read-form-<id>-<time>/agent_read/` (`prompt.md`; `agent.out.log`, Claude Code's JSON
result with the answer in `result`; and `agent.err.log`; an account's own `runs/` is in its profile
folder). The server says at start whether it is on; the Docker image has the browser and
docker-compose.yml turns it on (see [DEPLOY.md](DEPLOY.md)). A rule on applicants
using AI the form shows is recorded on the job and listed with the review's checks; it never
stops the AI from drafting essays.
**Download for submission** downloads the pieces in one zip, exactly as approved (one that changes
while the zip is made stops the download until the packet is approved again), and each piece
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

## Accounts

Every email that signs in ([Signing in](#signing-in)) is its own account, whether with the
page's own sign-in or, hosted, Cloudflare Access ([the deployment guide](DEPLOY.md)). Each has its own folder, `profiles/<account>/` (or under
`JOB_PIPELINE_PROFILES`), with its job database, prefs, survey answers and uploads, packets,
applicant and browser profile, and run logs, and its own apply queue and scan. Nobody sees or
changes another account's jobs, runs or packets.

Every account is the same, yours included: none of them uses the `--db`, prefs or
`applications/` the command line uses. To start an account with the jobs and packets you
already have, copy them in once with `job-pipeline import-account EMAIL` (it reads `--db` or
`JOB_PIPELINE_DB`, the applications folder and the prefs file, and refuses an account that
already has jobs (removed ones count), packets or interview prep; the originals are left as they are).

**Download my data**, on the **Data** page (in the profile picture's menu at the top right, once
the profile is set up), gives the signed-in account a zip of its own data:
`jobs.xlsx` (its jobs, as `export` writes them, with any text too long for a cell in its Full text
sheet), `removed-jobs.xlsx` (the jobs it removed, when
there are any), `survey/` (its answers, uploads and company
notes) and
`packets/` (every packet's files; links to other folders and hidden files are left out, and a
file's date or name that a zip can't hold is changed to one it can). When someone is taken out of `ALLOWED_EMAILS` (or their sign-in
is turned off on the Account page), delete their folder with `job-pipeline remove-account EMAIL`:
it asks you to type the email again, refuses an email still in `ALLOWED_EMAILS` or one that can
still sign in to the page (and removes a turned-off sign-in with the folder), and never removes `OWNER_EMAIL`'s account (locally,
`DEV_AUTH_EMAIL`'s). Someone removed and invited again starts clean, in a new folder, with no
restart needed. Both commands take `--token NAME` instead of `EMAIL` for a Cloudflare Access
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

On a server that gets people's AI from their [AI profile in a portal](DEPLOY.md#ai-profiles-from-the-portal),
that profile is the only place to connect it, and the Profile tab has no AI panel. The rest of
this section is for a server without one.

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
| OpenAI | an API key | yes, with OpenAI's Codex, where the server's sandbox runs | no |
| Google Gemini | an API key | yes, with Google's Gemini CLI, where the server's sandbox runs | yes |

Its Apply runs, AI-checked scans and survey drafts then use only the AI it connected, none of the
server's AI logins or keys, with their spend and limit pauses in the account's own
`runs/ai-usage.jsonl`. With several connected, each task goes to the best of them
(`--llm auto`). A packet is built by the first of these it has: its Claude plan (Claude Code in
its own folder), its Anthropic key (Claude Code), OpenRouter (Claude Code through OpenRouter's
Anthropic-compatible endpoint), its Copilot plan (the copilot agent), its OpenAI key (Codex, on
the model list's GPT-6.1 Terra), or its Gemini key (Gemini CLI, on the model list's Gemini 4
Hydrogen). Codex builds packets only where its OS sandbox runs, as in the
Docker image ([how it is confined](APPLY.md)): on Windows, with `JOB_PIPELINE_AGENT_SANDBOX=off` or
without the `codex` CLI, the OpenAI card says why this server can't build with it, and the next
connected provider does. The same goes for Gemini CLI and the Gemini card, and on macOS too, as its
scripts run only in bubblewrap. **Read it in a browser** still needs Claude, Anthropic or OpenRouter.

The server owner's own plans, where their AI profile in the portal gives them
([Your own plans](DEPLOY.md#your-own-plans-through-ai-plans)), come right after a Claude plan
signed in here, so before any key billed per token. Switch to another provider to build with that
one instead. When the plans reach their limits a build stops and says so; it doesn't move on to a
billed key by itself.

The plans an account signs in to here run through their providers' own CLIs, as each provider
allows:

- **Claude Pro or Max.** Anthropic lets a platform host the unmodified Claude Code binary for
  people who sign in to it with their own plan, but no app may collect, store or relay Claude.ai
  credentials itself ([Claude Code legal and compliance](https://code.claude.com/docs/en/legal-and-compliance)).
  So Sign in to Claude runs `claude auth login` in a pseudo-terminal with `CLAUDE_CONFIG_DIR` set
  to the account's own folder (`claude-login/`), shows the page what Claude Code prints, and types
  what the person types into it. A sign-in left open for 15 minutes is ended, and the page says
  it timed out. Claude Code keeps the sign-in there; job-pipeline never reads it,
  and the account's runs point `CLAUDE_CONFIG_DIR` at it with none of the server's sign-ins. Your
  server must run on macOS or Linux, and hosting Claude Code this way means accepting Anthropic's
  Commercial Terms. Pro and Max limits assume ordinary individual use, and the plan's limits are
  shared with the person's own Claude use.
- **GitHub Copilot.** GitHub documents apps signing each user in to their own Copilot plan. Sign
  in with GitHub runs GitHub's device flow through your GitHub App (`GITHUB_APP_CLIENT_ID`, see
  `.env.example`): the person types a code at github.com/login/device, and the token GitHub
  gives is kept encrypted and handed to the `copilot` CLI as `COPILOT_GITHUB_TOKEN`, refreshed
  when it expires (before a run, or when the person validates it; once, however many runs need
  it) if `GITHUB_APP_CLIENT_SECRET` is set. Without an app, a fine-grained token with the
  Copilot Requests permission can be pasted instead.

A key or sign-in code being typed stays in its own field while another provider is connected,
checked or disconnected, and a code that couldn't be sent stays to send again. The page drops what
was typed if another account turns out to be signed in now.

While either sign-in is open on the Profile, its page asks the server how it is going. A request
that fails is asked again, waiting longer each time, and after five retries in a row the page says
why and stops; an answer that the sign-in ended stops it at once.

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

If the server's `JOB_PIPELINE_SECRET_KEY` changed, the keys saved under the old one can't be read,
and the panel says so. They aren't deleted: saving a key first sets the old file aside in the
account's folder (`ai-keys.unreadable.enc`, still encrypted), and disconnecting one provider
changes nothing in it. Removing the account deletes it with the rest, and Download my data never
includes it. [Putting the old secret back](DEPLOY.md#what-the-image-contains) covers reading it again.

Saving a key first checks it with its provider by a request that bills no tokens (listing its
models, or reading an OpenRouter key's limits): a key the provider refuses (such as a revoked or
mistyped key) isn't saved, and the panel says why, as it does for a key pasted under the wrong
provider. When the provider can't be reached (offline, a timeout, a busy API) the key is saved
anyway and the page says it couldn't be checked. Once a key is saved, its provider's card sets a
monthly spending cap in US dollars, or no cap, for that provider. Until the account sets one, a
provider keeps the model list's limit for its account (`accounts.<name>.limits` in
`src/job_pipeline/ai_models.yaml`, $20 a month for `claude-api` and `openrouter`); once set, the
cap replaces that limit on the account's scans' AI checks and its survey drafts, pulls and
rescans, counted against its own ledger. Each provider pauses at its own cap, and the others carry
on. A cap set when there was one for all of them still applies to every provider that hasn't been
given its own. Apply counts toward it too: an apply or revise run whose agent signs in with the
account's Anthropic or OpenRouter key keeps what Claude Code reports each of its runs cost in the
same ledger, under `claude-api` or `openrouter`. On an OpenAI key, Codex reports the tokens each
run used, which are priced from the model list (cached ones at the full rate) and kept under
`openai-api`; it won't start on a model with no price there. On a Gemini key,
Gemini CLI's tokens are kept under `gemini-api` the same way. The browser agent's reads of a form
(**Read it in a browser**) are kept as Claude Code's other runs are.

A cap on Gemini covers everything the app does on the account's Gemini key: packets and revisions,
and the posting checks, job title suggestions and other calls its scans and survey send there. All
of it counts at the paid tier's price (`paidPrice` in the model list), because a key doesn't say
whether it is on the free tier. So a free key's use counts toward the cap too, though Google bills
nothing for it. It doesn't cover what other apps spend on the same key. The server's own Gemini key
is still counted as free, unless the owner sets its model's `price` in the model list.

An agent run that is stopped before
it finishes (a timeout, say) reports nothing, so its cost isn't counted. While the key is over its
cap, Apply and revisions don't start, and say the cap and when the month's window frees up; a run
that crosses the cap finishes the job it is on and starts no more. A form read still starts over the
cap, and its cost counts. A cap is checked before a call starts, against what finished calls cost,
so calls already running can pass it: eight $0.90 calls at once under a $1 cap spend $7.20, and the
next is refused. A Claude or Copilot plan has no per-call price and doesn't count. The caps are kept
in the account's folder (`ai-cap.json`), apart from the keys, and stay when they are replaced or
removed.

## Signing in

The page opens on its sign-in screen. Who signs people in is `AUTH_PROVIDER` in `.env`:

- `app` (the default on your own computer, `APP_ENV=development`): accounts of the page's own,
  with an email and a password. The screen has **Sign in**, **Create an account** and **Use a
  reset code**; a browser stays signed in for 30 days, or until **Sign out** in the profile
  picture's menu, and signing in again opens the same account and its jobs. If **Sign out**
  doesn't work (the server restarted since the page was opened, say), the page stays open and
  says so: reload it and sign out again. The owner
  (`OWNER_EMAIL`, or `DEV_AUTH_EMAIL` locally) creates their own account first: locally with no
  code, hosted with the one-time link the server prints at start. Anyone else needs an invite
  code from the owner to create an account. `SIGN_UP=open` is no longer supported.
- `cloudflare` (the default anywhere else): Cloudflare Access signs you in before the page
  opens (an invited email and a one-time PIN; see [the deployment guide](DEPLOY.md)), and
  the page has no sign-in screen of its own. With `APP_ENV=development` and `DEV_AUTH_EMAIL`, its
  development sign-in signs you in as that email with no screen at all, as before.

**Account**, in the profile picture's menu with `app`, shows who is signed in, signs out, and
changes your password (your other browsers are signed out then). For the owner it also has
**People**: everyone's account, status and last sign-in, **Make an invite code** for an email,
**Reset password** (a reset code for someone who forgot theirs), **Turn sign-in off** (signs them
out at once, until turned back on) and **Remove sign-in**. Hand each code over yourself, as the
code or as the link it comes with (or have it emailed, below); each works once, for 7 days. The
link opens its form with the code filled in, also when pasted into a tab already on the sign-in
screen. After
5 failed tries in 15 minutes an email waits before it may try again, and one network gets 20
sign-in, sign-up and reset tries in 15 minutes, whatever emails it names; either way the screen
says how many minutes to wait. At most two passwords are checked at once, so when many people
sign in together the screen may ask you to try again in a minute.

### Email

With `app` and a mail server in `.env` (`SMTP_HOST` and the settings beside it in
`.env.example`), the page can also email these links. Without one it sends nothing, and the
buttons below don't show.

- **Email an invite** and **Email reset link**, in People, mail the link instead of showing the
  code. If the mail server refuses, you get a code to hand over as before.
- **Email me a verification link**, on the Account page, verifies your address when you open the
  link signed in (it works once, for 24 hours). Using an emailed invite or reset link verifies it
  too. A code the owner handed over doesn't, since it doesn't show who reads that mailbox. An
  unverified account works the same in every other way.
- **Forgot your password? Email me a reset link**, on the sign-in screen, mails a link that works
  once, for 1 hour, to an account whose email is verified. The screen answers the same whether or
  not the email has an account. One account gets at most 3 such emails an hour, verification
  emails included.

Links always open the address you set (`APP_URL`, or https on `APP_HOSTNAME`). A mail that fails
is a warning in the server's log, without the address or the code.

From a terminal, `job-pipeline users` lists the accounts, `job-pipeline users invite EMAIL`
makes an invite code, and `job-pipeline users reset EMAIL` a reset code, which is also how the
owner gets back in after forgetting their own password. The accounts live in `users.db` in the
profiles folder: passwords as salted scrypt hashes, and sessions and codes as hashes only.
Removing a sign-in keeps the account's files; `job-pipeline remove-account EMAIL` deletes those.

## Profile setup

An account with no profile yet opens on the **Profile** tab, which walks through the survey
below. Once it is complete, the same tab shows your answers to edit.

Profile asks one question per screen. Next saves the screen's answer and moves on; Back goes to
the one before. While an answer is saving, the question's choices are off. A finished profile is
a page of your answers instead: Edit opens one answer in place with Save and Cancel (an answer
already being saved stays saved after Cancel), and the questions are never walked through again.
The questions, in order:

1. **About you**: full name, contact email, and where you live: city, state (a US state name
   becomes its code) and optional ZIP. Saving it drafts commute tiers around your home in the
   background (`draft_commute`, a browsing AI); until they arrive, or if no AI can browse, your
   home alone is the nearest tier. A home that matches `prefs.yaml`'s keeps its tiers. This
   screen and the summary say whether the tiers are drafting, ready (with each tier's size) or
   failed (with why), and **Try again** drafts them again without changing any answer. When
   drafting them again fails, the tiers that home already had are kept and still used.
2. **Education**: college or university, major(s), and optional degree and graduation date.
3. **Field or industry**: pick any number, or add your own.
4. **Job titles**: suggestions follow the fields you picked: a built-in list for each listed
   field, and titles an AI drafts (once, no web) for a field you added; add any title. Then put
   the titles you picked in order (drag them, or use the arrows), the one you want most first.
   An AI also drafts other ways employers
   write each title, which scans match too: the Profile page lists them under the titles, where
   you can remove one, add your own (up to 10 a title) or have the AI draft a title's list again.
5. **Company types**: drag large, mid-size, scale-up, startup, small, and public-sector or
   nonprofit employers into your order, and switch off any you're not interested in (at least
   one stays on).
6. **Companies**: choose how many employers to ask for (1 to 100, 100 unless you change it;
   fewer is quicker and costs less), then an AI drafts that many that hire those titles in
   those fields, split across the company types you left on by your ranking (with all six on
   and 100 asked for, the first gets about 29, the last 5; a type you switched off gets none),
   leaning toward employers near your home (through the same [AI models](SCANNING.md#ai-models) as
   `scan`; it may browse, job boards such as LinkedIn and Indeed included, to see who is hiring).
   Each company keeps its type and its own careers-site link; a LinkedIn, Indeed or other job
   board link is never kept, and `scan` drops any posting on one. Untick any, tick them again,
   add your own, or ask again after changing an answer it was drafted from or the number to
   ask for (the number is saved with your answers). If no AI answers,
   you can still add companies yourself.
7. **Experiences**: jobs, internships, projects, research and anything else you'd put on a
   resume, one card each: a title, what you did, and optionally the company or organization, start
   and end dates (month and year, or just the year; tick **Present** for one you still do), links
   (web links only) and files that show it (documents, .pptx, .png or .jpg, up to 10 MB each, at most 10 links and 10 files
   per experience). It starts with one card; **Add another experience** adds more (up to 25).
   Your finished profile shows about the first 200 characters of each description; **Edit** has it all.
   A file is uploaded when you pick it and kept beside your other uploads; one you remove is
   deleted when you save. Your tailored resumes and cover letters are to be written from these.
   Asked in turn, but a survey finished before it was added stays finished.
8. **Resume style**: optionally upload a resume whose style to copy (.docx, .pdf, .doc, .odt,
   .rtf, .md or .txt, up to 10 MB): a style guide only, for its layout, fonts, section order and
   tone. Skip it to use a standard layout; your resumes are then written from your experiences
   alone, and Apply asks you to add experiences in Profile if there are none.
   With no experiences saved, Interview Prep reads your background from it (.docx, .pdf, .md or .txt).
9. **Cover letter style**: optionally upload a cover letter whose style to copy, or skip it to
   use a standard style. The Profile page links to each style file you uploaded as a download.
10. **References**: people who can vouch for you, one card each: their name, how you know them, an
    email or phone, and optionally their role, company, how well you know them and anything else
    worth knowing (up to 25). When a job's form asks for references, the AI picks the ones who fit
    it best ([Applying](APPLY.md)); it isn't given their email or phone. Optional, and a survey
    finished before it was added stays finished.
11. **Links**: LinkedIn, portfolio, GitHub and website, all optional.
12. **Relocation**: whether you'd move for the right job.
13. **Workplace**: remote, hybrid and/or on-site.
14. **Experience**: internship, entry, mid, senior, or lead.
15. **Work authorization**: authorized to work, and need for sponsorship, or leave either to
    answer on each form (the same answers `applicant.yaml` takes).
16. **Anything else**: free text, such as a clearance, languages or companies to avoid.
17. **Causes**: optional free text naming the causes you want your work to serve, such as
    climate, public health or education. The survey counts as finished without it (it was added
    later, so a survey finished before it stays finished), and you can answer it any time. Saving it
    also rates your stored jobs' mission fit against the new causes in the background when the
    account has AI, except jobs you've started on or whose mission score you corrected.
18. **Priorities**: drag pay, location, benefits, career growth, work-life balance, mission,
    job security, team and culture, company size and fit with your experience
    into your order. A priorities answer saved before one of these was asked keeps its order,
    with the new one last.

While you first rank your priorities, the companies you kept are scanned in the background and their
matching postings are added to the job table; each company's row shows how many jobs it added,
or why it was skipped or failed. If you go back and change the list, only the companies you added
are scanned and the rest keep their results; changing your job titles (or their order) or experience
level scans them all again. The scan looks for your job titles (in any word order, at your
experience level) instead of the AI/ML roles, and the AI classifier judges each posting against
them; AI/ML titles also keep the broader AI/ML title screen. The page's Scan does the same for
the companies you kept, each through its `sources.yaml` board, never the server's `companies.md`
(`job-pipeline scan --survey profiles/<account>/onboarding --survey-companies`): a company with
no board yet is skipped and one that fails doesn't stop the rest. When it finishes, the Companies
tab says how many companies it scanned, skipped and failed, names each skipped or failed one with
the reason, and how many jobs were left out for their link, and updates each company's Status.
It also says how many matches it skipped because you removed those jobs earlier, with a
**Restore N jobs** button that puts them all back; each company's row has the same for its own.
Jobs rated too far from your experience aren't counted. (`scan --summary PATH` writes the same as
JSON, each company's left-out jobs as `left_out` and the skipped jobs' ids as `was_removed`.)
Before you pick companies in Setup the page asks you to. With no job titles answered, a scan
looks for the AI/ML roles as before. Your pay, location, benefits,
career growth, work-life balance, team and culture, mission, job security, company size
and fit priorities
determine the supported ranking keys. Packets started from the page are built from your
Profile, with your other answers as prompt context. Each resume is written from your experiences
(the bundled `profile-resume` prompt): the ones that fit the posting are picked and rewritten,
with their links and attached files as evidence, and each one's bullets are written with the
`resume-bullets` prompt, aimed at the posting. The uploaded resume gives the style
(layout, fonts, section order, tone and length) and any job
or project your experiences leave out: a `.docx` is the layout each resume keeps, and another
format is styled after in a standard layout. A survey finished before experiences were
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

Before a company is scanned in that pull, its job board is looked up: among the account's
own boards and in `sources.yaml`, or, for a company in neither and an account that may use AI
(the server's login or its own key), by a browsing AI (`find_board`) that finds the careers
site's applicant tracking system (or, when the owner's plans can't search, by a model that names
a board it knows).
A board it proposes is checked the way `job-pipeline probe` checks one (it must answer with
postings; a careers site the AI reads instead needs a public link) and only then appended to
`sources.yaml` with a `# Found in Setup` comment, and the company to `companies.md` under
`### Added in Setup`, and scanned. Each company's row on the priorities screen says which board
was found and how many jobs it gave, or why none was found.

An unfinished pull is kept in the account's `pull.json`, so when the server restarts it carries
on, once the account's page is open again, from the company it was on. The Companies tab's
Rescan and Refresh queue is kept the same way, in `rescans.json`. A scan whose result can't be
saved is tried again, then shown as failed with the reason. While the server is
restarting, the page asks again for about 15 seconds before it says something couldn't be loaded.

A board found by adding or rescanning one company on the Companies tab is kept with the account
instead. Its scans, applies and form reads use it too, as do commands given `--account`; other
accounts never see it.

Finishing the survey also fills in that account's `prefs.yaml` and `applicant.yaml` (and saving
any answer after that, or commute tiers drafted later, updates them):

- `prefs.yaml`: `home` from your basics, `commute` from the tiers drafted around it, `titles`
  from your job titles in your order, and `rank` from your priorities: pay is `comp`, location
  and commute is `location`, benefits is `benefits`, career growth is `growth`, work-life
  balance is `balance`, team and culture is `culture`, mission and impact is `mission`, job
  security is `stability`, company size is `size`, fit with your
  experience is `fit`, in your order,
  ahead of whatever the file already ranks (`fde` by default). `company_types` gets your company
  types in your order, and `employer_types` the kind each listed company was drafted as. `filters.workplace` gets the ways of working you picked, so
  jobs known to be only another kind are filtered out, and `mission` gets the causes you named
  (a blank answer leaves the file's own).
- `applicant.yaml`: your name (first word as `first_name`, the rest as `last_name`), email,
  `location` from your basics' city and state (no ZIP; nothing when the basics give no home), the
  links you gave, the work-authorization questions you answered yes or no, and `relocate` when
  you said whether you'd move (not when you picked "Not sure"). Clearing one of these answers
  later takes the value the survey wrote back out, so it is yours to answer on each form again; a
  value you wrote or changed in the file yourself stays.

Every other key and comment in those files stays. A value you wrote yourself that your answers
would change is kept, and that file is left as it is; the summary says which values (old → new)
and offers **Use my answers instead**, which replaces them in your own files and re-ranks the
Jobs table. An answer open for editing stays open as it is. (Only one is open at a time: opening
another over unsaved changes asks first.) Values the survey wrote earlier are updated freely, until you change them in the
file. (Versions before this rule didn't record which values were yours, so after updating, a
value already in those files is kept as yours the first time a new answer would change it.) To do the same from the command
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
`cover_letter.<ext>` (or `resume-2.<ext>` and `cover_letter-2.<ext>`: a new upload is saved beside
the one it replaces, which is deleted only once the new one is recorded). No other account reads them, and the profiles folder is gitignored.
Reloading the page picks up where you left off.
