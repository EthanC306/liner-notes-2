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

**Contents:** [How to build and run](#how-to-build-and-run) · [Status](#status) ·
[External code, data and APIs](#external-code-data-and-apis) · [How LLMs were used](#how-llms-were-used) ·
[REQUIREMENTS.md](REQUIREMENTS.md) (each requirement marked done, partly done or dropped) ·
[REFLECTION.md](REFLECTION.md) (how LLMs were used to build it, and where they were wrong) ·
[TESTING.md](TESTING.md) (dated testing and feedback history) ·
[PLAN.md](PLAN.md) (design decisions and risks)

## How to build and run

There's nothing to compile. You download the project, install one program (Docker **or** Python), type a few
commands, and then use the app in your web browser. Everything runs on your own computer: nothing you upload
leaves it. You don't need a Spotify account to try it, because sample data is included.

The first time takes about 15 to 30 minutes, mostly waiting for downloads. After that, starting it takes a few
seconds.

**Choose one way. You only need one, and both end with the app open in your browser:**

* **[Way 1: Docker](#way-1-with-docker) (recommended).** Works the same on Windows, macOS and Linux. Use it if
  you already have Docker, or don't mind installing it (it's free). **Already have Docker?** Download the project
  ([Step 1](#step-1-download-liner-notes)), then go straight to [Start the app](#docker-start).
* **[Way 2: Python](#way-2-with-python-no-docker).** Use it if you'd rather not install Docker, or Docker won't
  run on your computer.

### Before you start: using a terminal

A **terminal** is a window where you type commands. All the steps below use one.

**To open a terminal:**

* **Windows:** click Start, type `PowerShell`, and open **Windows PowerShell**.
* **macOS:** press **Cmd+Space**, type `Terminal`, and press **Enter**.
* **Linux:** press **Ctrl+Alt+T**, or open **Terminal** from your apps.

**To run a command:** type it, or copy it from this page and paste it into the terminal, exactly as shown. Then
press **Enter** and wait until it finishes. To paste: **Ctrl+V** or right-click on Windows, **Cmd+V** on macOS,
**Ctrl+Shift+V** on Linux. A command that finishes without printing anything usually worked.

**To open a terminal *in the project folder*.** Most commands only work when the terminal is "in" the project
folder (the folder you'll download in Step 1, the one that contains `README.md`):

* **Windows:** open the folder in File Explorer, right-click an empty space inside it and choose **Open in
  Terminal**. On Windows 10, hold **Shift** while you right-click and choose **Open PowerShell window here**.
* **macOS and Linux:** open a terminal, type `cd` followed by a space (don't press Enter yet), drag the folder
  from Finder or your file manager onto the terminal window, then press **Enter**.

To check, type `dir` (Windows) or `ls` (macOS and Linux) and press **Enter**. If `README.md`,
`docker-compose.yml` and `backend` are in the list, you're in the right place.

### Step 1: Download Liner Notes

1. Go to **https://github.com/EthanC306/liner-notes-2**.
2. Click the green **Code** button, then **Download ZIP**.
3. Unzip the downloaded file:
   * **Windows:** right-click it, choose **Extract All**, then **Extract**.
   * **macOS:** double-click it (Safari may already have unzipped it for you).
   * **Linux:** right-click it and choose **Extract Here**.
4. You now have a folder called `liner-notes-2-main`. This is **the project folder**. On Windows, Extract All
   sometimes puts a second `liner-notes-2-main` folder inside the first one: the project folder is the one that
   contains `README.md`. You can move it somewhere easy to find, like Documents.

If you already use Git, you can run `git clone https://github.com/EthanC306/liner-notes-2.git` instead. The
project folder is then called `liner-notes-2`.

Now follow **either** Way 1 or Way 2.

### Way 1: With Docker

> **Already have Docker installed?** Skip steps 1 and 2 and go straight to
> **[step 3, Start the app](#docker-start)**.

**1. Check whether you already have Docker.** Open a terminal (any folder) and run these two commands:

```
docker --version
docker compose version
```

* **Both print a version number** (like `Docker version 28.…` and `Docker Compose version v2.…`): you have
  Docker. Skip to [step 3, Start the app](#docker-start).
* **Either one says** `not recognized`, `command not found` or `'compose' is not a docker command`: install
  Docker in step 2.

**2. Install Docker Desktop (only if you don't have Docker).**

1. Go to **https://www.docker.com/products/docker-desktop/** and download Docker Desktop for your computer:
   * **Windows:** needs 64-bit Windows 10 or 11. If the installer offers to use **WSL 2**, leave that ticked.
     Restart your computer if it asks you to.
   * **macOS:** choose **Apple silicon** or **Intel chip**. To find out which one you have, open the Apple menu
     and click **About This Mac**: "Chip: Apple M1" (or M2, M3...) means Apple silicon, and "Processor: ...
     Intel" means Intel.
   * **Linux:** follow the instructions on that page for your distribution.
2. Run the installer and accept the default options.
3. Open **Docker Desktop**. Accept the terms. You can skip signing in and skip the survey: you don't need a
   Docker account.
4. Wait until Docker Desktop shows **Engine running** (bottom-left corner, in green).
5. Close any terminal you opened before installing and open a new one. Run the two commands from step 1 again.
   Both should print a version number now.

<a id="docker-start"></a>

**3. Start the app.**

1. Make sure Docker is running. Open **Docker Desktop** and wait until it shows **Engine running**. It has to be
   open whenever you use the app (it's fine to minimize it). On Linux without Docker Desktop, Docker usually
   runs by itself.
2. Open a terminal **in the project folder** (see [Before you start](#before-you-start-using-a-terminal)) and
   run:

   ```
   docker compose up --build
   ```

   The first time, this downloads and builds everything. It takes 3 to 10 minutes, and a lot of text scrolls
   past. The app is ready when you see a line that ends in **`Application startup complete.`** Leave this window
   open while you use the app.

**4. Open the app.** In your web browser (Chrome, Firefox, Edge or Safari), go to **http://localhost:8000**.

**5. Get the sample data.** Open a **second** terminal, also in the project folder (leave the first one
running), and run these two commands. Type them exactly, including the space and the dot at the end:

```
docker compose cp app:/app/sample_export.zip .
docker compose cp app:/app/friend_export.zip .
```

Two files, `sample_export.zip` and `friend_export.zip`, appear in the project folder. Now go to
**[Try the app](#try-the-app)**.

**Stopping it, and starting it again later**

* **To stop it:** click on the first terminal window and press **Ctrl+C** (Ctrl, not Cmd, on a Mac too). Or open
  Docker Desktop, go to **Containers**, and click the stop button next to the project.
* **To start it again later:** open Docker Desktop and wait for **Engine running**. Then open a terminal in the
  project folder and run `docker compose up` (without `--build`), wait for `Application startup complete.`, and
  go to **http://localhost:8000**. Your accounts and uploads are still there. Use `--build` again only after
  downloading a newer version of Liner Notes.
* **To erase everything the app saved** (accounts and uploads): run `docker compose down -v` in the project
  folder.

**If something goes wrong (Docker)**

| What you see | What to do |
|---|---|
| `Cannot connect to the Docker daemon`, `error during connect`, or `The system cannot find the file specified` | Docker Desktop isn't running. Open it, wait for **Engine running**, and run the command again. |
| `no configuration file provided: not found` | The terminal isn't in the project folder. See [Before you start](#before-you-start-using-a-terminal). |
| `port is already allocated` or `address already in use` | Something else is using the app's address, perhaps a copy of the app you started earlier (with Docker or Python). Stop it, or restart your computer, and try again. |
| `permission denied` (Linux) | Put `sudo` and a space in front of the command, and type your password when asked. |
| The browser says "This site can't be reached" | The app isn't ready yet. Wait for `Application startup complete.` in the first terminal, then reload the page. |

### Way 2: With Python (no Docker)

**1. Check whether you have Python 3.12 or newer.** Open a terminal and run:

* **Windows:** `py --version`
* **macOS and Linux:** `python3 --version`

If it prints `Python 3.12` or higher (for example `Python 3.12.8` or `Python 3.13.1`), skip to step 3. If it
says the command isn't found, or prints an older version such as `Python 3.10.12`, install Python in step 2.

**2. Install Python (only if you need to).**

* **Windows:** go to **https://www.python.org/downloads/** and click the big download button. Run the installer
  and, on its first screen, **tick "Add python.exe to PATH"**. Then click **Install Now**. When it's done, close
  your terminal and open a new one.
* **macOS:** go to **https://www.python.org/downloads/**, download the macOS installer and run it. When it's done,
  close Terminal and open it again.
* **Linux (Ubuntu or Debian):** run `sudo apt update` and then `sudo apt install python3 python3-venv`. Ubuntu
  24.04 and newer come with Python 3.12. On an older system that only has an older Python, use Docker (Way 1)
  instead.

Run the check from step 1 again: it should print 3.12 or higher now.

**3. Install the app (only the first time).** Open a terminal **in the project folder** and run these commands
one at a time, waiting for each to finish.

Windows:

```powershell
py -m venv .venv
.venv\Scripts\pip install --require-hashes -r requirements.txt
.venv\Scripts\python scripts\make_sample_export.py --seed-db
.venv\Scripts\python scripts\make_sample_export.py --friend
```

macOS and Linux:

```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.txt
.venv/bin/python scripts/make_sample_export.py --seed-db
.venv/bin/python scripts/make_sample_export.py --friend
```

What they do:

1. The first makes a `.venv` folder inside the project folder, where the app's packages go. Nothing is installed
   anywhere else on your computer. It prints nothing.
2. The second downloads and installs the packages the app needs. It takes a minute or two and ends with
   `Successfully installed ...`.
3. The last two create the sample data, `sample_export.zip` and `friend_export.zip`, in the project folder.

**4. Start the app.** In the same terminal, run these two commands:

Windows:

```powershell
cd backend
..\.venv\Scripts\uvicorn main:app
```

macOS and Linux:

```bash
cd backend
../.venv/bin/uvicorn main:app
```

The app is ready when you see a line that ends in **`Application startup complete.`** Leave this window open while
you use the app.

**5. Open the app.** In your web browser, go to **http://localhost:8000**. Now go to
**[Try the app](#try-the-app)**.

**Stopping it, and starting it again later**

* **To stop it:** click on the terminal window and press **Ctrl+C** (Ctrl, not Cmd, on a Mac too).
* **To start it again later:** open a terminal in the project folder and do step 4 again. You don't need to
  repeat step 3. Your accounts and uploads are still there.

**If something goes wrong (Python)**

| What you see | What to do |
|---|---|
| `py` or `python3` is "not recognized" or "not found" right after installing | Close the terminal and open a new one. On Windows, if it still fails, run the Python installer again and make sure **Add python.exe to PATH** is ticked. |
| `No such file or directory` or `Cannot find path` with `requirements.txt` or `scripts` in it | The terminal isn't in the project folder. See [Before you start](#before-you-start-using-a-terminal). |
| `uvicorn` not found, or `No such file or directory` in step 4 | Check you ran `cd backend` first, and that step 3 finished with `Successfully installed ...`. |
| `ensurepip is not available` (Linux) | Run `sudo apt install python3-venv`, delete the `.venv` folder in the project folder, and do step 3 again. |
| `address already in use`, `Errno 98` or `WinError 10048` | Another copy of the app is already running (perhaps the Docker one). Stop it and try again. |
| The browser says "This site can't be reached" | The app isn't running. Check the terminal from step 4 says `Application startup complete.`, then reload the page. |

### Try the app

1. In your browser, at **http://localhost:8000**, click **Sign up**. Any email address works (for example
   `me@example.com`): no email is sent. Choose a password and remember it.
2. Click **Upload your export** and choose `sample_export.zip` from the project folder. It reads about 31,000
   plays in a few seconds.
3. Look through the pages: eras, ghosted artists, skips, the listening clock, and the others.
4. To try **Compare**: open a private (incognito) browser window, go to **http://localhost:8000**, sign up as a
   second user with a different email, and upload `friend_export.zip`. Copy that user's **share code** from the
   **You** page, then paste it into **Compare** in the first window.

The artists and songs in the sample data are real, but the listening history is made up. To look at your own
Spotify history instead, see [Using real data](#using-real-data).

**Optional extras.** Genres for your own uploads (Last.fm), the "Ask your data" chat (Claude), the Spotify login
and password-reset emails are off until you add keys for them. The app works without any of them. To turn them on,
copy the file `.env.example` in the project folder to a new file named `.env`, fill in the keys you have (the file
explains each one), and restart the app. To run the tests, see [Tests](#tests).

### Other ways to run it (for developers)

Run a released image without downloading the project:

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

## Status

As of December 8, 2026, on `main`. All 558 automated tests pass. Another 21 need a Postgres server and are skipped
without one. CI runs the full suite on both SQLite and Postgres for every change.

### What works

* **Uploading** the Spotify export, as the `.zip` or the JSON files inside it. Both the quick "Account data"
  export and the "Extended streaming history" are supported. Uploading again merges the new data and removes
  duplicates.
  The page shows progress while sending the files, then says when it is reading them. If the request times out,
  check your history before retrying: the server may still finish the import.

* **Accounts:** sign up, log in, log out, log out everywhere, change your password, and reset a forgotten
  one. You can also upload as a guest and sign up afterwards to keep the data. **Delete everything** erases a
  profile.
* **Every page:** Home; Stats (Top, Over time, Decades & genres, Clock); Habits (Ghosts, Repeats, Skips & love,
  Clean up); Swipe; Explore (Discover, Mixtape, Local scene); Social (Compare, You). Most pages filter by date range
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
* **Unreadable JSON is reported.** If the rest of the upload is usable, Liner Notes imports it and reports
  the skipped files so you can replace a damaged download. An upload with no usable data still fails.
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
* **On SQLite, stop the old version before starting the new one** (no rolling or blue-green deploys onto the
  same database file). Migration 0004 stops SQLite reusing an erased profile's id, but an id erased just before
  the upgrade can still be given out once more. That's only a problem for a request the old version started
  before the upgrade and finishes after it, which a full stop rules out. Render does this on its own for a
  service with a disk: it stops the old instance before starting the new one. Docker Compose does too when it
  recreates the container. Postgres doesn't need this.
* Production refuses unsafe settings at startup (`SPOTIFY_FAKE`, `CLAUDE_LOCAL`, reset links in the log,
  plain-HTTP URLs, unencrypted SMTP to another machine) and says which and why.

All the settings, with their defaults, are in [`.env.example`](.env.example). See also [SECURITY.md](SECURITY.md).

### Render: deploy automatically once the tests pass

The live copy runs on [Render](https://render.com) as a Docker service built from this repo. Every push to `main`
runs the whole CI suite. If every job passes, the **Deploy to Render** job in [`ci.yml`](.github/workflows/ci.yml)
tells Render to deploy that exact commit. It then waits until the live site reports that commit on `/healthz`
(Render sets `RENDER_GIT_COMMIT`), and runs [`smoke/test_live.py`](smoke/test_live.py) against it. Those checks
confirm that the site and its database answer, that the page and all its files load, and that the security headers
and HTTPS redirect are in place. They also create a throwaway account, upload a small made-up export, read its
stats and erase the account. A push that fails any test is never deployed.

One-time setup:

1. **Render → the service → Settings:**
   * **Auto-Deploy: Off.** CI starts deploys now. Otherwise Render would also deploy untested pushes.
   * **Health Check Path:** `/healthz`.
   * **Deploy Hook:** copy the URL. Treat it like a password: anyone who has it can start a deploy.
   * **Environment:** `PUBLIC_URL` set to the site's `https://` address.
   * **Keep the database.** A Render service's own filesystem is wiped on every deploy, restart and (on the free
     plan) spin-down, and the image's default database is a SQLite file on it. So either set `DATABASE_URL` to a
     Render Postgres database's Internal URL (a `postgres://` URL works as is), or, on a paid instance, add a
     Disk mounted at `/data` and set `EPHEMERAL_DISK=0`. Without one of these, every account and upload
     disappears on the next deploy. On Render with a SQLite database and no `EPHEMERAL_DISK=0`, the app logs an
     `ERROR` at startup and `/readyz` adds a `warning`, so the post-deploy smoke test fails.
   * **Upload limits fit the free plan's 512 MB.** By default one export is read at a time
     (`MAX_CONCURRENT_UPLOADS=1`), an upload can be up to 110 MB (`MAX_UPLOAD_MB`), each JSON file up to 24 MB
     (`MAX_JSON_MB`) and all of them together up to 160 MB unzipped (`MAX_TOTAL_JSON_MB`). A full export is about
     100 MB of JSON; at these limits the server peaks around 410 MB, and higher ones can run it out of memory.
     Bigger uploads are asked to come in smaller batches. Raise these only on a larger instance.
2. **GitHub → the repo → Settings → Secrets and variables → Actions:**
   * Secret `RENDER_DEPLOY_HOOK_URL`: the deploy hook URL.
   * Variable `RENDER_URL`: the same `https://` address as `PUBLIC_URL`, with no `/` at the end.

To run the same checks against the live site by hand: `make smoke LIVE_URL=https://<your app>.onrender.com`.

## Configuration (environment variables)

The ones you're most likely to set (the full list is in [`.env.example`](.env.example)):

| Variable | Default | Purpose |
|---|---|---|
| `APP_ENV` | `development` (`production` in the image) | Production: HTTPS-only cookies, HSTS, strict checks |
| `PUBLIC_URL` | none | The site's address; required in production. Reset-email links are built from it |
| `DATABASE_URL` | SQLite file in `backend/` | e.g. `postgresql+psycopg://liner:<password>@db:5432/linernotes` (`docker compose --profile postgres up` starts one; set `POSTGRES_PASSWORD` in `.env`) |
| `EPHEMERAL_DISK` | on when Render's `RENDER` is set | Production on SQLite on a disk that is wiped on deploy: logs an `ERROR` at startup and adds a `warning` to `/readyz`. `0` if the SQLite file is on a persistent disk (a Render Disk at `/data`) |
| `LASTFM_API_KEY` | none | Genres, similar artists, top tracks ([get a free key](https://www.last.fm/api/account/create)) |
| `ANTHROPIC_API_KEY` | none | Claude: the "Ask your data" chat (Haiku 5.5) and AI notes for Discover, Mixtape and the summary (Sonnet 5.5). Without it those fall back to plain text and the chat is off. |
| `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` | none | Quick setup ("Connect Spotify"). From the [Spotify developer dashboard](https://developer.spotify.com/dashboard). Development Mode allows 5 users, each added in the dashboard, and the app owner needs Premium |
| `SPOTIFY_REDIRECT_URI` | none | Must exactly match a redirect URI registered in the dashboard. Spotify rejects `localhost`, so locally open the site at `http://127.0.0.1:8000` and register `http://127.0.0.1:8000/api/spotify/callback` |
| `SPOTIFY_FAKE` | off | `1` makes "Connect Spotify" skip the real login and use built-in sample data (`make run-fake-spotify`). Refused in production |
| `SMTP_HOST`, `SMTP_FROM`, ... | none | Email for reset links. In development, without it, links are printed to the server log |

Without Last.fm, real uploads won't have genres, recommendations, or the genre half of eras (the demo
has its metadata seeded). Without `ANTHROPIC_API_KEY`, the summary uses a template, recommendations show
similarity reasons instead of AI-written explanations. If a listener sends a question while chat is off, the
chat panel says it isn't available.

### Spotify: troubleshooting Connect

If Liner Notes says "Spotify connection isn't available right now," check the server logs for configuration
guidance. The app does not show operator settings to listeners.

If the address bar still says `accounts.spotify.com`, Spotify has not reached the app's callback. Check that
`SPOTIFY_CLIENT_ID` is for the same Spotify Dashboard app as the redirect URI, and register the exact
`https://<your-public-host>/api/spotify/callback` URI there (no trailing slash, query, or fragment).
In Render, set `PUBLIC_URL` to that HTTPS site origin. Leave `SPOTIFY_REDIRECT_URI` unset to use the
default callback, or set it to the exact registered URI for that same origin. For local development, use
`http://127.0.0.1:8000` rather than `localhost`. See Spotify's
[redirect URI troubleshooting](https://developer.spotify.com/documentation/web-api/concepts/redirect_uri).

## Tests

```bash
make setup          # first time: needs Python 3.12 exactly (see .python-version); the test tools have no 3.13 build yet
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

## Working with AI agents

Bots work on this repo in parallel. Their rules are in [`AGENTS.md`](AGENTS.md) (also loaded by Claude Code
through `CLAUDE.md`); a specialist guide for each area of the app is in [`.claude/agents/`](.claude/agents/), and
[`docs/agents/README.md`](docs/agents/README.md) says which to assign. CI enforces the important rules: a test with
every change, no skipped or deleted tests, a coverage floor, covered changed lines, and one straight line of
migrations. Run `make ready` before pushing.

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
           swipe.py (the Swipe page)  taste.py (how swipes change recommendations)
           db.py (models)  migrate.py + migrations/ (Alembic)  middleware.py ratelimit.py validation.py
           maintenance.py (retention)  mailer.py  config.py (settings, checked at startup)
frontend/  index.html  styles.css  lib.js (escaping, Markdown)  app.js  vendor/ (pinned, hash-checked)
scripts/   make_sample_export.py  with_postgres.py
tests/     pytest suites (see Tests), frontend/ (node --test)
smoke/     checks against the deployed site, run by CI after each deploy to Render
requirements*.in  (what we depend on)  requirements*.txt (the hash-pinned locks)
Dockerfile, docker-compose.yml, docker-entrypoint.sh, .env.example, SECURITY.md
.github/   workflows/ (ci, pr-rules, release, codeql)  dependabot.yml  pull_request_template.md
AGENTS.md CLAUDE.md  .claude/agents/  docs/agents/   rules and specialist guides for AI agents
```

## Rediscovery Mixtape

The **Mixtape** tab builds a tape of songs you loved but stopped playing, ordered as a walk through your
eras with a liner note for each one. Use the sliders to set the length and how long a song has to be gone. **Save**
gives you a public link (`/?mixtape=...`) that shows only the tracklist. **Copy to Spotify** works like the
fix-it exports below.

## Swipe

The **Swipe** page deals one recommended song at a time: songs by the artists Discover would suggest (Last.fm
similar artists you've never played), never one you've swiped before or one already in your history. Drag the card
right to like it or left to pass, or use the buttons or the arrow keys. Every swipe is saved and feeds back into the
recommendations, Discover included: a like raises that artist and genre, and passes lower them. One pass is free, so
a single song you didn't like doesn't demote an artist, and however many passes there are, an artist is pushed down,
never removed. The weights are at the top of `backend/taste.py`.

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
