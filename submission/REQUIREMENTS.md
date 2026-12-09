# Liner Notes Requirements (final version)

Final status as of December 8, 2026. The requirements come from [PLAN.md](PLAN.md), which was written from the
course discussion posts and critique. A last section lists requirements added while the project was being built.
Each status was checked against the code on `main`.

**Status key:** **Done** = works as specified. **Partly done** = works, with a gap described in the notes.
**Dropped** = not built, or replaced by something else (the notes say what).

**Summary:** of the 44 planned requirements, 39 are done, 3 are partly done and 2 were dropped. Of the 8 added
later, 7 are done and 1 is partly done.

## 1. Core

| ID | Requirement | Status | Notes |
|---|---|---|---|
| R1 | Upload the Spotify data export, as the `.zip` or the JSON files inside it | Done | |
| R2 | Accept the quick "Account data" export right away. The "Extended streaming history" adds skips and older years when it arrives | Done | |
| R3 | Uploading again merges the new data and removes duplicates | Done | Plays are deduplicated on time, track and artist. |
| R4 | Store plays and playlists in the database | Done | |
| R5 | Each user has their own private profile | Done | |
| R6 | Open a profile with a secret profile key | Dropped | Replaced by accounts with passwords and server sessions (A1) and by guest uploads (A2). A key saved by an older version of the page can be traded once for a session. |
| R7 | Overview, top tracks and top artists | Done | |
| R8 | Listening clock | Done | |
| R9 | Timeline | Done | |

## 2. Autobiography

| ID | Requirement | Status | Notes |
|---|---|---|---|
| R10 | Eras | Done | Each half-year is named after its main genre, or its main artist when genres are missing. |
| R11 | Ghosts (artists you stopped playing) | Done | |
| R12 | Decades | Partly done | Release years come from MusicBrainz, which allows one request per second. Only the 150 most-played tracks of each upload are looked up, so the rest stay out of the chart. |
| R13 | Genres | Done | Needs a Last.fm API key for your own uploads. The sample data comes with genres. |
| R14 | Count vs. love | Done | |
| R15 | Skips | Done | Needs the extended history, because the quick export has no skip data. |

## 3. Fix-it actions

| ID | Requirement | Status | Notes |
|---|---|---|---|
| R16 | Dead-weight list (playlist tracks you no longer play) | Done | |
| R17 | Ghost playlist | Done | |
| R18 | Skip cleanup | Done | |
| R19 | Export as `spotify:track:` links to paste into a Spotify desktop playlist, with no Spotify API | Done | |

## 4. Social and local

| ID | Requirement | Status | Notes |
|---|---|---|---|
| R20 | Compare with a friend: overlap and compatibility | Done | Uses the friend's share code. |
| R21 | "Who got who into what" | Done | Shows who started playing a shared artist at least 30 days before the other person. |
| R22 | Tag local-scene artists | Done | |

## 5. Enrichment and AI

| ID | Requirement | Status | Notes |
|---|---|---|---|
| R23 | Look up genres and release years in the background | Done | |
| R24 | Keep all outside API calls in `enrich.py`, and cache each artist and track lookup so it runs once | Partly done | When Last.fm fails (a bad key, a rate limit or an outage), the artists looked up at that moment are saved as having no genres and never looked up again. A fix is in progress but not merged. |
| R25 | Recommendations from Last.fm similar artists | Done | Needs a Last.fm API key. |
| R26 | The AI only ranks and explains candidates from real Last.fm data, and its answer is checked against that list | Done | Any pick that isn't on the list is dropped. |
| R27 | AI-written autobiography summary | Done | |
| R28 | Everything works with the AI turned off | Done | Without an API key, the summary and notes use plain templates. |
| R29 | Run the AI on our own server with Ollama | Dropped | Replaced by Claude through the Anthropic API on December 1, 2026. See the README's [How LLMs were used](README.md#how-llms-were-used). |

## 6. Rediscovery Mixtape

| ID | Requirement | Status | Notes |
|---|---|---|---|
| R30 | Pick tracks with 5 or more plays and at most 30% skips that you haven't played in N months, with at most 2 per artist | Done | N is set with a slider (6 months by default). |
| R31 | Label each track with the era it peaked in | Done | |
| R32 | Order the tape as a walk through your eras, with a template liner note for each track | Done | |
| R33 | The AI may reorder the tape and rewrite the notes, but can't add tracks | Done | |
| R34 | A few new picks from Last.fm similar artists | Done | Needs a Last.fm API key. |
| R35 | Saved tapes get a public share link that shows only the tracklist | Done | The shared page also shows the tape's title, the owner's display name and the date it was saved. |
| R36 | "Copy to Spotify" reuses the link export from R19 | Done | |

## 7. Design decisions and constraints

| ID | Requirement | Status | Notes |
|---|---|---|---|
| R37 | Python and FastAPI backend | Done | |
| R38 | PostgreSQL, with SQLite for quick local development, using the same code for both | Done | CI runs every test on both databases. |
| R39 | Plain HTML/CSS/JavaScript front end with Chart.js | Done | |
| R40 | Raw uploads are parsed in memory and never written to disk | Done | |
| R41 | One-click "delete everything" | Done | |
| R42 | Missing years and genres show up as "Unknown" instead of being guessed | Partly done | Nothing is guessed, but the pages don't show an "Unknown" group. The Decades page says these plays are still waiting on release-year lookups, even when the lookup found nothing. The Genres page doesn't show them at all. |
| R43 | The site doesn't depend on Spotify's API | Done | An optional "Connect Spotify" sign-in was added later (A4), but uploading stays the main way in. |
| R44 | A script that makes a realistic sample export, so the site can be shown without real data | Done | `scripts/make_sample_export.py` |

## 8. Added during the project

| ID | Requirement | Status | Notes |
|---|---|---|---|
| A1 | Accounts: sign up, log in, log out, log out everywhere, change password, reset a forgotten password | Done | Reset emails need an email (SMTP) server. Without one, the reset link is printed in the server log. |
| A2 | Upload as a guest, then sign up to keep the data | Done | |
| A3 | "Ask your data" chat | Done | Needs an Anthropic API key. The chat can only read the logged-in user's own data. |
| A4 | Optional "Connect Spotify" sign-in | Done | Needs Spotify developer credentials. Spotify's Development Mode allows only 5 users, added by hand. |
| A5 | Repeats page | Done | |
| A6 | Download all of your data | Done | |
| A7 | Docker image, CI, security scans and tagged releases | Done | |
| A8 | Rate limits on logins, uploads and other writes | Partly done | Limits are counted per server process, so a server running several processes allows more than the limit. The login lockout is kept in the database and isn't affected. |
