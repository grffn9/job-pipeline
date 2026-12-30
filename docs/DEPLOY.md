# Private Cloudflare Access deployment

This deployment uses a Cloudflare Tunnel and Access. The app service has no published port.
The configured hostname is `jobs.example.com`; keep credentials and the Access AUD tag in
the untracked `.env` file.

1. Add the domain to Cloudflare.
2. In Cloudflare Zero Trust, create a tunnel using the Docker connector. Put its token in
   `TUNNEL_TOKEN` in `.env`; never put it in a command line or commit it.
3. Add a public hostname (`jobs.example.com`) to that tunnel, targeting
   `http://app:8737`.
4. Create a self-hosted Access application for that hostname. Enable Email one-time PIN.
5. Add an Allow policy with an Emails include rule for every invited person, and choose a
   session duration. Copy the application's AUD tag into `CF_ACCESS_AUD`.
6. If automation calls the UI, create a service token and a Service Auth policy. Put its
   common name in `ALLOWED_SERVICE_TOKENS`. The client supplies the Access client ID and secret;
   Access returns the same JWT the app verifies. The token gets an account of its own, named by
   that common name: `import-account --token NAME` copies existing files into it, and once the
   name is out of `ALLOWED_SERVICE_TOKENS`, `remove-account --token NAME` deletes it (see below).

`.env.example` is set up for running on your own computer, so the server's `.env` needs these
instead (`docker-compose.yml` sets `APP_ENV=production` and `APP_HOST` itself, so a leftover
`APP_ENV=development` or `DEV_AUTH_EMAIL` there has no effect):

```sh
APP_HOSTNAME=jobs.example.com
CF_ACCESS_TEAM_DOMAIN=https://your-team.cloudflareaccess.com
CF_ACCESS_AUD=<the application's AUD tag>
ALLOWED_EMAILS=<every invited email, comma-separated>
OWNER_EMAIL=<your own sign-in email>
TUNNEL_TOKEN=<the tunnel token>
```

Put every allowed email in both the Access policy and `ALLOWED_EMAILS`.

The app fetches Access's signing keys again once they are an hour old. While that fetch fails, it
tries once a minute and keeps using the keys it has for at most one more hour, then refuses every
request until a fetch works. So a key Cloudflare withdraws during such an outage may be accepted
for up to that extra hour; restart the app to drop the keys it holds at once.

The AI steps (company suggestions, job titles, commute tiers, scans) use API keys. Put at least
one of `ANTHROPIC_API_KEY` or `OPENROUTER_API_KEY` in `.env`; those two can search the web, which
company suggestions and commute tiers need (`GEMINI_API_KEY`'s free tier can't). With `OPENROUTER_API_KEY` as well, TypeSafe Jev
picks the model for each call. Check which models the app can use, which are paused and what
each account has spent against its budget with `docker compose exec app job-pipeline models`.

Apply runs Claude Code in the container, which the image includes with LibreOffice for the
PDF check. It signs in to your Claude subscription, never an API key. On any machine signed in
to Claude Code, run `claude setup-token` and put the token it prints in `.env` as
`CLAUDE_CODE_OAUTH_TOKEN`. The token lasts a year; treat it like a password. Without it Apply
fails with "isn't signed in". With it, Claude Code also becomes one of the models the AI steps
may use. Other Claude Code settings you give the server, such as a gateway's `ANTHROPIC_BASE_URL`
and `ANTHROPIC_CUSTOM_HEADERS`, `CLAUDE_CODE_OAUTH_REFRESH_TOKEN`, Bedrock or Vertex, or a model
name, reach your own Apply agent but never one that builds packets on an account's own AI. The
server's `ANTHROPIC_BASE_URL` applies only to server-owned credentials. AI steps using the server's
`ANTHROPIC_API_KEY` also use its `ANTHROPIC_CUSTOM_HEADERS`. Both the packet agent and the API calls
using an account's own Anthropic key go straight to Anthropic. In that case, neither the account's
key nor its AI requests are sent to the server's gateway.

