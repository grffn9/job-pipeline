# Job Pipeline Charter

Extend this application into a self-contained, Dockerized, bring-your-own-AI job-application and interview-prep tool for friends and family across any occupation—from artists and trades/blue-collar workers to computer scientists and beyond.

Once finished, invited users can complete the entire workflow in the web UI without a terminal: connect their own AI via `model-backends`, onboard with occupation-tailored details, build a job list from company sites, ATS boards, public aggregators (used only to find postings on companies' own sites), preferred companies, and manual entries, generate or tailor field-appropriate resumes/CVs, cover letters, and application answers, preview and approve each packet before download, and use an Interview Prep section to track stages and interviews and generate tailored practice questions and advice.

## Non-goals

- Submitting applications automatically without the user's explicit review and action.
- Scraping behind logins, CAPTCHAs, or anti-bot gates, or storing/applying via aggregator URLs (e.g., LinkedIn, Indeed) instead of resolving postings to companies' own career sites or ATS boards.
- Sharing a host AI key/CLI across invited users by default (assumed), public sign-up, billing/subscriptions, cloud hosting, or external email/calendar integrations (assumed).
- Live audio/video mock interviews, or requiring CLI commands.

## Constraints

- **Stack and runtime**: Python 3.12+ (`uv`), `model-backends` (from the local `dev` folder if present or GitHub otherwise (assumed)) for AI routing/adapters, SQLite, PyYAML, `openpyxl`, stdlib `http.server`, vanilla HTML/CSS/JS in `ui_files/` (no build step or CDN), LibreOffice (`soffice`) for PDFs, and local `Dockerfile` / `docker-compose.yml`.
- **Data and privacy**: Each user's profile, companies, jobs, packets, interviews, and encrypted AI credentials (`JOB_PIPELINE_SECRET_KEY`) stay isolated under `profiles/<key>/`. Usage logs never store prompts, UI errors strip server paths, untrusted posting/aggregator text runs LLMs with tools disabled, stored job URLs only use company sites or ATS boards, and the UI renders job data as plain text.
- **No paid setup required**: Local Docker verification and tests must pass with local fixtures or mockable `model-backends`/board/aggregator adapters without spending money, creating accounts/API keys, or deploying online.
- **Must keep working**: Existing CLI commands (`scan`, `check`, `probe`, `list`, `update`, `remove`, `restore`, `export`, `add`, `apply`, `read-form`, `revise`, `ui`, `models`, `usage`, `users`, `accounts`, `import-account`, `remove-account`, `prefs from-survey`), ATS sources, AI ledger/budget rules, location/dedup/ranking/edit-protection rules, auth modes (`auth/users.py`, `auth/cloudflare_access.py`), packet previews, browser `--fill`/`--agent-fill` (`--extra fill`), and `pytest`/`ruff` checks.

## Done when

- **Friends-and-family Docker container**: `docker compose` builds and serves the web UI with LibreOffice PDF rendering, lets an owner issue invite codes for registration/sign-in, persists `users.db` and `profiles/` across restarts, and isolates all routes and data per user.
- **Bring-your-own-AI (`model-backends`)**: Using `model-backends`, each user can connect, validate, switch, and remove their own AI providers/credentials in the web UI (encrypted under `profiles/<key>/`), with AI actions prompting for setup until configured and no host AI key/login shared by default (assumed).
- **Universal user intake**: Users across diverse occupations (verifiable with an artist/creative, a trades/blue-collar worker, and a computer scientist) can complete and edit the web survey with occupation-appropriate details—portfolios/exhibitions, trade licenses/certifications/apprenticeships, work history, skills, any experience level—and matching/filtering works without AI/ML-only or early-career-only blocks.
- **Aggregator-assisted online discovery**: From a user's profile and preferences, the app discovers companies and roles across any industry—searching public job aggregators without login/anti-bot bypass solely to locate roles and resolve each posting to its canonical link on the company's career site or ATS board (discarding unresolved aggregator-only hits (assumed))—and populates the user's web job list.
- **Company and job management in the UI**: Users can add companies by name or career URL (mapping ATS boards or browsing career sites), add jobs by company/ATS URL or manual entry (rejecting direct aggregator URLs unless resolved to a company site (assumed)), toggle or remove companies and jobs, and refresh one or all checked companies.
- **Field-appropriate packet generation**: Using their `model-backends` AI, users can generate a resume/CV or tailor an uploaded one, generate/tailor a cover letter, and answer application questions (extracted or user-entered) following field conventions—allowing multi-page CVs or non-standard layouts instead of a one-page cutoff (assumed).
- **Preview, approval, and download**: In the web UI, users can preview all generated documents and question answers, request revisions, click an explicit Approve control, and download the packet archive (PDFs, DOCX files, and answers) only once approved (assumed).
- **Stage and interview tracking**: An Interview Prep section lets users update each job's stage (`applied`, `screening`, `interviewing`, `offer`, `rejected`, `withdrawn`) (assumed), edit upcoming interview details (date/time, round/format, interviewer, notes), and log/view chronological prior interviews with outcomes and notes per user.
- **Interview preparation assistance**: For any job and interview entry, users can generate and refresh tailored practice questions and preparation advice grounded in the posting, their profile/packet, and logged interview details.

## Decisions

- **How should #407 Add aggregator discovery and canonical URL resolution go on? Its build handed the goal back to be refined, and it isn't built again until you answer.** Fix all three findings strictly: Pass the hit's location into board matching so wrong-city duplicates are not selected, prioritize explicit Apply links over unrelated ATS links (failing if the target remains ambiguous), and parse sources.yaml before deleting from the checklist in remove_company().
- **How should #409 Support universal occupation intake and matching go on? Its build handed the goal back to be refined, and it isn't built again until you answer.** Field sets titles; level breaks ties last: Each survey field maps to a built-in list of title keywords (Skilled Trades & Construction → carpenter, electrician, plumber…), and the AI/ML screen no longer applies outside AI fields, so 'Senior Carpenter' passes. Experience-level fit only breaks ties after all of the user's rank keys, so location still decides between equal Electrician titles.
