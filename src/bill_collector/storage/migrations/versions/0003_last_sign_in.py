"""When the owner last tried to sign in at the provider, which the next check keeps away from."""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("account", sa.Column("last_sign_in_at", sa.DateTime()))
