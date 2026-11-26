# Multi-user status

`job-pipeline ui` is multi-user: every Cloudflare Access identity works in its own account
(`src/job_pipeline/accounts.py`, `ui.Workspace`), with its own job database, prefs, setup survey,
application packets, resume copy, applicant and browser profile, apply queue, scan, pull and run
logs. Every account is the same; `job-pipeline import-account` copies a single-user setup's files
into one, `--account EMAIL` points a command (`list`, `update`, `scan`, `apply`, ...) at one
account's files, and `job-pipeline accounts` lists them. The server's AI login is used only by `AI_ALLOWED_EMAILS` (`*`: everyone). Packets
download in the browser; the server opens nothing.

Remaining limits:

- Every AI user shares the server's one claude or copilot login and its plan limits; there is no
  per-account credential or usage cap.
- `apply --fill` and `--agent-fill` drive a browser on the server and are not offered from the page.
