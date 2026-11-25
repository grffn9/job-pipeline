# Multi-user follow-up

Cloudflare Access supplies a verified identity in `request.user`; these current shared resources
still need per-user ownership before this becomes a true multi-tenant application.

- `cli.py:286` and `ui.py:545`: one shared SQLite job database. Partition database rows or paths by `request.user.email`.
- `prefs.py:437` and `cli.py:61`: one shared `prefs.yaml`. Load a per-user preference file.
- `apply.py:498`: shared application and resume folders. Derive a per-user folder from `request.user.email`.
- `applicant.py:49` and `fill.py:350`: one applicant and browser profile. Select them from `request.user.email`.
- `ui.py:236` and `ui.py:328`: shared apply/scan queues and runs. Scope queues and displayed logs to `request.user.email`.
- `agent.py:64`: one host CLI identity/API credential. Use a deliberate per-user credential model.
- `ui.py:799`: `/api/open` opens a browser on the server. Replace it with a browser-delivered link.
