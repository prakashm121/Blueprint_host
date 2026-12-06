"""add mentor_context_version to users

Revision ID: 2a9e4c7d1f80
Revises: 0f06122a8c06
Create Date: 2026-12-05 14:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '2a9e4c7d1f80'
down_revision: Union[str, Sequence[str], None] = '0f06122a8c06'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'users',
        sa.Column('mentor_context_version', sa.Integer(), server_default='1', nullable=False),
    )


def downgrade() -> None:
    op.drop_column('users', 'mentor_context_version')