The agent's shell runs in Claude Code's OS sandbox (`JOB_PIPELINE_AGENT_SANDBOX=on`, the
compose default): bubblewrap, which the image includes, gives each command its own process
list (so it can't read the server's environment), writes only to the packet and the agent's uv
cache, reads nothing under `/data/profiles` (other accounts' files) or the project's `.env`
except the packet it is building, and reaches only PyPI. Docker's default seccomp profile refuses the user namespaces
bubblewrap creates, so the `app` service runs under `deploy/seccomp.json` instead: Docker's
default profile (moby `docker-v29.9.3`) with one rule added at the end, letting `clone`,
`unshare`, `mount`, `umount2` and `pivot_root` through without `CAP_SYS_ADMIN`, and `chroot`, which
Chromium's sandbox calls, without `CAP_SYS_CHROOT`. The kernel still asks for those capabilities,
which a process has only inside a user namespace of its own. Every other
syscall rule is Docker's, and the container drops every capability. The cost is
that code in the container can create user namespaces, which reach more of the host kernel
than Docker's default allows; `seccomp=unconfined` would also work but drops the whole filter.
When you update Docker, take its newer default profile and add the same rule back.

Apply checks bubblewrap before each run and stops with the reason if it can't start. On a host
with AppArmor it can't until you do the next section. Otherwise fix the host, or set
`JOB_PIPELINE_AGENT_SANDBOX=off` in `.env` to run the agent's shell without the sandbox.

### Ubuntu and other AppArmor hosts

Docker gives containers its own AppArmor profile, `docker-default`, on hosts that have AppArmor
(Ubuntu and Debian do, Docker Desktop doesn't). It refuses every mount, and Docker's masks over
parts of `/proc` stop a sandbox mounting its own, so bubblewrap can't start. The repo's
`deploy/apparmor-job-pipeline` fixes both. On the server, in the repo's folder:

1. Install the profile. It then loads at every boot:

   ```bash
   sudo install -m 644 deploy/apparmor-job-pipeline /etc/apparmor.d/job-pipeline
   sudo apparmor_parser -r -W /etc/apparmor.d/job-pipeline
   ```

2. Put `JOB_PIPELINE_SYSTEMPATHS=unconfined` in `.env` and run `docker compose up -d`. Without step
   1 the container won't start. Any other value is refused.
3. Check it. This prints `ok`, or what is still wrong:

   ```bash
   docker compose exec app python -c "from job_pipeline import agent; agent.check_linux_sandbox(); print('ok')"
   ```

Do step 1 again when the file changes. To go back, take the line out of `.env` and run
`docker compose up -d`.

The profile is `docker-default` plus the mounts bubblewrap makes, at the paths it makes them; any
other mount is still refused. The setting also lifts Docker's masks (`systempaths=unconfined`),
which the kernel requires before it allows a new `/proc`, and the profile denies the masked paths
instead. AppArmor goes by path, so that is weaker than the masks against code that imitates
bubblewrap's own mounts; such code still runs as an ordinary user with no capabilities. A host
without AppArmor has nothing in the masks' place, so leave the setting out there. The host's own
limits on user namespaces (`kernel.apparmor_restrict_unprivileged_userns`, the
`bwrap-userns-restrict` profile) can stay on, since they don't apply inside this profile. The Image
workflow tries the agents' sandboxes this way on Ubuntu.

### The agents and their sandboxes

Under the sandbox LibreOffice can't start (it needs a unix socket and a writable `/tmp`, which
the sandbox blocks), so job-pipeline runs the one-page PDF check itself, outside the sandbox,
after each document is saved; the agent's shell has no LibreOffice. The image also has OpenAI's
Codex CLI (pinned by `CODEX_CLI_VERSION` in the Dockerfile), which builds packets for accounts on
an OpenAI key alone, in the same kind of sandbox under the same seccomp profile; with the sandbox
off it builds none. Google's Gemini CLI (`GEMINI_CLI_VERSION`) does the same for accounts on a
Gemini key alone, its scripts in bubblewrap. Either way the agent gets
only an allowlisted environment: no API keys, GitHub tokens or cloud
credentials.

The review's **Read it in a browser** (for a form its board can't serve: Workday, Oracle,
SmartRecruiters, Eightfold) runs `job-pipeline read-form <id> --headless` in the container: the
same locked-down browser agent, Claude Code with only Playwright MCP's browser tools, reading the
form in a headless Chromium. Compose turns it on (`JOB_PIPELINE_BROWSER_AGENT=on`), and the
server's start log says so: `Browser form reads: on`. Set `JOB_PIPELINE_BROWSER_AGENT=off` in
`.env` to stop the review offering it. Each read runs on the account's own browser profile,
`/data/profiles/<account>/browser-profile/`, never a shared one, so one account's cookies or
sign-ins never reach another's reads. That browser opens public sites only: never the server
itself, the compose network or the host's network (see "Agent lockdown" in [APPLY.md](APPLY.md)).

