"""Add press_release_submission table

Revision ID: a1f3c5e7d9b2
Revises: c4f2a9e1b7d3
Create Date: 2026-11-11 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'a1f3c5e7d9b2'
down_revision = 'c4f2a9e1b7d3'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('press_release_submission',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('message_id', sa.String(length=512), nullable=False),
    sa.Column('message_url', sa.String(length=1024), nullable=True),
    sa.Column('from_email', sa.String(length=256), nullable=True),
    sa.Column('subject', sa.String(length=1024), nullable=True),
    sa.Column('user_id', sa.Integer(), nullable=True),
    sa.Column('publication_id', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(length=32), nullable=True),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('headline', sa.String(length=512), nullable=True),
    sa.Column('organization', sa.String(length=256), nullable=True),
    sa.Column('extracted_text', sa.Text(), nullable=True),
    sa.Column('editor_instructions', sa.Text(), nullable=True),
    sa.Column('embargo_until', sa.String(length=128), nullable=True),
    sa.Column('attachments', sa.JSON(), nullable=True),
    sa.Column('static_source_id', sa.Integer(), nullable=True),
    sa.Column('workflow_run_id', sa.String(length=36), nullable=True),
    sa.Column('received_at', sa.DateTime(), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], ),
    sa.ForeignKeyConstraint(['publication_id'], ['publication.id'], ),
    sa.ForeignKeyConstraint(['static_source_id'], ['static_source.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['workflow_run_id'], ['workflow_run.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('message_id')
    )
    with op.batch_alter_table('press_release_submission', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_press_release_submission_from_email'), ['from_email'], unique=False)
        batch_op.create_index(batch_op.f('ix_press_release_submission_publication_id'), ['publication_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_press_release_submission_status'), ['status'], unique=False)
        batch_op.create_index(batch_op.f('ix_press_release_submission_workflow_run_id'), ['workflow_run_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_press_release_submission_received_at'), ['received_at'], unique=False)


def downgrade():
    with op.batch_alter_table('press_release_submission', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_press_release_submission_received_at'))
        batch_op.drop_index(batch_op.f('ix_press_release_submission_workflow_run_id'))
        batch_op.drop_index(batch_op.f('ix_press_release_submission_status'))
        batch_op.drop_index(batch_op.f('ix_press_release_submission_publication_id'))
        batch_op.drop_index(batch_op.f('ix_press_release_submission_from_email'))

    op.drop_table('press_release_submission')
