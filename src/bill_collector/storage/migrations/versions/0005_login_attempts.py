"""The passwords sent of late, so that the limit on them holds after a restart."""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "login_attempt",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.String(), nullable=False),
        sa.Column("at", sa.DateTime(), nullable=False),
        sa.Column("failed", sa.Boolean(), nullable=False),
        sa.Column("seen_ahead_at", sa.DateTime()),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_login_attempt")),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["account.id"],
            name=op.f("fk_login_attempt_account_id"),
            ondelete="CASCADE",
        ),
    )
    op.create_index(op.f("ix_login_attempt_account_id"), "login_attempt", ["account_id"])
