# Multi-user status

`job-pipeline ui` is multi-user: every Cloudflare Access identity works in its own account
(`src/job_pipeline/accounts.py`, `ui.Workspace`), with its own job database, prefs, setup survey,
application packets, resume copy, applicant and browser profile, apply queue, scan, pull and run
logs. The owner (`JOB_PIPELINE_OWNER`) keeps the server's configured files. The server's AI login
is used only by `AI_ALLOWED_EMAILS` (default: the owner). Packets download in the browser; the
server opens nothing.

Remaining limits:

- The command line (`job-pipeline list`, `apply`, `scan` and the rest) works on the owner's files
  only; another account's files are reached through the page.
- Every AI user shares the server's one claude or copilot login and its plan limits; there is no
  per-account credential or usage cap.
- `apply --fill` and `--agent-fill` drive a browser on the server and are not offered from the page.
