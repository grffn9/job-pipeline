# job-pipeline

[![CI](https://github.com/grffn9/job-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/grffn9/job-pipeline/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)

Finds jobs on companies' own career sites, ranks them by what you care about, and has an AI agent
build a tailored application packet for each one you pick. You review the packet and press Submit
yourself.

```mermaid
flowchart LR
    A[Career sites and job boards] --> B[Filter by title and location]
    B --> C[Classify with an LLM]
    C --> D[Check links, read pay and forms]
    D --> E[(Ranked job database)]
    E --> F[You pick a job]
    F --> G[Agent drafts resume, letter and answers]
    G --> H[You review and submit]
```

- **Scans the source, not an aggregator.** It reads public job-board APIs (Greenhouse, Lever,
  Ashby, Workday, SmartRecruiters, Workable, Eightfold, Oracle Recruiting Cloud, Amazon, Apple, IBM, Google, Phenom, Microsoft, Meta), and an
  AI agent browses the sites that have none. [How a scan works](docs/SCANNING.md)
- **Ranks jobs your way.** Commute tiers, pay, role type, benefits, growth, work-life balance and
  other signals, in the order you choose. [Preferences](docs/PREFERENCES.md)
- **Builds packets.** Claude Code tailors your resume, writes a cover letter when the job asks for
  one, drafts essay answers and checks that each document fits on one page.
  [Applying](docs/APPLY.md)
- **Runs in a browser or a terminal.** The web page has a profile survey, the job table, packet
  review and interview prep. [Web page](docs/WEB.md) · [Command line](docs/CLI.md)
- **Takes several users.** Each account has its own files and connects its own AI, with the keys
  encrypted on disk, and may set a monthly spending cap per provider that Apply, AI-checked scans and
  setup drafts all count toward. [Hosting it](docs/DEPLOY.md) · [Your own AI](docs/WEB.md#accounts)

It never submits an application, and never tries to get past a login or a CAPTCHA.

## Install

The same steps work on Windows, macOS and Linux.

1. **Python tooling:** install [uv](https://docs.astral.sh/uv/) (it fetches Python 3.12+ itself).
2. **The code:** clone the repo into your code folder (not a OneDrive or Google Drive folder) and
   install it:

   ```bash
   git clone https://github.com/grffn9/job-pipeline.git
   cd job-pipeline
   uv sync
   uv sync --extra fill   # optional: Playwright, for `apply --fill` and `--agent-fill`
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
   resume sources and packets live) is optional. Optionally copy `prefs.example.yaml` to
   `prefs.yaml` and edit it for your home, commute and ranking, and put your resume sources in
   `resume/`. All three are gitignored: never commit them.
4. **AI:** give it at least one of these ([how it picks](docs/SCANNING.md#ai-models)):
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
   for `apply`, Copilot, whose OS sandbox leaves the network open) whatever keys are set. `uv run job-pipeline models` lists which models
   can run here and why the others can't. With none at all, scan with `--llm none` (regex only).
5. **PDF export,** for `apply`'s one-page check, which job-pipeline runs itself: LibreOffice
   (`soffice`) anywhere, or Microsoft Word on Windows or macOS
   ([Word on a Mac](docs/APPLY.md#word-on-a-mac) asks for permission the first time). Without
   either the check is skipped, and each packet's `notes.md` says so.
6. **Check it:** `uv run job-pipeline scan --dry-run --only Anthropic` prints matches without
   saving anything, and `uv run job-pipeline ui` opens the page at `http://127.0.0.1:8737/`
   ([more](docs/WEB.md)).

Postings are untrusted text, so scans run every LLM with no tools. Gemini runs through `agy` with
a no-tools agent, or else the Gemini CLI with a deny-all policy and an empty tool allowlist from a
throwaway folder (checked against Gemini CLI 0.70.0). A CLI too old for those options fails, and
the next LLM in the chain takes over.

## Try it

```bash
uv run job-pipeline scan --only Anthropic Palantir --dry-run   # print matches, save nothing
uv run job-pipeline scan                  # scan every unticked company in companies.md
uv run job-pipeline list --status new     # jobs, best first
uv run job-pipeline apply 12              # build job 12's application packet
uv run job-pipeline ui                    # the same in a web page
```

```
Scanning 1 companies with LLM=auto ...
  ✓ Palantir: 302 postings, 81 candidates, 6 matches (4 FDE), 12 filtered

Done: 1 companies, 6 matches, 5 new jobs, 1 existing jobs updated (#41), 0 errors. Reports: runs/2026-11-14
Filtered out 12: 11 no location in US, 1 active clearance required
```

The command line looks for early-career AI, ML and forward-deployed roles by default. In the web
page, the profile survey sets the job titles and level, for any occupation.

## Keeping the agents contained

Job postings are text written by strangers, and this app gives them to language models.

- Scans run every model with no tools, so a posting can't make one act.
- The packet agent works in one folder on a copy of your resume sources. It gets an allowlist of
  environment variables and no web tools, and on macOS and Linux its shell runs in an OS sandbox.
- Copilot as the packet agent gets a sandbox for files only, with the network open, and every agent
  on Windows runs without one.
  [Applying](docs/APPLY.md) lists the limits and what they don't cover.
- `apply --fill` stops before Submit, and so does the experimental browser agent.

## Docs

| Guide | Covers |
| :--- | :--- |
| [Scanning](docs/SCANNING.md) | What a scan does step by step, AI model routing, limits and budgets |
| [Command line](docs/CLI.md) | Every command, adding a job by hand, the database, the project's files |
| [Web page](docs/WEB.md) | The tabs, accounts, sign-in and the profile survey |
| [Applying](docs/APPLY.md) | Packets, the agent's limits, form filling |
| [Preferences](docs/PREFERENCES.md) | Every key in `prefs.yaml` |
| [Deployment](docs/DEPLOY.md) | Docker, Cloudflare Access, the published image |
| [Developing](docs/DEVELOPING.md) | Tests, lint and the browser tests |

## How it was built

Built in five weeks, from November 14 to December 18, 2026. AI coding agents, mainly Claude Code,
wrote most of the code from GitHub issues, on branches merged through pull requests.
[`AGENTS.md`](AGENTS.md) is the guide they work from, and [`CHARTER.md`](CHARTER.md) is the goal
and the acceptance criteria for the multi-user version, which `acceptance/` tests.

## License

[MIT](LICENSE) © 2026 Griffin Munhall
