"""ตรวจจับความเร็ว: cameras.speed_config + ตาราง speed_jobs, speed_events

Revision ID: a7d4e2c9b315
Revises: f1a6c3e8b524
Create Date: 2026-12-07 11:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a7d4e2c9b315'
down_revision: Union[str, Sequence[str], None] = 'f1a6c3e8b524'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('cameras', sa.Column('speed_config', sa.JSON(), nullable=True))
    op.create_table(
        'speed_jobs',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('camera_id', sa.Integer(), nullable=True),
        sa.Column('source', sa.String(length=10), nullable=False),
        sa.Column('trigger', sa.String(length=10), nullable=False),
        sa.Column('file_name', sa.String(length=200), nullable=True),
        sa.Column('status', sa.String(length=10), nullable=False),
        sa.Column('config', sa.JSON(), nullable=True),
        sa.Column('summary', sa.JSON(), nullable=True),
        sa.Column('error', sa.String(length=255), nullable=True),
        sa.Column('frame_w', sa.Integer(), nullable=True),
        sa.Column('frame_h', sa.Integer(), nullable=True),
        sa.Column('created_by', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('started_at', sa.DateTime(), nullable=True),
        sa.Column('finished_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['camera_id'], ['cameras.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_speed_jobs_camera_id', 'speed_jobs', ['camera_id'])
    op.create_index('ix_speed_jobs_status', 'speed_jobs', ['status'])
    op.create_index('ix_speed_jobs_created_at', 'speed_jobs', ['created_at'])
    op.create_table(
        'speed_events',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('job_id', sa.Integer(), nullable=False),
        sa.Column('camera_id', sa.Integer(), nullable=True),
        sa.Column('at', sa.DateTime(), nullable=False),
        sa.Column('track_no', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(length=20), nullable=False),
        sa.Column('speed_kmh', sa.Float(), nullable=False),
        sa.Column('direction', sa.String(length=5), nullable=False),
        sa.Column('over_limit', sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(['job_id'], ['speed_jobs.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_speed_events_job_id', 'speed_events', ['job_id'])
    op.create_index('ix_speed_events_camera_id', 'speed_events', ['camera_id'])
    op.create_index('ix_speed_events_at', 'speed_events', ['at'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('speed_events')
    op.drop_table('speed_jobs')
    with op.batch_alter_table('cameras') as batch_op:
        batch_op.drop_column('speed_config')
