# Deploying on a VPS behind an existing Caddy (multi-user)

Replace `jobs.example.com` with your own domain throughout.

This branch runs the MCP server at **https://jobs.example.com/mcp**, behind the
VPS's existing Caddy, for several people at once. Each person has their own
token, and their CVs, jobs, scores, notes and application statuses are stored
under their own user id on the server.

```
Claude (Alice) ──HTTPS + Bearer sjh_…A──┐
                                        ├─► Caddy (jobs.example.com) ─► swissjobhunter-mcp:8000 ─► job boards
Claude (Bob)   ──HTTPS + Bearer sjh_…B──┘        shared Docker network        /data: SQLite + users/<id>/cvs
```

## 1. DNS

Add an **A record** `jobs` → the VPS's IPv4 address in your domain's DNS zone
(and an **AAAA record** → its IPv6 address if the other sites have one). Caddy
gets the TLS certificate on its own once the name resolves to the VPS.

## 2. Copy two files to the VPS

No checkout is needed. GitHub Actions builds this branch's image on its own
runners and publishes it as `ghcr.io/ppoinha/swissjobhunter-mcp:multiuser`
(amd64 and arm64, each built natively, so it runs on x86 and ARM servers). `:latest` stays `main`'s
single-user build.

```bash
mkdir -p ~/swissjobhunter && cd ~/swissjobhunter
# from this folder of the repository:
#   docker-compose.yml  → docker-compose.yml
#   env.example         → .env   (then edit it)
```

In `.env`, set `CADDY_NETWORK` to the Docker network your Caddy container is
on. Find it with:

```bash
docker inspect <caddy container> -f '{{json .NetworkSettings.Networks}}'
```

It is the network that Caddy shares with the other containers it proxies to. Leave `MCP_AUTH_TOKEN` empty: every user gets their own token.

## 3. Pull and start

If the GHCR package is private, log in to GHCR once with a personal access
token (classic) that has only `read:packages`; for a public package skip
`docker login`:

```bash
docker login ghcr.io -u <github-user>
docker compose pull
docker compose up -d
docker compose ps                   # health: healthy after ~20 s
docker compose logs --tail 20
```

No port is published on the host: `docker compose ps` shows none, and the
server is only reachable through Caddy.

## 4. Add the site to Caddy

Append [`Caddyfile.example`](Caddyfile.example) to the VPS's Caddyfile and reload
Caddy:

```bash
docker exec <caddy container> caddy reload --config /etc/caddy/Caddyfile
```

It differs from the other sites in two ways: no `encode gzip zstd`, and
`flush_interval -1`, because MCP streams replies as server-sent events. It
only lets `/mcp`, `/healthz` and the OAuth sign-in paths (`/.well-known/…`,
`/authorize`, `/token`, `/register`, `/revoke`, `/login`) through.

Check from anywhere:

```bash
curl https://jobs.example.com/healthz                 # ok
curl -i -X POST https://jobs.example.com/mcp          # 401 unauthorized: the token check works
```

## 5. Create users: invite codes or tokens

There are two ways for a person to connect, and they can be mixed:

| | Invite code (OAuth sign-in) | Token (`sjh_…`) |
|---|---|---|
| Works in | Claude Desktop, claude.ai web and mobile ("Add custom connector") | Claude Code, Claude Desktop via `mcp-remote`, any client that can send a header |
| The user gets | a one-time code, entered once on the sign-in page | a long-lived token to paste into a config |
| Needs | `PUBLIC_URL` set in `.env` (e.g. `https://jobs.example.com`) | nothing extra |

**Invite code** (set `PUBLIC_URL=https://jobs.example.com` in `.env` and
`docker compose up -d` first):

```bash
docker exec swissjobhunter-mcp swissjobhunter-admin user invite alice
```

creates the user if needed and prints a code like `ABCD-EFGH-JKLM-NPQR`, valid
once for 7 days (`--days N` to change). Alice adds the connector in Claude,
signs in with the code, and Claude keeps her signed in (access tokens last an
hour and are refreshed automatically for up to 90 days of inactivity). For a
new device or after `user signout`, give her a new invite.

