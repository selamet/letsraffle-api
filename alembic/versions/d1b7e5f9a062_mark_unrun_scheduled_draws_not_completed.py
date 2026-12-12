"""mark_unrun_scheduled_draws_not_completed

Scheduled draws whose date passed with fewer than 3 participants used to stay
active forever. Close them as not_completed. No e-mails are sent for these.

Revision ID: d1b7e5f9a062
Revises: c3f8a1d6e924
Create Date: 2026-12-12 22:00:00.000000

"""
from alembic import op


# revision identifiers, used by Alembic.
revision = 'd1b7e5f9a062'
down_revision = 'c3f8a1d6e924'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE draws
        SET status = 'not_completed',
            not_run_notified_at = COALESCE(not_run_notified_at, CURRENT_TIMESTAMP)
        WHERE status IN ('active', 'in_progress')
          AND draw_date IS NOT NULL
          AND draw_date <= CURRENT_TIMESTAMP
          AND (SELECT COUNT(*) FROM participants p WHERE p.draw_id = draws.id) < 3
          AND NOT EXISTS (SELECT 1 FROM draw_results r WHERE r.draw_id = draws.id)
        """
    )


def downgrade() -> None:
    op.execute("UPDATE draws SET status = 'active' WHERE status = 'not_completed'")
