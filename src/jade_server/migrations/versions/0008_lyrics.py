"""lyrics: Jellyfin's lyrics flag in the index, checks of each song's lyrics, hints from the apps

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-20 13:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("library_tracks") as batch:
        batch.add_column(sa.Column("has_lyrics", sa.Boolean(), nullable=True))
    op.create_table(
        "lyrics_checks",
        sa.Column("track_id", sa.String(), primary_key=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("reasons", sa.JSON(), nullable=False),
        sa.Column("had_lyrics", sa.Boolean(), nullable=False),
        sa.Column("lrclib_id", sa.Integer(), nullable=True),
        sa.Column("checked_at", sa.DateTime(), nullable=False),
        sa.Column("changed_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_lyrics_checks_changed_at", "lyrics_checks", ["changed_at"])
    op.create_table(
        "lyrics_signals",
        sa.Column("user_id", sa.String(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("track_id", sa.String(), primary_key=True),
        sa.Column("day", sa.String(), primary_key=True),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_lyrics_signals_track_id", "lyrics_signals", ["track_id"])


def downgrade() -> None:
    op.drop_index("ix_lyrics_signals_track_id", "lyrics_signals")
    op.drop_table("lyrics_signals")
    op.drop_index("ix_lyrics_checks_changed_at", "lyrics_checks")
    op.drop_table("lyrics_checks")
    with op.batch_alter_table("library_tracks") as batch:
        batch.drop_column("has_lyrics")