The image installs `@playwright/mcp` at the version `agent_fill.PLAYWRIGHT_MCP_VERSION` names
(the Dockerfile's `PLAYWRIGHT_MCP_VERSION`, which `tests/test_deploy.py` keeps equal to it), and
the agent runs that `playwright-mcp` command: nothing is fetched at run time. It is pinned in the
Dockerfile, like Claude Code, rather than in `package.json`: adding it to the lock file needs
`npm install`, and would download Playwright for every local `npm ci` that doesn't use it. Outside
the image, where `playwright-mcp` isn't on PATH, the agent runs `npx --yes
@playwright/mcp@<that version>`, the same release. The build also installs the Chromium that
release drives (Chrome for Testing, in `appuser`'s `~/.cache/ms-playwright`) and the system
libraries it needs, and starts it once, so an image that can't run it fails to build. The
browser adds a few hundred MB to the image.

Chromium's own sandbox stays on (`JOB_PIPELINE_BROWSER_SANDBOX=on`, the compose default, which
passes Playwright MCP `--sandbox`; on Linux it would otherwise start Chromium with
`--no-sandbox`). It isolates the renderer that runs a career site's own scripts, and builds on the
same user namespaces bubblewrap uses, plus `chroot`, which `deploy/seccomp.json` lets through; no
capability is added. The Image workflow starts it this way. A host that refuses unprivileged user namespaces fails
bubblewrap's check and Chromium's start alike ("No usable sandbox"); fix the host, or set
`JOB_PIPELINE_BROWSER_SANDBOX=off` in `.env` to run Chromium without it. Bubblewrap itself never
wraps the browser: the agent has no shell (`--tools ""`), and Playwright MCP runs beside Claude
Code, not inside its sandbox. Filling or submitting forms stays a local command (`apply
--agent-fill`); the server only reads.

Compose passes these to the app; nothing else in `.env` reaches it unless
`docker-compose.yml` names it.

## What the image contains

`docker compose build` makes one image with Python, Node, `soffice` (LibreOffice) and the
`model-backends` package, so the bridge and the PDF rendering both run in the container. The
build runs `npm ci` against `package-lock.json`. It takes `model-backends` from a checkout in
`dev/model-backends` in the build context when one is there (built if it has no `dist/`), and
from GitHub otherwise. The lock names the package by an ssh URL, so the build fetches it over
https: no GitHub account, key or token is needed.

The image can't include Microsoft's fonts, so a first build stage makes stand-ins for Garamond,
Cambria and Georgia with `deploy/fonts/build.py`: open fonts from Google Fonts, each letter set to
the width it has in Microsoft's (`deploy/fonts/metrics.json`), so a resume breaks its lines and
fills its page as it does in Word.

On every start the image's self-check runs first. It checks that Node, `model-backends` and
`soffice` are present, names each one that is missing and exits instead of starting a server
that can't run AI or render PDFs; rebuild the image if it fails.

Start it:

```sh
docker compose up -d
docker compose logs -f app
docker compose logs -f cloudflared
```

The named `app-data` volume holds every account's files. Each allowed email is its own account
with its own job database, prefs, survey, packets and run logs in `/data/profiles/<account>/`;
every account is the same, yours included.

The company sources and checklist every account's scans share live on the volume too, at
`/data/sources.yaml` and `/data/companies.md` (`JOB_PIPELINE_SOURCES`, `JOB_PIPELINE_COMPANIES`).
On first start each is copied from the repo's own file in the image. After that the volume's
copy is never replaced, so the job boards the Setup survey finds (each marked `# Found in Setup`)
survive rebuilds; instead, every start merges in what the repo added since:

- A company the repo's `sources.yaml` maps and the volume's copy lacks is appended to it, with
  the comment above it in the repo. The copy's own comments and entries stay as they are.
- A company the volume's copy has an AI browse (`source: llm`), and the repo now reads through a
  job board with the same `careers_url`, takes the repo's entry.
- Any other company both files map differently keeps the volume's mapping, and the start log names it
  (`Kept /data/sources.yaml's own mapping for ...`). To take the repo's mapping, delete that
  company's entry from the volume's copy and restart `app`.
- A company the repo's `companies.md` lists and the volume's checklist lacks is added unticked
  under the same heading (so the next scan picks it up). Existing items and their ticks are
  left alone.

Names are compared ignoring case. Entries the repo deletes are not removed from the volume. To
bring the found boards back into the repo, copy the files out and commit what you want to keep:

```sh
docker compose cp app:/data/sources.yaml sources.yaml
docker compose cp app:/data/companies.md companies.md
git diff
```

To replace a volume copy with the repo's file outright (dropping the boards Setup found), delete
the volume's copy and restart `app` to seed it again.

To change membership, update both the Access policy and `ALLOWED_EMAILS`, then restart `app`.

Taking someone out of `ALLOWED_EMAILS` only stops them signing in: their jobs, resume, survey
answers and packets stay in their account folder. Each person can take a copy first with
**Download my data** on the Data page, in the profile picture's menu at the top right (a zip of their jobs as a spreadsheet, survey
answers, uploads and packets). Once they are out of `ALLOWED_EMAILS` and `app` has restarted,
delete their folder:

