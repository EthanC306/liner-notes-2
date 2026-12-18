"""swipes: likes and passes on recommended songs (the Swipe page).

Revision ID: 0007
Revises: 0005 (temporarily; see down_revision)
Create Date: 2026-12-17

Each row is one swipe on one song. Recommendations are names (Last.fm similar artists and their top tracks), so a
song is identified by its normalized "artist\\ttrack" key, unique per profile: a song is never shown or saved twice.
The Spotify id columns are empty until track search can fill them. taste.py turns these rows into boosts and
penalties for recommend.candidates.

Self-contained on purpose: nothing is imported from the app, so later code changes can't change this migration.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
# TODO(swipe): change to "0006" once Song of the Day (which adds migration 0006) merges into main.
down_revision: Union[str, Sequence[str], None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "swipes",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("profile_id", sa.Integer, sa.ForeignKey("profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("track", sa.String(300), nullable=False),
        sa.Column("artist", sa.String(300), nullable=False),
        sa.Column("album", sa.String(300)),
        sa.Column("track_key", sa.String(620), nullable=False),
        sa.Column("genre", sa.String(100)),
        sa.Column("direction", sa.String(4), nullable=False),
        sa.Column("spotify_track_id", sa.String(64)),
        sa.Column("spotify_artist_id", sa.String(64)),
        sa.Column("spotify_album_id", sa.String(64)),
        sa.Column("swiped_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("profile_id", "track_key", name="uq_swipe"),
        sa.CheckConstraint("direction IN ('like', 'pass')", name="ck_swipe_direction"),
    )
    op.create_index("ix_swipes_profile_artist", "swipes", ["profile_id", "artist"])


def downgrade() -> None:
    op.drop_index("ix_swipes_profile_artist", table_name="swipes")
    op.drop_table("swipes")
