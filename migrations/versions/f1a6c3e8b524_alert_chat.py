"""แจ้งเตือน LINE / Telegram (alerts.chat_sent_at, alerts.chat_resolved_sent_at)

Revision ID: f1a6c3e8b524
Revises: d3b8f6a2c471
Create Date: 2026-11-16 15:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f1a6c3e8b524'
down_revision: Union[str, Sequence[str], None] = 'd3b8f6a2c471'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('alerts', sa.Column('chat_sent_at', sa.DateTime(), nullable=True))
    op.add_column('alerts', sa.Column('chat_resolved_sent_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('alerts') as batch_op:
        batch_op.drop_column('chat_resolved_sent_at')
        batch_op.drop_column('chat_sent_at')
