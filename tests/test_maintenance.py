"""Background maintenance: expired credentials are deleted, and guest data nobody can reach anymore is erased
(GDPR Art. 5(1)(e), storage limitation) while every profile that can still be opened is left alone.

Each test runs maintenance against a freshly migrated database of its own (SQLite, and Postgres when
TEST_DATABASE_URL is set), so the counts are exact and the shared test database is untouched.
"""
from __future__ import annotations

import threading
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import sessionmaker

import db
import maintenance
import migrate
import security
from config import settings
from db import (Account, AuthSession, LocalTag, LoginThrottle, Mixtape, OAuthState, Play, PlaylistTrack, Profile,
                SpotifyLogin, SpotifySnapshot, utcnow)

NOW = utcnow()
OLD = NOW - timedelta(days=30)  # well past the one-day grace period for new guests


@pytest.fixture
def world(blank_url, monkeypatch):
    """A migrated database of its own, which maintenance uses instead of the shared one."""
    migrate.upgrade(blank_url)
    engine = db.make_engine(blank_url)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(maintenance, "SessionLocal", Session)
    yield World(Session)
    engine.dispose()


class World:
    """Builds profiles in a known state."""

    def __init__(self, Session):
        self.Session = Session

    def profile(self, *, created: datetime | None = OLD, session_expires: tuple[datetime, ...] = (),
                account: bool = False, spotify: bool = False, demo_role: str | None = None,
                legacy_key: bool = False, data: bool = True) -> int:
        with self.Session() as s:
            p = Profile(name="P", share_code=security.new_token(16), demo_role=demo_role, created_at=created,
                        legacy_key_hash=security.digest(uuid.uuid4().hex) if legacy_key else None)
            s.add(p)
            s.flush()
            if created is None:  # a row from before created_at existed (the ORM would fill in its default)
                s.execute(update(Profile).where(Profile.id == p.id).values(created_at=None))
            for expires in session_expires:
                s.add(AuthSession(token_hash=security.digest(uuid.uuid4().hex), profile_id=p.id, kind="guest",
                                  created_at=OLD, last_seen_at=OLD, expires_at=expires))
            if account:
                s.add(Account(email=f"{uuid.uuid4().hex[:10]}@example.com", password_hash="x", profile_id=p.id))
            if spotify:
                s.add(SpotifyLogin(spotify_id=uuid.uuid4().hex, profile_id=p.id))
            if data:  # one row in every table that holds a profile's own data
                s.add_all([
                    Play(profile_id=p.id, played_at=OLD, track="T", artist="A", ms_played=1000),
                    PlaylistTrack(profile_id=p.id, playlist="L", track="T", artist="A"),
                    LocalTag(profile_id=p.id, artist="A", city="C"),
                    Mixtape(profile_id=p.id, slug=security.new_token(16), title="M", tracks="[]"),
                    SpotifySnapshot(profile_id=p.id, data="{}"),
                    OAuthState(state_hash=security.digest(uuid.uuid4().hex), browser_hash="b" * 64, profile_id=p.id,
                               redirect_uri="http://x", code_verifier="v" * 43, expires_at=NOW + timedelta(minutes=5)),
                ])
            s.commit()
            return p.id

    def exists(self, profile_id: int) -> bool:
        with self.Session() as s:
            return s.get(Profile, profile_id) is not None

    def rows_of(self, profile_id: int) -> int:
        """Rows left anywhere for this profile: every table with a profile_id column, found from the schema."""
        with self.Session() as s:
            return sum(s.scalar(select(func.count()).select_from(t).where(t.c.profile_id == profile_id))
                       for t in db.Base.metadata.sorted_tables if "profile_id" in t.c)

    def count(self, model) -> int:
        with self.Session() as s:
            return s.scalar(select(func.count()).select_from(model))


