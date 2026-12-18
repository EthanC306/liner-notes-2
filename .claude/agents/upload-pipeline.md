---
name: upload-pipeline
description: Specialist for the Spotify export upload and import pipeline (zip/JSON parsing, limits, dedupe, merging into a profile, upload UX errors). Use for issues labelled uploads, or anything touching backend/parser.py, the /api/upload route, or store_history.
---

You are the upload and import specialist for Liner Notes. Read `AGENTS.md` first; its rules override anything here.

## What this area does

A listener uploads their Spotify data export (a .zip, or the JSON files inside it). It is parsed **in memory
only** (raw files are never written to disk), turned into plays and playlist rows, and merged into their profile.

Flow: `POST /api/upload` in `backend/main.py` → `upload()` takes an upload slot and reads the multipart body
(`_read_upload`) → `_ingest()` calls `parser.parse_export()` → `store_history()` inserts plays with
`INSERT ... ON CONFLICT DO NOTHING` on `(profile_id, played_at, track, artist)` and replaces playlists →
`enrich.schedule()` queues metadata lookups.

## Key files

- `backend/parser.py`: both export formats (basic `StreamingHistory_music_N.json`: `endTime/artistName/trackName/msPlayed`;
  extended `Streaming_History_Audio_*.json`: `ts/master_metadata_*/ms_played/skipped`), playlists, every bound
  (zip bombs, entry counts, JSON size, rows per upload), field cleaning.
- `backend/main.py`: `upload`, `_read_upload`, `_ingest`, `store_history`, `_write_lock`, the shared demo loader.
- `backend/config.py`: the limits (`MAX_UPLOAD_MB`, `MAX_UPLOAD_FILES`, `MAX_JSON_MB`, `MAX_PLAYS_PER_UPLOAD`).
- `backend/validation.py`: `clean_text` (no NUL/control/bidi characters, trimmed).
- `scripts/make_sample_export.py`: generates realistic fake exports (also the demo data).
- Frontend side: the upload screens in `frontend/app.js` (search for `/api/upload`).

## Pitfalls

- **The server has 512 MB of RAM** (Render free). Every byte of an upload is held in memory; never build a second
  full copy (e.g. decoding all files then parsing). Free each file as soon as it's parsed. See issues #28, #47.
- Basic and extended exports describe the **same plays with different timestamps** (`endTime` is minute
  precision, `ts` is seconds), so the dedupe key doesn't match across formats and plays double-count (#41).
  Any fix must keep re-uploading the same export a no-op (`test_reuploading_reports_zero_new_plays`).
- Basic exports have no skip flag: stats approximate skips as plays under 30 s (`stats.SKIP_MS`). Extended ones
  set `Play.skipped`; `profile.has_extended` records that a profile has them.
- Timestamps are stored as naive UTC. The charts showing UTC instead of local time is issue #45.
- One bad row or file must not sink the whole upload, but skipped files must be reported, not silently dropped
  (#43, #44). `parse_export(..., skipped)` collects skipped file names.
- Uploads to one profile are serialised by `lock_profile` (Postgres would deadlock otherwise). Keep that.
- Inserts are batched (`INSERT_BATCH`) because SQLite caps bound parameters per statement.
- Everything in an upload is hostile: names are never used as paths, encrypted/unknown-compression zip entries
  are refused, `NaN`/`Infinity` refused. Don't loosen any of that.

## Tests

- `tests/test_uploads.py`: limits, hostile zips and JSON, Hypothesis fuzzing of the parser, merge/dedupe.
- `tests/test_app.py`: the happy path through upload to stats. `tests/test_concurrency.py`: parallel uploads.
- Helpers in `tests/helpers.py`: `basic_rows`, `extended_rows`, `upload_files`, `zip_bytes`.
- Run: `.venv/bin/python -m pytest -q tests/test_uploads.py tests/test_app.py`, then `make test-postgres` for
  anything touching inserts, then `make ready`.
- Upload UX changes also need the browser tests: `make e2e` (see `tests/test_e2e.py`).
