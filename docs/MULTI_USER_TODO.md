# Multi-user status

`job-pipeline ui` is multi-user: every Cloudflare Access identity works in its own account
(`src/job_pipeline/accounts.py`, `ui.Workspace`), with its own job database, prefs, setup survey,
application packets, resume copy, applicant and browser profile, apply queue, scan, pull and run
logs. Every account is the same; `job-pipeline import-account` copies a single-user setup's files
into one, `job-pipeline remove-account` deletes one, `--account EMAIL` points a command (`list`,
`update`, `scan`, `apply`, ...) at one account's files, `job-pipeline accounts` lists them, and
Download my data gives an account a zip of its own data. The server's AI login is used only by
`AI_ALLOWED_EMAILS` (`*`: everyone); with `JOB_PIPELINE_SECRET_KEY` set, any account may save its
own Anthropic API key instead, which its runs and drafts then use alone. Packets download in the
browser; the server opens nothing.

Remaining limits:

- Every account on the server's AI shares its one claude or copilot login and its plan limits;
  only an Anthropic API key can be an account's own (no Copilot or Gemini sign-in), and an
  account's own key gets the model list's claude-api budget, not one it sets itself.
  `JOB_PIPELINE_MAX_RUNS` (default 1) caps the apply and scan processes running at once across
  accounts, `JOB_PIPELINE_DAILY_APPLY_LIMIT` optionally caps each account's packets per day (one
  cap for all, with overrides per account), and every run's start and end is recorded under its
  account in the usage ledger (`JOB_PIPELINE_AI_LEDGER`), which `job-pipeline usage` reports;
  the page shows an account only its own limits, never others' usage.
- `apply --fill` and `--agent-fill` drive a browser on the server and are not offered from the page.
  The review's Read it in a browser (`read-form`, opt-in with `JOB_PIPELINE_BROWSER_AGENT`) reads a
  form only, headless, in each account's own browser profile.
- With the page's own sign-in (`AUTH_PROVIDER=app`), emails are never verified and the server
  sends no email: invite and reset codes are handed over by the owner, and with `SIGN_UP=open`
  anyone may create an account under any email that has none yet. Failed sign-ins are limited
  per email only, not per address, and there is no second factor.
