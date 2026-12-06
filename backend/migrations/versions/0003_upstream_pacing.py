"""upstream_pacing: request pacing for outside services, shared by every server process.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-06

MusicBrainz allows one request a second per client. Each server process used to pace its own requests, so N
processes could send N a second. One row per service now holds when its next request may start
(db.reserve_slot), so every process takes its turn from the same clock.

Self-contained on purpose: nothing is imported from the app, so later code changes can't change this migration.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: Union[str, Sequence[str], None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "upstream_pacing",
        sa.Column("name", sa.String(32), primary_key=True),
        sa.Column("next_at", sa.DateTime, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("upstream_pacing")
