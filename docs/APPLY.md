# Applying (job-pipeline apply)

`apply` does everything up to the Submit button; you click it. No job board lets an applicant
submit through an API: Greenhouse, Lever, Ashby, Workable, SmartRecruiters and Eightfold only
take applications through endpoints authorized with the employer's own key, and Workday, Amazon
and Oracle need an account on each employer's site. Every hosted form also runs bot checks
(reCAPTCHA, hCaptcha, Turnstile or similar) that a program must not try to get past.

Pick jobs by id (`apply 12 15`, ids before flags) or take the best-ranked `new` ones
(`apply --top 3`, with `list`'s `--company`, `--category` and `--max-per-company`; jobs your
prefs filter out and jobs marked "similar to" a better one are passed over). For each job, one at a time:

1. **Re-read the posting** from its board (through `sources.yaml`, or `--sources`), else from
   the posting's page, into `applications/<id>_<Company>_<Role>/job_description.md`. When it
   can't be read, that file is a stub: paste the posting into it and run `apply` again. On a
   rerun job-pipeline refreshes its own unedited copy and keeps one you edited or pasted.
2. **Show the application's rules on AI.** A posting or form question that asks applicants not
   to use AI, or points to an AI policy for candidates, is quoted in the build's result and in
   `notes.md`, for you to check before you submit. It never stops the build or its essay drafts
   (`--force`, which used to be needed, changes nothing now). The check reads both your copy of
   `job_description.md` and the fresh posting. The rule is recorded on the job: `list`, the ui
   and `export` show it ("AI rule"). `apply <id>` checks the posting again and clears the mark
   once the rule is gone. Boards whose form job-pipeline can't read (Workday, `llm` and others)
   are noted as unchecked.
3. **Tailor the resume** with your resume prompt and, when the form (or the stored materials)
   requires a cover letter, **write the letter** with your letter prompt and the tailored
   resume. Optional letters are written with `--optional-letters`.
   With `--essays`, the letter prompt then runs once more in its questions mode on the form's
   required essay questions (label and help text), and the drafts go to `answers.md` (see
   below).
4. **Check the result and mark the job `ready`**, with its packet folder recorded, only when
   each .docx (and, with `--essays`, the answers) was written in this run and opens as a Word
   file. Otherwise the job stays `new` and its folder is kept, with the agent's logs in `.work/`.

