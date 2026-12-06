"""Baseline: the schema as the app created it with create_all(), before migrations existed.

Revision ID: 0001
Revises:
Create Date: 2026-12-04

Databases made by older versions of the app already have these tables; `migrate.upgrade()` stamps them with
this revision (creating any table they lack) instead of running it. The tables are defined here, frozen, rather
than imported from db.py, so later model changes can never alter what this migration does.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

metadata = sa.MetaData()


def _profile_fk(**kw):
    return sa.Column("profile_id", sa.Integer, sa.ForeignKey("profiles.id", ondelete="CASCADE"), **kw)


sa.Table(
    "profiles", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("name", sa.String(80), nullable=False),
    sa.Column("secret", sa.String(64), unique=True, nullable=False, index=True),
    sa.Column("created_at", sa.DateTime),
    sa.Column("has_extended", sa.Boolean),
)
sa.Table(
    "accounts", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("email", sa.String(254), unique=True, nullable=False, index=True),
    sa.Column("password_hash", sa.String(255), nullable=False),
    _profile_fk(unique=True, nullable=False),
    sa.Column("created_at", sa.DateTime),
    sa.Column("reset_token_hash", sa.String(64)),
    sa.Column("reset_expires", sa.DateTime),
)
sa.Table(
    "spotify_snapshots", metadata,
    _profile_fk(primary_key=True),
    sa.Column("data", sa.Text, nullable=False),
    sa.Column("fetched_at", sa.DateTime),
)
sa.Table(
    "plays", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    _profile_fk(index=True),
    sa.Column("played_at", sa.DateTime, nullable=False),
    sa.Column("track", sa.String(300), nullable=False),
    sa.Column("artist", sa.String(300), nullable=False, index=True),
    sa.Column("album", sa.String(300)),
    sa.Column("uri", sa.String(64)),
    sa.Column("ms_played", sa.Integer, nullable=False),
    sa.Column("skipped", sa.Boolean),
    sa.Column("year", sa.Integer, index=True),
    sa.Column("month", sa.String(7)),
    sa.Column("hour", sa.Integer),
    sa.Column("weekday", sa.Integer),
    sa.UniqueConstraint("profile_id", "played_at", "track", "artist", name="uq_play"),
)
sa.Table(
    "playlist_tracks", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    _profile_fk(index=True),
    sa.Column("playlist", sa.String(300), nullable=False),
    sa.Column("track", sa.String(300), nullable=False),
    sa.Column("artist", sa.String(300), nullable=False),
    sa.Column("album", sa.String(300)),
    sa.Column("uri", sa.String(64)),
)
sa.Table(
    "artist_info", metadata,
    sa.Column("artist", sa.String(300), primary_key=True),
    sa.Column("genres", sa.Text),
    sa.Column("similar", sa.Text),
    sa.Column("looked_up", sa.Boolean),
)
sa.Table(
    "artist_top_tracks", metadata,
    sa.Column("artist", sa.String(300), primary_key=True),
    sa.Column("tracks", sa.Text),
)
sa.Table(
    "spotify_logins", metadata,
    sa.Column("spotify_id", sa.String(255), primary_key=True),
    _profile_fk(unique=True, nullable=False),
)
sa.Table(
    "artist_images", metadata,
    sa.Column("artist", sa.String(300), primary_key=True),
    sa.Column("url", sa.String(500)),
)
sa.Table(
    "track_info", metadata,
    sa.Column("key", sa.String(620), primary_key=True),
    sa.Column("release_year", sa.Integer),
    sa.Column("looked_up", sa.Boolean),
)
sa.Table(
    "local_tags", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    _profile_fk(index=True),
    sa.Column("artist", sa.String(300), nullable=False),
    sa.Column("city", sa.String(120), nullable=False),
)
sa.Table(
    "mixtapes", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    _profile_fk(index=True),
    sa.Column("slug", sa.String(32), unique=True, nullable=False, index=True),
    sa.Column("title", sa.String(120), nullable=False),
    sa.Column("tracks", sa.Text, nullable=False),
    sa.Column("created_at", sa.DateTime),
)


def create_missing(connection) -> None:
    """Create whichever baseline tables a pre-migration database lacks (used before stamping it)."""
    metadata.create_all(connection, checkfirst=True)


def upgrade() -> None:
    metadata.create_all(op.get_bind())


def downgrade() -> None:
    metadata.drop_all(op.get_bind())
