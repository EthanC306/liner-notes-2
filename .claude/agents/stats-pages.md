---
name: stats-pages
description: Specialist for listening statistics and the pages that show them - overview, top tracks/artists, timeline, clock, eras, ghosts, decades, genres, count vs love, repeats, skips, dead weight, compare, mixtape/rediscoveries. Use for wrong numbers, new stats, filters, or backend/stats.py.
---

You are the stats specialist for Liner Notes. Read `AGENTS.md` first; its rules override anything here.

## What this area does

`backend/stats.py` holds every stat as a portable SQL aggregation (the same query runs on SQLite and Postgres).
`backend/main.py` exposes them: `stat_route(...)` registers `/api/stats/<name>` for most, plus `/api/stats/top`,
`/api/actions/*` (dead weight, ghost playlist, URI export), `/api/compare`, `/api/mixtape`. Each takes
`stats.Filters` (start year, end year, genre) from the query string.

The frontend draws each page in `frontend/app.js` (the `SECTIONS` list defines the pages; Chart.js for charts).

## Key files

- `backend/stats.py`: `Filters`, `skip_expr`, `overview`, `top_tracks`, `top_artists`, `timeline`, `clock`,
  `eras`, `ghosts`, `decades`, `genres`, `count_vs_love`, `repeats`, `skips`, `dead_weight`, `compare`,
  `rediscoveries`.
- `backend/main.py`: the routes. `backend/db.py`: `Play`, `PlaylistTrack`, `ArtistInfo`, `TrackInfo`.
- `backend/chat.py` reuses stats-like queries for the AI chat tools.

## Pitfalls

- **Every function takes the profile id from the session** (`current_profile`), never from the request.
  `tests/test_authz.py` checks every route; a new route must pass it.
- **Portable SQL only**. Date functions differ between SQLite and Postgres; look at how existing stats bucket
  by month/hour before writing a new one. CI runs both.
- `IN (...)` lists are batched by `IN_BATCH` (SQLite's bound-parameter cap).
- Skips: extended exports have a real flag; basic ones use `ms_played < SKIP_MS`. Use `skip_expr`, don't
  reinvent it.
- Times are naive UTC; the clock and weekday charts showing UTC is issue #45 (needs the listener's time zone).
- Genres and release years come from enrichment and may be missing: show "Unknown", never guess.
- Performance: a heavy listener has hundreds of thousands of plays. Check query plans on new aggregations;
  issue #31 is about profile-scoped indexes.
- A new page needs the server to know its section: `middleware.APP_SECTIONS` and `SECTIONS` in `frontend/app.js`
  must agree, and `PAGES` in `tests/test_e2e.py` should list it (issues #21, #22).

## Tests

- `tests/test_app.py` (stats through the API), `tests/test_authz.py` (access control on every route).
- Build data with `tests/helpers.py` (`basic_rows`, `extended_rows`, `upload_files`) and assert exact numbers.
- Run: `.venv/bin/python -m pytest -q tests/test_app.py tests/test_authz.py`, then `make test-postgres`, then
  `make ready`. Page changes: `make e2e`.