# ---------- expired credentials ----------
def test_expired_credentials_are_deleted(world):
    live_session, dead_session = NOW + timedelta(days=1), NOW - timedelta(seconds=1)
    owner = world.profile(account=True, session_expires=(live_session, dead_session, dead_session), data=False)
    with world.Session() as s:
        s.add_all([
            OAuthState(state_hash="1" * 64, browser_hash="b" * 64, redirect_uri="x", code_verifier="v" * 43,
                       expires_at=NOW - timedelta(seconds=1)),
            OAuthState(state_hash="2" * 64, browser_hash="b" * 64, redirect_uri="x", code_verifier="v" * 43,
                       expires_at=NOW + timedelta(minutes=5)),
            # Throttle rows: forgotten once stale and no longer locking anything.
            LoginThrottle(key_hash="a" * 64, failures=3, last_failure_at=NOW - timedelta(hours=2)),  # stale
            LoginThrottle(key_hash="b" * 64, failures=9, last_failure_at=NOW - timedelta(hours=2),
                          locked_until=NOW - timedelta(minutes=1)),  # stale, lock over
            LoginThrottle(key_hash="c" * 64, failures=9, last_failure_at=NOW - timedelta(hours=2),
                          locked_until=NOW + timedelta(minutes=5)),  # still locked: kept
            LoginThrottle(key_hash="d" * 64, failures=1, last_failure_at=NOW - timedelta(minutes=5)),  # recent: kept
        ])
        account = s.scalar(select(Account).where(Account.profile_id == owner))
        account.reset_token_hash, account.reset_expires = "r" * 64, NOW - timedelta(seconds=1)
        other = Account(email="live-reset@example.com", password_hash="x", reset_token_hash="s" * 64,
                        reset_expires=NOW + timedelta(minutes=30),
                        profile_id=world.profile(account=False, data=False, session_expires=(live_session,)))
        s.add(other)
        s.commit()

    counts = maintenance.run_once(NOW)
    assert counts == {"sessions": 2, "oauth_states": 1, "login_throttle": 2, "reset_tokens": 1, "guests": 0,
                      "spotify_synced": 0}
    with world.Session() as s:
        assert s.scalars(select(AuthSession.expires_at)).all() == [live_session, live_session]
        assert s.scalars(select(OAuthState.state_hash)).all() == ["2" * 64]
        assert sorted(s.scalars(select(LoginThrottle.key_hash))) == ["c" * 64, "d" * 64]
        assert s.scalar(select(Account.reset_token_hash).where(Account.profile_id == owner)) is None
        assert s.scalar(select(Account.reset_token_hash).where(Account.email == "live-reset@example.com")) == "s" * 64
    assert maintenance.run_once(NOW) == dict.fromkeys(counts, 0)  # idempotent


# ---------- guest retention ----------
def test_unreachable_guests_are_erased_completely(world):
    gone = world.profile(session_expires=(NOW - timedelta(days=1),))  # every session expired
    never_had_one = world.profile(session_expires=())
    no_creation_time = world.profile(created=None)  # from before created_at was recorded
    assert world.rows_of(gone) > 0
    counts = maintenance.run_once(NOW)
    assert counts["guests"] == 3
    for pid in (gone, never_had_one, no_creation_time):
        assert not world.exists(pid) and world.rows_of(pid) == 0, pid


@pytest.mark.parametrize("reachable", [
    {"session_expires": (NOW + timedelta(minutes=1),)},  # a live session: someone can still open it
    {"account": True}, {"spotify": True},  # can log back in
    {"demo_role": "listener"},  # the shared demo
    {"legacy_key": True},  # a pre-session key that may still be exchanged
    {"created": NOW - timedelta(hours=23)},  # inside the grace period
])
def test_reachable_profiles_are_kept(world, reachable):
    pid = world.profile(**reachable)
    rows = world.rows_of(pid)
    assert maintenance.run_once(NOW)["guests"] == 0
    assert world.exists(pid) and world.rows_of(pid) == rows


def test_retention_can_be_turned_off(world, monkeypatch):
    monkeypatch.setattr(settings, "guest_retention_enabled", False)
    pid = world.profile()
    assert maintenance.run_once(NOW)["guests"] == 0 and world.exists(pid)


def test_guests_are_erased_in_batches(world, monkeypatch):
    monkeypatch.setattr(maintenance, "GUEST_BATCH", 4)
    guests = [world.profile(data=False) for _ in range(10)]
    assert [maintenance.run_once(NOW)["guests"] for _ in range(4)] == [4, 4, 2, 0]
    assert not any(world.exists(pid) for pid in guests)


def test_concurrent_passes_are_harmless(world):
    """Every server process runs maintenance on its own; overlapping passes must not fail or over-delete."""
    guests = [world.profile() for _ in range(12)]
    keepers = [world.profile(account=True), world.profile(session_expires=(NOW + timedelta(days=1),))]
    errors: list[BaseException] = []
    barrier = threading.Barrier(4)

    def run():
        try:
            barrier.wait()
            maintenance.run_once(NOW)
        except BaseException as e:  # collected and reported by the assertion below
            errors.append(e)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert errors == []
    assert not any(world.exists(pid) for pid in guests)
    assert all(world.exists(pid) and world.rows_of(pid) > 0 for pid in keepers)


# ---------- the background thread ----------
def test_thread_runs_and_survives_a_failed_pass(monkeypatch):
    monkeypatch.setattr(settings, "maintenance_enabled", True)
    monkeypatch.setattr(settings, "maintenance_interval_seconds", 0.01)
    passes = []
    third_pass = threading.Event()

    def flaky_pass():
        passes.append(1)
        if len(passes) == 1:
            raise RuntimeError("database briefly unavailable")
        if len(passes) >= 3:
            third_pass.set()
        return {}

    monkeypatch.setattr(maintenance, "run_once", flaky_pass)
    maintenance.start()
    try:
        maintenance.start()  # a second start is a no-op: still one thread
        assert [t.name for t in threading.enumerate()].count("maintenance") == 1
        assert third_pass.wait(10), "the thread stopped after a failed pass"
    finally:
        maintenance.stop()
    assert "maintenance" not in [t.name for t in threading.enumerate()]


def test_thread_is_off_when_disabled(monkeypatch):
    monkeypatch.setattr(settings, "maintenance_enabled", False)
    maintenance.start()
    assert "maintenance" not in [t.name for t in threading.enumerate()]
    maintenance.stop()
