"""Add lease fencing, retry backoff, dead-letter timestamp, and cleanup indexes to outbox_events.

Revision ID: 5f2c8d1a9e30
Revises: 4d8a2c6e1b20
Create Date: 2026-12-06 19:08:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = "5f2c8d1a9e30"
down_revision = "4d8a2c6e1b20"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("outbox_events", sa.Column("claim_token", sa.String(length=36), nullable=True))
    op.add_column("outbox_events", sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("outbox_events", sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("outbox_events", sa.Column("dead_lettered_at", sa.DateTime(timezone=True), nullable=True))

    op.create_index("ix_outbox_poll", "outbox_events", ["status", "next_attempt_at", "created_at"])
    op.create_index("ix_outbox_in_progress_claimed", "outbox_events", ["status", "claimed_at"])
    op.create_index("ix_outbox_processed_at", "outbox_events", ["status", "processed_at"])
    op.create_index("ix_outbox_dead_lettered_at", "outbox_events", ["status", "dead_lettered_at"])


def downgrade() -> None:
    op.drop_index("ix_outbox_dead_lettered_at", table_name="outbox_events")
    op.drop_index("ix_outbox_processed_at", table_name="outbox_events")
    op.drop_index("ix_outbox_in_progress_claimed", table_name="outbox_events")
    op.drop_index("ix_outbox_poll", table_name="outbox_events")

    op.drop_column("outbox_events", "dead_lettered_at")
    op.drop_column("outbox_events", "next_attempt_at")
    op.drop_column("outbox_events", "claimed_at")
    op.drop_column("outbox_events", "claim_token")
