"""library index for suggestions

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-29 15:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "library_tracks",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("album_id", sa.String(), nullable=True),
        sa.Column("album", sa.String(), nullable=True),
        sa.Column("album_artist", sa.String(), nullable=True),
        sa.Column("artists", sa.JSON(), nullable=False),
        sa.Column("duration_seconds", sa.Float(), nullable=True),
        sa.Column("genres", sa.JSON(), nullable=False),
        sa.Column("recording_mbid", sa.String(), nullable=True),
        sa.Column("artist_mbids", sa.JSON(), nullable=False),
        sa.Column("album_artist_mbids", sa.JSON(), nullable=False),
        sa.Column("release_group_mbid", sa.String(), nullable=True),
        sa.Column("seen_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_library_tracks_album_id", "library_tracks", ["album_id"])
    op.create_table(
        "user_track_stats",
        sa.Column("user_id", sa.String(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("track_id", sa.String(), primary_key=True),
        sa.Column("play_count", sa.Integer(), nullable=False),
        sa.Column("last_played_at", sa.DateTime(), nullable=True),
        sa.Column("is_favorite", sa.Boolean(), nullable=False),
    )
    op.create_table(
        "artist_profiles",
        sa.Column("mbid", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("tags", sa.JSON(), nullable=False),
        sa.Column("genres", sa.JSON(), nullable=False),
        sa.Column("relations", sa.JSON(), nullable=False),
        sa.Column("missing", sa.Boolean(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "meta",
        sa.Column("key", sa.String(), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("meta")
    op.drop_table("artist_profiles")
    op.drop_table("user_track_stats")
    op.drop_index("ix_library_tracks_album_id", "library_tracks")
    op.drop_table("library_tracks")
