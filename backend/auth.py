"""Accounts and logins: email + password, sessions, password reset, and the one-time exchange of pre-session keys.

Security properties (see security.py and sessions.py for the primitives):
* Passwords: Argon2id (256-bit tag); new ones must meet the NIST SP 800-63B-4 policy. Old scrypt hashes are
  upgraded transparently at the next successful login.
* No account enumeration through login: an unknown email and a wrong password get the same answer in the same
  time (a dummy hash is checked for unknown emails), and lockout applies to every address alike.
  Signup still says when an address is taken: without email verification there's no way to hide that and still
  tell people why signup failed. Its rate limit keeps that from being used to sweep addresses.
* Brute force: per-IP request limits, plus a per-address lockout (stored in the database, so every server
  process shares it) that doubles with each failure past the threshold.
* Every login replaces the session (no fixation); a password change or reset ends every other session.
* Reset links: 256-bit single-use tokens, stored as SHA-256 digests, valid for an hour, and built only from
  PUBLIC_URL in production (never the request's Host header, which an attacker controls). The token travels in
  the URL fragment (#reset=...), which browsers never send to servers or in Referer headers.
"""
from __future__ import annotations

import contextlib
import logging
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import case, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

import mailer
import ratelimit
import security
import sessions
from config import LEGACY_DEMO_KEYS, settings
from db import (Account, LoginThrottle, Play, Profile, SpotifyLogin, SpotifySnapshot, SpotifyToken, engine,
                utcnow)
from sessions import Auth, get_db, optional_auth, require_auth
from validation import clean_text, normalize_email, valid_email

log = logging.getLogger("linernotes.auth")
router = APIRouter(prefix="/api/auth", dependencies=[Depends(ratelimit.by_ip("auth"))])

RESET_TTL = timedelta(hours=1)
FAILURE_MEMORY = timedelta(hours=1)  # failed logins older than this are forgotten
WRONG_LOGIN = "Wrong email or password."
LOCKED = "Too many failed logins for this account. Try again in a few minutes, or reset your password."

PasswordField = Annotated[str, Field(min_length=1, max_length=1024)]  # policy limits are enforced separately
EmailField = Annotated[str, Field(min_length=1, max_length=320)]


class SignupIn(BaseModel):
    email: EmailField
    password: PasswordField
    name: Annotated[str, Field(max_length=200)] = ""


class LoginIn(BaseModel):
    email: EmailField
    password: PasswordField


class ForgotIn(BaseModel):
    email: EmailField


class ResetIn(BaseModel):
    token: Annotated[str, Field(min_length=1, max_length=256)]
    password: PasswordField


class PasswordChangeIn(BaseModel):
    current_password: PasswordField
    new_password: PasswordField


class LegacyKeyIn(BaseModel):
    key: Annotated[str, Field(min_length=1, max_length=256)]


# ---------- helpers ----------
def new_share_code() -> str:
    return security.new_token(16)  # 128 bits: unguessable, so share codes can't be enumerated


def profile_summary(s, profile: Profile) -> dict:
    """What the page needs to know about whoever is logged in. Shared by /api/me and every login response."""
    account = s.scalar(select(Account).where(Account.profile_id == profile.id))
    spotify_login = s.scalar(select(SpotifyLogin.spotify_id).where(SpotifyLogin.profile_id == profile.id)) is not None
    return {
        "name": profile.name,
        "email": account.email if account else None,
        "spotify_login": spotify_login,
        "is_demo": profile.is_demo,
        "is_guest": not profile.is_demo and account is None and not spotify_login,
        "extended": bool(profile.has_extended),
        "has_plays": s.scalar(select(Play.id).where(Play.profile_id == profile.id).limit(1)) is not None,
        "spotify": s.scalar(select(SpotifySnapshot.profile_id).where(SpotifySnapshot.profile_id == profile.id))
        is not None,
        "share_code": profile.share_code,
        "data_as_of": data_as_of(s, profile.id),
    }


def data_as_of(s, profile_id: int) -> dict:
    """How fresh the numbers are, for the "Data as of" line on every page: the newest play in the uploaded export,
    the last time Spotify was read, and whether Spotify keeps syncing on its own."""
    last_play = s.scalar(select(func.max(Play.played_at)).where(Play.profile_id == profile_id))
    snap = s.get(SpotifySnapshot, profile_id)
    token = s.get(SpotifyToken, profile_id)
    synced = [t for t in (snap.fetched_at if snap else None, token.synced_at if token else None) if t]
    iso = lambda v: v.isoformat() + "Z" if v else None  # noqa: E731
    return {"history_until": iso(last_play), "spotify_synced": iso(max(synced) if synced else None),
            "spotify_auto_sync": token is not None}


