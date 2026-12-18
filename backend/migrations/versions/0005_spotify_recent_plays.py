"""spotify_recent_plays: keep Spotify's recently-played list across reconnects.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-10

Spotify's API only returns a listener's last 50 plays, and the snapshot is replaced on every reconnect. This table
keeps every play seen by any fetch (keyed by profile and played_at, so overlapping fetches add only new plays), which
lets the "guess your top artists" page rank who someone has really been playing over the last 30 days.

Self-contained on purpose: nothing is imported from the app, so later code changes can't change this migration.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: Union[str, Sequence[str], None] = "0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "spotify_recent_plays",
        sa.Column("profile_id", sa.Integer, sa.ForeignKey("profiles.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("played_at", sa.DateTime, primary_key=True),
        sa.Column("track", sa.String(300), nullable=False),
        sa.Column("artist", sa.String(300), nullable=False),
        sa.Column("album", sa.String(300)),
        sa.Column("uri", sa.String(64)),
    )


def downgrade() -> None:
    op.drop_table("spotify_recent_plays")