If a code is refused, `user invites alice` shows each of her invites as
`valid`, `used` or `expired` (times in UTC), and the server log says why it
refused one (`docker compose logs | grep -i invite`). A code is used up the
moment the sign-in page accepts it: if Claude then fails to finish connecting,
the code is gone and she needs a new one. Codes ignore case and dashes and
never contain 0, O, 1 or I.

**Token:**

```bash
docker exec swissjobhunter-mcp swissjobhunter-admin user add alice
```

prints Alice's token (`sjh_…`) **once**. Send it to her privately. Other
commands:

```bash
docker exec swissjobhunter-mcp swissjobhunter-admin user list
docker exec swissjobhunter-mcp swissjobhunter-admin token create alice --label phone
docker exec swissjobhunter-mcp swissjobhunter-admin token list
docker exec swissjobhunter-mcp swissjobhunter-admin token revoke 3
docker exec swissjobhunter-mcp swissjobhunter-admin user signout alice   # ends all her OAuth sign-ins
docker exec swissjobhunter-mcp swissjobhunter-admin user disable alice   # blocks all her tokens and sign-ins, keeps data
docker exec swissjobhunter-mcp swissjobhunter-admin user delete alice --yes  # removes her jobs, tokens and CVs
```

## 6. Bring over your existing data (optional)

On the machine that runs the single-user server now:

```bash
docker run --rm -v swissjobhunter-data:/data -v "$PWD":/backup alpine \
  tar czf /backup/sjh-data.tgz -C /data .
scp sjh-data.tgz <user>@<your-server>:~/
```

On the VPS, **before** the first `up` (or after `docker compose down`):

```bash
docker volume create swissjobhunter-data
docker run --rm -v swissjobhunter-data:/data -v ~/:/backup alpine \
  sh -c 'tar xzf /backup/sjh-data.tgz -C /data && chown -R 1000:1000 /data'
docker compose up -d
```

On its first start the server upgrades the database: every existing job and
CV is given to the user `LEGACY_OWNER`. Then create your token with
`swissjobhunter-admin token create alice`. (If you skipped `LEGACY_OWNER`, the
owner is called `default`: `swissjobhunter-admin user rename default alice`.)

## 7. Connect Claude

**With an invite code** (Claude Desktop, claude.ai web; mobile apps use the
connectors added on the web):

1. In Claude, open *Settings → Connectors* (or claude.ai/customize/connectors),
   click *Add* → *Add custom connector*.
2. Name: `Swiss Job Hunter`; URL: `https://jobs.example.com/mcp`. Keep the
   sign-in method on OAuth with automatic registration. Click *Add*, then
   *Connect*.
3. A sign-in page opens: paste the invite code, click *Sign in*. Done.

On Team and Enterprise plans only owners can add custom connectors; members
then connect to it.

**With a token** — each person uses their own.

**Claude Code:**

```bash
claude mcp add --transport http swiss-job-hunter https://jobs.example.com/mcp \
  --header "Authorization: Bearer sjh_…"
```

