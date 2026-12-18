"""Background housekeeping, run every MAINTENANCE_INTERVAL_SECONDS on one daemon thread per server process.

* Expired sessions, Spotify login states and reset tokens are deleted: a credential that can't be used anymore
  shouldn't sit in the database.
* Login-throttle rows are dropped once they're stale and no longer locking anything.
* Guest data nobody can reach anymore is erased (GDPR storage limitation, Art. 5(1)(e)). A guest profile has no
  password, email or Spotify link: its only way in is a session cookie. Once every one of its sessions has
  expired (GUEST_SESSION_IDLE_DAYS without a visit), no one can ever open it again, so it is deleted.
  Profiles that can still be reached are never touched: accounts, Spotify-linked profiles, the shared demo, and
  profiles whose pre-session key hasn't been exchanged yet.

* Spotify's recently-played list is pulled for every connected listener whose last sync is older than
  spotify.SYNC_EVERY. Spotify only returns the last 50 plays, so without this, plays between logins were lost.

Every step is idempotent (a DELETE, or an upsert keyed by play time), so several processes running it at once is
harmless.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, exists, or_, select, update

from config import settings
from db import (Account, AuthSession, LoginThrottle, OAuthState, Profile, SessionLocal, SpotifyLogin, delete_profile,
                utcnow)

log = logging.getLogger("linernotes.maintenance")

THROTTLE_MEMORY = timedelta(hours=1)  # matches auth.FAILURE_MEMORY: older failures no longer count
GUEST_GRACE = timedelta(days=1)  # never erase a profile younger than this, whatever its sessions say
GUEST_BATCH = 100  # profiles erased per run, so one run never holds the write lock for long


def unreachable_guests(s, now: datetime, limit: int = GUEST_BATCH) -> list[int]:
    """Ids of guest profiles with no way back in: no account, no Spotify link, not the demo, no unexchanged
    legacy key, and no live session."""
    return list(s.scalars(
        select(Profile.id).where(
            Profile.demo_role.is_(None),
            Profile.legacy_key_hash.is_(None),
            or_(Profile.created_at.is_(None), Profile.created_at < now - GUEST_GRACE),
            ~exists().where(Account.profile_id == Profile.id),
            ~exists().where(SpotifyLogin.profile_id == Profile.id),
            ~exists().where(and_(AuthSession.profile_id == Profile.id, AuthSession.expires_at > now)),
        ).order_by(Profile.id).limit(limit)))


def run_once(now: datetime | None = None) -> dict[str, int]:
    """One maintenance pass. Returns how many rows of each kind were removed."""
    now = now or utcnow()
    counts: dict[str, int] = {}
    with SessionLocal() as s:
        counts["sessions"] = s.execute(delete(AuthSession).where(AuthSession.expires_at <= now)).rowcount or 0
        counts["oauth_states"] = s.execute(delete(OAuthState).where(OAuthState.expires_at <= now)).rowcount or 0
        counts["login_throttle"] = s.execute(delete(LoginThrottle).where(
            LoginThrottle.last_failure_at < now - THROTTLE_MEMORY,
            or_(LoginThrottle.locked_until.is_(None), LoginThrottle.locked_until <= now))).rowcount or 0
        counts["reset_tokens"] = s.execute(
            update(Account).where(Account.reset_expires.is_not(None), Account.reset_expires <= now)
            .values(reset_token_hash=None, reset_expires=None)).rowcount or 0
        s.commit()

        counts["guests"] = 0
        if settings.guest_retention_enabled:
            for pid in unreachable_guests(s, now, GUEST_BATCH):
                delete_profile(s, pid)
                s.commit()  # one profile per transaction: a failure leaves the others untouched
                counts["guests"] += 1
    import spotify  # deferred: spotify pulls in the web app's modules, which the tests load separately
    try:
        counts["spotify_synced"] = spotify.sync_due(now)
    except Exception:  # Spotify being down must not stop the cleanup above from being reported
        log.exception("Spotify sync failed")
        counts["spotify_synced"] = 0
    if any(counts.values()):
        log.info("Maintenance: %s", ", ".join(f"{n} {kind}" for kind, n in counts.items() if n))
    return counts


# ---------- the thread ----------
_stop = threading.Event()
_thread: threading.Thread | None = None
_lock = threading.Lock()


def _loop() -> None:
    while not _stop.is_set():
        try:
            run_once()
        except Exception:  # a failed pass is logged and retried next interval; the thread must survive
            log.exception("Maintenance pass failed")
        _stop.wait(settings.maintenance_interval_seconds)


def start() -> None:
    """Start the maintenance thread (once per process). A no-op when MAINTENANCE_ENABLED is off."""
    global _thread
    if not settings.maintenance_enabled:
        return
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="maintenance", daemon=True)
        _thread.start()


def stop(timeout: float = 5.0) -> None:
    global _thread
    with _lock:
        _stop.set()
        if _thread is not None:
            _thread.join(timeout)
            _thread = None
