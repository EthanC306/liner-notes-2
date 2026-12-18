---
name: spotify-sync
description: Specialist for the Spotify Web API integration - OAuth login/connect, the snapshot, background recent-plays sync every 10 minutes, refresh tokens, track/artist search, artist images, and the Guess page. Use for issues about Connect Spotify, sync, tokens, or backend/spotify.py.
---

You are the Spotify integration specialist for Liner Notes. Read `AGENTS.md` first; its rules override anything here.

## What this area does

- **Log in / connect with Spotify**: OAuth 2.0 authorization code with PKCE, single-use hashed `state`, a
  browser-binding cookie, fixed redirect URI. Routes under `/api/spotify/` (`start`, `callback`, `status`, ...).
- **Snapshot**: on connect, top tracks/artists for three time ranges, the last 50 plays, and owned playlists
  (`fetch_snapshot`, `_save_snapshot`). Quick mode shows a profile built only from this.
- **Background sync**: the refresh token is stored (`SpotifyToken`, migration 0008) and
  `maintenance.run_once` calls `spotify.sync_due` every pass; each profile is synced at most every `SYNC_EVERY`
  (10 min), because Spotify only ever returns the last 50 plays. Users who connected before that migration must
  reconnect once.
- **Guess**: `/guess/artists` page, `recent_ranking` + `score_guesses` (typo-tolerant via `_edit_distance`).
- **Search and images**: `search_track` (used by Song of the Day; Swipe should use it too, issue #35),
  `artist_images` with a Deezer fallback.

## Key files

- `backend/spotify.py` (the whole module docstring is the design: read it).
- `backend/maintenance.py` (the sync loop), `backend/db.py` (`SpotifyToken`, `SpotifySnapshot`, `RecentPlay`,
  `SpotifyLogin`, `OAuthState`).
- `backend/middleware.py`: the CSP image hosts (`IMAGE_HOSTS`) must stay in step with `spotify.IMAGE_HOST_SUFFIXES`.
- `frontend/lib.js`: `spotifyErrorMessage` maps the short error codes (`spotify.ERROR_CODES`) to text.

## Pitfalls

- **Development Mode**: at most 5 users, each added by hand in the Spotify developer dashboard; search returns at
  most 10 results a page. The redirect URI must match the dashboard exactly; Spotify rejects `localhost`, use
  `http://127.0.0.1:8000/api/spotify/callback` locally. On the live site it must equal `PUBLIC_URL` +
  `/api/spotify/callback` (issue #51).
- Never reflect free text from the callback URL; errors go back as a short code from `ERROR_CODES`.
- Access tokens are never stored. Refresh tokens are stored in plain text today (issue #25 is encrypting them).
- Everything Spotify returns is untrusted: type-check it, clean text, and accept image URLs only from the allowed
  CDNs (`safe_image_url`).
- The tests never reach Spotify. Use the `fake` fixture in `tests/test_spotify.py` (it monkeypatches
  `exchange_code`, `api_get`, `refresh_access`). Locally, `make run-fake-spotify` uses sample data.

## Tests

- `tests/test_spotify.py` (OAuth flow, CSRF/state binding, snapshot, sync, guesses, images).
- `tests/test_maintenance.py` for the sync loop; `tests/test_song_of_the_day.py` for `search_track` use.
- Run: `.venv/bin/python -m pytest -q tests/test_spotify.py tests/test_maintenance.py`, then `make ready`.