```sh
docker compose exec app job-pipeline remove-account them@example.com
```

It lists what the folder holds and asks you to type the email again (`--yes` skips that). It
refuses an email that is still in `ALLOWED_EMAILS`, and never removes `OWNER_EMAIL`'s own account;
without `OWNER_EMAIL` it removes nothing. A service token's account is named by its common name
instead: `remove-account --token NAME` (and `import-account --token NAME`) take it exactly as
Access gives it, case and all, and removing one is refused while `ALLOWED_SERVICE_TOKENS` still
lists it.

You can invite the same person again without a restart: they start clean, in a new folder. The app
never uses a deleted account's folder again (`profiles/<account>.removed` counts them, and the
next folder is `profiles/<account>-2/`), so to put a deleted folder back from a backup, delete
that `.removed` file too and restart `app`.

Every account brings its own AI, the owner's too. Online discovery, Interview Prep and packet
generation run only on the AI the signed-in account connected (`llm.user_backend`) and answer
409 `{"error": ..., "code": "ai_setup_required"}` without it. Your server's own API keys and
claude or copilot login are used for Apply, scan's classifier and the survey's drafts only if you
opt in: `JOB_PIPELINE_WEB_HOST_AI=1` in `.env` lends them to `OWNER_EMAIL`, and
`AI_ALLOWED_EMAILS` (comma-separated emails, or `*` for everyone signed in, which then spends
your plan for all of them) to the accounts it lists. Anyone else scans with the regex prefilter only and can't
start Apply until they connect their own AI. `JOB_PIPELINE_MAX_RUNS` (default 1) is how many apply and scan processes run at
once across every account; the rest wait, queued (a build waiting for its questions' answers
gives its slot back meanwhile). `JOB_PIPELINE_DAILY_APPLY_LIMIT` caps each
account's application packets per day (unset: no cap; `10,friend@example.com=3` gives one account
a cap of its own). Every run's start, end, account and exit code are appended to
`/data/runs/ai-usage.jsonl`, kept about 31 days; `docker compose exec app job-pipeline usage`
lists each account's runs and packets and the runs that failed.

