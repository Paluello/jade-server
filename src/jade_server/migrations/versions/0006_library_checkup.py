"""library checkup: file paths in the index, requests that may duplicate an album

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-02 10:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("library_tracks") as batch:
        batch.add_column(sa.Column("path", sa.String(), nullable=True))
    with op.batch_alter_table("requests") as batch:
        batch.add_column(sa.Column("allow_duplicate", sa.Boolean(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("album_artist", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("requests") as batch:
        batch.drop_column("album_artist")
        batch.drop_column("allow_duplicate")
    with op.batch_alter_table("library_tracks") as batch:
        batch.drop_column("path")
