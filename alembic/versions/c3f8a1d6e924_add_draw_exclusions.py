"""add_draw_exclusions

Revision ID: c3f8a1d6e924
Revises: a4d9e2c6b815
Create Date: 2026-12-01 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c3f8a1d6e924'
down_revision = 'a4d9e2c6b815'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'draw_exclusions',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('draw_id', sa.Integer(), nullable=False),
        sa.Column('participant_a_id', sa.Integer(), nullable=False),
        sa.Column('participant_b_id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['draw_id'], ['draws.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['participant_a_id'], ['participants.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['participant_b_id'], ['participants.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('draw_id', 'participant_a_id', 'participant_b_id', name='uq_draw_exclusion_pair'),
    )
    op.create_index(op.f('ix_draw_exclusions_id'), 'draw_exclusions', ['id'], unique=False)
    op.create_index(op.f('ix_draw_exclusions_draw_id'), 'draw_exclusions', ['draw_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_draw_exclusions_draw_id'), table_name='draw_exclusions')
    op.drop_index(op.f('ix_draw_exclusions_id'), table_name='draw_exclusions')
    op.drop_table('draw_exclusions')
