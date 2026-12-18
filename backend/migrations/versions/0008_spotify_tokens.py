"""spotify_tokens: keep Spotify's refresh token so recent plays sync in the background.

Revision ID: 0008
Revises: 0006
Create Date: 2026-12-18

Spotify's recently-played list only ever holds the last 50 plays, and the app used to read it only at login, so
anything played between logins was lost. With the refresh token kept, the server pulls the list every few minutes.

Numbered 0008 because the Swipe PR adds 0007. Whichever of the two merges second must point its down_revision at
the other one, so the history stays a single line.

Self-contained on purpose: nothing is imported from the app, so later code changes can't change this migration.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: Union[str, Sequence[str], None] = "0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "spotify_tokens",
        sa.Column("profile_id", sa.Integer, sa.ForeignKey("profiles.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("refresh_token", sa.String(1000), nullable=False),
        sa.Column("synced_at", sa.DateTime),
    )


def downgrade() -> None:
    op.drop_table("spotify_tokens")
