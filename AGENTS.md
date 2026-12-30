# AGENTS.md

Instructions for every AI coding agent in this repo: Claude Code, GitHub Copilot and Gemini/Antigravity.

## Project

`job-pipeline`: a Python CLI (uv, openpyxl, PyYAML) that scans company career sites for
early-career AI/ML and forward-deployed roles, adds matches to the user's SQLite job database,
and builds per-job application packets (tailored resume and cover letter) for the user to submit.

## Commands

- Install: `uv sync`
- Run locally: `uv run job-pipeline scan --dry-run --only <Company>`
- Test: `uv run pytest`
  - Quick run, leaving out the tests that start a browser, Node or a nested pytest (markers set
    in `tests/conftest.py`): `uv run pytest -m "not browser and not node and not nested_pytest"`.
  - A full run can outlast a 10-minute command limit (it took 28 minutes on Windows): run it in
    the parts CI uses (`.github/workflows/ci.yml`), each a command of its own: `tests/test_ui.py`;
    `tests/test_app_js.py tests/test_onboarding.py tests/test_onboarding_js.py tests/test_account_js.py`;
    `tests/test_apply.py tests/test_apply_build.py tests/test_agent.py tests/test_cli.py`; then
    `tests` with an `--ignore=` for each of those files. CI gives those parts `-m "not browser"`
    and runs `-m browser` as a job of its own, with `REQUIRE_BROWSER=1` so a skip there fails. Add `--durations=10` to see the slowest.
- Lint / format: `uv run ruff check . && uv run ruff format --check .`

## Layout

- `src/job_pipeline/sources/` — one module per job-board API; register new ones in `sources/__init__.py`.
  A fetch that couldn't read all its board lists returns a `sources.Listing` saying so
  (`scan.Result.partial`, shown with the outcome; such a scan is never ticked). `posting_cache.py`
  keeps the postings of a board read a page at a time (`sources/meta.py`) in `cli.postings_folder()`,
  which every account shares.