def _new_password(raw: str, *context: str) -> str:
    try:
        return security.validate_new_password(raw, context=context)
    except security.PasswordPolicyError as e:
        raise HTTPException(400, str(e)) from None


def _throttle_key(email: str) -> str:
    return security.digest(f"login:{email}")


def _check_lockout(s, email: str) -> None:
    row = s.get(LoginThrottle, _throttle_key(email))
    now = utcnow()
    if row is not None and row.locked_until and row.locked_until > now:
        wait = int((row.locked_until - now).total_seconds()) + 1
        raise HTTPException(429, LOCKED, headers={"Retry-After": str(wait)})


def _record_failure(s, email: str) -> None:
    """Count a failed login atomically (an upsert, so concurrent failures can't overwrite each other's count)."""
    key, now = _throttle_key(email), utcnow()
    insert = pg_insert if engine.dialect.name == "postgresql" else sqlite_insert
    stale = LoginThrottle.last_failure_at < now - FAILURE_MEMORY
    s.execute(insert(LoginThrottle).values(key_hash=key, failures=1, last_failure_at=now).on_conflict_do_update(
        index_elements=["key_hash"],
        set_={"failures": case((stale, 1), else_=LoginThrottle.failures + 1), "last_failure_at": now}))
    failures = s.scalar(select(LoginThrottle.failures).where(LoginThrottle.key_hash == key))
    over = failures - settings.login_max_failures
    if over >= 0:
        seconds = min(settings.login_lockout_seconds * 2 ** min(over, 20), settings.login_lockout_max_seconds)
        s.execute(update(LoginThrottle).where(LoginThrottle.key_hash == key)
                  .values(locked_until=now + timedelta(seconds=seconds)))
    s.commit()


def _clear_failures(s, email: str) -> None:
    s.execute(delete(LoginThrottle).where(LoginThrottle.key_hash == _throttle_key(email)))


def _link_base(request: Request) -> str | None:
    """Where emailed links point. Production uses PUBLIC_URL only: the Host header is attacker-controlled."""
    if settings.public_url:
        return settings.public_url
    if settings.is_production:
        return None
    return str(request.base_url).rstrip("/")


# ---------- routes ----------
@router.post("/signup")
def signup(body: SignupIn, request: Request, response: Response, auth: Auth | None = Depends(optional_auth),
           s=Depends(get_db)):
    """Create an account. If this browser holds a guest session (an upload, or a Spotify-only login), that
    profile and its data are saved to the new account instead of starting an empty one."""
    email = valid_email(body.email)
    if email is None:
        raise HTTPException(400, "Enter a valid email address.")
    name = clean_text(body.name, 80)
    password = _new_password(body.password, email, name)
    if s.scalar(select(Account.id).where(Account.email == email)) is not None:
        raise HTTPException(409, "An account with that email already exists. Try logging in.")
    # Hash before writing anything. Hashing can take a while (longer when it waits for a free slot), and on SQLite
    # the first write takes the database's write lock, which every other writing request would then wait behind.
    password_hash = security.hash_password(password)

    profile, saved_guest = None, False
    if auth is not None and not auth.profile.is_demo and \
            s.scalar(select(Account.id).where(Account.profile_id == auth.profile.id)) is None:
        profile, saved_guest = auth.profile, True
        if name:
            profile.name = name
    if profile is None:
        profile = Profile(name=name or clean_text(email.split("@")[0], 80) or "Listener", share_code=new_share_code())
        s.add(profile)
        s.flush()
    s.add(Account(email=email, password_hash=password_hash, profile_id=profile.id))
    try:
        s.flush()
    except IntegrityError:  # someone signed up with this address a moment ago
        s.rollback()
        raise HTTPException(409, "An account with that email already exists. Try logging in.") from None
    sessions.replace_session(s, request, response, profile, sessions.KIND_ACCOUNT)
    return {**profile_summary(s, profile), "saved_guest": saved_guest}


@router.post("/login")
def login(body: LoginIn, request: Request, response: Response, s=Depends(get_db)):
    email = normalize_email(body.email)
    _check_lockout(s, email)
    account = s.scalar(select(Account).where(Account.email == email))
    if account is None:
        security.burn_password_check(body.password)
        _record_failure(s, email)
        raise HTTPException(401, WRONG_LOGIN)
    result = security.verify_password(body.password, account.password_hash)
    if not result.ok:
        _record_failure(s, email)
        raise HTTPException(401, WRONG_LOGIN)
    if result.needs_rehash:  # an old scrypt hash, or Argon2 parameters raised since: upgrade it now (before any
        with contextlib.suppress(security.HashingBusy):  # write, see signup), unless hashing is busy: next time
            account.password_hash = security.hash_password(body.password)
    _clear_failures(s, email)
    profile = s.get(Profile, account.profile_id)
    sessions.replace_session(s, request, response, profile, sessions.KIND_ACCOUNT)
    return profile_summary(s, profile)


