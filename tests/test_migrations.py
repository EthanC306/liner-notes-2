"""Database migrations (Alembic). Every starting point reaches the same schema, which matches the models; nothing
is lost on the way; a migration that fails changes nothing; concurrent migrators are safe; and the plaintext
profile keys of the old schema don't survive in the file.

Each test builds its own database, so the shared test database is never touched. The SQLite cases always run;
with TEST_DATABASE_URL pointing at Postgres, the same checks also run on a temporary Postgres database.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import sqlite3.dbapi2
import stat
import subprocess
import sys
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.pool import NullPool

import db
import migrate
from config import settings

BACKEND = Path(migrate.__file__).resolve().parent
BASELINE = ScriptDirectory.from_config(migrate.alembic_config()).get_revision("0001").module
HEAD = migrate.head_revision()

# Profile keys as the old schema stored them: in plain text, as the login. Two were public demo keys.
LEGACY_KEYS = {1: "demo-listener", 2: "demo-friend", 3: "ann-old-profile-key-6f1d0c2e9b",
               4: "guest-old-profile-key-41aa7c03d5"}


# ---------- databases (blank_url comes from conftest) ----------
def connect(url: str):
    """A plain, short-lived engine for inspecting a database from a test."""
    return sa.create_engine(url, poolclass=NullPool)


def make_legacy(url: str, *, skip_tables: tuple[str, ...] = ()) -> None:
    """A database as the app's create_all() built it before migrations existed, filled with some data."""
    engine = connect(url)
    tables = BASELINE.metadata.tables
    present = [t for t in BASELINE.metadata.sorted_tables if t.name not in skip_tables]
    when = datetime(2024, 1, 1, 12)
    rows = {
        "profiles": [{"id": pid, "name": f"P{pid}", "secret": key} for pid, key in LEGACY_KEYS.items()],
        "accounts": [{"email": "ann@example.com", "password_hash": "scrypt$legacy", "profile_id": 3}],
        "plays": [{"profile_id": pid, "played_at": when + timedelta(minutes=i), "track": f"T{i}", "artist": "A",
                   "ms_played": 1000} for pid in LEGACY_KEYS for i in range(40)],
        "playlist_tracks": [{"profile_id": 3, "playlist": "Mine", "track": "T1", "artist": "A"}],
        "spotify_snapshots": [{"profile_id": 3, "data": "{}"}],
        "spotify_logins": [{"spotify_id": "sp-ann", "profile_id": 3}],
        "local_tags": [{"profile_id": 3, "artist": "A", "city": "Athens"}],
        "mixtapes": [{"profile_id": 3, "slug": "ann-mixtape-1", "title": "Ann's", "tracks": "[]"}],
        "artist_info": [{"artist": "A", "genres": "indie", "similar": "", "looked_up": True}],
    }
    try:
        with engine.begin() as conn:
            BASELINE.metadata.create_all(conn, tables=present)
            for name, values in rows.items():
                if name not in skip_tables:
                    conn.execute(tables[name].insert(), values)
    finally:
        engine.dispose()


def row_counts(url: str) -> dict[str, int]:
    engine = connect(url)
    try:
        with engine.connect() as conn:
            names = sa.inspect(conn).get_table_names()
            return {n: conn.execute(sa.text(f'SELECT COUNT(*) FROM "{n}"')).scalar_one()
                    for n in names if n != "alembic_version"}
    finally:
        engine.dispose()


def columns(url: str, table: str) -> set[str]:
    engine = connect(url)
    try:
        with engine.connect() as conn:
            return {c["name"] for c in sa.inspect(conn).get_columns(table)}
    finally:
        engine.dispose()


def schema_drift(url: str) -> list:
    """What `alembic revision --autogenerate` would generate: empty when the migrations match the models."""
    engine = connect(url)
    try:
        with engine.connect() as conn:
            return compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), db.Base.metadata)
    finally:
        engine.dispose()


def alembic(url: str, action, target: str) -> None:
    """Run an alembic command the way migrate.upgrade() does: one locked transaction, safe connection settings."""
    cfg = migrate.alembic_config()
    engine = migrate.migration_engine(url)
    try:
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            action(cfg, target)
    finally:
        engine.dispose()


# ---------- every starting point ends at the same schema ----------
def test_a_new_database_gets_the_whole_schema(blank_url):
    migrate.upgrade(blank_url)
    assert migrate.current_revision(blank_url) == HEAD
    assert schema_drift(blank_url) == []


