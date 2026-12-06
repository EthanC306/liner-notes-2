# Liner Notes

A Spotify listening-stats site that reads like a music autobiography. Upload your Spotify
data export and get your **eras**, the artists you **ghosted**, songs you **skip but never
remove**, **dead weight** in your playlists, **count vs. love**, decades, genres, a listening
clock, friend **compatibility**, a **local scene** map, and recommendations.

See [PLAN.md](PLAN.md) for the design decisions and risks.

## Run it

### With Docker (recommended)

You need [Docker Desktop](https://www.docker.com/products/docker-desktop/) (or Docker Engine) and git.

```bash
git clone https://github.com/EthanC306/liner-notes-2.git
cd liner-notes-2
docker compose up --build
```

Open **http://localhost:8000**, sign up, and upload your Spotify export. Stop it with `Ctrl+C`; your
data is kept in a Docker volume (`docker compose down -v` wipes it).

Prefer not to clone? Run a released image directly:

```bash
docker run -p 127.0.0.1:8000:8000 -e PUBLIC_URL=http://localhost:8000 ghcr.io/ethanc306/liner-notes-2:latest
```

The image runs in production mode as an unprivileged user, so it needs `PUBLIC_URL` (the address people
use) and refuses to start without it. To turn on optional features (Last.fm, Spotify login, Claude, email),
copy `.env.example` to `.env`, fill in what you need, and restart.

### Without Docker (for development)

Needs Python 3.12+.

```bash
python3 -m venv .venv && .venv/bin/pip install --require-hashes -r requirements-dev.txt
.venv/bin/python scripts/make_sample_export.py --seed-db   # sample data
.venv/bin/python scripts/make_sample_export.py --friend    # someone to compare with
cd backend && ../.venv/bin/uvicorn main:app --reload
```

Or the short version: `make setup` once, then `make`.

## Using real data

1. Request your export at spotify.com → Account → Privacy settings ("Account data" and/or
   "Extended streaming history").
2. Upload the zip. Without an account it starts a guest profile; sign up (before or after) to keep it and
   to merge in more data later. Give a friend your **share code** (on the You page) to compare tastes;
   it shows them nothing else and you can replace it any time.

This gets around Spotify's 5-user Development Mode cap, since no Spotify login is involved.

## Deploying it

* Put it behind an HTTPS reverse proxy, set `APP_ENV=production` (the image's default),
  `PUBLIC_URL=https://<your domain>` and `FORWARDED_ALLOW_IPS=<the proxy's address>`.
* More than one server process (`WEB_CONCURRENCY`) or container: use Postgres (`DATABASE_URL`).
  Rate limits are kept per process, so each process allows the full limit; login lockout is in the database.
* Email for password resets: `SMTP_HOST`, `SMTP_FROM` and credentials (TLS, certificate checked).
* Schema changes are applied at startup by migrations (Alembic), under a lock, so several instances can start
  at once. SQLite databases are backed up first; delete the `.bak` once the upgrade is verified.
* Production refuses unsafe settings at startup (`SPOTIFY_FAKE`, `CLAUDE_LOCAL`, reset links in the log,
  plain-HTTP URLs, unencrypted SMTP to another machine) and says which and why.

All the settings, with their defaults, are in [`.env.example`](.env.example). See also [SECURITY.md](SECURITY.md).

## Configuration (environment variables)

The ones you're most likely to set (the full list is in [`.env.example`](.env.example)):

| Variable | Default | Purpose |
|---|---|---|
| `APP_ENV` | `development` (`production` in the image) | Production: HTTPS-only cookies, HSTS, strict checks |
| `PUBLIC_URL` | none | The site's address; required in production. Reset-email links are built from it |
| `DATABASE_URL` | SQLite file in `backend/` | e.g. `postgresql+psycopg://liner:<password>@db:5432/linernotes` (`docker compose --profile postgres up` starts one; set `POSTGRES_PASSWORD` in `.env`) |
| `LASTFM_API_KEY` | none | Genres, similar artists, top tracks ([get a free key](https://www.last.fm/api/account/create)) |
| `ANTHROPIC_API_KEY` | none | Claude: the "Ask your data" chat (Haiku 5.5) and AI notes for Discover, Mixtape and the summary (Sonnet 5.5). Without it those fall back to plain text and the chat is off. |
| `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` | none | Quick setup ("Connect Spotify"). From the [Spotify developer dashboard](https://developer.spotify.com/dashboard). Development Mode allows 5 users, each added in the dashboard, and the app owner needs Premium |
| `SPOTIFY_REDIRECT_URI` | none | Must exactly match a redirect URI registered in the dashboard. Spotify rejects `localhost`, so locally open the site at `http://127.0.0.1:8000` and register `http://127.0.0.1:8000/api/spotify/callback` |
| `SPOTIFY_FAKE` | off | `1` makes "Connect Spotify" skip the real login and use built-in sample data (`make run-fake-spotify`). Refused in production |
| `SMTP_HOST`, `SMTP_FROM`, ... | none | Email for reset links. In development, without it, links are printed to the server log |

Without Last.fm, real uploads won't have genres, recommendations, or the genre half of eras (the demo
has its metadata seeded). Without `ANTHROPIC_API_KEY`, the summary uses a template, recommendations show
similarity reasons instead of AI-written explanations, and the "Ask your data" chat is off.

## Tests

```bash
make test           # unit, API, security, migration and concurrency tests on SQLite, plus the JS tests (Node)
make test-postgres  # the same on a throwaway local Postgres (no Docker needed)
make stress         # load and concurrency against a real 3-worker server
make e2e            # the real page in Chromium (first: .venv/bin/playwright install chromium)
make check          # ruff, bandit, pip-audit
```

Highlights: Hypothesis fuzzing of the upload parser and validators, a seeded fuzz and an XSS corpus for the
page's Markdown renderer, every API route checked for access control, migrations tested on both databases
(including concurrent starts and a failed migration rolling back), races released by a barrier (uploads, erasure,
reset links, shared caches, per-profile caps), and a production-mode server checked from outside (cookies, HSTS,
CSRF, host allowlist, body limits, and logs that hold no secrets).

## Releases

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs lint, security lint and a dependency audit,
the whole test suite on SQLite and Postgres, the load and browser tests, and builds and smoke-tests the
locked-down Docker image, on every push to `main` and every pull request. CodeQL scans the code weekly and on
every change; Dependabot proposes dependency, action and base-image updates.

To publish a version, tag it and push the tag:

```bash
git tag v1.0.0
git push origin v1.0.0
```

[`release.yml`](.github/workflows/release.yml) then runs the tests, pushes the image to
`ghcr.io/ethanc306/liner-notes-2` as `1.0.0`, `1.0` and `latest` with a build-provenance attestation and an
SBOM, and creates a GitHub Release with generated notes. Use [semantic versioning](https://semver.org): bump
the patch for fixes, the minor for new features.

## Layout

```
backend/   main.py (API routes)  auth.py sessions.py security.py (accounts, sessions, hashing)
           spotify.py (OAuth + API)  chat.py llm.py (Claude)  stats.py parser.py enrich.py recommend.py
           db.py (models)  migrate.py + migrations/ (Alembic)  middleware.py ratelimit.py validation.py
           maintenance.py (retention)  mailer.py  config.py (settings, checked at startup)
frontend/  index.html  styles.css  lib.js (escaping, Markdown)  app.js  vendor/ (pinned, hash-checked)
scripts/   make_sample_export.py  with_postgres.py
tests/     pytest suites (see Tests), frontend/ (node --test)
requirements*.in  (what we depend on)  requirements*.txt (the hash-pinned locks)
Dockerfile, docker-compose.yml, docker-entrypoint.sh, .env.example, SECURITY.md
.github/   workflows/ (ci, release, codeql)  dependabot.yml
```

## Rediscovery Mixtape

The **Mixtape** tab builds a tape of songs you loved but stopped playing, ordered as a walk through your
eras with a liner note for each one. Use the sliders to set the length and how long a song has to be gone. **Save**
gives you a public link (`/?mixtape=...`) that shows only the tracklist. **Copy to Spotify** works like the
fix-it exports below.

## Fix-it actions

The Clean up, Ghosts, and Skips pages export `spotify:track:` URIs and copy them to your
clipboard. In the Spotify desktop app, open a playlist and press Ctrl+V (Cmd+V on a Mac) to add
them all, or use the list to find and remove dead weight. No Spotify API access needed.
