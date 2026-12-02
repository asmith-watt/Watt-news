"""add site_topic (publication website taxonomy from Mindful)

Revision ID: b9e4d1a7c2f5
Revises: d2b6f8a4c1e7
Create Date: 2026-12-02 16:30:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'b9e4d1a7c2f5'
down_revision = 'd2b6f8a4c1e7'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'site_topic',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('hostname', sa.String(length=255), nullable=False),
        sa.Column('website_id', sa.String(length=32), nullable=False),
        sa.Column('topic_id', sa.String(length=32), nullable=False),
        sa.Column('path', sa.String(length=512), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('parent_name', sa.String(length=255), nullable=True),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('news_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('is_placement', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('synced_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('topic_id'),
    )
    op.create_index('ix_site_topic_hostname', 'site_topic', ['hostname'], unique=False)


def downgrade():
    op.drop_index('ix_site_topic_hostname', table_name='site_topic')
    op.drop_table('site_topic')