A packet holds the resume (`First_Last_Resume.docx`, named after you from `applicant.yaml`, else
your Profile's name), the cover letter (`First_Last_Cover_Letter.docx`) when one was written,
`answers.md` with `--essays`,
`job_description.md`, and `notes.md`: the apply link, what to upload, the form's essay
questions, and what to review first: every claim in the resume and letter (nothing compares them
with your own facts), then any `[placeholders]` left in the letter or answers,
answers over their limit, questions the agent would have asked and requirements the documents
don't cover. `answers.md` has each question with its help text, its draft ready to copy, and
the draft's length counted against any word or character limit the question states. Without
`--essays` you write the answers yourself. Earlier outputs move to `old-N/` before a rebuild, and
come back if a build of a job that had a packet fails, one set back to `new` too. Then submit it and record it with `update <id> --status applied` (the submitted date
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
A cover letter you added from the review stays part of the packet, even when the form has no field
for one, and what notes.md lists as revisions of the resume and letter is kept.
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
posting is read. Your resume sources come from `JOB_PIPELINE_RESUME_DIR` (default `resume/`),
following any links in it (an account's runs, which set `JOB_PIPELINE_RESUME_LINKS=0`, leave them out);
when that folder doesn't exist and `JOB_PIPELINE_ONBOARDING` names a setup survey with saved
experiences or an uploaded resume, its uploads and answers are used instead (see the setup
survey above). The run says which source it used, and so does each packet's `notes.md`. A
`cover_letter_template.<ext>` among the sources is the template every cover letter follows. A packet built from the setup survey writes
its letter with the `profile-cover-letter` prompt instead, from the experiences in its
`setup-answers.json`, and reads that file as a style guide only (the run's line and `notes.md` call it the cover letter style); a letter prompt you name in
`apply.letter_prompt` still wins. That packet's essay answers (`--essays`) come from the same
prompt's questions mode, drawing a different experience for each question where it can, or from the
resume when no experiences are saved.

When the application form asks for references, a build also picks them from the ones saved in the
setup survey, with the `pick-references` prompt: the agent reads the posting, the resume being
sent, what the form asks for, and each person's role, how you know them, how well, and your notes,
then picks and orders the ones who can best speak to the job. Their email and phone are never in
the prompt; job-pipeline copies them from your Profile into the packet's `references.md`, with why
each was picked. `notes.md` reminds you to ask each person first, and says so when you have none
saved, fewer than the form wants, or the pick failed (which never fails the build). `--fill` types
them into a form's one box for references and leaves separate name, email or phone fields to you;
`--agent-fill` fills those too. For a form job-pipeline couldn't read, add them from the review, or
with `job-pipeline revise <id> references --add --request "Two former managers"`.

When the form takes references as a file, the packet also holds them as a Word document
(`First_Last_References.docx`), which job-pipeline writes itself from `references.md`, without why
each was picked. It is reviewed, approved and downloaded with the other documents, `--fill` uploads
it to that field, and `--agent-fill` gets the file to upload in place of their details, so it leaves
any other field about references to you. Changing, undoing or removing the references writes the
document again (or removes it), so make your own edits to it last. References added from the review
get the document too, unless the form was read and takes no such file.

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
  `--interactive` session, which gets no second run) is flagged, as is one whose pages couldn't
  be counted again after the second run. A one-page resume that leaves more than 0.3 inches
  empty at the bottom gets up to three runs told how many lines there is room for, to add the
  rows, bullets and experiences it left out; the fullest version that fitted is kept. What is
  still empty then goes to the top and bottom margins, which job-pipeline sets between 0.5 and
  0.85 inches (and narrows first when a page runs over), and one still short is flagged. A revision is never filled, since you may have asked for less.
  The check needs the document's font, or one as wide: the Docker image covers Garamond, Calibri,
  Cambria, Georgia, Arial, Times New Roman and Courier New. On Linux a document in any other font
  that isn't installed is flagged for you to check in Word, and is never cut or filled.
  `notes.md` gives each result.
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
  sandbox (Seatbelt on macOS; bubblewrap and socat on Linux, which you install), writing only to the
  packet folder and a uv cache of its own, reaching only PyPI (for `uv run --with`), and never
  reading common credential stores such as `~/.ssh` or `~/.aws`, the profiles folder (every ui
  account's files), the applications folder, the project's `.env` or the server's own job database
  (and its journal), runs folder, prefs and applicant files (`JOB_PIPELINE_DB`, `JOB_PIPELINE_RUNS`,
  `JOB_PIPELINE_PREFS`, `JOB_PIPELINE_APPLICANT`, else `jobs.db`, `runs/`, `prefs.yaml` and
  `applicant.yaml`, plus any `--db` or `--prefs` given; a ui account's run is kept from both its own
  and the server's): of those it reads only the packet it is building. Nor can it read the agents'
  sign-ins and sessions (`~/.codex`, `~/.gemini`, `~/.copilot` and Claude Code's own `~/.claude`,
  `~/.claude.json` or `CLAUDE_CONFIG_DIR`, unless that is set to hold your home folder) or their
  runs' folders in `~/.cache/job-pipeline`, where only the uv cache is open to it.
  `JOB_PIPELINE_PRIVATE` adds more paths, separated like `PATH`. On Linux a file is hidden by
  hiding the folder it is in and putting back everything else that was there when the run started, so
  it stays hidden when it is replaced or first written during the run; anything new in that folder
  (your home folder, say) stays hidden too. A link right in your home folder is not
  put back for claude, so uv must be on your `PATH` by a folder that isn't reached through one (a
  linked `~/.local`, say). A private file right in `/tmp` or in a system folder such as `/etc`
  or `/run` is hidden only until it is replaced, so keep yours elsewhere. If the
  sandbox can't start, the run stops rather than going ahead without it: on Linux, apply checks bubblewrap
  first and says why. The container runs it too, under the repo's own seccomp profile
  ([docs/DEPLOY.md](DEPLOY.md)). [tests/test_claude_sandbox.py](../tests/test_claude_sandbox.py)
  tries it with the real CLI and a stand-in for Anthropic's API, on Linux and macOS (CI runs it).
  LibreOffice can't start inside it, which is one reason the one-page check runs outside the agent.
  `JOB_PIPELINE_AGENT_SANDBOX=off` turns it off. There is no sandbox on Windows or for
  `--interactive` sessions (you approve what runs). Copilot has one of a different kind, below.

**Ubuntu**: recent releases load an AppArmor profile, `bwrap-userns-restrict`, under which bubblewrap
starts but every command in claude's sandbox fails. Apply's check finds that and stops before the
run. To let the sandbox work, replace that profile with
[the one Claude Code's docs give](https://code.claude.com/docs/en/sandbox-troubleshooting):

```bash
sudo ln -s /etc/apparmor.d/bwrap-userns-restrict /etc/apparmor.d/disable/
sudo apparmor_parser -R /etc/apparmor.d/bwrap-userns-restrict
sudo tee /etc/apparmor.d/bwrap > /dev/null <<'EOF'
abi <abi/4.0>,
include <tunables/global>

profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,
  include if exists <local/bwrap>
}
EOF
sudo systemctl reload apparmor
```

Any program on the computer can then make user namespaces through `bwrap`, which Ubuntu's profile
limits.

**Codex builds packets only for a ui account on its own OpenAI key**, headless, and only inside
its OS sandbox (bubblewrap on Linux, Seatbelt on macOS). It has no list of allowed commands, so
its sandbox, which covers its file edits as well as its commands, is stricter: they can read the
packet, uv and the system's own programs, and nothing else on the machine; write only the packet,
the agents' uv cache and a temp folder; and reach only PyPI. Its commands don't get the key. It
runs with none of the server's `~/.codex`: each run has a settings folder of its own, deleted when
it ends, with web search, MCP servers, plugins, hooks and subagents off, and settings or
instructions found in the packet are ignored. Apply starts the sandbox once before each run and
stops with the reason if it can't. [tests/test_codex_sandbox.py](../tests/test_codex_sandbox.py)
checks all of this with the real CLI and a stand-in for OpenAI's API; it runs on Linux where
`codex` is installed (CI does). The sandbox hasn't been tried on macOS.

**Gemini CLI builds packets only for a ui account on its own Gemini key**, headless, on Linux with
bubblewrap. Its own sandbox shows commands the whole disk, and unattended it loads the settings,
hooks and MCP servers of the folder it starts in, so it isn't trusted with either: it starts in an
empty folder made for the run, every tool of its own is off, and it gets the five tools of
`packet_tools.py` instead: list, read, write and edit files in the packet, and run a Python script
from it. Scripts run in bubblewrap with the packet, Python and its packages (`python-docx`, `lxml`,
`pypdf`) and nothing else: no network, not even PyPI, no other file, and no key. Settings,
instructions and `.env` files found in the packet are never loaded, and the server's `~/.gemini` is
never read. [tests/test_gemini_sandbox.py](../tests/test_gemini_sandbox.py) checks all of this with
the real CLI and a stand-in for Google's API (CI runs it).

**The server owner's own plans build packets with no CLI on this side.** The plans' CLIs run in the
server's `ai-plans` service, beside their sign-ins, so they get no packet, file tool or shell there.
Each turn, `ai-plans` answers with text saying what to do next; `plans_agent.py` does it here and
sends back the result, for up to 40 turns:

- It can list, read, write and edit files in the packet, and run a Python script from it. Nothing
  else exists to ask for, and a path or link that leads out of the packet is refused.
- A script runs in bubblewrap with the packet, Python and its packages (`python-docx`, `lxml`,
  `pypdf`), and nothing else of the machine: no network at all, so neither the internet nor the
  server's other services, no environment variables of the app's, and at most 2 minutes. A link or
  other special file it leaves in the packet is deleted.
- It is Linux only, headless only, and never runs without that sandbox. Before each run the sandbox
  is started once, so a host that refuses it fails before a plan is asked for anything.

[tests/test_plans_agent.py](../tests/test_plans_agent.py) checks the sandbox for real where
bubblewrap is installed (CI does).

**Copilot's sandbox covers files, not the network.** On macOS and Linux, a headless copilot runs
whole inside an OS sandbox of job-pipeline's own (`sandbox-exec` on macOS; bubblewrap on Linux,
which you install). It can't read the private paths listed above, except the packet it is
building, nor the other agents' sign-ins (`~/.claude`, `~/.codex`, `~/.gemini`), and writes only
that packet, a temp folder, the agents' uv cache and copilot's own folder (`COPILOT_HOME`, else
`~/.copilot`). Copilot keeps its sessions there, so a run on a ui account's own Copilot plan gets a
new folder instead, deleted after it, and can't read the server's. If the sandbox can't start, the
run stops, and `JOB_PIPELINE_AGENT_SANDBOX=off` turns it off here too. What it doesn't cover:

- **Network**: copilot must reach GitHub, so its shell can reach any site too. Copilot's shell
  rules match a command's first word, so its `uv` rule allows any `uv` command, and a `uv run`
  script can send what it can read anywhere.
- **Everything else you can read**: only the paths above are hidden, so other files in your home
  folder stay readable, as does copilot's own folder with its sign-in.
- **Copilot's own folder**: a script can change its settings, which your next copilot session
  reads.
- **Programs outside it, on Linux**: one that is already running could read a hidden file for a
  script that asks. Docker's socket (`/run/docker.sock`, your own Docker's, and `DOCKER_HOST`'s) is
  hidden. With a token variable to sign in with, so is your runtime folder (`/run/user/<uid>`),
  which holds your desktop's session bus and systemd. Without one, copilot may need that bus for the
  keyring its sign-in is in, so a script can use it too: set a token variable to close it. Sockets
  elsewhere stay open. macOS refuses every program's socket but the system's DNS and those in the
  folders copilot may write.
- **Other programs' environment, on macOS**: a script can read the variables of your other running
  programs, job-pipeline's own and any API key in them included. No sandbox rule stops it: macOS
  hands them over (the `kern.procargs2` sysctl) without asking the sandbox. Rules naming it, an
  allow list of sysctl names, denying every sysctl and denying everything by default were all
  tried on macOS 26. On Linux a script can't see them.

Sign copilot in with `copilot` itself or a token variable: it can't fall back on `gh`'s sign-in,
which is hidden. On Windows and in `--interactive` sessions there is no sandbox. That is why
Copilot stays experimental: build with it only from postings you trust, or use claude.
[tests/test_agent_sandbox.py](../tests/test_agent_sandbox.py) tries both sandboxes with a stand-in
agent, and starts the real CLI in them without signing in (CI runs it on Linux and macOS). A
signed-in copilot's confinement hasn't been checked yet by the live spikes in
[tests/test_live_agent_confinement.py](../tests/test_live_agent_confinement.py), which start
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
using AI for shows that rule. `--open` opens a job's apply page and packet folder, after building it
or straight away when it is already `ready` (`--rebuild` builds a `ready` job again). Only an
`http://` or `https://` link reaches the browser: any other stored link (a file path, say, from
an imported workbook) is skipped with a note, and just the folder opens.

## Applying through another page

When a posting is applied to somewhere else, save that link and read its form before building:

```
uv run job-pipeline update 12 --apply-url https://airtable.com/app.../form
uv run job-pipeline read-form 12 --out runs/forms/12.json
uv run job-pipeline apply 12 --essays
```

`apply` uses a read kept there for a day. A link on a known job board needs no `read-form`: its
form comes from the board. Without a read the packet is built from the posting alone, and its
notes say the form wasn't read. `--open` and `notes.md` give the apply link, and `--fill` and
`--agent-fill` fill the form there. The web page does all of this from its Apply dialog
([WEB.md](WEB.md)).

## Word on a Mac

LibreOffice is used first where it is installed. Without it, the one-page check and the review's
PDF previews go through Microsoft Word on macOS:

- **Open Word once yourself first**, so it has set up its folder and finished its first-run screens.
- **Allow the two permissions macOS may ask for** the first time: to control Microsoft Word (System
  Settings → Privacy & Security → Automation) and to access data from other apps. They belong to
  the app that started job-pipeline, such as Terminal. A prompt nobody answers makes that check
  fail after two minutes at most, never the packet; `notes.md` says so.
- job-pipeline opens a copy of the document read-only in Word's own folder
  (`~/Library/Containers/com.microsoft.Word/Data`), with macros off where Word allows it, and
  removes the copy afterwards. It closes only that copy: your other documents stay open, and so
  does Word. If an export hangs, its copy may stay open in Word; close it without saving.

This follows Word's published scripting dictionary and is tested with a faked Word; it has not yet
been run on a real Mac. To try it there: `JOB_PIPELINE_REAL_WORD=1 uv run pytest tests/test_pages.py`.

## Filling the form (apply --fill)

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
  board's custom questions, by label ("LinkedIn Profile", "Phone Number"). A link question
  that may want someone else's link, or one particular page ("Current employer website",
  "Reference's LinkedIn profile", "Link to GitHub project you admire"), is left for you.
- Your `location` in Lever's and Ashby's location fields and in questions about where you live
  now ("Where are you currently located?", "What is the address from which you plan on
  working?"), and your `current_company` in Lever's `org` and "Current company" questions. In a
  location autocomplete it picks the first suggestion that starts with what it typed, with a US
  state's two letters also read as its name ("Burlington, VT" takes "Burlington, Vermont, United
  States"), and leaves the field (and says so) when none does. Questions about where you'd like to work are left.
- The packet's resume, and its cover letter and references document where the form has an upload
  for them.
- A yes/no question on work authorization or on sponsorship, only with the answer your profile
  states. One that asks "authorized to work without the need for sponsorship?" or "can you work
  without sponsorship?" is answered yes only when you are authorized and won't need
  sponsorship, and left when either answer is missing. Only plain questions it recognizes whole
  are answered. Any other is left for you: one that asks both at once, whether you need a work
  permit, what kind of authorization you hold (temporary, tied to an employer, expiring), or
  whether you need sponsorship today when your profile says you will need it, and one put as a
  statement or in the negative ("I do not require sponsorship"). The answers are for the job's
  country: check them on each form.
- A yes/no "willing to relocate?" question, only when your profile states `relocate`. Questions
  about relocation assistance or where you live now, or with conditions ("at your own expense"),
  are left for you.

What it never does:

- Click Submit. While it fills, the page can't submit the form at all, from a script of its own or
  on a page the form goes on to either. You submit, after checking every field.
- Answer a question with another's buttons. One whose own Yes and No buttons it can't tell apart
  from the next question's is listed for you to fill in.
- Touch EEO, demographic or voluntary self-identification questions.
- Answer legal or attestation questions (certifications, agreements, consents, policies,
  background checks), essays, or anything your profile doesn't state. It lists the required
  ones for you at the end; `--essays` drafts are in the packet's `answers.md`.
- Get past a CAPTCHA, bot check, sign-in, account creation or verification code. When one
  shows, before or during the fill, it stops there and hands the browser to you.

Then it prints what it filled and what's left on each form and waits, once, until you close the
browser. A blocker on one tab stops only that tab, and so does closing a tab while it fills: the
other forms are still filled and handed over. Record each application with
`update <id> --status applied`. It exits 0 when every job's form was filled without a blocker,
1 when a page stopped one, its tab was closed or a job couldn't be built or filled, and 2 on a
setup problem (no profile, Playwright or browser).

## Browser agent fill (apply --agent-fill)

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
   form questions (shown, never a reason to skip the job), and lets `--essays` draft required essay
   answers into `answers.md`. On a `ready` packet whose form the build couldn't read, a rule found
   now is shown and recorded on the job, so `list`, the ui and `export` show
   `AI rule`. A new job's form is read during its build in the same browser and on the same
   profile the fill uses (`JOB_PIPELINE_BROWSER`, and `browser-profile/` or
   `JOB_PIPELINE_BROWSER_PROFILE`, an account's own with `--account`), so a board you signed in
   to there stays signed in for the read too.
   When the review's **Read it in a browser** read the same form in the last day, the build uses
   that read and starts no second browser run; notes.md says when it was read.
2. **Builds the packet**: If the job is new, its application packet (tailored resume, optional
   letter, and essay drafts) is built using the discovered form details.
3. **Fills from the packet and profile**: The agent fills contact details, current location and
   company, and the work-authorization answers the profile states (an "authorized to work
   without the need for sponsorship" question is Yes only when you're authorized and won't need
   sponsorship, and left when either answer is unstated), uploads the packet's resume (and cover
   letter where asked), and enters drafted essay answers.
4. **Hands over for submission**: The agent is told never to submit, and the browser blocks
   submitting a form while it works (see below for what that can't stop). The visible browser
   remains open until you close it, for you to verify the answers, complete any remaining fields,
   and submit. This needs Playwright (`uv sync --extra fill`): job-pipeline opens the browser on
   the agent's profile, and each run's Playwright MCP attaches to it through a debugging port on
   127.0.0.1, open only while that browser is, since a browser the agent opened itself would close
   with its run. Forms the builds couldn't read are read before it opens.

**The agent's report**: After each run the terminal shows what the agent says it filled and what it
left for you, each line marked `|`, as plain text (terminal codes and invisible characters removed).
A report over 40 lines is saved as plain text in the packet's `.work/agent_fill/report.txt`, and the
terminal says so. It is the agent's own account, written after reading a web page, and nothing
checks it against the form, so still check every field. When it says the resume isn't attached, or
doesn't say that it is, the form isn't reported as ready to submit and `apply` exits 1; the browser
still stays open for you to attach the resume and finish.

**Several jobs**: `apply 12 15 --agent-fill` and `apply --top 3 --agent-fill` build every new job
first, then have the agent fill each form in turn, each in its own tab of one browser that stays
open until you close it. A job that can't be built, has no resume or stops on a blocker
is reported, and the others still run. It exits 0 only when every job's form
was filled cleanly.

**Signing in and verification checks**: When the agent stops on a sign-in, account step, CAPTCHA,
or verification code (a Workday or Oracle tenant account, say) and you ran `apply` in a terminal,
it opens the form in a tab of that browser (or, while reading the form, in a browser on the same
profile, `browser-profile/` or `JOB_PIPELINE_BROWSER_PROFILE`) and waits. Complete that step
yourself there, then press Enter in the terminal: that tab or browser closes and the agent runs
again, signed in, and carries on reading or filling the form. Type `q` and Enter to stop instead. It
hands over at most three times per fill. The agent itself never signs in, creates an account or
solves a check, and still stops before Submit. A run with no terminal (from a pipe or the ui)
doesn't hand over: it reports the step it stopped on.
The read during a new job's build doesn't hand over itself: when it stops on such a step, the
build goes on with the form unread (notes.md flags `application form read stopped`), and the fill
step right after reads the form again first, handing that step to you as above and checking its
AI rule before it fills. Essays aren't drafted for that build, since its form wasn't read; a
later build with `--agent-fill` reads it on the same profile, where you're now signed in.
When the agent itself ends with an error (a refused key, say), the build goes on the same way
(notes.md flags `application form read failed`, with the agent's message), and a form that can't
be read before its fill isn't filled: the run says why.

**Agent lockdown & safety constraints**:
- **Strict MCP configuration**: Runs Claude Code with `--strict-mcp-config` loading only the
  Playwright MCP server (`@playwright/mcp`, pinned to `agent_fill.PLAYWRIGHT_MCP_VERSION`: an
  installed `playwright-mcp` runs as is, else `npx` fetches that release).
- **Tool restriction**: Built-in tools are disabled (`--tools ""`). Only safe Playwright browser
  tools (`browser_navigate`, `browser_snapshot`, `browser_click`, `browser_type`,
  `browser_file_upload`, etc.) are allowed.
- **Reads get fewer tools**: A run that only reads the form (`read-form`, the review's **Read it
  in a browser**, and the read before a fill or during a build) may use just `browser_navigate`,
  `browser_snapshot`, `browser_click`, `browser_hover`, `browser_tabs` and `browser_wait_for`.
  The tools that type, choose from a list, upload or press keys are denied. Clicking stays
  allowed, since many forms open from an Apply button, so only the agent's instructions keep a
  read from clicking a checkbox or a button in the form.
- **Execution denied**: `browser_evaluate`, `browser_run_code_unsafe`, `Bash`, `PowerShell` and
  `REPL` are explicitly denied.
- **`dontAsk` permission mode**: Any off-allowlist tool call is denied immediately.
- **Uploads**: The agent runs in the packet's `.work/uploads/`, which holds copies of the resume,
  cover letter and references document only; Playwright MCP refuses to upload a file from anywhere else.
- **Public sites only**: Every request the agent's browser makes, redirects, frames and assets
  included, goes through a small proxy job-pipeline runs on 127.0.0.1 while that browser is open
  (`browser_proxy.py`). It connects only to public names, on the usual web ports (80 and 443), at
  the address it checked, and to nothing on this computer or its network; a proxy set for the
  computer (`HTTPS_PROXY`, or the system's) is still used. When the form's page is refused, the
  run stops and says the page isn't at a public address, with nothing handed to you to clear, and
  other parts of a page that are refused just don't load. In the browser that holds the filled
  forms this lasts until you close it, so a private page doesn't open there for you either. The
  browser that opens for you to clear a step met while a form is read, and `--fill`'s, are your
  own and aren't limited.
- **Submitting is blocked**: While the agent works, the browser itself stops every form from being
  submitted, in all of its tabs and in frames: a click on the form's button, Enter in a field, and
  a page script that submits the form or sends it from the form's submit handler, also for a form
  inside a web component. Pressing a
  button whose name is plainly a final submit (by click, Enter or Space) does nothing either, even
  where the page would send the application from a script of its own. Those names are "Submit",
  "Submit application" and "Send application", also with "now" after them; "my", "your", "the",
  "this" or "job" may come before "application", and capitals, punctuation and icons don't matter.
  Any other button, such as Apply, Next, Save and continue, Attach or Yes, works. The block is
  yours too, so wait until the last form is filled; it lifts as each run ends (also while you
  clear a sign-in), and the same page then submits without loading again. Each blocked try is
  reported (`the browser blocked 1 try to submit a form`). One may be harmless, since some sites
  make a Yes/No or Next button a submit button: a form that needs one submitted to reach its next
  page, or to upload a file, is left there for you. If the block can't be turned on, the agent
  doesn't run.
  **What it can't block, and only the agent's instructions prevent**: a page that sends the
  application from a script of its own (`fetch` or XHR), with no form submitted, in any other way:
  from a button with another name ("Finish", "Apply", or one not in English), or from something
  that isn't a button to the browser, such as a link. That looks the same as the page saving a
  draft or uploading your resume, which has to work. The runs that only read a form use a browser of
  their own, without the block; they can click but not type, upload or press keys.
- **Fill-only rules**: The agent fills exclusively from `applicant.yaml` and the packet files.
- **No EEO or demographic answers**: Voluntary self-identification, demographic, diversity, or
  EEO questions (race, gender, veteran status, disability, pronouns) are never touched.
- **No legal or attestation answers**: Certifications of truthfulness, arbitration agreements,
  privacy consents, and background check authorizations are left for the person.
- **Stops on blockers**: Stops immediately on sign-in / login / account creation (such as Workday
  per-tenant accounts), CAPTCHAs, bot checks, or verification codes. Account creation and CAPTCHA
  solving are never attempted: in a terminal you complete the step yourself and press Enter to
  resume. A stop is read only from the line the agent starts with `STOPPED:`, so a filled form
  whose report mentions a login or security-code field isn't counted as stopped.
