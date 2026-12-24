"""When an amount was last given, which is not always when its bill or address was reported."""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("location", sa.Column("balance_given_at", sa.DateTime()))
    op.add_column("bill", sa.Column("remaining_given_at", sa.DateTime()))
    # Until now an amount was always the one of the latest report.
    op.execute("UPDATE location SET balance_given_at = balance_at WHERE balance_minor IS NOT NULL")
    op.execute("UPDATE bill SET remaining_given_at = last_seen WHERE remaining_minor IS NOT NULL")