def test_upgrading_twice_changes_nothing(blank_url):
    migrate.upgrade(blank_url)
    before = row_counts(blank_url)
    migrate.upgrade(blank_url)
    assert migrate.current_revision(blank_url) == HEAD and row_counts(blank_url) == before


def test_the_models_and_migrations_agree_on_one_head():
    script = ScriptDirectory.from_config(migrate.alembic_config())
    assert script.get_heads() == [HEAD]  # no branches waiting to be merged
    assert [r.revision for r in script.walk_revisions()][-1] == migrate.BASELINE


def test_adopting_a_database_from_before_migrations(blank_url):
    make_legacy(blank_url)
    before = row_counts(blank_url)
    migrate.upgrade(blank_url)
    assert migrate.current_revision(blank_url) == HEAD and schema_drift(blank_url) == []
    after = row_counts(blank_url)
    # Rebuilding profiles (SQLite can't drop a column in place) cascaded nothing away.
    assert {table: after[table] for table in before} == before
    assert "secret" not in columns(blank_url, "profiles")
    engine = connect(blank_url)
    with engine.connect() as conn:
        rows = {r.id: r for r in conn.execute(sa.text(
            "SELECT id, share_code, demo_role, legacy_key_hash FROM profiles"))}
    engine.dispose()
    # Demo keys were public: they become read-only roles, never logins.
    assert (rows[1].demo_role, rows[1].legacy_key_hash) == ("listener", None)
    assert (rows[2].demo_role, rows[2].legacy_key_hash) == ("friend", None)
    # Everyone else's old key works once more, through its SHA-256 (POST /api/auth/legacy).
    for pid in (3, 4):
        assert rows[pid].demo_role is None
        assert rows[pid].legacy_key_hash == hashlib.sha256(LEGACY_KEYS[pid].encode()).hexdigest()
    codes = [r.share_code for r in rows.values()]
    assert len(set(codes)) == len(codes) and all(len(c) >= 22 for c in codes)


def test_adopting_a_database_missing_newer_tables(blank_url):
    """Very old databases predate some baseline tables; adoption creates them before stamping."""
    make_legacy(blank_url, skip_tables=("spotify_logins", "artist_images", "track_info", "mixtapes"))
    migrate.upgrade(blank_url)
    assert migrate.current_revision(blank_url) == HEAD and schema_drift(blank_url) == []


def test_downgrade_and_upgrade_again(blank_url):
    make_legacy(blank_url)
    migrate.upgrade(blank_url)
    before = row_counts(blank_url)
    alembic(blank_url, command.downgrade, migrate.BASELINE)
    assert migrate.current_revision(blank_url) == migrate.BASELINE
    assert {"secret"} <= columns(blank_url, "profiles") and "sessions" not in row_counts(blank_url)
    engine = connect(blank_url)
    with engine.connect() as conn:
        secrets_back = dict(conn.execute(sa.text("SELECT id, secret FROM profiles")).all())
    engine.dispose()
    assert secrets_back[1] == "demo-listener" and secrets_back[2] == "demo-friend"
    assert all(secrets_back[pid] and secrets_back[pid] != LEGACY_KEYS[pid] for pid in (3, 4))  # new, random
    migrate.upgrade(blank_url)
    assert migrate.current_revision(blank_url) == HEAD and schema_drift(blank_url) == []
    after = row_counts(blank_url)
    assert {t: after[t] for t in ("plays", "accounts", "mixtapes", "local_tags")} == \
        {t: before[t] for t in ("plays", "accounts", "mixtapes", "local_tags")}


# ---------- all or nothing ----------
def test_a_failed_migration_changes_nothing(blank_url):
    """0002 fails at its last step (a table it creates already exists). Every earlier step, the new columns, the
    backfill and the profiles rebuild, must roll back with it, and so must the adoption stamp."""
    make_legacy(blank_url)
    engine = connect(blank_url)
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE login_throttle (x INTEGER)"))
    engine.dispose()
    before, profile_columns = row_counts(blank_url), columns(blank_url, "profiles")
    with pytest.raises(Exception, match="(?i)login_throttle"):
        migrate.upgrade(blank_url)
    assert migrate.current_revision(blank_url) is None
    assert columns(blank_url, "profiles") == profile_columns and row_counts(blank_url) == before
    engine = connect(blank_url)
    with engine.connect() as conn:
        assert dict(conn.execute(sa.text("SELECT id, secret FROM profiles")).all()) == LEGACY_KEYS
        assert "sessions" not in sa.inspect(conn).get_table_names()
    engine.dispose()
    # Once the conflict is gone, the same database upgrades cleanly.
    engine = connect(blank_url)
    with engine.begin() as conn:
        conn.execute(sa.text("DROP TABLE login_throttle"))
    engine.dispose()
    migrate.upgrade(blank_url)
    assert migrate.current_revision(blank_url) == HEAD and schema_drift(blank_url) == []


