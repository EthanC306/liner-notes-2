# Security

## Reporting a vulnerability

Please report it privately through GitHub: the repository's **Security** tab → **Report a vulnerability**.
Don't open a public issue. Include what you found, how to reproduce it, and what it lets someone do.

## How the app protects accounts and data

**Passwords** (NIST SP 800-63B-4)
* Stored as Argon2id hashes: 64 MiB of memory, 3 passes, 4 lanes, a 16-byte random salt and a 256-bit tag
  (RFC 9106's second recommended option). Hashes from before Argon2 are upgraded at the next login.
* New passwords need at least 15 characters (up to 256, any characters, spaces included). They're checked
  against common passwords (also padded or in leetspeak), repeated patterns, keyboard and alphabet runs, and
  the account's own email and name. There are no composition rules and no forced periodic changes.
* Each email address is locked after repeated failed logins (10 by default), with the lock doubling up to 15
  minutes. The lock is kept in the database, so it holds across processes and against guesses spread over many IPs.
* Unknown emails take as long to check as real ones, and get the same answer.
* Password checks are capped (memory) and so is the queue for them, so a login flood gets quick 503s instead of
  stalling the server.

**Sessions**
* A 256-bit random token in an `HttpOnly`, `SameSite=Lax` cookie, which is `Secure` and `__Host-` prefixed over
  HTTPS. The database stores only its SHA-256.
* Sessions expire when idle and at a fixed maximum. They're replaced at login, signup and password change.
  "Log out everywhere" and password changes and resets end every other session.
* Password-reset links carry a 256-bit token in the URL fragment, so it's never sent to a server or in a
  Referer header. The database keeps only its SHA-256. A link expires in an hour and works once, even when
  submitted twice at the same moment.

**Spotify login** (OAuth 2.0 with PKCE S256, RFC 9700 / RFC 7636)
* The `state` is single use (claimed atomically), expires in 10 minutes, is stored only as a digest, and is
  bound to the browser that started the login, so a login can't be completed in someone else's browser.
* Spotify access tokens are used once to read your data and never stored. Errors reach the page only as fixed
  codes.

**Requests**
* CSRF: every state-changing request needs the app's own header. Another site can only send that with a CORS
  preflight, which is never granted. Any `Origin` or `Sec-Fetch-Site` the browser sends must also say same-origin
  (in production, `PUBLIC_URL`'s origin only).
* A strict Content-Security-Policy: no inline script, no `eval`, nothing from other origins except artist
  photos from Spotify's and Deezer's image hosts. No framing. `nosniff`, `no-referrer`, COOP/CORP and a
  restrictive Permissions-Policy. HSTS (two years) in production.
* Host-header allowlist. Body-size limits on every route. Per-address rate limits (IPv6 by /64) and per-profile
  limits for costly things (uploads, AI, exports).
* Uploads are parsed in memory with limits on size, file count, zip entries, decompressed size and rows, so a zip
  bomb or a malformed file is refused rather than crashing or filling the disk. Raw files are never stored.
* Everything shown on the page goes through one escaping function. Markdown from the AI is rendered by a small
  renderer that emits only its own tags, with no links, images or attributes. Tool calls from the chat model only
  ever see the caller's own data.
* Access logs redact tokens, codes and keys from URLs. Passwords, emails and session tokens are never logged.

**Your data** (GDPR)
* Download everything stored about you as JSON (Art. 15 and 20), or delete all of it (Art. 17).
* Guest profiles nobody can reach anymore (all of their sessions expired) are deleted automatically, along with
  expired sessions, logins in progress and reset links (Art. 5(1)(e)).

## Running it safely

* Use HTTPS, set `PUBLIC_URL=https://...`, and set `FORWARDED_ALLOW_IPS` to your proxy's address only. Never use
  `*` where the app's port can be reached directly, or anyone could fake their IP.
* Keep secrets in the environment or a secret store, never in the image or the repository. `.env` is ignored by
  git and by Docker builds.
* The container runs as an unprivileged user. `docker-compose.yml` also drops every capability, forbids
  privilege escalation, and makes the filesystem read-only except `/data`.
* Dependencies are installed from hash-pinned locks (`--require-hashes`). CI audits them for known
  vulnerabilities, Dependabot proposes updates, and CodeQL scans the code.

### Deleted data and backups

Deletion removes rows, but copies can outlive it:

* **SQLite** runs with `secure_delete`, so deleted rows are overwritten in the file. The WAL file can hold
  recent pages until a checkpoint.
* **Postgres** keeps deleted and updated rows as dead tuples until `VACUUM` reclaims them, and a dropped column's
  old values stay in each row until the row is rewritten. They can also linger in WAL archives and replicas. Use
  disk encryption, keep autovacuum on, and run `VACUUM` after a large erasure if it matters that the bytes are
  gone soon.
* **Backups** hold whatever was in the database when they were taken: erased profiles, old password hashes, and
  hashed tokens. That includes the `.bak` file made before a SQLite migration. Encrypt backups, keep them only as
  long as you need them (delete the migration `.bak` once the upgrade is verified), and treat restoring one as
  undoing erasures since it was made.

## Known limits

* Per-address rate limits are kept in each server process, so N processes allow N times the limit. The
  checks that matter most against attackers (login lockout, single-use tokens) are in the database.
* There's no second factor and no email verification at signup. An account is as strong as its password and
  its email inbox.
