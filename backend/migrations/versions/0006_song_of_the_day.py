"""song_of_the_day: one never-heard song a day per listener, and every past pick.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-17

One row per profile per day, so the day's song stays the same however often the page is loaded. The rows also keep
every past pick: a song is never given twice (the unique constraint on profile and track), and no artist repeats
within 7 days or album within 14. Ids are Spotify's track, artist and album ids.

Self-contained on purpose: nothing is imported from the app, so later code changes can't change this migration.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: Union[str, Sequence[str], None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "song_of_the_day",
        sa.Column("profile_id", sa.Integer, sa.ForeignKey("profiles.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("day", sa.Date, primary_key=True),
        sa.Column("track_id", sa.String(64), nullable=False),
        sa.Column("artist_id", sa.String(64), nullable=False),
        sa.Column("album_id", sa.String(64), nullable=False),
        sa.Column("track", sa.String(300), nullable=False),
        sa.Column("artist", sa.String(300), nullable=False),
        sa.Column("album", sa.String(300)),
        sa.Column("image", sa.String(500)),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("profile_id", "track_id", name="uq_song_of_the_day_track"),
    )


def downgrade() -> None:
    op.drop_table("song_of_the_day")
