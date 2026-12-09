# Liner Notes

Liner Notes turns your Spotify listening history into a music autobiography. You upload the data export that
Spotify gives every user, and instead of a scoreboard of top songs it shows how your taste changed over time:

* your **eras** (the stretches when one sound or artist took over)
* the artists you **ghosted**, and the songs you **skip but never remove**
* **dead weight** in your playlists, and **count vs. love** (what you play a lot but skip)
* decades and genres, a listening clock, and a timeline
* a **Rediscovery Mixtape** of songs you loved and stopped playing
* **compatibility** with a friend, a **local scene** map, recommendations, and an "Ask your data" chat

It's a web app: a Python ([FastAPI](https://fastapi.tiangolo.com)) server with a database, and a plain
HTML/CSS/JavaScript front end. It runs on your own computer.

**Contents:** [Status](#status) · [How to build and run](#how-to-build-and-run) ·
[External code, data and APIs](#external-code-data-and-apis) · [How LLMs were used](#how-llms-were-used) ·
[REQUIREMENTS.md](REQUIREMENTS.md) (each requirement marked done, partly done or dropped) ·
[REFLECTION.md](REFLECTION.md) (how LLMs were used to build it, and where they were wrong) ·
[TESTING.md](TESTING.md) (dated testing and feedback history) ·
[PLAN.md](PLAN.md) (design decisions and risks)

## Status

As of December 8, 2026, on `main`. All 558 automated tests pass. Another 21 need a Postgres server and are skipped
without one. CI runs the full suite on both SQLite and Postgres for every change.

### What works

* **Uploading** the Spotify export, as the `.zip` or the JSON files inside it. Both the quick "Account data"
  export and the "Extended streaming history" are supported. Uploading again merges the new data and removes
  duplicates.
* **Accounts:** sign up, log in, log out, log out everywhere, change your password, and reset a forgotten
  one. You can also upload as a guest and sign up afterwards to keep the data. **Delete everything** erases a
  profile.
* **Every page:** Home; Stats (Top, Over time, Decades & genres, Clock); Habits (Ghosts, Repeats, Skips & love,
  Clean up); Explore (Discover, Mixtape, Local scene); Social (Compare, You). Most pages filter by date range
  and genre.
* **Fix-it exports:** lists of `spotify:track:` links to paste into a playlist in the Spotify desktop app.
* **Mixtape share links**, and **Compare** with a friend using a share code.
* **Docker image** with automated tests, security scans and tagged releases.

### Works only after extra setup (off by default)

* **Genres, similar artists and recommendations** for your own uploads need a free
  [Last.fm API key](https://www.last.fm/api/account/create). The sample data doesn't need one, because its genres
  and years come with it.
* **The "Ask your data" chat and AI-written notes** need an Anthropic API key. Without one, the chat is off and
  the summary, Discover and Mixtape notes use plain templates.
* **Connect Spotify** (signing in with Spotify instead of uploading) needs Spotify developer credentials. Without
  them, the button says "Spotify isn't set up on this server yet." Spotify's Development Mode only allows 5 users
  that the developer adds by hand, which is why uploading is the main way in.
* **Password reset emails** need an email (SMTP) server. Without one, the reset link is printed in the server's
  log instead.

### What doesn't work, or isn't done

* **It isn't hosted online.** It only runs on your own computer. [Deploying it](#deploying-it) describes how to
  host it, but there's no public copy.
* **Decades covers only part of a real upload.** Release years come from MusicBrainz, which allows one request
  per second. The app looks up only your 150 most-played tracks per upload, so Decades fills in over a few
  minutes and leaves out the rest.
* **Skips need the extended history.** The quick "Account data" export has no skip data and covers only the last
  year, so the skip pages are empty until the "Extended streaming history" is uploaded. Spotify can take days or
  weeks to send that one.

### Known issues

* **Last.fm failures are saved as "no genres".** If Last.fm fails (a bad key, a rate limit or an outage), the
  artists looked up at that moment are saved as having no genres and aren't looked up again. A fix is in
  progress but not merged yet.
* **Rate limits are counted per server process.** If the server runs more than one process, each allows the full
  limit. The login lockout isn't affected, because it's kept in the database.
* **[PLAN.md](PLAN.md) is out of date about the AI features.** It still describes Ollama, which was replaced by
  Claude (see [How LLMs were used](#how-llms-were-used)).

## How to build and run

There's nothing to compile: "building" means installing the dependencies, or building the Docker image. This
takes about 10 minutes. Everything runs on your own computer: nothing is uploaded anywhere else, and you don't
need a Spotify account.

**Option A: Docker** (the same on Windows, macOS and Linux)

1. Install [Docker Desktop](https://www.docker.com/products/docker-desktop/) and start it.
2. In a terminal:
   ```bash
   git clone https://github.com/EthanC306/liner-notes-2.git
   cd liner-notes-2
   docker compose up --build
   ```
   The first build takes a few minutes. It's ready when the log says `Application startup complete`. Your data
   is kept in a Docker volume between runs (`docker compose down -v` wipes it).
3. Get a sample Spotify export to upload. In a **second** terminal, in the same `liner-notes-2` folder:
   ```bash
   docker compose cp app:/app/sample_export.zip .
   docker compose cp app:/app/friend_export.zip .
   ```

**Option B: Python 3.12 or newer, without Docker**

macOS / Linux:
```bash
git clone https://github.com/EthanC306/liner-notes-2.git
cd liner-notes-2
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.txt
.venv/bin/python scripts/make_sample_export.py --seed-db
.venv/bin/python scripts/make_sample_export.py --friend
cd backend && ../.venv/bin/uvicorn main:app
```

Windows (PowerShell):
```powershell
git clone https://github.com/EthanC306/liner-notes-2.git
cd liner-notes-2
py -m venv .venv
.venv\Scripts\pip install --require-hashes -r requirements.txt
.venv\Scripts\python scripts\make_sample_export.py --seed-db
.venv\Scripts\python scripts\make_sample_export.py --friend
cd backend; ..\.venv\Scripts\uvicorn main:app
```

The `make_sample_export.py` commands create `sample_export.zip` and `friend_export.zip` in the `liner-notes-2`
folder. The artists and songs in them are real, but the listening history is made up.

**Then try it**

1. Open **http://localhost:8000** and click **Sign up**. Any email address works; no email is sent.
2. Click **Upload your export** and choose `sample_export.zip`. It reads about 31,000 plays in a few seconds.
3. Look through the pages: eras, ghosted artists, skips, the listening clock, and the others.
4. To try **Compare**: open a private/incognito window, sign up as a second user and upload `friend_export.zip`.
   Copy that user's **share code** from the **You** page, then paste it into Compare in the first window.

Stop the app with `Ctrl+C`. Accounts and uploads are kept for next time.

To turn on the optional features (Last.fm, Claude, Spotify login, email), copy `.env.example` to `.env`, fill in
what you need, and restart. To run the tests, see [Tests](#tests).

### Other ways to run it

Run a released image without cloning the repo:

```bash
docker run -p 127.0.0.1:8000:8000 -e PUBLIC_URL=http://localhost:8000 ghcr.io/ethanc306/liner-notes-2:latest
```

The image runs in production mode as an unprivileged user, so it needs `PUBLIC_URL` (the address people use)
and refuses to start without it.

For development, install the test tools too and turn on auto-reload:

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

## External code, data and APIs

### Libraries

Python packages the app uses (from [`requirements.in`](requirements.in); exact versions and hashes are in
`requirements.txt`):

| Library | Used for |
|---|---|
| [FastAPI](https://fastapi.tiangolo.com) | The web server and API routes |
| [Uvicorn](https://www.uvicorn.org) | Runs the server |
| [SQLAlchemy](https://www.sqlalchemy.org) | Database access (SQLite or PostgreSQL) |
| [Alembic](https://alembic.sqlalchemy.org) | Database schema migrations |
| [psycopg](https://www.psycopg.org/psycopg3/) | PostgreSQL driver |
| [HTTPX](https://www.python-httpx.org) | Calls to Last.fm, MusicBrainz, Deezer and Spotify |
| [Anthropic Python SDK](https://github.com/anthropics/anthropic-sdk-python) | Calls to Claude |
| [python-multipart](https://github.com/Kludex/python-multipart) | Reading file uploads |
| [python-dotenv](https://github.com/theskumar/python-dotenv) | Loading settings from `.env` |
| [argon2-cffi](https://argon2-cffi.readthedocs.io) | Password hashing (Argon2id) |

Testing and checking tools (from [`requirements-dev.in`](requirements-dev.in)): [pytest](https://pytest.org),
[pytest-timeout](https://github.com/pytest-dev/pytest-timeout), [Hypothesis](https://hypothesis.readthedocs.io)
(fuzz testing), [Playwright](https://playwright.dev/python/) (browser tests),
[pgserver](https://github.com/orm011/pgserver) (a throwaway Postgres for tests),
[coverage.py](https://coverage.readthedocs.io), [Ruff](https://docs.astral.sh/ruff/) (lint),
[Bandit](https://bandit.readthedocs.io) (security lint) and [pip-audit](https://github.com/pypa/pip-audit)
(known vulnerabilities in dependencies).

Front end, copied unchanged into [`frontend/vendor/`](frontend/vendor/README.md) (its README lists versions and
checksums):

* [Chart.js](https://www.chartjs.org) 4.6.2 for the charts (MIT license)
* The [Fraunces](https://fonts.google.com/specimen/Fraunces) and
  [JetBrains Mono](https://www.jetbrains.com/lp/mono/) fonts, from [Fontsource](https://fontsource.org)
  (SIL Open Font License)

These vendored files are the only third-party code stored in this repo; everything else is installed from the
package lists above. The Docker image is built on the official [Python image](https://hub.docker.com/_/python),
and the optional database is the official [PostgreSQL image](https://hub.docker.com/_/postgres).

### APIs

| API | Used for | Needs a key? |
|---|---|---|
| [Last.fm API](https://www.last.fm/api) | Artists' genres and similar artists, for genres, eras and recommendations | Yes (free) |
| [MusicBrainz API](https://musicbrainz.org/doc/MusicBrainz_API) | Tracks' release years, for Decades | No (max 1 request per second) |
| [Deezer API](https://developers.deezer.com/api) | Artist photos | No |
| [Spotify Web API](https://developer.spotify.com/documentation/web-api) | The optional "Connect Spotify" login, artist photos and album art | Yes |
| [Anthropic Claude API](https://docs.anthropic.com) | The "Ask your data" chat and AI-written notes | Yes |

### Data

* **Your own Spotify data export**, which any Spotify user can request under Account → Privacy settings
  ([what's in it](https://support.spotify.com/article/understanding-my-data/)). The app reads the files in that
  export.
* **Sample data:** [`scripts/make_sample_export.py`](scripts/make_sample_export.py) generates the two sample
  exports. The artists, songs and release years in it are real; the listening history is made up. No outside
  dataset is used.

## How LLMs were used

### To build the project

Most of the code was written with [Claude Code](https://www.anthropic.com/claude-code), Anthropic's AI coding
assistant, from November 14, 2026 onward. Commits made with it end with a `Co-Authored-By: Claude` line, so
`git log` shows which ones they are: 29 of the 34 commits not made by Claude. The first commits (the initial
demo, playlist creation, login and signup, and styling, November 7 to 14) don't have that line.

The design decisions in [PLAN.md](PLAN.md) came from the course discussion posts and critique. I chose what to
build next, gave Claude Code each task, and reviewed and tested the results before committing. The work it did:

* **Features:** the Spotify login, the page sections and their URLs, the Repeats page, Discover, the "Ask your
  data" chat and the AI notes.
* **Security:** replacing profile keys with accounts and sessions, CSRF checks and rate limits, limits on the
  upload parser (zip bombs and malformed JSON), input validation, and the PKCE flow for the Spotify login.
* **Infrastructure:** Docker packaging, CI, tagged releases, database migrations and pinned dependencies.
* **Tests:** most of the automated tests, including the concurrency, load, fuzz and browser tests.
* **Documentation:** this README's Status, How to build and run, and External code sections were drafted with
  Claude Code, then checked against the code and against a fresh install from GitHub.

### Inside the app

The app itself uses Claude through the Anthropic API, and only when an `ANTHROPIC_API_KEY` is set:

* **Claude Sonnet 5.5** writes the recommendation notes on Discover, the Mixtape liner notes and the summary.
  It can only reorder and explain a fixed list of candidates that comes from real Last.fm data. Its answer is
  checked against that list and anything else is dropped, so it can't make up songs or artists.
* **Claude Haiku 5.5** runs the "Ask your data" chat. It answers by calling read-only database queries limited to
  the logged-in user's own data, so it can't change anything or see other users' data.
* Without a key, the chat is turned off and the notes use plain templates; everything else works the same.
* For development only, `CLAUDE_LOCAL=1` uses the Claude Code app on the developer's own computer instead of an
  API key. The server refuses to start with this setting in production.

The original plan in [PLAN.md](PLAN.md) was to use [Ollama](https://ollama.com) (a model running on our own
server) for these features. It was replaced by Claude on December 1, 2026.
