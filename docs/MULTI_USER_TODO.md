# Multi-user status

The page keeps each account's jobs, profile, packets and credentials in its own folder. The
owner can issue, list and revoke one-use invite codes in **Account → People**. Registration
requires an unused code for the same email; only the owner running locally can create their
first account without one. These paths are covered by `tests/test_users.py` and
`tests/test_ui_sign_in.py`. The deployment procedure is in `docs/DEPLOY.md`.

The server's AI login is used by nobody unless the owner opts in:
`JOB_PIPELINE_WEB_HOST_AI=1` lends it to `OWNER_EMAIL`, and `AI_ALLOWED_EMAILS` lends it to the
accounts it lists (`*`: everyone signed in). Each account can instead connect its own supported
AI with `JOB_PIPELINE_SECRET_KEY` configured. Discovery, interview prep and packet APIs use
only that account's credentials; `tests/test_byo_ai_routing.py` covers this isolation.

Remaining limits and why they remain:

- Accounts allowed to use the server's AI share its Claude or Copilot login and plan limits.
  The owner can instead limit access with `AI_ALLOWED_EMAILS`; invited accounts can connect
  their own supported AI. A separate login per person cannot be made from a host plan, and
  the app does not provide unsupported ChatGPT, Google or xAI plan sign-ins. Claude sign-in
  still needs a POSIX server. `JOB_PIPELINE_MAX_RUNS`, `JOB_PIPELINE_DAILY_APPLY_LIMIT` and
  the usage ledger cap and record work, but do not divide a host plan into independent plans.
- `apply --fill` and `--agent-fill` use a browser on the server and remain terminal workflows.
  The page offers only `read-form`, which reads without submitting in each account's browser
  profile. Offering interactive server browser control on the page needs a separate design.
- With a mail server set (`SMTP_HOST`; [Email](WEB.md#email)) the page emails invite, reset and
  verification links; without one the owner hands codes to people directly. Sign-up stays
  invite-only either way: public sign-up is a charter non-goal. Failed sign-ins are
  limited per email and sign-in tries per client address (in memory, per server process), but
  there is no second factor or CAPTCHA. Those need separate design and are outside invite-code
  management.
