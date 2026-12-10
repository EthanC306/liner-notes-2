"""profile_ids_never_reused: SQLite stops handing out an erased profile's id again.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-10

Without AUTOINCREMENT, SQLite gives a new row the highest id in use plus one, so erasing the newest profile freed
its id for the next one. A request that had looked up the erased profile (an upload being parsed, a Spotify login
waiting on Spotify) then locked and wrote to the newcomer's profile by that id: the erased user's history, or
their Spotify login, ended up in a stranger's profile. Postgres sequences never reuse an id, so this is SQLite
only, and a no-op on Postgres.

SQLite can only add AUTOINCREMENT by rebuilding the table. The rows are copied with their ids, which also sets
the table's counter (sqlite_sequence) to the highest id there. Foreign keys are off during migrations (see
migrate.py), so dropping the old table cascades nothing; the child tables refer to profiles by name and point
at the rebuilt table.

What this can't fix: an id erased before the upgrade, above every id still in use, can be given out once more.
That only matters to a request that looked the profile up before the upgrade and writes after it, so a server
on SQLite must stop its old processes before the new version starts (see README, Deploying it).

Self-contained on purpose: nothing is imported from the app, so later code changes can't change this migration.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "0004"
down_revision: Union[str, Sequence[str], None] = "0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _rebuild_profiles(autoincrement: bool) -> None:
    if op.get_bind().dialect.name != "sqlite":
        return
    with op.batch_alter_table("profiles", recreate="always",
                              table_kwargs={"sqlite_autoincrement": autoincrement}):
        pass


def upgrade() -> None:
    _rebuild_profiles(True)


def downgrade() -> None:
    _rebuild_profiles(False)
