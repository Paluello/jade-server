"""second look: why a file could not be read, and another try for the songs not recognised

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-22 13:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("track_sounds") as batch:
        batch.add_column(sa.Column("error", sa.String(), nullable=True))
    # Unread files are read again, to keep the reason this time.
    op.execute("DELETE FROM track_sounds WHERE features IS NULL")
    # Songs not found by title are looked up again: remasters and guests in the title no longer hide them.
    op.execute("UPDATE library_tracks SET recording_checked_at = NULL WHERE recording_mbid IS NULL")


def downgrade() -> None:
    with op.batch_alter_table("track_sounds") as batch:
        batch.drop_column("error")
