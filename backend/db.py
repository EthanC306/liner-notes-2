"""Database models and engine. PostgreSQL in production; SQLite for local runs and tests.

The schema is owned by Alembic migrations (backend/migrations). `init_db()` applies any that are pending, so a
fresh database, one made by an older version of the app, and an up-to-date one all end up at the same schema.
Datetimes are stored as naive UTC (see `utcnow`).
"""
import logging
import sqlite3
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    Boolean, CheckConstraint, Column, Date, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint,
    create_engine, delete, event, select, update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import declarative_base, sessionmaker

from config import settings


def dialect_insert(s, model_or_table):
    """An INSERT for the session's database, with the on_conflict_* methods (Postgres and SQLite have their own)."""
    make = pg_insert if s.get_bind().dialect.name == "postgresql" else sqlite_insert
    return make(model_or_table)


def utcnow() -> datetime:
    """The current UTC time as a naive datetime, which is how every DateTime column stores it."""
    return datetime.now(UTC).replace(tzinfo=None)


log = logging.getLogger("linernotes.db")

WAL_SWITCH_SECONDS = 30.0


def ensure_wal(dbapi_conn, *, wait: float = WAL_SWITCH_SECONDS) -> bool:
    """Put a SQLite database in WAL mode, if it isn't already, and say whether it is.

    WAL is a property of the file, not the connection: once one connection switches it, every connection that
    opens it afterwards uses it. So this checks first and only switches a database that isn't WAL yet, which in
    practice is only a brand-new file.

    The switch needs the database to itself, and SQLite can report "database is locked" without waiting on the
    busy timeout while anyone else holds a lock on it. That happens when several server processes start together
    on a fresh database while one of them is creating the schema. So the switch is retried for a while, and if the
    database is still busy the connection carries on in the default journal mode, which is correct, just slower
    for readers; the next connection to open the file switches it."""
    deadline = time.monotonic() + wait
    delay = 0.01
    while True:
        try:
            if dbapi_conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
                return True
            return dbapi_conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc):
                raise
            if time.monotonic() >= deadline:
                log.warning("SQLite database is busy; this connection stays in its current journal mode")
                return False
            time.sleep(delay)
            delay = min(delay * 2, 0.25)


def make_engine(url: str, *, app_pragmas: bool = True):
    """An engine tuned for the app. SQLite gets foreign keys enforced (it ignores them by default, which would
    make ON DELETE CASCADE a no-op), WAL so readers never block the writer, a busy timeout so concurrent
    writers wait their turn instead of failing, and secure_delete so deleted rows are overwritten with zeros
    instead of lingering in free pages of the file (erasure under GDPR Art. 17 should actually erase).
    Postgres connections are health-checked before reuse."""
    if url.startswith("sqlite"):
        engine = create_engine(url, connect_args={"timeout": 30})
        if app_pragmas:
            @event.listens_for(engine, "connect")
            def _sqlite_pragmas(dbapi_conn, _record):
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA busy_timeout=30000")  # first, so everything after it waits its turn
                cur.execute("PRAGMA foreign_keys=ON")
                cur.execute("PRAGMA secure_delete=ON")
                cur.close()
                ensure_wal(dbapi_conn)
                dbapi_conn.execute("PRAGMA synchronous=NORMAL")  # durable across app crashes; standard with WAL
        return engine
    return create_engine(url, pool_pre_ping=True, pool_recycle=1800)


DATABASE_URL = settings.database_url
engine = make_engine(DATABASE_URL)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
Base = declarative_base()


