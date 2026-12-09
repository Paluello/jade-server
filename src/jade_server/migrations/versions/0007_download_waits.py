"""download waits: what a request waits for, its story, Soulseek users who refuse

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-09 09:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("requests") as batch:
        batch.add_column(sa.Column("wait_kind", sa.String(), nullable=True))
        batch.add_column(sa.Column("wait_detail", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("wait_since", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("give_up_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("enqueued_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("place_asked_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("bytes_done", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("file_retries", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("requeues", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("search_round", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("step_errors", sa.Integer(), nullable=False, server_default="0"))
    with op.batch_alter_table("candidates") as batch:
        batch.add_column(sa.Column("problem", sa.String(), nullable=True))
        batch.add_column(sa.Column("problem_detail", sa.Text(), nullable=True))
    op.create_table(
        "request_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("request_id", sa.Integer(), sa.ForeignKey("requests.id", ondelete="CASCADE"), nullable=False),
        sa.Column("at", sa.DateTime(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False, server_default="{}"),
    )
    op.create_index("ix_request_events_request_id", "request_events", ["request_id"])
    op.create_table(
        "peers",
        sa.Column("username", sa.String(), primary_key=True),
        sa.Column("rejected", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("unresponsive", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_problem_at", sa.DateTime(), nullable=True),
        sa.Column("last_reason", sa.Text(), nullable=True),
        sa.Column("last_success_at", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("peers")
    op.drop_index("ix_request_events_request_id", "request_events")
    op.drop_table("request_events")
    with op.batch_alter_table("candidates") as batch:
        batch.drop_column("problem_detail")
        batch.drop_column("problem")
    with op.batch_alter_table("requests") as batch:
        for name in (
            "search_round",
            "requeues",
            "file_retries",
            "bytes_done",
            "place_asked_at",
            "enqueued_at",
            "give_up_at",
            "wait_since",
            "wait_detail",
            "wait_kind",
        ):
            batch.drop_column(name)