To let them connect it, put a secret in `.env` as `JOB_PIPELINE_SECRET_KEY` (print one with
`docker compose run --rm app job-pipeline secret-key`) and restart `app`. Each account can then
connect Anthropic, OpenAI, Gemini, DeepSeek, Groq, xAI or Mistral with an API key, or OpenRouter
by signing in, in its Profile tab; its Apply, scans and drafts use only that AI, billed to the person, never your login or
keys. OpenRouter's sign-in comes back to `https://$APP_HOSTNAME/?ai_connect=openrouter`, through
Access like every other page load, so it needs no Access exemption. The keys are stored
encrypted with the secret under `/data/profiles/`; keep the secret out of backups of the volume,
and know that changing it makes every account connect its AI again. The keys saved under the old
secret are kept, not deleted: put it back and restart `app`, and an account that has saved none
since reads them again. For one that has, its old keys are in `ai-keys.unreadable.enc` in its
folder; with `app` stopped, move its `ai-keys.enc` elsewhere and give the old file that name.

Two plans connect by their own sign-ins, as their providers allow:

- **Claude Pro or Max** runs the image's unmodified Claude Code in each account's own folder under
  `/data/profiles/`, signed in by the person through Claude Code's own `claude auth login`.
  Hosting Claude Code for others this way requires accepting Anthropic's Commercial Terms; see
  [Claude Code legal and compliance](https://code.claude.com/docs/en/legal-and-compliance).
- **GitHub Copilot** needs a GitHub App of yours: create one at github.com/settings/apps/new with
  the account permission Copilot Requests (read-only), Enable Device Flow ticked and no webhook,
  then put its client ID in `.env` as `GITHUB_APP_CLIENT_ID` (and its client secret as
  `GITHUB_APP_CLIENT_SECRET` if its user tokens expire, so they can be refreshed). The image
  installs GitHub's `copilot` CLI, which those accounts' runs use. Without an app, people can
  paste a fine-grained token with the Copilot Requests permission instead.

A server from before this change that set `AI_ALLOWED_EMAILS=*` in `.env` still lends your AI to
everyone: remove that line to make them bring their own.

### AI profiles from the portal

Behind a portal that runs an `ai-profiles` service (mine is in a private deployment repo), a
person can set up their AI once on the portal's profile page and every app uses it. Three settings
in `.env`, all unset by default:

- `AI_PROFILE_URL` is the service's address on the Docker network, `http://ai-profiles:8091`.
- `AI_PROFILE_TOKEN` is this app's own token for it. Both are needed to turn profiles on. The token
  can ask for any allowed person's keys, so no scan, build or agent the app starts gets it.
- `AI_PROFILE_PAGE` is the portal's profile page, `https://<portal>/profile`, which the page links
  to wherever it asks someone to set up their AI. Without it the page names the profile in plain
  text.

With profiles on, the portal is the only place to connect AI: the Profile tab has no AI panel, and
keys or plan sign-ins someone saved in this app before stay in their folder, unused. A monthly cap
set here before still applies, but can't be changed in the page. Without one, each provider keeps
the limit in `ai_models.yaml`. Profile keys stay in memory, for about a minute, are never written
to `/data`, and don't need `JOB_PIPELINE_SECRET_KEY`.

If the service can't be reached, the app uses what it last read for up to 10 minutes. After that
the account is told its profile can't be reached. It never falls back to the server's AI, even for
an account you lend it to.

#### Your own plans through ai-plans

Where the server also runs an `ai-plans` service, which runs your own Claude, ChatGPT and
Antigravity plans through their CLIs, the portal gives your profile alone one more connection:
"Your plans", a key that works for a few hours. Your account then uses the `plans` backend in
`ai_models.yaml`, the service's OpenAI-compatible endpoint with that key and model `plans` (Claude,
then ChatGPT, then Antigravity). Set `AI_PLANS_URL` only if it isn't at the default,
`http://ai-plans:8092/v1`.

