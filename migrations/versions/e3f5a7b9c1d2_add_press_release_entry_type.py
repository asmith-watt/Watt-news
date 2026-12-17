"""Add entry type (news / product / event) and listing details to press release submissions

Revision ID: e3f5a7b9c1d2
Revises: d2e4f6a8b0c1
Create Date: 2026-12-17

"""
from alembic import op
import sqlalchemy as sa


revision = 'e3f5a7b9c1d2'
down_revision = 'd2e4f6a8b0c1'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('press_release_submission') as batch_op:
        batch_op.add_column(sa.Column('entry_type', sa.String(length=16), nullable=False, server_default='news'))
        batch_op.add_column(sa.Column('suggested_type', sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column('listing', sa.JSON(), nullable=True))


def downgrade():
    with op.batch_alter_table('press_release_submission') as batch_op:
        batch_op.drop_column('listing')
        batch_op.drop_column('suggested_type')
        batch_op.drop_column('entry_type')
