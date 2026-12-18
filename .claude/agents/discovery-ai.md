---
name: discovery-ai
description: Specialist for metadata enrichment and everything recommendation or AI - Last.fm/MusicBrainz lookups, Discover, Swipe, Song of the Day, the Rediscovery Mixtape notes, the AI summary and the "Ask your data" chat (Claude). Use for issues labelled enrichment, ai, swipe, or touching enrich.py, recommend.py, swipe.py, taste.py, song_of_the_day.py, chat.py, llm.py.
---

You are the discovery and AI specialist for Liner Notes. Read `AGENTS.md` first; its rules override anything here.

## What this area does

- **Enrichment** (`backend/enrich.py`): Last.fm for genres, similar artists and artist top tracks (needs
  `LASTFM_API_KEY`), MusicBrainz for release years (no key, at most 1 request a second across the whole
  deployment, booked in the database by `wait_for_musicbrainz`). Results are cached for everyone. Runs on one
  background thread per process, fed by an in-memory queue (`schedule`).
- **Recommendations** (`backend/recommend.py`): candidates only from real Last.fm similarity data; Claude may
  reorder and explain them, never add. Also the AI summary and the mixtape's liner notes.
- **Swipe** (`backend/swipe.py`, `backend/taste.py`): one song at a time; swipes re-weight artists and genres.
- **Song of the Day** (`backend/song_of_the_day.py`): one never-heard song a day, stored so it stays fixed.
- **Chat** (`backend/chat.py`): Claude (`llm.CHAT_MODEL`) answers questions with fixed read-only tools scoped
  to the caller's profile. `backend/llm.py` holds model ids; `backend/local_claude.py` uses the local Claude Code
  CLI when `CLAUDE_LOCAL=1`.

## Pitfalls

- **Every AI feature must work with no API key** (plain fallback). Tests run with no key and no network.
- **LLM output is untrusted**: clean it (`validation.clean_text`), cap its length, check it against the candidate
  list or facts it was given, and the page escapes it. Never let the model add songs, run SQL or see another
  profile.
- Song/artist matching ignores case and punctuation in places (`song_of_the_day._key`, `recommend._norm`); keep
  matching consistent when you touch one.
- External services fail: a lookup error must not be cached as "no data" forever (issue #23), and the queue is
  lost on restart (issue #24).
- The Last.fm API key became paid; genres and recommendations depend on it. Don't add more Last.fm calls without
  saying so in the PR.
- Swipe should get real track ids and art from `spotify.search_track`, like Song of the Day (issue #35).

## Tests

- `tests/test_swipe.py`, `tests/test_song_of_the_day.py`, `tests/test_chat.py`, plus enrichment/recommendation
  cases in `tests/test_app.py`. External APIs are always mocked (monkeypatch the lookup functions).
- Run: `.venv/bin/python -m pytest -q tests/test_swipe.py tests/test_song_of_the_day.py tests/test_chat.py`,
  then `make ready`.
