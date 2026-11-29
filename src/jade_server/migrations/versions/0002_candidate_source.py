"""candidate source

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-29 02:30:00
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("candidates") as batch:
        batch.add_column(sa.Column("source", sa.String(), nullable=False, server_default="soulseek"))


def downgrade() -> None:
    with op.batch_alter_table("candidates") as batch:
        batch.drop_column("source")