- `match.py` regex prefilter and clearance rules, `llm.py` the AI prompts (classification/
  enrichment/site browsing/commute drafts) and the CLI backends, `router.py` sends each AI task
  to the best model available (`--llm auto`, models and skills in `ai_models.yaml`, CLI and API
  adapters in `ai_adapters.py`, which go through the Node `model-backends` package (`package.json`, `npm ci`) by way of `model_backends.py` and its `model_backends_bridge.mjs` when Node and it are there (its `run` for tool-free calls; its `web_run` and `cli_exec` for the web-search calls and CLI runs its adapters don't offer; a CLI past its limit is stopped with everything it started, by the bridge's `killTree` or, without the bridge, `llm.run_cli_process`; tests of that path fake the bridge, `fake_bridge` in `tests/conftest.py`), spend and limit pauses in the shared `ai_usage.py` ledger, which
  never holds prompt text and also records each ui apply and scan run by account, which
  `job-pipeline usage` reports; per-account daily packet caps are `ui.DailyCaps`), `prefs.py` prefs.yaml load/validate/write, `location.py` place
  parsing and commute-tier verdicts, `comp.py` pay parsing, `dedup.py` near-duplicate title keys,
  `benefits.py` the benefits a posting lists (a 0-3 score for the `benefits` rank key),
  `qualify.py` whether a posting's stated minimum degree and years are ones the person meets
  (`unmet`, rules over the full text; `match.Target` carries the level and degree; scans and
  discovery drop what it names, on clear evidence only),
  `fit.py` the 1-5 scale of `llm.rate_fit`, the person's chance of an interview (the `fit` key),
  judged against `survey_background.for_fit`; `scan` leaves out one that is `fit.too_far` and
  `JobDB.add` only scores a row it already has,
  `culture.py` the 0-3 team-and-culture scale the AI answers in `llm.enrich` (the `culture` key;
  a posting's 0 takes `llm.company_culture`, the company's own pages, kept with when it was
  read in `company_book`'s companies.json, the runs folder's without `--survey`, and asked
  again after `culture.COMPANY_KEEP_DAYS`; a failed answer is never kept),
  `growth.py` the career-growth signals a posting lists (a 0-4 score for the `growth` key),
  `balance.py` how a posting leans on work-life balance (a signed score for the `balance` key),
  `negation.py` takes what a posting says it lacks ("no 401(k)") out of the text those three and
  `stability.py` read,
  `llm.rate_mission` the 1-5 fit with prefs `mission` causes (the `mission` key; `mission.py`
  rates stored jobs again once the causes change, after the page's causes answer, whose run the
  page follows at `ui.MISSIONS_PATH` to reload the jobs when it ends, or by
  `job-pipeline rerate-mission`),
  `stability.py` job security from the posting and employer (stable/temporary, the `stability` key;
  when a posting gives none, an employer of the `public` kind in prefs `employer_types` is stable
  and `llm.company_stability_answer` judges any other, kept like the culture
  score for `stability.COMPANY_KEEP_DAYS`; an unknown is asked again),
  `addresses.py` which links and IP addresses are public: `http.py` fetches only those (each
  redirect and what each name resolves to included; raw spaces and accents after the host are
  percent-encoded first, as a browser does; `http.SPACED_HOSTS` are asked at a set pace across
  threads, Workday's companies together per data center (`http._spaced`), since they share its limit, a 429 is tried again after a pause that grows only while they come in a row,
  `BLOCKED_PAUSES`, never working around a browser check, and `http.AT_ONCE` caps the requests a site has open), entered and edited links are refused by it,
  and a test with its own server on localhost takes the `localhost_is_public` fixture,
  `link_check.py` whether a job's link opens its posting (`problem`; `scan.scan_company` and
  `discovery.discover` leave out a job it finds fault with, before any enrichment; `listed=True`
  for a job its own board just listed, whose unreadable page is then no fault; tests stub it with
  `links_open` in `tests/conftest.py`; `check_saved` checks saved jobs again on request, never
  `db.started` or removed ones, asking `posting.still_listed` for `listed` and spacing requests
  per host with `Pace`, for `job-pipeline check-links` and the Jobs tab's Check links,
  `ui.LinkCheck` behind `/api/jobs/links`; it removes nothing, the person removes what they pick),
  `rank.py` rank order shared by scan/list/export/ui, `edits.py` which job fields the ui may
  correct and how each typed value is read (`JobDB.update`; corrected fields are recorded in
  the `edited` column and a scan never changes them again, and `JobDB.unmark_edited` /
  `/api/jobs/unmark` / `update --unmark` removes fields from `edited` so future scans can update them again;
  the link a job had before its first correction stays in `original_url`, which `JobDB.find` also
  matches, so a scan knows the job even once its title and link are both corrected;
  `JobDB.remove` / `remove_jobs` marks jobs
  `removed` instead of deleting them, so `JobDB.add` leaves them out when a scan finds them again
  (`JobDB.restore_jobs`, the ui's Undo and Removed jobs list via `/api/jobs/restore` and
  `/api/jobs/removed`, puts them back), and
  a scan never replaces anything on a `db.started` job), `redact.py` cuts server paths out of error
  text the ui shows (the full error goes to the log) and takes AI keys out of every AI error where
  it arrives (`redact.keys`, before any shortening; each adapter is wrapped in
  `ai_adapters._keyless`, a new key variable goes in `redact.KEY_VARS`, and a new kind of key
  an account may save also needs its shape in `redact._SHAPES`, which is how a key since replaced
  or a plan's sign-in token is known). `job-pipeline ui` cleans what earlier versions and killed
  runs left in the accounts' folders and the AI ledgers when it starts (`cli._clean_saved`, all of
  it within `redact.START_SECONDS`): an error kept in a file is also read through `redact.saved`,
  a new kind of record that keeps one goes in `cli._RUN_RECORDS`, and the clean-up opens only
  ordinary files (`redact._open_plain`, `onboarding._check_cleanable`), since an agent may have
  left a link, a pipe or a huge file where one was.
  `scan.py` per-company pipeline, `db.py`
  SQLite job store, `xlsx_io.py` Excel import and csv/xlsx export, `cli.py` commands.
  `file_retry.retrying` waits out Windows' brief `PermissionError` on opening a file being
  replaced, or replacing one being read; the writers that replace a file the ui reads (prefs,
  progress, the survey and company files, sources.yaml, backups, exports) and those reads go
  through it, and so should a new one (`boards.read_sources` reads a sources.yaml that way).
  `file_lock.locked` holds a file's lock across processes (`.<name>.lock` beside it), from the
  read to the write, for sources.yaml and companies.md (`boards.Finder`, the start-up merge
  and a scan's tick, `companies.set_checked`), for companies.json (`CompanyBook._changing`, since a scan process writes it too),
  for answers.json (`Onboarding._changing`) and the prefs and applicant files (`prefs.changing`, all
  of `from_survey.sync`), since `prefs from-survey` runs beside the page, and
  around each append to the AI usage ledger and its pruning (`ai_usage.Ledger._append`).
- Sign-in: `auth/users.py` is the page's own accounts (`AUTH_PROVIDER=app`, the default with
  `APP_ENV=development`; `users.provider`): `UserStore` in the profiles folder's users.db keeps
  scrypt password hashes, hashed session tokens (the `jp_session` cookie), the owner's one-time
  invite and reset codes and failed tries per email; `UserStore.addresses` (`AddressLimit`, in
  memory) limits sign-in, sign-up and reset tries per client address, which
  `Handler._client_address` takes from `CF-Connecting-IP` only with `APP_HOSTNAME` set, else the
  socket's peer, and `users.HASH_SLOTS` caps scrypt hashes at once (429/503 with Retry-After);
  `ui.App.users` turns it on, `Handler._signed_in` sets
  `request.user` from the cookie, and only `ui.PUBLIC_GETS`/`PUBLIC_POSTS` answer without one
  (`/signin`, signin.js; everything else 401s or redirects there). `/account` (account.js) changes
  the password and signs out, and for `OWNER_EMAIL` manages the others (`/api/users/*`);
  `job-pipeline users` lists them and makes codes. `auth/mailer.py` emails invite, reset and
  verification links when `SMTP_HOST` is set (`ui.App.mailer`, None otherwise; tests use a fake);
  a code the server mailed has its own kind (`users.MAILED_INVITE`, `MAILED_RESET`), since only
  using one of those verifies the email, and `/api/auth/forgot` answers before it looks anything
  up. Otherwise `auth/cloudflare_access.py` verifies
  each request's Access assertion.
