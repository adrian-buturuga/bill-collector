"""What the real providers need, and no values the application does not know.

The allowed values are written out: a revision must not change when an enum does.
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # SQLite can neither add a check nor drop a column with one in place, hence batch mode.
    with op.batch_alter_table("account") as batch:
        batch.drop_column("settings")
        batch.create_check_constraint(
            op.f("ck_account_state"),
            "state IN ('new', 'ok', 'failing', 'action_required', 'invalid_credentials')",
        )
    with op.batch_alter_table("location") as batch:
        batch.add_column(sa.Column("dismissed", sa.String()))
        batch.create_check_constraint(
            op.f("ck_location_dismissed"), "dismissed IN ('location', 'balance')"
        )
    op.add_column("bill", sa.Column("total_changed_at", sa.DateTime()))
    with op.batch_alter_table("check_run") as batch:
        batch.create_check_constraint(
            op.f("ck_check_run_outcome"),
            "outcome IN ('running', 'ok', 'partial', 'failed', 'interrupted')",
        )
        batch.create_check_constraint(
            op.f("ck_check_run_category"),
            "category IN ('invalid_credentials', 'action_required', 'rate_limited', 'blocked', "
            "'provider_unavailable', 'format_changed', 'login_limit')",
        )
