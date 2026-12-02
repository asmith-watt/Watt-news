"""add article_template, publication.style_guide, content_recipe.article_template_id

Revision ID: c4f2a9e1b7d3
Revises: b9e4d1a7c2f5
Create Date: 2026-12-02 18:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c4f2a9e1b7d3'
down_revision = 'b9e4d1a7c2f5'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'article_template',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('publication_id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=128), nullable=False),
        sa.Column('use_when', sa.Text(), nullable=True),
        sa.Column('structure', sa.Text(), nullable=True),
        sa.Column('examples', sa.Text(), nullable=True),
        sa.Column('min_words', sa.Integer(), nullable=True),
        sa.Column('max_words', sa.Integer(), nullable=True),
        sa.Column('subheads', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('attribution', sa.String(length=8), nullable=False, server_default='said'),
        sa.Column('is_default', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column('sort_order', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['publication_id'], ['publication.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_article_template_publication_id', 'article_template', ['publication_id'])
    op.add_column('publication', sa.Column('style_guide', sa.Text(), nullable=True))
    op.add_column('content_recipe', sa.Column('article_template_id', sa.Integer(), nullable=True))
    op.create_foreign_key('fk_content_recipe_article_template', 'content_recipe', 'article_template',
                          ['article_template_id'], ['id'], ondelete='SET NULL')


def downgrade():
    op.drop_constraint('fk_content_recipe_article_template', 'content_recipe', type_='foreignkey')
    op.drop_column('content_recipe', 'article_template_id')
    op.drop_column('publication', 'style_guide')
    op.drop_index('ix_article_template_publication_id', table_name='article_template')
    op.drop_table('article_template')