class Profile(Base):
    """One listener's data. Reached through a session (see sessions.py), never by a key in a request."""
    __tablename__ = "profiles"
    id = Column(Integer, primary_key=True)
    name = Column(String(80), nullable=False)
    # Public, revocable code that lets a friend compare tastes with you. Grants nothing else.
    share_code = Column(String(32), nullable=False)
    # "listener" / "friend" for the two shared, read-only demo profiles; None for everyone else.
    demo_role = Column(String(16))
    # SHA-256 of the profile key from before sessions existed, until that key is exchanged for a session
    # (POST /api/auth/legacy). One use: the hash is cleared on exchange.
    legacy_key_hash = Column(String(64))
    created_at = Column(DateTime, default=utcnow)
    has_extended = Column(Boolean, default=False)  # extended history has skips
    __table_args__ = (
        Index("ix_profiles_share_code", "share_code", unique=True),
        Index("ix_profiles_demo_role", "demo_role", unique=True),
        Index("ix_profiles_legacy_key_hash", "legacy_key_hash", unique=True),
        # Never hand out an erased profile's id again (Postgres never does; SQLite does without this). A request
        # that looked its profile up before an erasure finds it gone by id (lock_profile), instead of finding a
        # newcomer under the same id and writing the erased user's data into it.
        {"sqlite_autoincrement": True},
    )

    @property
    def is_demo(self) -> bool:
        return self.demo_role is not None


class Account(Base):
    """Email + password login for a profile. Email is not verified yet."""
    __tablename__ = "accounts"
    id = Column(Integer, primary_key=True)
    email = Column(String(254), unique=True, nullable=False, index=True)  # stored lowercased
    password_hash = Column(String(255), nullable=False)  # Argon2id PHC string (see security.py)
    profile_id = Column(Integer, ForeignKey("profiles.id", ondelete="CASCADE"), unique=True, nullable=False)
    created_at = Column(DateTime, default=utcnow)
    reset_token_hash = Column(String(64))  # SHA-256 of the one-time reset token; the raw token is never stored
    reset_expires = Column(DateTime)


