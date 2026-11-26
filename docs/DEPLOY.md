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
   Access returns the same JWT the app verifies.

Set the team issuer to `https://your-team.cloudflareaccess.com`, put every allowed email in both the
Access policy and `ALLOWED_EMAILS`, and start it:

```sh
docker compose up -d
docker compose logs -f app
docker compose logs -f cloudflared
```

The named `app-data` volume holds every account's files. Each allowed email is its own account
with its own job database, prefs, survey, packets and run logs in `/data/profiles/<account>/`.
The owner's account uses `/data/jobs.db` and `/data/applications` instead.

To change membership, update both the Access policy and `ALLOWED_EMAILS`, then restart `app`.
With more than one email, also set in `.env`:

- `JOB_PIPELINE_OWNER`: your own email, so your account keeps the server's database
  (`/data/jobs.db`). With one allowed email it is that one; with several and none named,
  nobody's account uses it and the server says so when it starts.
- `AI_ALLOWED_EMAILS`: who may use the server's claude or copilot login for Apply, scan's
  classifier and the survey's drafts (comma-separated, or `*`). Unset, it is the owner alone,
  so an invited friend never spends your AI plan unless you list them. Everyone else scans with
  the regex prefilter only and can't start Apply.

Packets download from the page (**Open**); nothing opens on the server.
If the tunnel token leaks, rotate it in the Cloudflare tunnel dashboard, replace it in `.env`, and
restart `cloudflared`.

Check the lock-down with a private browser (it should show Access sign-in), an unlisted email
(it should be refused), and `curl` to the host public IP on port 8737 (it should fail). A direct
container request with no JWT or a forged JWT gets HTTP 403. There are no exempt routes.