**Claude Desktop** (needs Node.js), in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "swiss-job-hunter": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "https://jobs.example.com/mcp",
               "--header", "Authorization:${AUTH_HEADER}"],
      "env": { "AUTH_HEADER": "Bearer sjh_…" }
    }
  }
}
```

### How the sign-in works, and adding Google later

With `PUBLIC_URL` set, the server is an OAuth 2.1 authorization server for its
own `/mcp` endpoint: protected-resource and authorization-server metadata,
dynamic client registration, `/authorize` with PKCE, `/token` (authorization
code and refresh token, rotated on every refresh), `/revoke`, and a `401` with
`WWW-Authenticate: Bearer resource_metadata=…` on `/mcp`. `/authorize` sends
the user to `/login`, where each configured sign-in method shows its form.
Today that is the invite code. A Google sign-in would be a second method on
that page (`LoginMethod` in `swissjobhunter/oauth.py`): a "Sign in with
Google" button, Google's callback mapping the verified account to a user,
then the same `complete_login()`. Tokens, storage and per-user data stay as
they are. Not built yet.

## 8. Find out which job boards block the VPS

Job boards often treat data-centre addresses differently from home
connections. Probe every board once from the server itself:

```bash
docker exec swissjobhunter-mcp swissjobhunter-admin probe-sources
docker exec swissjobhunter-mcp swissjobhunter-admin probe-sources --keyword "data engineer" --location Basel
```

Each line says `ok`, `empty`, `timed_out` or `failed` with the reason (e.g.
`HTTP 403`). Our guesses, to check against the real result:

| Board | Expectation from a data-centre IP |
|---|---|
| swissdevjobs.ch | Likely blocked: behind Cloudflare bot protection |
| linkedin.com | Likely throttled (HTTP 429) or redirected to sign-in; it is strict with data-centre IPs |
| indeed.ch | Fails anyway: the RSS feed is gone (404) and the site is behind Cloudflare |
| efinancialcareers.ch | Uncertain: uses a headless browser, which bot protection may spot |
| jobs.ch, jobscout24.ch, jobup.ch, züri.jobs, michael-page.ch | Probably fine, but unverified |

Run it a few times over a day or two: blocks are sometimes rate-based and
only show up under use. If a board important to you stays blocked, the plan
B is a small "home fetcher" that scrapes those boards from a home internet
connection and hands the results to this server. The scrapers already sit
behind one registry (`SCRAPER_REGISTRY`), so a remote stand-in for a board
can be added there later without touching the tools or the per-user storage.

## Updating

Every push to this branch publishes a new `:multiuser` image (about 10
minutes; see the repository's *Actions* tab). Then, on the VPS:

```bash
cd ~/swissjobhunter
docker compose pull
docker compose up -d
```

Every update leaves the previous image (about 2 GB) behind. Clean up after
updating, and keep a few GB free for the next pull:

```bash
docker image prune -a      # removes images no container uses
df -h /                    # check free space
```

If the disk fills up, the server stops at start with "Only N MB free on the
disk" (older images: SQLite's `disk I/O error`). Free space, then
`docker compose up -d` again.

Each build is also tagged `:multiuser-<run number>`; set
`SJH_IMAGE=ghcr.io/ppoinha/swissjobhunter-mcp:multiuser-<n>` in `.env` to pin
or roll back to one.

## Terms and privacy notice

With `PUBLIC_URL` set, the sign-in page has a required "I agree to the Terms of
use and the Privacy notice" checkbox, and the server serves `/terms` and
`/privacy`. The version each user accepted, and when, is stored on the user.

- **They are templates, not legal advice.** Read them, adapt them to what you
  actually do, and have them checked for your situation (the Swiss FADP, and
  the GDPR if you serve people in the EU) before relying on them.
- Your details come from `.env`: `OPERATOR_NAME`, `OPERATOR_CONTACT` (an
  address people can write to about their data) and `OPERATOR_JURISDICTION`.
  Nothing personal needs to go into the repository.
- To change the texts, copy `swissjobhunter/legal_texts/terms.html` and
  `privacy.html` into a folder in the data volume (e.g. `/data/legal`), edit
  them, and set `LEGAL_DIR=/data/legal`. The same `$operator_name`-style
  placeholders work there.
- After any change, raise `TERMS_VERSION` (e.g. `2`) and restart. Signed-in
  users keep their connection, but their next tool call answers with a
  one-time link to `/terms/accept`; Claude shows it, they accept, and carry on.
  Users with `sjh_` tokens get the same link on their first call.
- `TERMS_VERSION=` (empty) turns acceptance off.
- `swissjobhunter-admin user list` shows who accepted which version.

## Privacy notes

- CVs, notes and statuses of every user are stored **unencrypted** on the VPS
  (`/data` volume). Anyone with root on the VPS, or with access to its
  backups, can read them. Tell your users so.
- Tokens are stored only as SHA-256 hashes; a database leak does not reveal
  them. A lost token is revoked and replaced, never recovered.
- Caddy does not log `Authorization` headers by default; keep it that way.
- `user delete … --yes` removes a person's data entirely (jobs, tokens, CV
  files). Backups you make of the volume still hold it until they expire.