class AuthSession(Base):
    """A logged-in browser. The cookie holds a 256-bit random token; only its SHA-256 digest is stored here,
    so a copy of the database can't be used to log in. Revoking a session deletes its row."""
    __tablename__ = "sessions"
    id = Column(Integer, primary_key=True)
    token_hash = Column(String(64), nullable=False)
    profile_id = Column(Integer, ForeignKey("profiles.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = Column(String(16), nullable=False)  # account | guest | demo (sets the lifetime)
    created_at = Column(DateTime, nullable=False, default=utcnow)
    last_seen_at = Column(DateTime, nullable=False, default=utcnow)
    expires_at = Column(DateTime, nullable=False)  # slides forward with use, up to absolute_expires_at
    absolute_expires_at = Column(DateTime)  # None = no hard cap (guests: they have no way to log back in)
    __table_args__ = (
        Index("ix_sessions_token_hash", "token_hash", unique=True),
        Index("ix_sessions_expires_at", "expires_at"),
    )


class OAuthState(Base):
    """A Spotify login in progress. Bound to the browser that started it (browser_hash = SHA-256 of a nonce in
    an HttpOnly cookie), single use, and short-lived, so a login started by someone else can't be completed
    in your browser (login CSRF)."""
    __tablename__ = "oauth_states"
    state_hash = Column(String(64), primary_key=True)
    browser_hash = Column(String(64), nullable=False)
    profile_id = Column(Integer, ForeignKey("profiles.id", ondelete="CASCADE"))  # None = log in / sign up
    redirect_uri = Column(String(500), nullable=False)
    code_verifier = Column(String(128), nullable=False)  # PKCE (RFC 7636)
    expires_at = Column(DateTime, nullable=False, index=True)


class LoginThrottle(Base):
    """Failed logins per email address (keyed by its SHA-256, so the table holds no addresses). Lives in the
    database so every server process enforces the same lockout."""
    __tablename__ = "login_throttle"
    key_hash = Column(String(64), primary_key=True)
    failures = Column(Integer, nullable=False, default=0)
    last_failure_at = Column(DateTime, nullable=False, index=True)
    locked_until = Column(DateTime)


class SpotifySnapshot(Base):
    """Quick setup: what the Spotify Web API returned when the user connected (top items, recent plays).
    It has no play counts or full history; uploading an export unlocks the rest of the app."""
    __tablename__ = "spotify_snapshots"
    profile_id = Column(Integer, ForeignKey("profiles.id", ondelete="CASCADE"), primary_key=True)
    data = Column(Text, nullable=False)  # JSON
    fetched_at = Column(DateTime, default=utcnow)


class RecentPlay(Base):
    """Plays from Spotify's recently-played list, collected every time a snapshot is fetched. Spotify only ever
    returns the last 50, so this is how plays build up into weeks of listening (the "guess your top artists" page
    ranks them). Spotify plays one thing at a time per user, so played_at identifies a play; a later fetch that
    overlaps an earlier one adds only the new plays. Every play counts, however short: Spotify doesn't say how long
    it lasted."""
    __tablename__ = "spotify_recent_plays"
    profile_id = Column(Integer, ForeignKey("profiles.id", ondelete="CASCADE"), primary_key=True)
    played_at = Column(DateTime, primary_key=True)
    track = Column(String(300), nullable=False)
    artist = Column(String(300), nullable=False)
    album = Column(String(300))
    uri = Column(String(64))


class SpotifyToken(Base):
    """What lets the server keep reading a connected listener's recently-played list after they log in: Spotify's
    refresh token. Spotify only ever returns the last 50 plays, so without a background sync every play older than
    that is lost before anyone looks. Deleted with the profile, and once Spotify stops accepting it (access
    revoked). Never included in the data export: it is a credential."""
    __tablename__ = "spotify_tokens"
    profile_id = Column(Integer, ForeignKey("profiles.id", ondelete="CASCADE"), primary_key=True)
    refresh_token = Column(String(1000), nullable=False)
    synced_at = Column(DateTime)  # the last time recent plays were pulled with it; None = never yet


class Play(Base):
    __tablename__ = "plays"
    id = Column(Integer, primary_key=True)
    profile_id = Column(Integer, ForeignKey("profiles.id", ondelete="CASCADE"), index=True)
    played_at = Column(DateTime, nullable=False)
    track = Column(String(300), nullable=False)
    artist = Column(String(300), nullable=False, index=True)
    album = Column(String(300))
    uri = Column(String(64))
    ms_played = Column(Integer, nullable=False)
    skipped = Column(Boolean)  # None when unknown (basic export)
    # Precomputed so stats SQL is identical on SQLite and Postgres.
    year = Column(Integer, index=True)
    month = Column(String(7))  # YYYY-MM
    hour = Column(Integer)
    weekday = Column(Integer)  # 0 = Monday
    __table_args__ = (UniqueConstraint("profile_id", "played_at", "track", "artist", name="uq_play"),)


class PlaylistTrack(Base):
    __tablename__ = "playlist_tracks"
    id = Column(Integer, primary_key=True)
    profile_id = Column(Integer, ForeignKey("profiles.id", ondelete="CASCADE"), index=True)
    playlist = Column(String(300), nullable=False)
    track = Column(String(300), nullable=False)
    artist = Column(String(300), nullable=False)
    album = Column(String(300))
    uri = Column(String(64))


class ArtistInfo(Base):
    """Shared cache: each artist is looked up once across all users."""
    __tablename__ = "artist_info"
    artist = Column(String(300), primary_key=True)
    genres = Column(Text, default="")  # comma-separated, best first
    similar = Column(Text, default="")
    looked_up = Column(Boolean, default=False)


class ArtistTopTracks(Base):
    """Shared cache of Last.fm top tracks, so recommendations don't re-ask Last.fm on every page load."""
    __tablename__ = "artist_top_tracks"
    artist = Column(String(300), primary_key=True)
    tracks = Column(Text, default="")  # "|"-separated, best first; "" = Last.fm has none


class SpotifyLogin(Base):
    """Links a Spotify user to a profile, so "Connect Spotify" also works as sign-up and log-in."""
    __tablename__ = "spotify_logins"
    spotify_id = Column(String(255), primary_key=True)
    profile_id = Column(Integer, ForeignKey("profiles.id", ondelete="CASCADE"), unique=True, nullable=False)


class ArtistImage(Base):
    """Shared cache of artist photos from Spotify search, matched by name. url "" = no source had a match."""
    __tablename__ = "artist_images"
    artist = Column(String(300), primary_key=True)
    url = Column(String(500))


class TrackInfo(Base):
    __tablename__ = "track_info"
    key = Column(String(620), primary_key=True)  # "artist\ttrack"
    release_year = Column(Integer)
    looked_up = Column(Boolean, default=False)


class UpstreamPacing(Base):
    """When the next request to a rate-limited outside service may start, shared by every server process. One row
    per service (just "musicbrainz" today). See reserve_slot."""
    __tablename__ = "upstream_pacing"
    name = Column(String(32), primary_key=True)
    next_at = Column(DateTime, nullable=False)


class LocalTag(Base):
    __tablename__ = "local_tags"
    id = Column(Integer, primary_key=True)
    profile_id = Column(Integer, ForeignKey("profiles.id", ondelete="CASCADE"), index=True)
    artist = Column(String(300), nullable=False)
    city = Column(String(120), nullable=False)


class Mixtape(Base):
    """A saved Rediscovery Mixtape. `slug` is a public share link; it reveals only the tracklist."""
    __tablename__ = "mixtapes"
    id = Column(Integer, primary_key=True)
    profile_id = Column(Integer, ForeignKey("profiles.id", ondelete="CASCADE"), index=True)
    slug = Column(String(32), unique=True, nullable=False, index=True)
    title = Column(String(120), nullable=False)
    tracks = Column(Text, nullable=False)  # JSON list of {track, artist, uri, era, note}
    created_at = Column(DateTime, default=utcnow)


class Swipe(Base):
    """A like or a pass on a recommended song (the Swipe page). Recommendations are names (Last.fm similar artists
    and their top tracks), so songs are identified by name too: track_key is the normalized "artist\\ttrack"
    (taste.track_key), and a song can be swiped once per profile. The Spotify ids stay empty until track search
    can fill them. taste.py turns these rows into the boosts and penalties recommend.candidates applies."""
    __tablename__ = "swipes"
    id = Column(Integer, primary_key=True)
    profile_id = Column(Integer, ForeignKey("profiles.id", ondelete="CASCADE"), nullable=False)
    track = Column(String(300), nullable=False)
    artist = Column(String(300), nullable=False)
    album = Column(String(300))
    track_key = Column(String(620), nullable=False)
    genre = Column(String(100))  # the artist's top Last.fm tag when swiped
    direction = Column(String(4), nullable=False)  # "like" | "pass"
    spotify_track_id = Column(String(64))
    spotify_artist_id = Column(String(64))
    spotify_album_id = Column(String(64))
    swiped_at = Column(DateTime, nullable=False, default=utcnow)
    __table_args__ = (
        UniqueConstraint("profile_id", "track_key", name="uq_swipe"),
        CheckConstraint("direction IN ('like', 'pass')", name="ck_swipe_direction"),
        Index("ix_swipes_profile_artist", "profile_id", "artist"),
    )


class SongOfTheDay(Base):
    """One listener's song of the day (see song_of_the_day.py). One row per day, so the pick stays put all day; the
    rows also remember every past pick, so a song is never given twice (enforced by the unique constraint) and the
    artist and album gaps can be checked. Ids are Spotify's. `day` is the listener's own calendar date."""
    __tablename__ = "song_of_the_day"
    profile_id = Column(Integer, ForeignKey("profiles.id", ondelete="CASCADE"), primary_key=True)
    day = Column(Date, primary_key=True)
    track_id = Column(String(64), nullable=False)
    artist_id = Column(String(64), nullable=False)
    album_id = Column(String(64), nullable=False)
    track = Column(String(300), nullable=False)
    artist = Column(String(300), nullable=False)
    album = Column(String(300))
    image = Column(String(500))  # album cover, already checked by spotify.safe_image_url
    created_at = Column(DateTime, nullable=False, default=utcnow)
    __table_args__ = (UniqueConstraint("profile_id", "track_id", name="uq_song_of_the_day_track"),)


# Every table that holds one profile's own rows, children before parents. Shared caches (artist_info,
# track_info, artist_top_tracks, artist_images) hold no personal data and are kept.
PROFILE_TABLES = (AuthSession, OAuthState, Account, SpotifyLogin, SpotifySnapshot, SpotifyToken, RecentPlay, Play,
                  PlaylistTrack, LocalTag, Mixtape, SongOfTheDay, Swipe)


def lock_profile(s, profile_id: int) -> bool:
    """Make this transaction the only writer to the profile until it commits or rolls back. Returns False if the
    profile is gone (erased since the request started).

    Every transaction that writes many of one profile's rows calls this first: uploads, resets, Spotify snapshots,
    erasure, and the writes that enforce a per-profile cap. Interleaved, they go wrong on Postgres: two uploads
    whose plays overlap deadlock (each waits for rows the other inserted), two playlist replacements both survive
    (doubling the playlists), and an erasure deadlocks with an upload. In sequence none of that can happen.

    The lock is a write that changes nothing. Postgres locks the row (FOR NO KEY UPDATE, since no key changes, so
    other requests can still insert rows that reference the profile); SQLite takes its database write lock now
    instead of at the first insert, so a count read after this can't be overtaken by another writer."""
    profiles = Profile.__table__
    done = s.execute(update(profiles).where(profiles.c.id == profile_id).values(name=profiles.c.name))
    return done.rowcount == 1


def upsert(s, model, rows) -> None:
    """Insert `rows` (dicts with the same keys), updating any whose primary key already exists. One atomic
    statement (INSERT ... ON CONFLICT DO UPDATE, on Postgres and SQLite alike), unlike Session.merge(), which reads
    first and inserts later, so two requests caching the same artist at once made the second fail."""
    table = model.__table__
    keys = [c.name for c in table.primary_key.columns]
    by_key = {tuple(row[k] for k in keys): row for row in rows}  # Postgres can't update one row twice in a statement
    if not by_key:
        return
    insert = dialect_insert(s, table)
    columns = [c for c in next(iter(by_key.values())) if c not in keys]
    s.execute(insert.on_conflict_do_update(index_elements=keys, set_={c: insert.excluded[c] for c in columns})
              if columns else insert.on_conflict_do_nothing(index_elements=keys), list(by_key.values()))


def reserve_slot(s, name: str, gap: timedelta) -> datetime:
    """Book the next start time for a request to the service `name`, at least `gap` after the previous booking by
    any process, and return it (now, if the service is idle). The caller commits, then waits until that time.

    Booking is read-modify-write on one row, so it runs under the row's write lock (the same no-op UPDATE as
    lock_profile): two processes booking at once get consecutive slots, never the same one. Times come from each
    process's clock, so processes on different machines need synchronized clocks (NTP)."""
    pacing = UpstreamPacing.__table__
    now = utcnow()
    insert = dialect_insert(s, pacing)
    s.execute(insert.values(name=name, next_at=now).on_conflict_do_nothing(index_elements=["name"]))
    s.execute(update(pacing).where(pacing.c.name == name).values(next_at=pacing.c.next_at))  # take the lock
    start = max(s.scalar(select(pacing.c.next_at).where(pacing.c.name == name)), now)
    s.execute(update(pacing).where(pacing.c.name == name).values(next_at=start + gap))
    return start


def delete_profile(s, profile_id: int) -> None:
    """Erase a profile and everything tied to it (GDPR Art. 17). The caller commits.

    Rows are deleted explicitly rather than left to ON DELETE CASCADE, so erasure is complete even on a
    database whose foreign keys predate the cascades. The profile is locked first (see lock_profile), so an
    upload still being stored finishes before its rows are erased, instead of deadlocking with the erasure or
    adding rows to a profile that no longer exists."""
    lock_profile(s, profile_id)  # if it's already gone, sweep the tables anyway: there may be orphaned rows
    for model in PROFILE_TABLES:
        s.execute(delete(model).where(model.profile_id == profile_id))
    s.execute(delete(Profile).where(Profile.id == profile_id))


def init_db():
    """Create the schema or bring it up to date."""
    import migrate  # deferred: migrate imports this module

    migrate.upgrade(DATABASE_URL)
