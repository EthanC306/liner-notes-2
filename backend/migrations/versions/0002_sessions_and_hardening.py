"""Sessions replace bearer profile keys; share codes, demo roles, OAuth state and login throttling.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-04

Before: every profile had one plaintext `secret`. It was the login, it was what you gave a friend to compare
tastes (handing them full control of your account), and it never expired.

After:
* profiles.secret is gone. Its SHA-256 is kept in legacy_key_hash so a browser that still holds an old key can
  exchange it, once, for a session (POST /api/auth/legacy); the hash is cleared on exchange.
* profiles.share_code: a separate, revocable code that only allows comparing tastes.
* profiles.demo_role marks the two shared demo profiles (their old keys were public strings), which are read-only.
* New tables: sessions (digests of cookie tokens), oauth_states (Spotify logins in progress, bound to the
  browser) and login_throttle (failed logins per hashed email).

Self-contained on purpose: nothing is imported from the app, so later code changes can't change this migration.
"""
import hashlib
import secrets
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: Union[str, Sequence[str], None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

LEGACY_DEMO_KEYS = {"demo-listener": "listener", "demo-friend": "friend"}

profiles = sa.table(
    "profiles",
    sa.column("id", sa.Integer),
    sa.column("secret", sa.String),
    sa.column("share_code", sa.String),
    sa.column("demo_role", sa.String),
    sa.column("legacy_key_hash", sa.String),
)


def _profile_fk(*, nullable: bool):
    return sa.Column("profile_id", sa.Integer, sa.ForeignKey("profiles.id", ondelete="CASCADE"), nullable=nullable)


def upgrade() -> None:
    bind = op.get_bind()

    # 1. New profile columns, nullable until they're filled in.
    op.add_column("profiles", sa.Column("share_code", sa.String(32)))
    op.add_column("profiles", sa.Column("demo_role", sa.String(16)))
    op.add_column("profiles", sa.Column("legacy_key_hash", sa.String(64)))

    # 2. Backfill. Old keys survive only as SHA-256 digests; demo profiles get their role instead (their keys
    #    were public, so they must never work as a login). The plaintext key is overwritten in the row before its
    #    column is dropped: dropping a column doesn't erase it (Postgres leaves the bytes in every row until the
    #    row is rewritten). The digest is a safe filler, unique like the keys, as the unique index requires.
    for pid, secret in bind.execute(sa.select(profiles.c.id, profiles.c.secret)).all():
        role = LEGACY_DEMO_KEYS.get(secret)
        key_hash = hashlib.sha256(secret.encode("utf-8")).hexdigest()
        bind.execute(
            profiles.update().where(profiles.c.id == pid).values(
                secret=key_hash,
                share_code=secrets.token_urlsafe(16),
                demo_role=role,
                legacy_key_hash=None if role else key_hash,
            )
        )

    # 3. Constrain the new columns and drop the plaintext keys. (On SQLite this rebuilds the table; migrate.py
    #    runs it with foreign keys off so the rebuild can't cascade-delete child rows.)
    with op.batch_alter_table("profiles") as batch:
        batch.alter_column("share_code", existing_type=sa.String(32), nullable=False)
        batch.drop_index("ix_profiles_secret")
        batch.drop_column("secret")
        batch.create_index("ix_profiles_share_code", ["share_code"], unique=True)
        batch.create_index("ix_profiles_demo_role", ["demo_role"], unique=True)
        batch.create_index("ix_profiles_legacy_key_hash", ["legacy_key_hash"], unique=True)

    # 4. New tables.
    op.create_table(
        "sessions",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("token_hash", sa.String(64), nullable=False),
        _profile_fk(nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("last_seen_at", sa.DateTime, nullable=False),
        sa.Column("expires_at", sa.DateTime, nullable=False),
        sa.Column("absolute_expires_at", sa.DateTime),
    )
    op.create_index("ix_sessions_token_hash", "sessions", ["token_hash"], unique=True)
    op.create_index("ix_sessions_profile_id", "sessions", ["profile_id"])
    op.create_index("ix_sessions_expires_at", "sessions", ["expires_at"])

    op.create_table(
        "oauth_states",
        sa.Column("state_hash", sa.String(64), primary_key=True),
        sa.Column("browser_hash", sa.String(64), nullable=False),
        _profile_fk(nullable=True),
        sa.Column("redirect_uri", sa.String(500), nullable=False),
        sa.Column("code_verifier", sa.String(128), nullable=False),
        sa.Column("expires_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_oauth_states_expires_at", "oauth_states", ["expires_at"])

    op.create_table(
        "login_throttle",
        sa.Column("key_hash", sa.String(64), primary_key=True),
        sa.Column("failures", sa.Integer, nullable=False),
        sa.Column("last_failure_at", sa.DateTime, nullable=False),
        sa.Column("locked_until", sa.DateTime),
    )
    op.create_index("ix_login_throttle_last_failure_at", "login_throttle", ["last_failure_at"])


def downgrade() -> None:
    """Restore the old schema shape. Lossy by necessity: old keys were stored only as one-way hashes, so every
    profile gets a new random secret (the demo profiles get their public keys back). Accounts can log in again;
    guests without an account lose access to their data."""
    bind = op.get_bind()
    op.drop_table("login_throttle")
    op.drop_table("oauth_states")
    op.drop_table("sessions")

    op.add_column("profiles", sa.Column("secret", sa.String(64)))
    by_role = {role: key for key, role in LEGACY_DEMO_KEYS.items()}
    for pid, role in bind.execute(sa.select(profiles.c.id, profiles.c.demo_role)).all():
        secret = by_role.get(role) or secrets.token_urlsafe(24)
        bind.execute(profiles.update().where(profiles.c.id == pid).values(secret=secret))
    with op.batch_alter_table("profiles") as batch:
        batch.drop_index("ix_profiles_legacy_key_hash")
        batch.drop_index("ix_profiles_demo_role")
        batch.drop_index("ix_profiles_share_code")
        batch.drop_column("legacy_key_hash")
        batch.drop_column("demo_role")
        batch.drop_column("share_code")
        batch.alter_column("secret", existing_type=sa.String(64), nullable=False)
        batch.create_index("ix_profiles_secret", ["secret"], unique=True)