def test_a_database_from_newer_code_is_refused(blank_url):
    """Old code must not run against a schema it doesn't know (a rollback deployed without a downgrade)."""
    migrate.upgrade(blank_url)
    engine = connect(blank_url)
    with engine.begin() as conn:
        conn.execute(sa.text("UPDATE alembic_version SET version_num = '9999'"))
    engine.dispose()
    with pytest.raises(Exception, match="9999"):
        migrate.upgrade(blank_url)
    assert migrate.current_revision(blank_url) == "9999"


# ---------- several processes starting at once ----------
def test_concurrent_migrators(blank_url):
    """Each server worker runs the migrations at startup. Started together on an empty database, exactly one
    does the work; the others wait for the lock, see the schema is current, and carry on."""
    script = ("import sys; sys.path.insert(0, sys.argv[1]); import migrate; migrate.upgrade(sys.argv[2])")
    env = {**os.environ, "DATABASE_URL": blank_url}
    workers = [subprocess.Popen([sys.executable, "-c", script, str(BACKEND), blank_url], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(4)]
    results = [(w.wait(timeout=180), w.stderr.read()) for w in workers]
    assert all(code == 0 for code, _ in results), [err[-2000:] for code, err in results if code]
    assert migrate.current_revision(blank_url) == HEAD and schema_drift(blank_url) == []


# ---------- SQLite files ----------
@pytest.fixture
def secure_delete_off_by_default(monkeypatch):
    """Debian and Ubuntu build SQLite with secure_delete on; macOS, python.org and Alpine builds don't. Start every
    connection with it off, so these tests prove the app turns it on itself rather than relying on the build."""
    real_connect = sqlite3.dbapi2.connect

    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.execute("PRAGMA secure_delete=OFF")
        return conn

    # SQLAlchemy connects through sqlite3.dbapi2; migrate.backup_sqlite through sqlite3.
    monkeypatch.setattr(sqlite3.dbapi2, "connect", connect)
    monkeypatch.setattr(sqlite3, "connect", connect)


def legacy_sqlite(tmp_path) -> tuple[str, Path]:
    path = tmp_path / "legacy.db"
    url = f"sqlite:///{path}"
    make_legacy(url)
    return url, path


def test_backup_before_migrating(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "sqlite_backup_before_migrate", True)
    url, path = legacy_sqlite(tmp_path)
    before = row_counts(url)
    migrate.upgrade(url)
    (backup,) = tmp_path.glob("legacy.db.pre-*.bak")
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600  # it holds the old plaintext keys: owner only
    conn = sqlite3.connect(backup)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert "secret" in {row[1] for row in conn.execute("PRAGMA table_info(profiles)")}  # as it was
    finally:
        conn.close()
    assert row_counts(f"sqlite:///{backup}") == before
    migrate.upgrade(url)  # already current: no second backup
    assert len(list(tmp_path.glob("*.bak"))) == 1


def test_no_backup_of_an_empty_database(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "sqlite_backup_before_migrate", True)
    migrate.upgrade(f"sqlite:///{tmp_path / 'new.db'}")
    assert list(tmp_path.glob("*.bak")) == []


def test_old_keys_are_overwritten_before_their_column_is_dropped(blank_url):
    """Dropping a column doesn't erase it: Postgres leaves the bytes in every row until the row is rewritten. So
    0002 overwrites each plaintext key with its digest first. (On SQLite this and secure_delete each suffice;
    the file test below checks that together they leave nothing.)"""
    make_legacy(blank_url)
    statements: list[tuple[str, str]] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append((" ".join(statement.split()), repr(parameters)))

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", record)
    try:
        migrate.upgrade(blank_url)
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", record)
    overwrites = [i for i, (sql, _) in enumerate(statements) if re.match(r"UPDATE profiles SET secret=", sql)]
    drop = next(i for i, (sql, _) in enumerate(statements)
                if sql in ("DROP TABLE profiles", "ALTER TABLE profiles DROP COLUMN secret"))
    assert len(overwrites) == len(LEGACY_KEYS) and max(overwrites) < drop
    for pid, key in LEGACY_KEYS.items():
        assert any(hashlib.sha256(key.encode()).hexdigest() in statements[i][1] for i in overwrites), pid
    assert not any(key in params for i in overwrites for key in LEGACY_KEYS.values() for params in [statements[i][1]])


def test_old_plaintext_keys_are_not_left_in_the_file(tmp_path, secure_delete_off_by_default):
    """SQLite drops a column by rebuilding the table; the old table's pages would keep the plaintext keys
    (which still work once, through the legacy exchange) in the file's free space."""
    url, path = legacy_sqlite(tmp_path)
    raw = path.read_bytes()
    assert all(key.encode() in raw for key in LEGACY_KEYS.values())  # the check below can see them
    migrate.upgrade(url)
    files = [path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-journal")]
    raw = b"".join(f.read_bytes() for f in files if f.exists())
    assert [key for key in LEGACY_KEYS.values() if key.encode() in raw] == []


def test_deleted_rows_are_overwritten(tmp_path, secure_delete_off_by_default):
    """The app's own SQLite connections use secure_delete, so erasing a profile erases its bytes too."""
    path = tmp_path / "app.db"
    engine = db.make_engine(f"sqlite:///{path}")
    marker = "erase-me-" + uuid.uuid4().hex
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)"))
        conn.execute(sa.text("INSERT INTO notes (body) VALUES (:b)"), [{"b": f"{marker}-{i}"} for i in range(200)])
    with engine.begin() as conn:
        conn.execute(sa.text("DELETE FROM notes"))
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA secure_delete").scalar() == 1
        conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
    engine.dispose()
    raw = b"".join(f.read_bytes() for f in tmp_path.iterdir() if f.name.startswith("app.db"))
    assert marker.encode() not in raw


def _hold_write_lock(path: Path, seconds: float, started) -> None:
    """Hold SQLite's write lock on a database still in the default journal mode, as a migrator creating the
    schema of a fresh database does, then let go."""
    holder = sqlite3.connect(path, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("CREATE TABLE IF NOT EXISTS being_built (id INTEGER)")
        started.set()
        threading.Event().wait(seconds)
        holder.execute("COMMIT")
    finally:
        holder.close()


def test_a_server_starting_beside_a_migration_waits_for_wal(tmp_path):
    """Several server processes starting on a brand-new SQLite file: one is creating the schema (holding the write
    lock, journal not yet WAL) while another opens its first connection. Switching to WAL needs the file to
    itself and SQLite doesn't wait for that on its own, so this used to fail the connection with "database is
    locked" (a 500, or a crashed startup). It now waits for the migration and the file ends up in WAL."""
    path = tmp_path / "fresh.db"
    started = threading.Event()
    holder = threading.Thread(target=_hold_write_lock, args=(path, 0.7, started))
    holder.start()
    try:
        assert started.wait(10)
        engine = db.make_engine(f"sqlite:///{path}")
        try:
            with engine.connect() as conn:
                assert conn.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
                assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
                assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar() == 30000
        finally:
            engine.dispose()
    finally:
        holder.join(10)


def test_a_database_busy_for_too_long_still_opens(tmp_path):
    """If the lock outlasts the wait, the connection still works, in the default journal mode, and the next
    connection after the lock is gone switches the file to WAL."""
    path = tmp_path / "busy.db"
    started = threading.Event()
    holder = threading.Thread(target=_hold_write_lock, args=(path, 1.0, started))
    holder.start()
    try:
        assert started.wait(10)
        conn = sqlite3.connect(path, isolation_level=None, timeout=0)
        try:
            assert db.ensure_wal(conn, wait=0.1) is False
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        finally:
            conn.close()
    finally:
        holder.join(10)
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        assert db.ensure_wal(conn) is True
    finally:
        conn.close()
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"  # it stuck to the file
    finally:
        conn.close()


def test_migrations_leave_a_new_sqlite_database_in_wal(tmp_path):
    """The migrator switches a new file to WAL before creating anything, so app connections rarely need to."""
    url = f"sqlite:///{tmp_path / 'new.db'}"
    migrate.upgrade(url)
    conn = sqlite3.connect(tmp_path / "new.db")
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        conn.close()


# ---------- profile ids are never reused (0004) ----------
ADDED_AFTER_0004 = ("spotify_recent_plays", "song_of_the_day", "swipes", "spotify_tokens")
CHILD_TABLES = ("accounts", "sessions", "oauth_states", "plays", "playlist_tracks", "spotify_snapshots",
                "spotify_logins", "local_tags", "mixtapes")


def sqlite_contents(url: str) -> dict:
    """Every row of every table, and every table's indexes and foreign keys: all that rebuilding profiles must keep."""
    engine = connect(url)
    try:
        with engine.connect() as conn:
            insp = sa.inspect(conn)
            names = sorted(n for n in insp.get_table_names() if n not in ("alembic_version", "sqlite_sequence"))
            rows = {n: sorted((sorted(r.items()) for r in conn.execute(sa.text(f'SELECT * FROM "{n}"')).mappings()),
                              key=repr) for n in names}
            indexes = {n: sorted(insp.get_indexes(n), key=lambda i: i["name"]) for n in names}
            fks = {n: insp.get_foreign_keys(n) for n in names}
            return {"rows": rows, "indexes": indexes, "foreign_keys": fks}
    finally:
        engine.dispose()


def profiles_sql(path: Path) -> str:
    with sqlite3.connect(path) as conn:
        return conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'profiles'").fetchone()[0]


def test_upgrading_a_populated_sqlite_database_stops_profile_ids_being_reused(tmp_path):
    """0004 rebuilds profiles with AUTOINCREMENT. Every id, every row that depends on a profile, every index and
    foreign key survives it; afterwards an erased profile's id is never given out again, and erasing a profile
    still cascades to its rows."""
    path = tmp_path / "populated.db"
    url = f"sqlite:///{path}"
    make_legacy(url)  # profiles 1-4, with plays, playlists, an account, Spotify, local tags and a mixtape
    alembic(url, command.upgrade, "0003")  # the schema just before 0004
    when = datetime(2024, 6, 1)
    engine = connect(url)
    with engine.begin() as conn:  # rows in the tables 0002 added, too
        conn.execute(sa.text("INSERT INTO sessions (token_hash, profile_id, kind, created_at, last_seen_at, expires_at) "
                             "VALUES ('t3', 3, 'account', :w, :w, :w), ('t4', 4, 'guest', :w, :w, :w)"), {"w": when})
        conn.execute(sa.text("INSERT INTO oauth_states (state_hash, browser_hash, profile_id, redirect_uri, "
                             "code_verifier, expires_at) VALUES ('s3', 'b3', 3, 'https://x/cb', 'v', :w)"), {"w": when})
    engine.dispose()
    assert "AUTOINCREMENT" not in profiles_sql(path).upper()
    before = sqlite_contents(url)
    assert all(before["rows"][t] for t in CHILD_TABLES), "every table that depends on profiles has rows"

    migrate.upgrade(url)
    assert migrate.current_revision(url) == HEAD and schema_drift(url) == []
    after = sqlite_contents(url)
    for part in after.values():  # tables that migrations after 0004 add aren't part of what 0004 must keep
        for table in ADDED_AFTER_0004:
            part.pop(table)
    assert after == before  # same ids, same rows everywhere, same indexes and foreign keys
    assert "AUTOINCREMENT" in profiles_sql(path).upper()
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'profiles'").fetchone() == (4,)
        # The newest profile is erased; the next one gets a new id, not its id.
        new = conn.execute("INSERT INTO profiles (name, share_code) VALUES ('new', 'code-new')").lastrowid
        assert new == 5
        conn.execute("DELETE FROM profiles WHERE id = 5")
        assert conn.execute("INSERT INTO profiles (name, share_code) VALUES ('next', 'code-next')").lastrowid == 6
        # The child tables still point at profiles, with their cascades: erasing profile 3 takes its rows with it.
        conn.execute("DELETE FROM profiles WHERE id = 3")
        for table in CHILD_TABLES:
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE profile_id = 3").fetchone() == (0,), table
        assert conn.execute("SELECT COUNT(*) FROM plays WHERE profile_id = 4").fetchone() == (40,)  # others kept

    alembic(url, command.downgrade, "0003")  # and back: the same rows, without AUTOINCREMENT
    assert migrate.current_revision(url) == "0003" and "AUTOINCREMENT" not in profiles_sql(path).upper()
    with sqlite3.connect(path) as conn:
        assert [r[0] for r in conn.execute("SELECT id FROM profiles ORDER BY id")] == [1, 2, 4, 6]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_profile_ids_on_a_new_database_are_never_reused(blank_url):
    """The same on a database migrated from empty, on SQLite and on Postgres (where a sequence always did this)."""
    migrate.upgrade(blank_url)
    engine = connect(blank_url)
    try:
        with engine.begin() as conn:
            insert = sa.text("INSERT INTO profiles (name, share_code) VALUES (:n, :n) RETURNING id")
            first = conn.execute(insert, {"n": "first"}).scalar_one()
            conn.execute(sa.text("DELETE FROM profiles WHERE id = :i"), {"i": first})
            assert conn.execute(insert, {"n": "second"}).scalar_one() > first
    finally:
        engine.dispose()