- `local_server.py` is the HTTP server class `ui.py` and `browser_proxy.py` start: it binds without
  the standard library's name lookup, which can take 35 seconds on a Mac.
- `ui.py` serves `job-pipeline ui` (stdlib `http.server`, 127.0.0.1 only): the ranked job table
  (whose rows the person can drag into their own order: `/api/order`, `JobDB.set_order`, each
  job's `position`; the jobs view itself stays in rank order) with its column order, hidden
  columns, sort, column widths and row heights saved per account (`column_prefs.py`'s `ColumnPrefs`, `/api/columns`, a columns.json,
  which also keeps the Companies table's widths, `/api/companies/widths`,
  beside the survey's companies.json; a layout from before this was saved per account is moved
  there once from the browser's localStorage and the localStorage keys are then removed,
  `app.js`'s `loadJobs`) and
  Apply and Rebuild buttons that queue `job-pipeline apply` processes (their dialog's only
  switches are `ui.APPLY_SWITCHES`, each shown only when a job's form may ask for it (`ui.apply_offers`; the review's pieces by `ui.form_asks`), and, for a ready packet, `essays_only`, never free-form flags; at most `JOB_PIPELINE_MAX_RUNS` apply
  and scan processes at once across accounts, `ui.Slots`; a run waiting for answers lends
  its slot back, `ui._Lent` and `progress.lend`/`grant`; daily caps in `ui.Usage`). The page is `ui_files/` (no build step,
  no CDN); it must only set job data as text. It is user-facing: no CLI reference; Profile, Data
  (Download my data) and Sign out live in the profile picture's menu at the top right
  (`wireMenu` in `app.js`); and Jobs, Companies and Data stay hidden until the profile
  survey is complete (`lockTabs` in `app.js`, which loads them only once unlocked), and the
  server answers their routes 409 until then (`ui.SET_UP_GETS`/`SET_UP_POSTS`; the server's check is `onboarding.set_up`, which also opens them for a survey sent through the API that left only its all-optional fields steps unanswered); a complete
  profile is edited in place on the Profile page, never walked again. There is no Runs tab:
  each run reports its step, each job's result and its agent's questions to a `--progress`
  folder of its own (`progress.py`), the job's row shows them, its Answer questions dialog
  answers them (`ui.Runs.answer`), and a built packet's Review dialog shows its pieces
  (`ui.review_pieces`), each .docx as its PDF pages where the server has an exporter
  (`previews.py` renders them with `pages.render`, outside the agent and cached per file
  version in the account's runs folder; until then, or without an exporter, `docx_page.py` reads
  the .docx's page layout and `drawPages` in `app.js` draws it as white Word-style pages
  (breaking pages between lines by Word's keep and widow rules, splitting a table's rows
  between their lines by the same rules unless they can't split and repeating its header rows,
  never leaving those alone at a sheet's bottom, `planPages`; its images come from
  `/api/review/<id>/image/<piece>/<name>`, which `docx_page.image` reads from that document's
  `word/media/` only, raster types only, size-capped; what the layout can't draw, such as a chart or a
  first page's own header, is in its `notes`, which the review shows, and `docx_page.text` gives
  the packet API preview its text, notes included), and
  the text is the last fallback; `Workspace.prerender` renders a finished apply or revise run's
  documents in a thread of its own, holding no run slot), queues `job-pipeline revise`
  runs and downloads them as one zip, with the PDFs only once every one is ready; the zip and
  its PDFs are made from the bytes the approval covers (`Previews.approved_files`), never a reread,
  and the approval is checked again before it is sent.
- Companies tab: the list is the survey's companies answer, edited through
  `Onboarding.update_companies` (checked like an answer); the Profile page saves it with the list it
  showed (`base`), and `Onboarding.answer_companies` makes only the changes from that one to the
  list as it is now (`_merge_companies`), so an old page undoes nothing (409 for a changed list
  sent with no `base`); Find more companies (`/api/companies/more`, `Handler._find_companies`) asks
  `App.suggest` for ones beyond every company on the tab and those found before (the basis's
  `listed`), in the background, kept in memory (`App._finding`), and only `/api/companies/more/add`
  puts the picked ones on the list; `company_book.py` keeps each company's
  notes and last scan outcome in the survey folder's companies.json, and `CompanyBook.with_boards` is the one merge of
  sources.yaml with the account's own boards (`cli._sources` for commands and the runs the ui
  starts), which are never written to the shared file; `ui.company_rows` builds the
  tab's rows; `ui.CompanyScans` rescans one company at a time with the survey pull's fetch
  (unfinished ones kept in the account's rescans.json for `resume` after a restart; background
  scans record through `CompanyBook.keep_scan`, which retries and shows a failed save; in
  the server's slots, logged as a scan run; every change to the list goes on to
  `Handler._drop_unticked_scans`, the setup pull asks `CompanyBook.wanted` at each company's
  turn, and a scan, `scan --survey-companies` in its own process too, saves its jobs within
  `CompanyBook.saving`, so one for a company removed meanwhile saves nothing); its Scan checked companies is `ui.ScanRun`, which
  reads the scan's `--summary` file (`ui.scan_summary`: each company scanned, skipped or failed)
  and records each outcome in the book too. Each outcome's `left_out` is the jobs that scan left
  out for their link (`scan.Result.link_left_out`: only `link_check.REASONS`, never location or
  clearance drops, nor a posting another of its group stood in for; written by
  `cli.ScanOutcomes`, passed on by `onboarding.board_scanner` for a rescan, kept as text by
  `onboarding.left_out`), which the row lists, less any since saved, with Add anyway
  (`openLeftOut` in `app.js`, prefilling Add job), and its `was_removed` the ids of the matches
  `JobDB.add` skipped because the person removed them, passed on the same way
  (`onboarding.was_removed`), which the row and the scan's summary count with a restore button
  (`restoreSkippedButton`). A row whose scan found no board or failed takes
  its link in place (`openBoard`, `/api/companies/board`, `CompanyBook.map_source`), then rescans. Companies that only appear in stored jobs follow
  the list as `listed: false` rows (notes, Add to list, Remove work on them). An unticked company's jobs are hidden from
  `/api/jobs`, never deleted; Remove deletes only its untouched jobs (`JobDB.remove_company`:
  `db.untouched`, not `db.started` and no `network`, `submitted` or corrected field, which the
  Remove confirmation counts too, as `untouched_jobs`).
- Web AI: `llm.user_backend(folder)` is the one entry point online discovery
  (`discovery.discover(ai=)`, which asks it for the board of a company no hit links,
  `llm.find_board`), Interview Prep and packet generation use: a `router.Router` built only from
  the account's encrypted credentials in `profiles/<key>/`, never the host's keys or CLI logins.
  Without them each answers `llm.AISetupRequired`, 409 `{"error", "code": "ai_setup_required"}`
  (`ui.Workspace.own_ai_backend`; the Handler turns the exception into that answer). The server's
  own AI reaches web accounts only when the owner opts in (`llm.host_ai_opted_in`:
  `JOB_PIPELINE_WEB_HOST_AI=1`, or an explicit `AI_ALLOWED_EMAILS`; `Workspace.ai`). Tests:
  `tests/test_byo_ai_routing.py`.
- Accounts: `accounts.py` maps each signed-in identity to its own files (`profiles/<key>/`; no
  account uses the server's --db or packets) and decides who may use the server's AI login once
  the owner opts in (`OWNER_EMAIL`, or `AI_ALLOWED_EMAILS` when set) and keeps the AI every other account brings:
  one key per provider in `accounts.PROVIDERS` (Anthropic, OpenRouter, Copilot, OpenAI, Gemini, and
  the OpenAI-compatible DeepSeek, Groq, xAI and Mistral, whose variables are `llm.PROVIDER_KEY_VARS`
  and whose keys are checked here, not by model-backends, as `Provider.catalog` is off for them;
  a Claude plan is `claude_login.ClaudeLogin`, the unmodified `claude auth login` in a
  pseudo-terminal in the account's own `CLAUDE_CONFIG_DIR`, whose credential the app never
  touches; Copilot signs in by GitHub's device flow, `Credential.start_device` / `poll_device`,
  through the owner's `GITHUB_APP_CLIENT_ID`; plans run through their CLIs, `Credential.logins`,
  `Router.load(own_logins=)`, and the packet agent is picked by `llm.OWN_AGENT_VAR`), encrypted
  with `JOB_PIPELINE_SECRET_KEY` (`accounts.Credential`; a key file the secret can't read is set aside,
  `_set_aside`, never written over or deleted by a change to one provider; each checked with its provider on save by
  `accounts.check_key`; OpenRouter also connects by OAuth PKCE, `Credential.start_oauth` /
  `finish_oauth`, coming back to the page's `?ai_connect=` link, the Profile's connect panel in
  `app.js` `showAiKey`, which comes first while the account has no AI); its runs then get
  `llm.OWN_KEY_VAR` and route only to those keys, each provider under the account's own monthly cap
  when it set one: `Credential.caps` (per provider), else `Credential.cap` (an older ai-cap.json's,
  for all of them), `llm.OWN_CAPS_VAR` and `OWN_CAP_VAR`, `Router.load(own_caps=, own_cap=)`, which its apply and
  revise agents' spend counts toward too (`agent_spend.AgentSpend`, from Claude Code's JSON
  result's `total_cost_usd`, the browser agent's runs too, checked before each job and by `ui.Runs`' `over_cap`); its apply
  agent signs in with the Anthropic key, else through OpenRouter (`agent.on_openrouter`), with none
  of the server's own Claude Code settings but the harmless ones in `agent.OWN_CLAUDE_ENV`, its
  Anthropic key goes only to `ai_adapters.ANTHROPIC_URL`, never a server's `ANTHROPIC_BASE_URL`
  (`tests/test_key_addresses.py`), and
  `Workspace.may_run_agent` keeps Apply off without either); with `AI_PROFILE_URL` and
  `AI_PROFILE_TOKEN` set, `central_ai.ProfileCredential` is the account's own AI instead: only what
  the person connected in their AI profile in the portal, with nothing saved or connected here (the
  page has no connect panel and its setup links go to the portal), and an outage is `ProfileUnreachable` / `llm.AIUnreachable`, never
  "no AI", so it can't fall to the server's; a profile may also hold the owner's own plans
  (`accounts.PLANS_PROVIDER` in `PROFILE_PROVIDERS`, never connectable here: a few-hour
  `AI_PLANS_KEY` for the ai-plans service, the `ownOnly` `plans` backend in `ai_models.yaml`, which
  takes only tasks with no web search or tools and never runs on a key set for the server); `service_tokens.py` keeps that token from every
  process the app starts; `job-pipeline import-account` copies existing files into one account,
  `remove-account` deletes one (never `OWNER_EMAIL`'s; the same identity's next folder is
  `profiles/<key>-2/`, counted in `profiles/<key>.removed`, so a running server's old `Workspace`
  and runs never touch it: always get the folder from `accounts.own_paths`), `ui.account_archive` is the page's
  Download my data zip, `--account EMAIL` points a CLI command at an existing account's files
  (`accounts.existing`, `cli._account_environ`), and `job-pipeline accounts` lists them from each
  folder's `account.json`. Every ui request works only on `Handler._ws()`, the signed-in account's
  `ui.Workspace` (built in `cli._ui_workspace`); never reach another account's files.
- Setup survey (the ui's Profile tab): `onboarding.py` defines the questions as data (`STEPS`),
  checks and saves each answer to `onboarding/answers.json` plus uploads (a new one beside the old,
  `resume-2.<ext>` when the kind is the same, and the old deleted only once the answer is saved) and the files
  attached to experiences (`save_attachment`, deleted once a save drops them) (and the AI drafts:
  commute tiers around the basics' home, job titles for custom fields), turns answers into prefs
  (`prefs_for_answers`), the scan's job titles and level (`target_for_answers`, a
  `match.Target`) and the company-type mix (`company_mix`), and runs the background
  company pull (`Pull`, with a per-company fetch seam; a changed list scans only what was added,
  changed titles or level, `pull_basis`, start over; kept in the account's pull.json until it
  ends so `Pull.resume` carries on after a restart; `board_scanner` scans and saves each
  company with a board, after `boards.Finder` finds any board sources.yaml lacks with
  `llm.find_board`, probes it, and appends it to sources.yaml and companies.md);
  `llm.suggest_companies` drafts the
  company list, `llm.suggest_titles` the titles, and `llm.title_variants` (drafted in the
  background once per answered title, `Onboarding.title_variants`; the Profile page edits and
  redrafts them through `ui.VARIANTS_PATH`) the other ways each title is written, which `match.Target.variants` also matches and searches (checked by
  `match.is_variant`); `llm.classify_company` gives a company the person typed in its kind
  (`ui.Handler._classify_typed_in`, in the background, only when the account may use AI, as
  the `stability` task); `ui_files/onboarding.js` draws each screen from
  the step definitions. `companies.is_job_board` keeps LinkedIn/Indeed-style links out: jobs
  only ever come from a company's own careers site or ATS. `from_survey.py` fills prefs.yaml and
  applicant.yaml from the answers (`prefs from-survey`, and the ui once the survey is complete),
  keeping keys and comments and holding a file whose own values differ unless `--force`.
- Apply pipeline: `apply.py` builds a job's application packet (the per-job steps and their
  helpers, and the one-page check: `pages.py` renders each document to PDF outside the agent
  and counts its pages, and one that runs over gets a second agent run to fit it, a one-page resume with over `apply.MAX_SPACE` inches empty (`pages.pdf_space`) up to `MAX_FILLS` to fill it, keeping the fullest page that fitted, and `margins.py` sets its top and bottom margins, 0.5 to 0.85 inches, over what is left (`pages.libreoffice` first gives Google Docs bullets the font Word draws them in, or LibreOffice's page runs an inch and a half longer than Word's, and Word's own bullets the height Word gives them; the image's fonts for Garamond, Cambria and Georgia are made by `deploy/fonts/build.py` to Microsoft's widths, and a resume in a font with no match, `pages.unmatched_fonts`, is flagged, never cut or filled); its resume sources are `resume/`, else the survey's uploads via `Onboarding.copy_sources`
  (with the experiences in setup-answers.json and only the files they list copied beside it; with a
  resume upload the `education` answer stays out, but its skills go in as a top-level `skills` list),
  which also copies a cover letter style guide when there is one (a skipped upload uses the prompt's standard style; a `cover_letter.docx` an earlier build drafted is kept when the step is skipped again, and `/api/onboarding/letter-draft` downloads it or, + `/remove`, discards it; the uploads themselves download from `/api/onboarding/files/<step>`, `Onboarding.uploaded`); `apply.resume_prompt` runs the
  bundled `profile-resume`, written from the experiences, for those survey packets (its
  frontmatter `uses:` the `resume-bullets` prompt for the bullets: `prompts.compose` adds it), and
  `apply.letter_prompt` the bundled `profile-cover-letter`, whose questions mode also drafts those packets' essays; a build the ui started may ask the
  person its prompt's questions, `_Job._asking_run`, and `apply.revise` changes one piece of a
  built packet as asked, keeping the version it replaced in `old-revisions/` (at most `apply.MAX_VERSIONS` per piece) for `apply.undo`
  (refused once the job is applied or further on, `apply.kept_as_sent`, which `packet_api`'s writes share; undo isn't),
  the review's Undo last change and `job-pipeline revise <id> <piece> --undo`, and `apply.add` (`revise --add`) writes a piece the packet lacks
  that the person found the form asks for, the review's Found another application requirement?,
  or for a packet with answers.md drafts more essay questions after the ones there (kept for
  undo); `apply.remove`, the review's Remove this piece, deletes only a piece `add` wrote, which
  `apply.was_added` reads from notes.md's Revisions (a version kept from before the add, which
  CHECKED's `added` notes, stays for undo); its Check the form again re-reads the form
  from its board, `posting.read_form`, and `ui.form_check` marks what it asks the packet lacks, for a packet with answers.md only the essays `apply.answered_questions` doesn't find, cut to `ui.MAX_REQUEST`;
  one the board can't serve may be read by the browser agent as a `form` run, `job-pipeline
  read-form --out` into `ui.BrowserForms` in the account's runs folder, where a server has
  `agent_fill.unavailable()` None; and
  `apply.rename_documents` names an older packet's documents after the applicant without the
  agent, as its review opens (`Workspace.person`) or with `job-pipeline rename-documents`),
  a packet's files may be an agent's work, so whatever reads one checks it with `apply.plain_file`
  (never `Path.is_file`, which follows links) or reads it with `apply.read_plain`,
  `references.py` holds the packet's references: when the form asks for them
  (`forms.asks_references`, also what keeps such a field from being an essay) the build has the
  bundled `pick-references` prompt pick from the survey's by number (`_Job._pick_references`, a
  `references` piece the review can add, revise, undo and remove), and job-pipeline writes
  `references.md` with their email and phone, which no prompt of a build or revision may hold, and,
  for a form that takes them as a file, the `_References.docx` made from it
  (`references.write_document`; `apply.REFERENCES_DOC`, no piece of its own: whatever changes
  `references.md` writes it again; `docx_write.py` is the writer `packet_api` shares), whose path is
  then all `--agent-fill`'s prompt gets,
  `posting.py` re-reads a stored job's posting and form (the form at the person's own `apply_url`
  when a job is applied to elsewhere: `posting.apply_link`, `form_board`; `JobDB.set_form` records
  what it asks and scans leave that alone; the ui's Apply takes the link, and `Runs.submit(first=)`
  has the browser agent read a page no board serves before the build, `Handler._forms_first`), `prompts.py` finds and renders
  prompt files like the prompt-library server (bundled fallbacks in `prompt_files/`, checked
  against your library by `compare_bundled`, the `check-prompts` command), `agent.py`
  runs claude/copilot locked down to one folder (headless or interactive;
  `tests/test_claude_sandbox.py` checks claude's sandboxed shell with the real CLI against a fake
  Anthropic API; `agent_sandbox.py`
  is the OS sandbox a headless copilot runs in, which `tests/test_agent_sandbox.py` tries for real
  on Linux and macOS in CI, and `agent.own_home` its folder on an account's own plan;
  on Linux both sandboxes hide a file by rebuilding its folder without it, `agent_sandbox.rebuilt`,
  since a mount over the file alone is lost when the file is replaced),
  `codex_agent.py` is
  the Codex agent for an account on its own OpenAI key: its config confines every tool to the
  packet, it runs only where its OS sandbox does (`codex_agent.unavailable`, `accounts.no_agent`),
  and `tests/test_codex_sandbox.py` checks the real CLI against a fake OpenAI API (rerun it before
  raising the Dockerfile's `CODEX_CLI_VERSION`); `gemini_agent.py` is the Gemini CLI agent for an
  account on its own Gemini key: every tool of the CLI's own is off, it never starts in the packet,
  and it works through `packet_tools.py`, an MCP server over `plans_agent.Tools`
  (`tests/test_gemini_sandbox.py` checks the real CLI against a fake Gemini API: rerun it before
  raising `GEMINI_CLI_VERSION`); `plans_agent.py` is the agent on the owner's own
  plans: `ai-plans` answers one tool-free turn at a time (model `plans-turns`) and this side does
  the file edits and runs the scripts, in bubblewrap with no network (`sandbox_argv`), never
  without it (`plans_agent.unavailable`); keep every tool on this side; `manual.py` gathers
  and checks a job entered with `job-pipeline add` (link, pasted posting, AI draft, batch files,
  `manual.rate_mission`, its fit with prefs `mission`, and `manual.fill_culture`, its company's
  culture score when the posting shows none; the ui's Add job rates its jobs
  through `App.rate_mission`).
- Form fill (`apply --fill`): `applicant.py` loads the gitignored applicant profile, `fill.py`
  plans which profile value or packet file goes into which board field key, spots CAPTCHAs and
  sign-ins, and drives Playwright (an optional extra) up to, never through, Submit, which
  `fill._guarded` blocks on the form's page, and any it goes on to, until the hand-over.
- Browser agent fill (`apply --agent-fill`): `agent_fill.py` runs Claude Code locked down with
  a Playwright MCP server in a visible browser to read and fill unreadable forms (Workday, Oracle,
  SmartRecruiters, Eightfold, llm), fill-only; every browser it works in (`fill.shared`,
  `agent_fill._own_browser`) reaches public addresses only, through `browser_proxy.running` with
  `addresses.py`'s checks (tests that serve it a page use `local_site_is_public`); `read-form` (`cmd_read_form`) runs only its form
  read, for the review's Read it in a browser; every fill runs in a browser job-pipeline opened
  (`fill.shared`), since one the agent opens closes with its run, and in the packet's
  `.work/uploads/`, the only folder Playwright MCP then uploads from; `Shared.no_submit` blocks
  submitting a form, and pressing a button named as a final submit, in that browser for each
  run, and `Shared.listen` must be called while another process works in it (`run_headless`'s `idle`), or new tabs there hang; on a sign-in or
  check it stops, and in a terminal `wait_for_person` opens the form on the agent's profile (a tab of that
  browser, or `fill.hold` for a read) for the person to clear it, then resumes the agent on Enter;
  `cli._agent_report` shows its report only as `agent_fill.report_lines` cleans it, and only its
  `RESUME STATUS:` line saying the resume is attached (or no field asks for one) makes a fill ready;
  `tests/test_live_agent_fill.py` is the opt-in check with the real agent on a local form.
- Interview Prep: `interviews.py` keeps each job's stage (`db.STAGES`), upcoming interviews and
  the prior-interview log in the account's jobs.db (any of them makes a job `db.started`; deleting
  a job's row deletes its interviews and its saved prep, `prep_file.py`, and `JobDB.insert` drops
  any left under a reused id), listed in time order, a time with no UTC offset read as UTC
  (`db._interview_order` and `chronological` in `app.js`, which must agree); `interview_prep.py` makes and saves practice
  questions and advice (`interview_prep.json`), from the survey's experiences or, with none saved,
  its uploaded resume (`resume_text.py`, the resume reader packets share; both list the
  account's `resume/` with `apply.own_files`, which leaves out links in it);
  `interview_api.py` is the section's request handlers over one account's folder, each `(folder, payload) -> (status, body)` with paths and
  payloads in its docstring and `ENDPOINTS`, which `ui.py` routes (`Handler._interviews`, over
  `Workspace.account_folder()`, closed until the profile is set up like the job routes); its prep
  handlers take the AI caller and an `ai_configured` check from the caller (`ui.py` passes
  `Workspace.own_ai_caller()` and `own_key`: the account's own AI only, never the server's) and
  answer 409 `ai_setup_required` without AI. The page's Interview Prep tab is `loadInterviews` in `app.js`.
  The prompt gets the packet's saved posting, else the one `Workspace.read_posting` reads again
  (tests that ask for prep through the ui stub `posting.read`), and the person's background, whose
  survey part is `survey_background.py` (education, skills, experiences; never companies or
  priorities): use it for any AI prompt that needs who the person is, and its `cut` to shorten
  any of that text, so a figure never reaches the AI in half.
- Packet API: `packet_api.py` is the per-account packet routes (`ENDPOINTS`, each `(folder, payload) -> (status, body)`): generate, preview, revise, approve and the approved zip, plus `/api/review/upload` (a .docx, .pdf or .txt resume/CV, kept as `profiles/<key>/uploads/<id>.<ext>` and named only by its `upload_id`), `/api/review/tailor` (the bundled `tailor-resume` prompt over that upload, the same preview and approval flow) and `/api/review/questions` (the person's own questions merged with the packet's answers.md ones, only new ones asked), and `/api/review/replace?job_id=&piece=resume|letter` (the person's own edited .docx, raw bytes, in place of the packet's: its PDF is made before anything is written, and `docx_page.reads_outside` refuses, before anything opens it, one that links a picture, template or text from outside the file; keep that check on any route that renders a document from outside); generate, tailor and questions reply with the asked questions left without an answer as `unanswered`. Without an `upload_id` its prompts get `_read_background`: `survey_background`, the uploaded resume's and `resume/` text, then contact details, each under its own limit. `_call_ai` takes half emoji and other characters no .docx or UTF-8 file can hold (`resume_text.UNSAVABLE`) out of the prompt and of every text in the reply. Uploaded and posting text go to the account's own AI as untrusted data through the tool-free `read_posting` task, and no prompt is logged. Every prompt holds the posting (`_posting_text`: the request's, else `apply.saved_posting`, else `Workspace.read_posting`), and with none the route answers 409 `posting_missing` and asks nothing (tests that build through the ui stub `posting.read`). Its writes refuse (409) while a run is on the packet: `_need_free` before the AI call, then `_writing`, which holds the packet's `.lock` for the write alone and refuses if a piece changed meanwhile; what they replace goes through `apply.replacing`, for undo. A new writing route does the same. A preview's `digest` is of the bytes it read (`Previews.preview`); approve takes it and refuses (409 `packet_changed`) when the files differ, so the page always sends the digest of the preview it shows. Added answers go into answers.md's own bytes (`_with_answers`, over `previews.answer_sections`); `previews.parse_answers` is cleaned for display, never written back.
- `README.md` is the overview; the reference guides are in `docs/` (one page per topic).
- `companies.md` (checklist) and `sources.yaml` (company → source mapping) are data.

## Workflow

- Never commit directly to `main`. Work on a branch and land through a PR.
- Commit in small, logical steps with imperative messages.

## Rules

- Never commit personal data: `prefs.yaml`, `resume/`, `applicant.yaml` and `profiles/` are
  gitignored. `prefs.example.yaml` is the committed example; tests use fictional people and places.
- Never commit secrets. Config goes in `.env` (gitignored) with a placeholder in `.env.example`.
- Code must work on Windows, macOS and Linux: use `pathlib`, no shell-specific scripts.
- Never touch the user's real job database or workbook from tests; tests build their own in
  `tmp_path`.
- Verify any new `sources.yaml` mapping with `uv run job-pipeline probe` before committing it.
- Update the bundled prompts in `src/job_pipeline/prompt_files/` alongside the prompt library:
  most are exact copies, and `cover-letter` and `tailor-resume` are adaptations whose library
  file's digest is recorded in `prompts.ADAPTED`. When a library prompt changes, update or re-port
  the bundled one in the same change, then run `uv run job-pipeline check-prompts` (or
  `JOB_PIPELINE_PROMPTS_DIR=<library> uv run pytest tests/test_prompts.py`) to confirm they match.

## Auth and deployment

- Every UI route goes through `auth.cloudflare_access`, or with `AUTH_PROVIDER=app` through an
  `auth.users` session; identity comes only from `request.user`.
- Adding an auth-exempt path needs the owner's approval. Leave that PR open and explain the reason.
- The `app` compose service never publishes `ports:`, and do not add a compose override file.
- The `app` container's sandboxes on AppArmor hosts need `deploy/apparmor-job-pipeline`, switched on
  by `JOB_PIPELINE_SYSTEMPATHS=unconfined` (`docs/DEPLOY.md`); the Image workflow tries every agent's
  sandbox under it, so a CLI or bubblewrap update that mounts differently fails there.
- UI feature tests use the development auth fixture in `tests/conftest.py` (or a signed Access token).
- Local UI development requires `APP_ENV=development` and `DEV_AUTH_EMAIL` in `.env`.
- Remaining multi-user limits are documented in `docs/MULTI_USER_TODO.md`.
- `.github/workflows/image.yml` builds the image on every PR and, from `main` only, publishes
  `ghcr.io/grffn9/job-pipeline:main` and `:sha-<commit>`. See `docs/DEPLOY.md`,
  "Published image".

## Charter non-goals and constraints

### Non-goals (do not implement)

- Never submit applications automatically without the user's explicit review and action.
- Never scrape behind logins, CAPTCHAs, or anti-bot gates, and never store or apply via aggregator URLs (e.g., LinkedIn, Indeed) instead of resolving postings to companies' own career sites or ATS boards.
- Never share a host AI key/CLI across invited users by default, and do not add public sign-up, billing/subscriptions, cloud hosting, or external email/calendar integrations.
- Never build live audio/video mock interviews, and never require CLI commands for end-user workflows.

### Constraints (must follow)

- **Stack and runtime**: Python 3.12+ (`uv`), `model-backends` (from the local `dev` folder if present or GitHub otherwise) for AI routing/adapters, SQLite, PyYAML, `openpyxl`, stdlib `http.server`, vanilla HTML/CSS/JS in `ui_files/` (no build step or CDN), LibreOffice (`soffice`) for PDFs, and local `Dockerfile` / `docker-compose.yml`.
- **Data and privacy**: Keep each user's profile, companies, jobs, packets, interviews, and encrypted AI credentials (`JOB_PIPELINE_SECRET_KEY`) isolated under `profiles/<key>/`. Never store prompts in usage logs, strip server paths from UI errors, run LLMs with tools disabled on untrusted posting/aggregator text, store job URLs only for company sites or ATS boards, and render job data in the UI as plain text.
- **No paid setup required**: Local Docker verification and tests must pass with local fixtures or mockable `model-backends`/board/aggregator adapters without spending money, creating accounts/API keys, or deploying online.
- **Must keep working**: Existing CLI commands (`scan`, `check`, `probe`, `list`, `update`, `remove`, `restore`, `export`, `add`, `apply`, `read-form`, `revise`, `ui`, `models`, `usage`, `users`, `accounts`, `import-account`, `remove-account`, `prefs from-survey`), ATS sources, AI ledger/budget rules, location/dedup/ranking/edit-protection rules, auth modes (`auth/users.py`, `auth/cloudflare_access.py`), packet previews, browser `--fill`/`--agent-fill` (`--extra fill`), and `pytest`/`ruff` checks.

## Learned conventions

<!-- When an agent gets something wrong in this repo, add a one-line rule here so no agent repeats it. -->
