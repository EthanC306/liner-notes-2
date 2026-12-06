"""Login sessions: an opaque random token in an HttpOnly cookie, and the FastAPI dependencies that check it.

Why a cookie instead of a key the page keeps in localStorage: JavaScript can't read an HttpOnly cookie, so a
script injected into the page can't steal the login (OWASP Session Management and HTML5 Security cheat sheets).
SameSite=Lax keeps other sites' POSTs from carrying it, and middleware.CSRFMiddleware rejects any state-changing
request that doesn't prove it came from this app's own pages.

* Token: 256 bits from the OS CSPRNG. The database stores only its SHA-256 digest (security.digest).
* Lifetime: sliding. Each use (at most once an hour, to keep writes cheap) pushes expiry out by the idle window,
  never past the absolute cap. Guests have no cap: they have no password to log back in with.
* Rotation: logging in, signing up and changing password replace the session, so a session ID planted before
  login (session fixation) is worthless after it. Password changes and resets end every other session.
* Over HTTPS the cookie is named with the __Host- prefix, which the browser only accepts when it's Secure,
  host-only (no Domain) and Path=/: a sibling subdomain or a plain-HTTP response can't plant or overwrite it.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy import delete, select

import security
from config import settings
from db import Account, AuthSession, Profile, SessionLocal, SpotifyLogin, utcnow

COOKIE_NAME = "ln_session"
SECURE_COOKIE_NAME = "__Host-ln_session"
MAX_TOKEN_LENGTH = 128  # bound what gets hashed; real tokens are 43 characters
TOUCH_INTERVAL = timedelta(hours=1)

KIND_ACCOUNT, KIND_GUEST, KIND_DEMO = "account", "guest", "demo"
FAR_FUTURE = datetime(9999, 1, 1)


def get_db():
    """One database session per request, shared by every dependency and the route itself."""
    with SessionLocal() as s:
        yield s


@dataclass(slots=True)
class Auth:
    session: AuthSession
    profile: Profile
    token: str


def is_https(request: Request) -> bool:
    """Whether the browser reached us over HTTPS (see Settings.https_only for production behind a proxy)."""
    return request.url.scheme == "https" or settings.https_only


def _lifetimes(kind: str) -> tuple[timedelta, timedelta | None]:
    """(idle window, absolute cap) for a session kind."""
    if kind == KIND_DEMO:
        hours = timedelta(hours=settings.demo_session_hours)
        return hours, hours
    if kind == KIND_GUEST:
        return timedelta(days=settings.guest_session_idle_days), None
    return timedelta(days=settings.session_idle_days), timedelta(days=settings.session_max_days)


def kind_for(s, profile: Profile) -> str:
    """Account sessions for profiles someone can log back into (email or Spotify); guest sessions otherwise."""
    if profile.is_demo:
        return KIND_DEMO
    if s.scalar(select(Account.id).where(Account.profile_id == profile.id)) is not None:
        return KIND_ACCOUNT
    if s.scalar(select(SpotifyLogin.spotify_id).where(SpotifyLogin.profile_id == profile.id)) is not None:
        return KIND_ACCOUNT
    return KIND_GUEST


# ---------- cookies ----------
def _set_cookie(response: Response, request: Request, token: str, lifetime: timedelta) -> None:
    secure = is_https(request)
    response.set_cookie(
        SECURE_COOKIE_NAME if secure else COOKIE_NAME, token,
        max_age=max(1, int(lifetime.total_seconds())), path="/", secure=secure, httponly=True, samesite="lax",
    )


def clear_cookie(response: Response, request: Request) -> None:
    for name in (SECURE_COOKIE_NAME, COOKIE_NAME):
        response.delete_cookie(name, path="/", secure=name.startswith("__Host-") or is_https(request),
                               httponly=True, samesite="lax")


def read_token(request: Request) -> str | None:
    token = request.cookies.get(SECURE_COOKIE_NAME)
    if token is None and not is_https(request):
        # The plain name is only honored over plain HTTP (local use). Over HTTPS it could have been planted by
        # someone on the network or a sibling subdomain, which the __Host- name rules out.
        token = request.cookies.get(COOKIE_NAME)
    return token if token and len(token) <= MAX_TOKEN_LENGTH else None


# ---------- lifecycle ----------
def start_session(s, request: Request, response: Response, profile: Profile, kind: str | None = None) -> Auth:
    """Create a session for `profile`, commit (together with anything else pending), and set its cookie."""
    kind = kind or kind_for(s, profile)
    idle, cap = _lifetimes(kind)
    now, token = utcnow(), security.new_token()
    absolute = now + cap if cap else None
    row = AuthSession(token_hash=security.digest(token), profile_id=profile.id, kind=kind, created_at=now,
                      last_seen_at=now, expires_at=min(now + idle, absolute or FAR_FUTURE),
                      absolute_expires_at=absolute)
    s.add(row)
    s.commit()
    _set_cookie(response, request, token, row.expires_at - now)
    return Auth(row, profile, token)


def end_session(s, request: Request, response: Response) -> None:
    """Revoke the request's session (if any) and clear the cookie. Safe to call when logged out."""
    token = read_token(request)
    if token:
        s.execute(delete(AuthSession).where(AuthSession.token_hash == security.digest(token)))
        s.commit()
    clear_cookie(response, request)


def revoke_all(s, profile_id: int, *, keep: AuthSession | None = None) -> int:
    """End every session of a profile (except `keep`). The caller commits. Returns how many ended."""
    stmt = delete(AuthSession).where(AuthSession.profile_id == profile_id)
    if keep is not None:
        stmt = stmt.where(AuthSession.id != keep.id)
    return s.execute(stmt).rowcount or 0


def replace_session(s, request: Request, response: Response, profile: Profile, kind: str | None = None) -> Auth:
    """Swap the request's session (if any) for a fresh one on `profile`: no token survives a login."""
    token = read_token(request)
    if token:
        s.execute(delete(AuthSession).where(AuthSession.token_hash == security.digest(token)))
    return start_session(s, request, response, profile, kind)


def _lookup(s, request: Request, response: Response) -> Auth | None:
    token = read_token(request)
    if not token:
        return None
    row = s.scalar(select(AuthSession).where(AuthSession.token_hash == security.digest(token)))
    if row is None:
        return None
    now = utcnow()
    if row.expires_at <= now:
        s.delete(row)
        s.commit()
        return None
    profile = s.get(Profile, row.profile_id)
    if profile is None:
        return None
    if now - row.last_seen_at >= TOUCH_INTERVAL:
        idle, _ = _lifetimes(row.kind)
        row.last_seen_at = now
        row.expires_at = min(now + idle, row.absolute_expires_at or FAR_FUTURE)
        s.commit()
        _set_cookie(response, request, token, row.expires_at - now)
    return Auth(row, profile, token)


# ---------- dependencies ----------
def optional_auth(request: Request, response: Response, s=Depends(get_db)) -> Auth | None:
    return _lookup(s, request, response)


def require_auth(auth: Auth | None = Depends(optional_auth)) -> Auth:
    if auth is None:
        raise HTTPException(401, "Please log in again.")
    return auth


def current_profile(auth: Auth = Depends(require_auth)) -> Profile:
    return auth.profile


def writable_profile(profile: Profile = Depends(current_profile)) -> Profile:
    """The current profile, if it may be changed. The shared demo profiles never may."""
    if profile.is_demo:
        raise HTTPException(403, "The demo is shared by everyone, so it's read-only. "
                                 "Upload your own export or create an account to do that.")
    return profile
