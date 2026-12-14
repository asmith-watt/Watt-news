"""Add press_release_image table

Revision ID: d2e4f6a8b0c1
Revises: a1f3c5e7d9b2
Create Date: 2026-12-14 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'd2e4f6a8b0c1'
down_revision = 'a1f3c5e7d9b2'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('press_release_image',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('submission_id', sa.Integer(), nullable=False),
    sa.Column('content_id', sa.Integer(), nullable=True),
    sa.Column('position', sa.Integer(), nullable=True),
    sa.Column('filename', sa.String(length=256), nullable=True),
    sa.Column('width', sa.Integer(), nullable=True),
    sa.Column('height', sa.Integer(), nullable=True),
    sa.Column('data', sa.LargeBinary(), nullable=False),
    sa.Column('thumbnail', sa.LargeBinary(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['submission_id'], ['press_release_submission.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['content_id'], ['news_content.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_press_release_image_submission_id', 'press_release_image', ['submission_id'])
    op.create_index('ix_press_release_image_content_id', 'press_release_image', ['content_id'])


def downgrade():
    op.drop_index('ix_press_release_image_content_id', table_name='press_release_image')
    op.drop_index('ix_press_release_image_submission_id', table_name='press_release_image')
    op.drop_table('press_release_image')
