"""add status and error_code to mentor_messages

Revision ID: 3c7f1a9b8e10
Revises: 2a9e4c7d1f80
Create Date: 2026-12-05 15:18:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '3c7f1a9b8e10'
down_revision: Union[str, Sequence[str], None] = '2a9e4c7d1f80'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'mentor_messages',
        sa.Column('status', sa.String(length=20), server_default='completed', nullable=False),
    )
    op.add_column(
        'mentor_messages',
        sa.Column('error_code', sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('mentor_messages', 'error_code')
    op.drop_column('mentor_messages', 'status')