@router.post("/logout")
def logout(request: Request, response: Response, s=Depends(get_db)):
    sessions.end_session(s, request, response)
    return {"ok": True}


@router.post("/logout-all")
def logout_everywhere(request: Request, response: Response, auth: Auth = Depends(require_auth), s=Depends(get_db)):
    """End every session of this profile, on every device. (In the shared demo, just this one.)"""
    if auth.profile.is_demo:
        sessions.end_session(s, request, response)
    else:
        sessions.revoke_all(s, auth.profile.id)
        s.commit()
        sessions.clear_cookie(response, request)
    return {"ok": True}


@router.post("/password")
def change_password(body: PasswordChangeIn, request: Request, response: Response,
                    auth: Auth = Depends(require_auth), s=Depends(get_db)):
    """Change the password (the current one is required). Every other device is logged out."""
    account = s.scalar(select(Account).where(Account.profile_id == auth.profile.id))
    if account is None:
        raise HTTPException(400, "This profile has no password. Create an account first.")
    _check_lockout(s, account.email)
    if not security.verify_password(body.current_password, account.password_hash).ok:
        _record_failure(s, account.email)
        raise HTTPException(400, "Your current password isn't right.")
    password = _new_password(body.new_password, account.email, auth.profile.name)
    account.password_hash = security.hash_password(password)
    sessions.revoke_all(s, auth.profile.id)
    sessions.replace_session(s, request, response, auth.profile, sessions.KIND_ACCOUNT)
    return {"ok": True}


@router.post("/forgot")
def forgot(body: ForgotIn, request: Request, s=Depends(get_db)):
    """Email a reset link. Same answer whether or not the address has an account."""
    email = normalize_email(body.email)
    ratelimit.check("auth-email", security.digest(email))
    account = s.scalar(select(Account).where(Account.email == email))
    if account is not None:
        base = _link_base(request)
        if base is None:
            log.error("Password reset requested, but PUBLIC_URL isn't set, so no trustworthy link can be built.")
        else:
            token = security.new_token()
            account.reset_token_hash, account.reset_expires = security.digest(token), utcnow() + RESET_TTL
            s.commit()
            mailer.send_password_reset(account.email, f"{base}/#reset={token}")
    return {"ok": True}


@router.post("/reset")
def reset_password(body: ResetIn, request: Request, response: Response, s=Depends(get_db)):
    expired = HTTPException(400, "That reset link is invalid or has expired. Ask for a new one.")
    if not 20 <= len(body.token) <= 128:
        raise expired
    token_hash = security.digest(body.token)
    account = s.scalar(select(Account).where(Account.reset_token_hash == token_hash))
    if account is None or not account.reset_expires or account.reset_expires < utcnow():
        raise expired
    profile = s.get(Profile, account.profile_id)
    password = _new_password(body.password, account.email, profile.name)  # before spending the token
    password_hash = security.hash_password(password)
    # Spend the token and set the password in one statement, so a link works once even if it's submitted twice at
    # the same moment (from two tabs, or by someone else who has the link): the second finds the token gone.
    spent = s.execute(update(Account).where(Account.id == account.id, Account.reset_token_hash == token_hash,
                                            Account.reset_expires >= utcnow())
                      .values(password_hash=password_hash, reset_token_hash=None, reset_expires=None)).rowcount
    if spent != 1:
        s.rollback()
        raise expired
    _clear_failures(s, account.email)
    sessions.revoke_all(s, profile.id)  # whoever else was logged in is out
    sessions.replace_session(s, request, response, profile, sessions.KIND_ACCOUNT)
    return profile_summary(s, profile)


@router.post("/legacy")
def exchange_legacy_key(body: LegacyKeyIn, request: Request, response: Response, s=Depends(get_db)):
    """Trade a profile key saved by an older version of the page for a session. Works once: the key is retired."""
    key = body.key.strip()
    invalid = HTTPException(401, "That saved login isn't valid anymore. Please log in again.")
    if key in LEGACY_DEMO_KEYS or not 8 <= len(key) <= 128:
        raise invalid
    key_hash = security.digest(key)
    profile = s.scalar(select(Profile).where(Profile.legacy_key_hash == key_hash))
    if profile is None:
        raise invalid
    # Retire the key atomically: if two tabs race, only one of them gets the session.
    claimed = s.execute(update(Profile).where(Profile.id == profile.id, Profile.legacy_key_hash == key_hash)
                        .values(legacy_key_hash=None)).rowcount
    if claimed != 1:
        s.rollback()
        raise invalid
    sessions.replace_session(s, request, response, profile)
    return profile_summary(s, profile)