Every AI step runs on them, building packets included. Tasks that need the web (company suggestions,
commute tiers, finding job boards, site scans and company culture) ask for the model `plans-web`,
which lets the plans search the web and read public pages, with no other tools. Against an
`ai-plans` without that model, or when it fails, `plans` still answers the first three from what
the models know, which can be out of date: check the lists; a proposed board is saved only once it
answers with postings.

Packets ask for the model `plans-turns`, which is Claude, then ChatGPT, with no tools at all:
`ai-plans` never gets a packet, and the files and scripts are handled here ([how](APPLY.md)). That
needs three things:

- An `ai-plans` that has `plans-turns`. Against an older one a build stops and says to update it;
  the other AI steps go on working.
- This server's agent sandbox, as Apply's Claude agent does: `JOB_PIPELINE_AGENT_SANDBOX` on and
  the `deploy/seccomp.json` profile. Without it the "Your plans" card says why packets can't be
  built, and the next connected provider builds them.
- Claude or ChatGPT signed in. Antigravity doesn't build packets.

**Read it in a browser** still needs Claude, Anthropic or OpenRouter.

The plans are never the server's own AI: nobody else's account uses it, the single-user CLI doesn't either, and like any profile key it
stays in memory and out of every CLI the app starts.

Profiles work only with Cloudflare Access sign-in, which verifies each email. With
`AUTH_PROVIDER=app` or the development bypass (`DEV_AUTH_EMAIL`) they stay off, and a service
token's account has none.

### Checking bring-your-own AI

`tests/test_live_providers.py` makes the real provider requests: each key check refuses a
made-up key, OpenRouter refuses a made-up sign-in code and lists every model id and web search
price used here, and the endpoints Claude Code and the decision models call exist. Give it real
keys as `LIVE_ANTHROPIC_API_KEY`, `LIVE_OPENAI_API_KEY`, `LIVE_GEMINI_API_KEY` and
`LIVE_OPENROUTER_API_KEY` to check that each is accepted, and with the OpenRouter one that a
classification and a web company suggestion run on OpenRouter alone (a few cents):

```sh
JOB_PIPELINE_LIVE_PROVIDERS=1 uv run python -m pytest tests/test_live_providers.py -v
```

The rest needs a person and a test account, on the hosted server and on one with its own
sign-in:

1. On an account with no AI, **Connect with OpenRouter**, sign in at OpenRouter and allow the
   key: the Profile should come back showing OpenRouter connected.
2. On that account (OpenRouter alone), **Apply** to one job: the packet should build. If Claude
   Code says a model doesn't exist, fix `accounts.OPENROUTER_AGENT_MODELS`.
3. Revoke the key at openrouter.ai/settings/keys, then paste it under OpenRouter: it should be
   refused, naming OpenRouter.

If the server already has jobs from before accounts (`/data/jobs.db`, `/data/applications`),
copy them into your account once, before it has jobs of its own (removed ones count):

```sh
docker compose exec app job-pipeline import-account you@example.com
```

The originals stay where they are; remove them once your account looks right.

To see the accounts, or inspect and fix one's jobs from the server:

