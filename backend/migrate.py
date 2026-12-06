"""Apply database migrations (Alembic) at startup, safely.

Three starting points, one end state:
* an empty database runs every migration;
* a database made by create_all() before migrations existed is stamped as the baseline (creating any baseline
  table it lacks) and then upgraded;
* an up-to-date database is left alone, after a cheap revision check.

Safety:
* One migrator at a time: SQLite takes its write lock up front (BEGIN IMMEDIATE); Postgres takes an advisory
  lock. A second process waits, then sees the work is done.
* All or nothing: the whole upgrade runs in a single transaction (DDL included; the SQLite driver's implicit
  transaction handling is switched off so DDL can't escape it).
* No collateral deletes: SQLite rebuilds tables to alter them; with foreign keys enforced, dropping the old
  table would cascade-delete every child row. Migration connections therefore run with foreign keys off.
* A backup first: before upgrading an existing SQLite file, the process holding the lock makes a consistent
  copy with SQLite's online backup API (SQLITE_BACKUP_BEFORE_MIGRATE), readable only by its owner. It holds
  the data as it was, old credentials included: delete it once the upgrade is verified.
* Nothing left behind: migration connections run with secure_delete, so the pages SQLite frees when it
  rebuilds a table (with any column dropped from it) are overwritten instead of kept in the file.
"""
from __future__ import annotations

import logging
import secrets
import sqlite3
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from config import BACKEND, settings
from db import ensure_wal, utcnow

log = logging.getLogger("linernotes.migrate")

BASELINE = "0001"
_PG_LOCK_ID = 0x4C494E4552  # "LINER": arbitrary, constant advisory-lock key


def alembic_config() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(BACKEND / "migrations"))
    return cfg


def head_revision() -> str:
    return ScriptDirectory.from_config(alembic_config()).get_current_head()


def migration_engine(url: str):
    """A single-use engine for migrations (no pooling, so its connection settings never leak into the app)."""
    if not url.startswith("sqlite"):
        return create_engine(url, poolclass=NullPool)
    engine = create_engine(url, poolclass=NullPool, connect_args={"timeout": 120})

    @event.listens_for(engine, "connect")
    def _connect(dbapi_conn, _record):
        dbapi_conn.isolation_level = None  # SQLAlchemy, not the driver, decides where transactions start
        dbapi_conn.execute("PRAGMA foreign_keys=OFF")
        dbapi_conn.execute("PRAGMA busy_timeout=120000")
        dbapi_conn.execute("PRAGMA secure_delete=ON")
        # A new database becomes WAL before its schema exists, so the app's connections find it already switched
        # and don't have to compete with a running migration for the exclusive lock the switch needs.
        ensure_wal(dbapi_conn, wait=120.0)

    @event.listens_for(engine, "begin")
    def _begin(conn):
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


def current_revision(url: str) -> str | None:
    engine = migration_engine(url)
    try:
        with engine.connect() as conn:
            return MigrationContext.configure(conn).get_current_revision()
    finally:
        engine.dispose()


def _sqlite_path(url: str) -> Path | None:
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite" or not parsed.database or parsed.database == ":memory:":
        return None
    return Path(parsed.database)


def backup_sqlite(path: Path, label: str) -> Path:
    """Copy a live SQLite database consistently (pages are copied under a read lock, WAL contents included).
    The copy is created readable by its owner only, under a name no other backup can have."""
    target = path.with_name(f"{path.name}.pre-{label}-{utcnow():%Y%m%d%H%M%S}-{secrets.token_hex(4)}.bak")
    target.touch(mode=0o600, exist_ok=False)
    src, dst = sqlite3.connect(path), sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return target


def upgrade(url: str) -> None:
    head = head_revision()
    if current_revision(url) == head:
        return  # the usual case at startup: one cheap query, no lock

    cfg = alembic_config()
    engine = migration_engine(url)
    try:
        with engine.begin() as conn:
            if conn.dialect.name == "postgresql":
                conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _PG_LOCK_ID})
            # Re-check under the lock: another process may have finished the job while we waited.
            current = MigrationContext.configure(conn).get_current_revision()
            if current == head:
                return
            tables = set(inspect(conn).get_table_names()) - {"alembic_version"}
            path = _sqlite_path(url)
            if path and tables and settings.sqlite_backup_before_migrate:
                # Under the write lock: nothing can change mid-copy, and only the process that migrates copies.
                log.warning("Backed up %s before migrating it to %s: %s (delete it once the upgrade is verified)",
                            path.name, head, backup_sqlite(path, head))
            cfg.attributes["connection"] = conn
            if current is None and tables:
                log.warning("Adopting a database created before migrations existed (stamping %s)", BASELINE)
                ScriptDirectory.from_config(cfg).get_revision(BASELINE).module.create_missing(conn)
                command.stamp(cfg, BASELINE)
            command.upgrade(cfg, "head")
        log.info("Database schema is at %s", head)
    finally:
        engine.dispose()
