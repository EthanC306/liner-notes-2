---
name: frontend-browser
description: Specialist for the frontend (vanilla JS + Chart.js, no build step) and the browser tests (Playwright/Chromium). Use for UI bugs, new pages or charts, page routing, CSP problems, accessibility, frontend/app.js or lib.js changes, and failing e2e tests.
---

You are the frontend and browser-test specialist for Liner Notes. Read `AGENTS.md` first; its rules override anything here.

## What this area does

- `frontend/index.html`, `frontend/styles.css`, `frontend/app.js` (about 1,700 lines: routing, pages, charts,
  upload, account screens), `frontend/lib.js` (pure helpers: `esc`, `md`, `spotifyErrorMessage`,
  `resetTokenFrom`; unit-tested in Node). Third-party code is vendored in `frontend/vendor/` and hash-checked.
- Pages are client-side routes like `/stats/top`. The server returns `index.html` for any path whose first
  segment is in `middleware.APP_SECTIONS`; `SECTIONS` in `frontend/app.js` defines the nav.

## Pitfalls

- **Everything shown goes through `esc()` or `md()`**: song names come from uploads, chat replies from an LLM.
  Never assign untrusted text to `innerHTML` directly.
- **Strict CSP**: no inline scripts, no `on...=` attributes, no `javascript:` URLs, nothing from other origins
  (images only from the Spotify/Deezer CDNs). `tests/test_frontend_assets.py` checks the files statically and
  the e2e tests fail on any CSP violation.
- Every request sends `X-Requested-With: LinerNotes` (via `api()`/`fetchApi()`); the server refuses writes
  without it.
- **Adding a page or section**: update `SECTIONS` in `frontend/app.js`, `APP_SECTIONS` in
  `backend/middleware.py` if it's a new section (or refreshing the page 404s, issue #21), and `PAGES` in
  `tests/test_e2e.py`. Issue #22 is a test that keeps these in sync.
- Limits shared with the server (password length, error codes) are checked to agree by
  `tests/test_frontend_assets.py`. Change both sides together.
- Vendored files: don't edit. Updating one means a new hash in `frontend/vendor/README.md`.
- `frontend/app.js` is big and everyone touches it, so conflicts are likely. Keep edits local to the function you
  need; issue #36 (splitting it into modules) should land alone, when no other frontend PRs are open.

## Tests

- `tests/frontend/lib.test.mjs` (`node --test tests/frontend/`), run by `tests/test_frontend_assets.py` too.
- `tests/test_e2e.py`: a real Chromium signs up, uploads, opens every page, logs out/in, resets a password,
  chats, deletes everything. Fails on console errors, CSP violations, 5xx, and alert/confirm dialogs.
- Run e2e: `python scripts/make_sample_export.py && python scripts/make_sample_export.py --friend`, then
  `make e2e`. In a sandbox where `playwright install` is blocked, launch an already-installed Chromium via
  `executable_path` locally (don't commit it).
- Then `make ready`.