```sh
docker compose exec app job-pipeline accounts
docker compose exec app job-pipeline list --account you@example.com
```

Packets download from the page (**Open**); nothing opens on the server.
If the tunnel token leaks, rotate it in the Cloudflare tunnel dashboard, replace it in `.env`, and
restart `cloudflared`.

Check the lock-down with a private browser (it should show Access sign-in), an unlisted email
(it should be refused), and `curl` to the host public IP on port 8737 (it should fail). A direct
container request with no JWT or a forged JWT gets HTTP 403. There are no exempt routes
(with `AUTH_PROVIDER=app` there are; see the last section).

## Signing in with the app's own accounts instead

Instead of Cloudflare Access's invited emails and one-time PINs, the page can have accounts of
its own (`AUTH_PROVIDER=app`; see [Signing in](WEB.md#signing-in)): it then opens on its own
sign-in screen, people create an account with an email, a password and an invite code you
give them, and you manage them on the Account page's People section or
with `job-pipeline users`. The tunnel stays as it is; only who checks the sign-in changes.

1. In `.env`, set `AUTH_PROVIDER=app` and `OWNER_EMAIL` (your own email). `CF_ACCESS_*` and
   `ALLOWED_EMAILS` are then not read. Leave `SIGN_UP` unset (invite codes are required).
   `SIGN_UP=open` is no longer supported. The compose default lends the server's AI to nobody.
   To opt in, set `JOB_PIPELINE_WEB_HOST_AI=1` for the owner or list accounts in
   `AI_ALLOWED_EMAILS` (`*` allows everyone signed in).
2. In Cloudflare Zero Trust, change the Access application's policy to **Bypass** for everyone
   (or delete the application), so Access no longer asks for a PIN in front of the page's own
   sign-in screen. The page ignores Access assertions in this mode.
3. Restart `app` and read its log: `docker compose logs app` prints a one-time link,
   `Owner setup: create you@example.com's account at .../signin#invite=...`. Open it on the
   public hostname, not the container's address, and create your account. Until you do, every
   restart prints a new link and the old one stops working.
4. Invite each person from **Account → People → Make an invite code** and send them the link
   yourself, or set a mail server and have the page email it (`SMTP_HOST` and the settings beside
   it in `.env.example`; see [Email](WEB.md#email)). **Reset password** makes a code for someone who forgot
   theirs; if you forget your own, `docker compose exec app job-pipeline users reset
   you@example.com` prints one.

The accounts are kept in `/data/profiles/users.db` on the volume (salted scrypt password hashes;
sessions and codes as hashes only), which the Apply agent's sandbox can't read. On the public
hostname the session cookie is `Secure`, `HttpOnly` and `SameSite=Strict`. Sign-in, sign-up and
reset tries are limited per email (5 failures in 15 minutes, kept in `users.db`) and per client
address (20 tries in 15 minutes, kept in the server's memory, so a restart forgets them), and at
most two password hashes run at once. With `APP_HOSTNAME` set the client's address is the
`CF-Connecting-IP` header Cloudflare adds; without it, the connection's own address, so a
made-up header changes nothing. In this mode the
sign-in page, `/signin.js`, `/app.css`, `/api/auth/options` and the sign-in, sign-up,
reset and forgotten-password actions answer without a session (`ui.PUBLIC_GETS` and `ui.PUBLIC_POSTS`); every other
route needs one, and a request with none gets 401 (a page is sent to `/signin`). To go back to
Access, set `AUTH_PROVIDER=cloudflare`, restore the Access policy and restart: the accounts' files
are untouched either way.

## Published image

Every merge to `main` builds the Dockerfile and publishes `ghcr.io/grffn9/job-pipeline:main`, plus
`:sha-<commit>` for that commit (`.github/workflows/image.yml`; pull requests build it without
publishing). A server can run that image instead of building its own, with a service like `app` in
`docker-compose.yml`. To roll back, pin it to an earlier `:sha-` tag.
