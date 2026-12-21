"""track sounds: what each song sounds like, from the analysis of its audio file

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-21 11:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "track_sounds",
        sa.Column("track_id", sa.String(), primary_key=True),
        sa.Column("path", sa.String(), nullable=False),
        sa.Column("features", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("analysed_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("track_sounds")
