"""add state_version to mentor_conversations

Revision ID: 4d8a2c6e1b20
Revises: 3c7f1a9b8e10
Create Date: 2026-12-05 16:25:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '4d8a2c6e1b20'
down_revision: Union[str, Sequence[str], None] = '3c7f1a9b8e10'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'mentor_conversations',
        sa.Column('state_version', sa.Integer(), server_default='1', nullable=False),
    )


def downgrade() -> None:
    op.drop_column('mentor_conversations', 'state_version')
