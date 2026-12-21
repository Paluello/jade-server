"""mixes: where a play came from, facts and similarity per recording, playlists made for each person

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-21 03:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("plays") as batch:
        batch.add_column(sa.Column("context", sa.String(), nullable=True))
    op.create_table(
        "recording_facts",
        sa.Column("mbid", sa.String(), primary_key=True),
        sa.Column("listen_count", sa.Integer(), nullable=False),
        sa.Column("user_count", sa.Integer(), nullable=False),
        sa.Column("tags", sa.JSON(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "similar_recordings",
        sa.Column("mbid", sa.String(), primary_key=True),
        sa.Column("similar_mbid", sa.String(), primary_key=True),
        sa.Column("score", sa.Float(), nullable=False),
    )
    op.create_table(
        "similar_recording_fetches",
        sa.Column("mbid", sa.String(), primary_key=True),
        sa.Column("fetched_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "mixes",
        sa.Column("user_id", sa.String(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("mood", sa.String(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("tracks", sa.JSON(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("generated_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_mixes_expires_at", "mixes", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_mixes_expires_at", "mixes")
    op.drop_table("mixes")
    op.drop_table("similar_recording_fetches")
    op.drop_table("similar_recordings")
    op.drop_table("recording_facts")
    with op.batch_alter_table("plays") as batch:
        batch.drop_column("context")
