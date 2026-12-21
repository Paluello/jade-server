"""recordings: the id in the tags is kept apart from the recording the library index finds

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-21 12:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("library_tracks") as batch:
        batch.add_column(sa.Column("tagged_mbid", sa.String(), nullable=True))
        batch.add_column(sa.Column("recording_source", sa.String(), nullable=True))
        batch.add_column(sa.Column("recording_checked_at", sa.DateTime(), nullable=True))
    # Until now the id in the tags was taken as the recording: every song is checked again.
    op.execute("UPDATE library_tracks SET tagged_mbid = recording_mbid, recording_mbid = NULL")
    # Answers kept for ids that were not recordings: empty, and in the way of asking again.
    op.execute("DELETE FROM recording_facts WHERE listen_count = 0")
    op.execute("DELETE FROM similar_recording_fetches WHERE mbid NOT IN (SELECT mbid FROM similar_recordings)")


def downgrade() -> None:
    op.execute("UPDATE library_tracks SET recording_mbid = tagged_mbid")
    with op.batch_alter_table("library_tracks") as batch:
        batch.drop_column("recording_checked_at")
        batch.drop_column("recording_source")
        batch.drop_column("tagged_mbid")
