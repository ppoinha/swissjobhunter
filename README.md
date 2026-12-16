# 🇨🇭 Swiss Job Hunter — MCP server

An [MCP](https://modelcontextprotocol.io) server that lets Claude **search Swiss job
boards live, keep the results in a local database, and match them against your CV**.

Ask Claude things like:

> *"Find data engineering jobs in Zürich posted this week and rank them against my CV"* (with your CV attached)
>
> *"Which of the jobs you found need French? Drop those and show me the top 5 with links."*
>
> *"Tailor my CV for job 42 and draft a cover letter in German."*

Claude calls the server's tools to scrape the boards, fetch full job descriptions,
score them against your CV, and remember its own assessments. **No LLM API key is
needed**: the server does the scraping, storage and fast keyword matching, and Claude
does the reasoning.

> **This branch: multi-user server for a VPS.** Several people can share one
> server: each connects with their own token, and their CVs, jobs, scores and
> application statuses are kept apart under their own user id. See
> [Multiple users](#multiple-users) and the deploy guide
> [`deploy/vps/README.md`](deploy/vps/README.md).

Based on [Donvink/swiss-job-hunter](https://github.com/Donvink/swiss-job-hunter) (AGPL-3.0);
it uses the same job boards and scrapers.

---

## Contents

- [Quick start](#quick-start)
- [Connecting Claude](#connecting-claude)
- [Running it on another PC](#running-it-on-another-pc)
- [Multiple users](#multiple-users)
- [How to use it](#how-to-use-it)
- [Tools and prompts](#tools-and-prompts)
- [Job boards](#job-boards)
- [How CV matching works](#how-cv-matching-works)
- [Configuration](#configuration)
- [Data and persistence](#data-and-persistence)
- [Limits and considerations](#limits-and-considerations)
- [Development](#development)

---

## Quick start

Requirements: [Docker](https://docs.docker.com/get-docker/) (Docker Desktop on
Windows/macOS). There are two ways to get the image.

**Option A: prebuilt image (recommended).** The
[*Publish Docker Image*](.github/workflows/docker-publish.yml) workflow builds the
image for amd64 and arm64 on every push to `main` (tag `:latest`) and on every
release tag `v*` (tag `:v1.2.3`), and pushes it to the GitHub Container Registry.
It runs on GitHub-hosted runners, each architecture natively on its own
(`ubuntu-latest` for amd64, `ubuntu-24.04-arm` for arm64). The multi-user branch
is published as `:multiuser`. The first build takes around 10 minutes; later builds
reuse cached layers. Because the repository is private, the runs use your GitHub
Actions minutes. To run them on your own machine instead, change `runs-on` in
[`docker-publish.yml`](.github/workflows/docker-publish.yml) and
[`ci.yml`](.github/workflows/ci.yml) back to `self-hosted`.
It logs in with the workflow's own token. If the run stops at *Log in to GitHub
Container Registry* with `denied`, create a personal access token (classic) with
the `write:packages` scope and add it as the repository secret `GHCR_TOKEN`
(*Settings → Secrets and variables → Actions*); the workflow then uses it instead.

To pull it:

```bash
docker pull ghcr.io/ppoinha/swissjobhunter-mcp:latest
docker tag ghcr.io/ppoinha/swissjobhunter-mcp:latest swissjobhunter-mcp   # short name used below
```

To update later, run the same two commands again (or `docker compose pull` in HTTP
mode, then `docker compose up -d`).

**Pulling a private image.** New GHCR packages are private by default, and so is this
one while the repository is private. `docker pull` and `docker compose pull` then fail
with `error from registry: unauthorized` until the machine has logged in. Either make
the package public (GitHub → your profile → *Packages* → `swissjobhunter-mcp` →
*Package settings* → *Change visibility*), or log in once on every machine that pulls
it, with a personal access token (classic) that has only the `read:packages` scope:

```bash
docker login ghcr.io -u <github-user>   # paste the token when asked for the password
```

Docker stores the login, so this is a one-off per machine (repeat it if the token
expires or is revoked).

**Option B: build it yourself.**

```bash
git clone https://github.com/ppoinha/swissjobhunter.git
cd swissjobhunter
docker build -t swissjobhunter-mcp .
```

The image (~2 GB) includes Chromium for the two JavaScript-rendered boards.

**Platforms.** The image builds natively on **x86-64 (amd64)** and **64-bit ARM
(arm64 / aarch64)**: Apple Silicon Macs, Raspberry Pi 4/5 running a 64-bit OS
(Raspberry Pi OS 64-bit, Ubuntu), AWS Graviton and similar. `docker build` picks the
machine's architecture automatically. To build for the other one, e.g. an arm64
image on an x86 PC for a Raspberry Pi:

```bash
docker buildx build --platform linux/arm64 -t swissjobhunter-mcp:arm64 --load .
```

32-bit ARM (armv7, e.g. a Raspberry Pi on a 32-bit OS) is **not** supported:
Playwright ships no Chromium or Python wheels for it. On a Raspberry Pi, give the
container at least 1 GB of free RAM; headless Chromium is the heaviest part.

Check that it starts (it waits silently on stdin; `Ctrl+C` to quit):

```bash
docker run -i --rm -v swissjobhunter-data:/data swissjobhunter-mcp
```

Then connect a client as described below. The server runs in one of two modes:

| Mode | When | How the client reaches it |
|---|---|---|
| **stdio** (default) | Claude Desktop / Claude Code on the same machine | The client starts `docker run -i …` itself, one container per session |
| **streamable HTTP** | A long-running server, another PC on your network, or several clients | `docker compose up -d` → `http://<host>:8000/mcp` |

Both modes use the same named volume `swissjobhunter-data`, so jobs and CVs are shared.

---

## Connecting Claude

### Claude Desktop

Open *Settings → Developer → Edit Config* (`claude_desktop_config.json`) and add:

```json
{
  "mcpServers": {
    "swiss-job-hunter": {
      "command": "docker",
      "args": [
        "run", "-i", "--rm",
        "-v", "swissjobhunter-data:/data",
        "swissjobhunter-mcp"
      ]
    }
  }
}
```

Restart Claude Desktop. The tools appear under the 🔨 icon, and the prompts under **+ → Add from swiss-job-hunter**.

To pass settings, add `"-e", "DEFAULT_LOCATION=Basel",` (or
`"--env-file", "/absolute/path/to/.env",`) before `"swissjobhunter-mcp"`.

> `-i` is required: stdio transport talks over the container's stdin/stdout.

### Claude Code

```bash
# stdio: Claude Code starts the container
claude mcp add swiss-job-hunter -- docker run -i --rm -v swissjobhunter-data:/data swissjobhunter-mcp

# or, with the HTTP server running (docker compose up -d)
claude mcp add --transport http swiss-job-hunter http://localhost:8000/mcp
```

### HTTP server on this machine (docker compose)

[`docker-compose.yml`](docker-compose.yml) runs the prebuilt image as a long-running
HTTP server. Copy [`docker-compose.yml`](docker-compose.yml) and
[`.env.example`](.env.example) (renamed to `.env`) into a folder, or use the cloned
repo, then:

```bash
docker compose pull      # fetch / update ghcr.io/ppoinha/swissjobhunter-mcp:latest
docker compose up -d     # serves http://localhost:8000/mcp
```

By default the port is published on **127.0.0.1 only**. To use an image you built
yourself, set `SJH_IMAGE=swissjobhunter-mcp` in `.env`.

---

## Running it on another PC

You can run the server on another machine on your network, such as an always-on PC
reachable by its network name (for example `\\my-server`), and use it from Claude on your own PC. What changes:

- The server runs in **HTTP mode** on that PC (via docker compose), not per-session
  via `docker run -i`. Your jobs and CVs live in *that* PC's Docker volume.
- Your own PC needs **no Docker**. Claude connects over the network to
  `http://my-server:8000/mcp`.
- The port must be **reachable on the network**, and it must be **protected with a
  token**, because anyone on the network could otherwise read your saved CV.

### 1. On the server PC

1. Install Docker Desktop and enable *Settings → General → Start Docker Desktop when
   you sign in*, so the server comes back after a reboot (compose restarts the
   container automatically).
2. Create a folder (e.g. `C:\swissjobhunter`) containing
   [`docker-compose.yml`](docker-compose.yml) and a `.env` file:

   ```ini
   # .env
   MCP_BIND=0.0.0.0
   MCP_AUTH_TOKEN=<a long random string>
   ```

   (Or leave `MCP_AUTH_TOKEN` out and give each person their own token, see
   [Multiple users](#multiple-users).) Generate a token in PowerShell with
   `-join ((1..40) | % { [char[]]'abcdefghijkmnpqrstuvwxyz23456789' | Get-Random })`.
3. Start it:

   ```powershell
   cd C:\swissjobhunter
   docker compose pull
   docker compose up -d
   docker compose logs      # should end with "Uvicorn running on http://0.0.0.0:8000"
   ```

   If `docker compose pull` says `unauthorized`, the image is private: run
   `docker login ghcr.io -u <github-user>` first (see
   [Pulling a private image](#quick-start)).
4. Allow the port through Windows Firewall, for private networks only. Run this in
   an administrator PowerShell:

   ```powershell
   New-NetFirewallRule -DisplayName "Swiss Job Hunter MCP" -Direction Inbound `
     -Protocol TCP -LocalPort 8000 -Action Allow -Profile Private
   ```

   Also check that the network is set to *Private* (*Settings → Network & internet →
   your connection → Network profile type*).

### 2. On your PC (the client)

Check that the name resolves: `ping my-server`. If it doesn't, use the server's IP
address (`ipconfig` on the server PC) instead of `my-server` below. It is worth giving
that PC a fixed address (a DHCP reservation in your router).

**Claude Code** connects to HTTP servers directly:

```bash
claude mcp add --transport http swiss-job-hunter http://my-server:8000/mcp \
  --header "Authorization: Bearer <your token>"
```

**Claude Desktop**'s config file only launches local programs, so it connects
through [`mcp-remote`](https://www.npmjs.com/package/mcp-remote), a small bridge
that runs locally and forwards to the network server. It needs
[Node.js](https://nodejs.org) (LTS) installed on your PC. Replace the stdio entry
in `claude_desktop_config.json` with:

```json
{
  "mcpServers": {
    "swiss-job-hunter": {
      "command": "npx",
      "args": [
        "-y", "mcp-remote", "http://my-server:8000/mcp",
        "--allow-http",
        "--header", "Authorization:${AUTH_HEADER}"
      ],
      "env": { "AUTH_HEADER": "Bearer <your token>" }
    }
  }
}
```

- `--allow-http` is needed because the connection is plain HTTP inside your home
  network.
- The token goes in `env` because arguments containing spaces are unreliable on
  Windows.
- If Claude Desktop can't find `npx`, use `"command": "cmd"` with
  `"args": ["/c", "npx", "-y", "mcp-remote", …]`.

Claude Desktop's *Settings → Connectors → Add custom connector* screen is meant for
servers reachable from the internet over HTTPS, so use the bridge for a LAN-only
server like this.

**Checking the connection.** `curl.exe http://my-server:8000/mcp` from your PC should
answer `401 unauthorized`. That means the server is reachable and the token check
is working. A timeout means the firewall or the name is the problem.

**Updating the server.** On the server PC, in the folder with `docker-compose.yml`, run
`docker compose pull` and then `docker compose up -d`. Clients reconnect on their own,
or reconnect them by hand (in Claude Code: `/mcp`).

**Troubleshooting a rejected sign-in.** An error like *Dynamic Client Registration
rejected (HTTP 401) … Send 'Authorization: Bearer …'* means the client connected
without the `Authorization` header, so the server answered 401 and the client then
tried an OAuth sign-in the server doesn't offer. Nothing is wrong with the server:
check that the client's saved configuration includes the header
(`Authorization: Bearer <your token>`, the same value as `MCP_AUTH_TOKEN`) and
reconnect.

**Not on the network?** This setup only works at home. To reach it from outside,
put both machines on a private network such as [Tailscale](https://tailscale.com)
and use the tailnet name instead of `my-server`. Don't forward the port on your
router.

---

## Multiple users

In HTTP mode the server is multi-user. A person is a **user**, and each user has
one or more **API tokens**:

```bash
swissjobhunter-admin user add alice        # prints Alice's first token, once
swissjobhunter-admin token create alice    # another one, e.g. for a second device
swissjobhunter-admin token revoke <id>
```

(In Docker: `docker exec <container> swissjobhunter-admin …`.) Each person puts
their own token in their MCP client's `Authorization: Bearer …` header. With
`PUBLIC_URL` set, people can instead sign in from Claude's "Add custom
connector" dialog (Desktop, web, mobile) with a one-time invite code
(`swissjobhunter-admin user invite alice`); see
[`deploy/vps/README.md`](deploy/vps/README.md). Users then accept terms of use
and a privacy notice (`/terms`, `/privacy`; editable templates, not legal advice).
The server
maps the token to a user id on every request, and every tool reads and writes only
that user's data:

- **Jobs** are rows tagged with the user id. Two users who find the same vacancy get
  separate rows, each with their own status, scores and notes. A job id that belongs
  to someone else behaves like one that does not exist.
- **CVs** are files in `DATA_DIR/users/<user id>/cvs`, a folder per user.

So the server does keep personal data, per user: a CV saved with `save_cv` stays on
the server under that user and is used by later calls, rather than being sent along
with every call. Tokens are stored only as SHA-256 hashes.

`MCP_AUTH_TOKEN`, if set, still works and acts as the user `MCP_USER` ("default"),
so clients set up for the single-user server keep working. stdio mode has no tokens
and always acts as `MCP_USER`. A database from the single-user server is upgraded on
first start: its jobs and CVs go to the user `LEGACY_OWNER` ("default").

---

## How to use it

1. **Give Claude your CV.** Attach it to the conversation (PDF, Word, or pasted text)
   and ask Claude to save it. Claude extracts the text and calls `save_cv`. You can
   keep several profiles, e.g. `backend` and `data`, if you are searching in
   different directions with different CVs. You can also drop `.txt`, `.md` or `.pdf`
   files into your folder in the volume, `users/<your user id>/cvs/`, yourself.
2. **Search.** "Search for *platform engineer* and *SRE* jobs in Zürich." Claude
   calls `search_jobs`. Results are stored and deduplicated across boards.
3. **Match.** "Rank them against my CV." Claude calls `match_jobs_to_cv` with your
   key skills. That fetches missing job descriptions for the most promising jobs and
   returns a ranking with matched and missing skills and the spoken languages each
   job requires.
4. **Assess.** Claude reads the top jobs (`get_job_details`) and judges the actual
   fit: seniority, domain, languages, location and hard requirements. It records
   each verdict with `update_job`, so later you can ask "show my best matches"
   (`query_jobs` sorted by `fit_score`).
5. **Apply.** Use the `tailor_cv` and `cover_letter` prompts on a job, and mark it
   `applied` with `update_job`.

The **`find_jobs_for_my_cv`** prompt runs steps 2–4 in one go.

---

## Tools and prompts

### Tools

| Tool | What it does |
|---|---|
| `list_sources` | The supported boards, each with a note on coverage and quirks |
| `search_jobs` | Scrape boards live for 1–5 keywords + a location, then store and dedupe. Reports each source's status (`ok` / `failed` / `timed_out`). LinkedIn filters: posting age, experience level |
| `query_jobs` | Filter stored jobs (text, board, location, status, recency, scores) and sort them (newest, keyword score, fit score) |
| `get_job_details` | Full job descriptions, fetched from the board on demand; `requirements_only` trims them to the requirements and responsibilities sections. A vacancy the board reports as gone is marked `expired` |
| `save_cv` / `list_cvs` / `get_cv` | Manage named CV profiles |
| `match_jobs_to_cv` | Rank stored jobs against a CV by weighted skill overlap, fetching missing descriptions for the best candidates first |
| `update_job` | Record Claude's `fit_score` / `fit_notes`, or set the status (`shortlisted`, `applied`, `interviewing`, `offer`, `rejected`, `archived`) |

### Prompts

| Prompt | Arguments | Purpose |
|---|---|---|
| `find_jobs_for_my_cv` | `roles`, `location`, `cv_name` | Full search → match → assess workflow |
| `evaluate_fit` | `job_id`, `cv_name` | Recruiter-style fit assessment of one job, saved with `update_job` |
| `tailor_cv` | `job_id`, `cv_name` | Concrete CV rewrite suggestions for one job, ATS-oriented |
| `cover_letter` | `job_id`, `cv_name`, `language` (`en`/`de`/`fr`) | Personalised cover letter |

The prompts carry over the scoring, CV-tailoring and cover-letter instructions of the
original project, which used to call an LLM API. Claude now follows them directly.

---

## Job boards

The boards, URLs and parsing are those of the original project. Status as verified on
2026-09-29, updated 2026-10-14 (jobs.ch 2026-12-12):

| Board | Coverage | Method | Status |
|---|---|---|---|
| `jobs.ch` | Largest Swiss board | Search page's embedded app state (`__INIT__`) + result cards, with the old JSON-LD list as a fallback; description from the detail page | ✅ — fixed 2026-12-12, see below |
| `jobscout24.ch` | JobCloud, 2nd largest | Search page → JSON-LD on each detail page (full descriptions, slower) | ✅ — search URL fixed, see below |
| `jobup.ch` | French-speaking CH | Public search API; description from the detail page | ✅ — keyword parameter fixed; brief 403s after bursts |
| `züri.jobs` | Zürich aggregator | HTML listing; description from the detail page | ✅ |
| `linkedin.com` | LinkedIn guest search | Guest HTML API; description via the guest posting API | ✅ — a 429 rate limit is waited out (Retry-After, else 15 s then 30 s) before the source is reported failed |
| `michael-page.ch` | Recruiter, senior roles | Server-rendered listing (client company hidden) | ✅ — keyword parameter fixed; a search with no matches answers 404, now reported as 0 jobs |
| `swissdevjobs.ch` | IT jobs with salaries | The site's job-list JSON API, filtered locally; description via headless Chromium | ✅ search (switched from headless Chromium, which returned 0 results); detail pages may hit a Cloudflare challenge |
| `efinancialcareers.ch` | Finance / banking | Headless Chromium | ⚠️ The site showed a maintenance page during verification, so this scraper is unverified |
| `indeed.ch` | Indeed CH | RSS feed | ❌ Indeed withdrew the feed (HTTP 404 on every query). Not searched unless named |

A failing board is always reported as **failed** with its error, never as "0 jobs".

**jobs.ch (December 2026).** jobs.ch removed the JSON-LD `JobPosting` list from its
search pages, so every search failed with *no JobPosting ItemList in search page*.
The results are still embedded in the page's inline `__INIT__` app state
(`vacancy.results.main.results`): id, title, company, place, workload and the exact
publication time. The scraper now reads that first, takes place and workload from the
visible result cards when present, and keeps the JSON-LD reader as a fallback. A page
with neither is still reported as a broken board.

A location of "Switzerland" (or Schweiz, Suisse, Svizzera, CH) searches the whole
country: it is not sent to the boards as a place, because jobs.ch and others treat it
as an unknown town and return nothing (jobs.ch: 0 "SAP HCM" jobs "in Switzerland",
48 without a location).
Claude is instructed to tell you which boards failed.

**Fixes made while building this server.** Three boards had changed their search
parameters, so the original scrapers were silently returning *unfiltered* job lists
(a "python developer" search returned psychologists and sales roles):

- **JobScout24** ignores `?q=`/`?where=`. It now uses the site's path form
  `/en/jobs-in-<city>/<keyword>/`, falls back to all of Switzerland for unknown cities,
  and paginates with `?p=N` (the old next-page check never matched, so it never went
  past page 1).
- **jobup.ch**: the API's keyword parameter is `query`, not `term`.
- **Michael Page**: the search form parameter is `search`, not `keywords`.

The live test suite (`pytest -m live`) checks that results are *relevant* to the
keyword, so this kind of breakage is caught next time.

---

## How CV matching works

`match_jobs_to_cv` is a fast, deterministic **pre-filter**, not the final judgement:

1. The CV and each job description are scanned for the same skill vocabulary: about
   160 built-in terms with synonyms, spanning software, data/ML, cloud, security,
   engineering, finance, business, degrees, and **German / French / Italian /
   English**.
2. Claude passes the CV's key skills as `skills` with weights (2.0 core, 1.5 solid,
   1.0 supporting). These are added to the vocabulary or re-weight existing terms.
3. **score = weighted share of the job's skills that the CV also has.** The response
   lists the matched and missing skills and the languages the job requires.
4. Jobs without a description yet (most boards only show it on the detail page) are
   scored on the title and flagged `scored_on: "title"`. The best of these get their
   descriptions fetched and are re-scored (`max_fetch`, default 15). Only
   description-based scores are stored.

Claude then reads the top jobs in full and gives its own assessment (`fit_score`),
which is what you should rely on.

---

## Configuration

All settings are environment variables and all are optional. See [`.env.example`](.env.example).

| Variable | Default | Meaning |
|---|---|---|
| `DEFAULT_LOCATION` | `Zürich` | Location used when a search names none (empty = all of Switzerland) |
| `SEARCH_TIME_BUDGET_SECONDS` | `50` | Wall-clock budget per search / fetch call; see below |
| `SCRAPER_MAX_PAGES` | `10` | Cap on pages per source |
| `SCRAPER_DELAY_MIN` / `_MAX` | `1.5` / `4.0` | Random pause between requests to a board |
| `PLAYWRIGHT_HEADLESS` | `true` | Headless Chromium for the JavaScript-rendered boards |
| `LINKEDIN_COOKIE` | *(empty)* | Optional `li_at` cookie for more LinkedIn results (treat it as a password) |
| `DATA_DIR` | `/data` (image) | Where the database and CVs live |
| `DATABASE_URL` | *(sqlite in `DATA_DIR`)* | Any SQLAlchemy URL |
| `MCP_TRANSPORT` | `stdio` | `stdio` or `streamable-http` |
| `MCP_HOST` / `MCP_PORT` | `0.0.0.0` / `8000` (image) | HTTP listen address inside the container |
| `MCP_AUTH_TOKEN` | *(empty)* | HTTP mode always needs a per-user token (see [Multiple users](#multiple-users)); this optional legacy shared token also works and acts as `MCP_USER` |
| `PUBLIC_URL` | *(empty)* | Public `https://…` address; enables OAuth sign-in with invite codes for Claude's "Add custom connector" |
| `TERMS_VERSION` | `1` | With `PUBLIC_URL`: version of the terms users must accept; raise it after changing the texts, empty turns acceptance off |
| `OPERATOR_NAME` / `OPERATOR_CONTACT` / `OPERATOR_JURISDICTION` | placeholders / `Switzerland` | Filled into the terms and privacy templates |
| `LEGAL_DIR` | *(empty)* | Folder with your own `terms.html` / `privacy.html` instead of the bundled templates |
| `MCP_USER` | `default` | The user stdio mode and `MCP_AUTH_TOKEN` act as |
| `LEGACY_OWNER` | `default` | Upgrading from the single-user server: who gets the existing jobs and CVs |
| `MCP_BIND` | `127.0.0.1` | *docker compose only:* host interface for the port; `0.0.0.0` = your whole network |
| `MCP_PUBLISHED_PORT` | `8000` | *docker compose only:* host port |
| `SJH_IMAGE` | `ghcr.io/ppoinha/swissjobhunter-mcp:latest` | *docker compose only:* image to run |
| `LOG_LEVEL` | `INFO` | Logs go to stderr (`docker logs` in HTTP mode) |

**Time budget.** MCP clients abort tool calls that take too long (the MCP SDKs'
default request timeout is 60 s). Every search therefore runs under
`SEARCH_TIME_BUDGET_SECONDS`: boards still running when it expires are stopped and
reported as `timed_out`, and everything they already returned is kept. JobScout24 is
the slowest because it fetches every detail page. If your client allows longer calls
(e.g. Claude Code with `MCP_TOOL_TIMEOUT`), raise the budget, or pass
`time_budget_seconds` per call.

---

## Data and persistence

Everything lives in the `/data` volume:

```
/data/swissjobhunter.db                 SQLite: users, token hashes, and each user's jobs,
                                        scores, statuses and Claude's assessments
/data/users/<user id>/cvs/<name>.txt    each user's saved CV profiles (.md and .pdf are read too)
```

CVs left in the single-user layout (`/data/cvs/`) are moved to the `LEGACY_OWNER`
user's folder on start.

**Coming from the old web-app version?** Its `data/jobs.db` is not reused (the schema
changed), and it is left untouched. To keep your CVs, copy `data/cv.txt` to
`cvs/default.txt`, and each `data/cv_<direction>.txt` to `cvs/<direction>.txt`
(the server then moves them to the `LEGACY_OWNER` user's folder).

```bash
# back up
docker run --rm -v swissjobhunter-data:/data -v "$PWD":/backup alpine \
  tar czf /backup/swissjobhunter-backup.tgz -C /data .
# start fresh
docker volume rm swissjobhunter-data
```

To use a host folder instead of a named volume, replace
`-v swissjobhunter-data:/data` with `-v /path/on/host:/data`. The container runs as
UID 1000, so that folder must be writable by UID 1000.

---

## Limits and considerations

- **Scraping is fragile by nature.** Boards change their markup and parameters
  without notice (three had when this server was built, and jobs.ch changed its page
  again in December 2026). Run `pytest -m live` or the *Scraper Health Check*
  workflow to find out quickly.
- **Rate limits and anti-bot measures.** jobs.ch, JobScout24 and jobup.ch (all
  JobCloud) briefly answer HTTP 403 after bursts of requests. Keep the polite delays
  and avoid very large searches. Cloudflare blocks Indeed and headless-browser access
  to swissdevjobs.ch, especially from cloud or data-centre IPs.
- **Terms of service.** Automated access may conflict with some boards' terms
  (notably LinkedIn and Indeed). Use it for personal job searching, at a modest pace.
- **Deduplication is exact** (normalised title + company + location). The same job
  listed under slightly different company names on two boards (e.g. "Zühlke
  Engineering AG" vs "Zühlke Group") is kept twice. The original project's
  embedding-based semantic dedup was dropped: it pulled in PyTorch (several GB) for a
  small gain, and Claude can spot such duplicates itself.
- **HTTP mode always needs a token.** Requests without a valid per-user token (or
  `MCP_AUTH_TOKEN`) get 401. Over plain HTTP the token travels unencrypted, which is
  fine inside your home network but not across the internet: on a public server put
  it behind HTTPS (see [`deploy/vps/README.md`](deploy/vps/README.md)), and
  never forward the port on your router.
- **Privacy.** Your CV stays in the server's volume, in your user's folder (on a
  shared server, whoever administers it can read it). It reaches Claude only when a tool
  returns it, as with anything else you share in the conversation.
- **Licence.** AGPL-3.0, inherited from the original project. If you run a modified
  version as a network service for others (HTTP mode), you must offer them its
  source code.

---

## Development

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
playwright install chromium

pytest                 # offline tests (scrapers against fixtures, MCP tools end to end)
pytest -m live         # hits the real boards: checks results are returned *and* relevant
ruff check .

# run the server locally
DATA_DIR=./data python -m swissjobhunter                                   # stdio
MCP_TRANSPORT=streamable-http DATA_DIR=./data python -m swissjobhunter     # http://127.0.0.1:8000/mcp
```

The [MCP Inspector](https://github.com/modelcontextprotocol/inspector) is handy for
trying the tools by hand:
`npx @modelcontextprotocol/inspector docker run -i --rm -v swissjobhunter-data:/data swissjobhunter-mcp`.

### Continuous integration

[`ci.yml`](.github/workflows/ci.yml) runs on every push to `main` and every pull
request, on **GitHub-hosted runners**. It lints and runs the offline tests inside
`python:3.11-slim` and `python:3.12-slim` containers, builds the Docker image, and,
from inside the image, checks that the server answers an MCP handshake over stdio
and that the bundled Chromium starts.

Everything runs in Linux containers, and each step is a single plain `docker`
command (the container-side logic lives in [`ci/`](ci)). The workflows run on
GitHub-hosted `ubuntu-latest` runners. If you switch them to a **self-hosted** runner,
the same steps also work on a Windows runner (PowerShell, Docker Desktop with Linux
containers) or a Linux/macOS one (bash), on amd64 or arm64, and test the runner's own
architecture. A self-hosted runner needs:

- Docker, usable by the runner's user (Docker Desktop on Windows/macOS)
- Outbound HTTPS to GitHub, PyPI, Docker Hub and the Playwright CDN

No Python is needed on the runner itself. `.gitattributes` keeps LF line endings on
Windows checkouts, which the container scripts need.

Pull requests from forks are skipped. (Keep that if you move back to a self-hosted
runner, so outside code never runs on your machine.)
The live board checks ([`scraper-health.yml`](.github/workflows/scraper-health.yml))
stay manual.

The image build installs `libatomic1` before `playwright install --with-deps`:
Playwright's bundled Node needs it, and a build without cached layers (as on a fresh
GitHub-hosted runner) fails with exit code 127 without it.

### Layout

```
swissjobhunter/
  __main__.py     entry point (transport selection, logging to stderr)
  server.py       MCP tools, prompts and server instructions
  pipeline.py     runs scrapers under a time budget; fetches descriptions
  matching.py     skill vocabulary, weighted scoring, JD requirements extraction
  cv.py           named CV profiles (txt / md / pdf)
  db.py           SQLAlchemy models, sessions, cross-board dedup
  config.py       settings from environment variables
  scrapers/       one module per job board + the shared BaseScraper
tests/            offline tests + live board checks (pytest -m live)
```

### Adding a job board

1. Create `swissjobhunter/scrapers/<board>.py` with a `BaseScraper` subclass that
   implements `scrape(keyword, location, max_pages)` and yields `ScrapedJob`s. Use
   `self._fetch()` for polite, retrying HTTP. If the board lists jobs without
   descriptions, add `fetch_full_description(key)`, which returns
   `(description, canonical_url)`, `()` when the vacancy is gone, or `None` on
   failure.
2. Register it in `swissjobhunter/scrapers/__init__.py` and describe it in
   `SOURCE_INFO` in `pipeline.py`.
3. Add an offline test with a fixture page in `tests/test_scrapers.py` and a case in
   `tests/test_live.py`.

## License

[AGPL-3.0](LICENSE). Scrapers and original concept by Leo Zhong ([Donvink/swiss-job-hunter](https://github.com/Donvink/swiss-job-hunter)).

**Modification notice.** This is a modified version of the original project. Modified in 2026 by ppoinha: Dockerised MCP server, token-protected HTTP mode, CI and image publishing, and scraper fixes (including jobs.ch). See the git history for the individual changes.
