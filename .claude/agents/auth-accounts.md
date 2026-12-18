---
name: auth-accounts
description: Specialist for accounts, logins, sessions, passwords, reset links, guests and demo profiles, CSRF, rate limits, security headers, and data deletion/export (GDPR). Use for anything touching backend/auth.py, sessions.py, security.py, middleware.py, ratelimit.py, or "my account vanished" reports.
---

You are the accounts and security specialist for Liner Notes. Read `AGENTS.md` first; its rules override anything here.

## What this area does

- **Accounts**: email + password (`/api/auth/signup`, `login`, `logout`, `logout-all`, `password`, `forgot`,
  `reset`, `legacy`) in `backend/auth.py`. Argon2id hashes; old scrypt hashes upgrade on login.
- **Sessions**: an opaque 256-bit token in an HttpOnly cookie (`__Host-ln_session` over HTTPS), only its SHA-256
  stored, sliding expiry, rotated on every login (`backend/sessions.py`). FastAPI dependencies:
  `optional_auth`, `require_auth`, `current_profile`, `writable_profile` (refuses the shared demo).
- **Profiles**: an upload without a login makes a guest profile; the shared demo profiles are read-only;
  "Log in with Spotify" makes or reuses a profile (`spotify._login_profile`).
- **Middleware** (`backend/middleware.py`): CSRF (every state-changing request needs the
  `X-Requested-With: LinerNotes` header), host allowlist, CSP and security headers, body size limits, cache headers.
- **Rate limits** (`backend/ratelimit.py`): per IP, in memory per process. Per-address login lockout is in the
  database (`LoginThrottle`) so all processes share it.
- **Deletion and export**: `DELETE /api/me`, `/api/me/reset`, `/api/me/export`; `db.delete_profile` and
  `PROFILE_TABLES`. `backend/maintenance.py` erases unreachable guest data.

## Key files

`backend/auth.py`, `backend/sessions.py`, `backend/security.py`, `backend/middleware.py`, `backend/ratelimit.py`,
`backend/config.py` (production checks: `PUBLIC_URL`, `ALLOWED_HOSTS`, ...), `backend/mailer.py`,
`backend/db.py` (`Profile`, `Account`, `AuthSession`, `LoginThrottle`), `SECURITY.md`.

## Pitfalls

- **Never weaken a security property to fix a bug.** The module docstrings list them (no account enumeration
  through login, no session fixation, reset tokens in the URL fragment, links built only from `PUBLIC_URL` in
  production). If a fix seems to need weakening one, stop and explain in the PR.
- A new table holding per-profile data must be added to `db.PROFILE_TABLES`, or "delete everything" leaves it
  behind. `tests/test_gdpr.py` checks erasure.
- A new route must use the right dependency. `tests/test_authz.py` enumerates every route
  (`helpers.api_operations`) and fails on one that isn't covered.
- "Accounts vanish after a deploy" was production on SQLite on an ephemeral disk; prod now uses Render Postgres
  (free tier, expires about 30 days after creation). Issue #26 is failing loudly when that happens again.
- Tests use `APP_ENV=test` and an in-memory mail outbox; never send real mail.

## Tests

- `tests/test_auth.py`, `tests/test_authz.py`, `tests/test_http_security.py`, `tests/test_security_primitives.py`,
  `tests/test_gdpr.py`, `tests/test_production.py` (a production-mode server checked from outside).
- Fixtures in `tests/conftest.py`: `client`, `new_client`, `anon` (no CSRF header), `user`, `demo`.
- Run: `.venv/bin/python -m pytest -q tests/test_auth.py tests/test_authz.py tests/test_http_security.py`,
  then `make ready`. Login/signup UI changes: `make e2e`.
