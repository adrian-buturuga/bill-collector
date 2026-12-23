"""Initial schema."""

from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def _id(name: str = "id") -> sa.Column[str]:
    return sa.Column(name, sa.String(), nullable=False)


def _text(name: str, *, nullable: bool = False) -> sa.Column[str]:
    return sa.Column(name, sa.String(), nullable=nullable)


def _moment(name: str, *, nullable: bool = False) -> sa.Column[datetime]:
    return sa.Column(name, sa.DateTime(), nullable=nullable)


def _money(table: str, prefix: str) -> tuple[sa.schema.SchemaItem, ...]:
    minor, currency = f"{prefix}_minor", f"{prefix}_currency"
    return (
        sa.Column(minor, sa.Integer()),
        sa.Column(currency, sa.String(3)),
        sa.CheckConstraint(
            f"({minor} IS NULL) = ({currency} IS NULL)", name=op.f(f"ck_{table}_{prefix}")
        ),
    )


def _reference(table: str, column: str, target: str, ondelete: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [column], [f"{target}.id"], name=op.f(f"fk_{table}_{column}"), ondelete=ondelete
    )


def _primary_key(table: str, column: str = "id") -> sa.PrimaryKeyConstraint:
    return sa.PrimaryKeyConstraint(column, name=op.f(f"pk_{table}"))


def upgrade() -> None:
    op.create_table(
        "household",
        _id(),
        _text("name"),
        _text("slug"),
        _primary_key("household"),
        sa.UniqueConstraint("slug", name=op.f("uq_household_slug")),
    )
    op.create_table(
        "account",
        _id(),
        sa.Column("short_id", sa.String(8), nullable=False),
        _id("household_id"),
        _text("connector"),
        _text("label"),
        sa.Column("settings", sa.JSON(), nullable=False),
        _text("state"),
        _primary_key("account"),
        _reference("account", "household_id", "household", "RESTRICT"),
        sa.UniqueConstraint("short_id", name=op.f("uq_account_short_id")),
    )
    op.create_index(op.f("ix_account_household_id"), "account", ["household_id"])
    op.create_table(
        "secret",
        _id("account_id"),
        _text("kind"),
        sa.Column("sealed", sa.LargeBinary(), nullable=False),
        _moment("updated_at"),
        _reference("secret", "account_id", "account", "CASCADE"),
        sa.UniqueConstraint("account_id", "kind", name=op.f("uq_secret_account_id_kind")),
        sa.CheckConstraint("kind IN ('credentials', 'session')", name=op.f("ck_secret_kind")),
    )
    op.create_table(
        "location",
        _id(),
        _id("account_id"),
        _text("provider_location_id"),
        _text("household_id", nullable=True),
        _text("label"),
        *_money("location", "balance"),
        _moment("balance_at", nullable=True),
        _primary_key("location"),
        _reference("location", "account_id", "account", "CASCADE"),
        _reference("location", "household_id", "household", "RESTRICT"),
        sa.UniqueConstraint(
            "account_id",
            "provider_location_id",
            name=op.f("uq_location_account_id_provider_location_id"),
        ),
    )
    op.create_index(op.f("ix_location_household_id"), "location", ["household_id"])
    op.create_table(
        "bill",
        _id(),
        _id("location_id"),
        _text("provider_bill_id"),
        _text("number", nullable=True),
        sa.Column("issue_date", sa.Date()),
        sa.Column("due_date", sa.Date()),
        *_money("bill", "total"),
        *_money("bill", "remaining"),
        sa.Column("explicitly_paid", sa.Boolean(), nullable=False),
        _text("provider_status", nullable=True),
        _moment("first_seen"),
        _moment("last_seen"),
        _moment("manual_paid_at", nullable=True),
        _primary_key("bill"),
        _reference("bill", "location_id", "location", "CASCADE"),
        sa.UniqueConstraint(
            "location_id", "provider_bill_id", name=op.f("uq_bill_location_id_provider_bill_id")
        ),
    )
    op.create_table(
        "check_run",
        _id(),
        _id("account_id"),
        _moment("started_at"),
        _moment("finished_at", nullable=True),
        _text("outcome"),
        _text("category", nullable=True),
        sa.Column("bills", sa.Integer(), nullable=False),
        _primary_key("check_run"),
        _reference("check_run", "account_id", "account", "CASCADE"),
    )
    op.create_index(
        op.f("ix_check_run_account_id_started_at"), "check_run", ["account_id", "started_at"]
    )
    op.create_table(
        "admin",
        sa.Column("id", sa.Integer(), nullable=False),
        _text("password_hash"),
        _moment("created_at"),
        _primary_key("admin"),
        sa.CheckConstraint("id = 1", name=op.f("ck_admin_single")),
    )
    op.create_table(
        "web_session",
        _text("token_hash"),
        _text("csrf_token"),
        _moment("created_at"),
        _moment("last_seen_at"),
        _primary_key("web_session", "token_hash"),
    )
    op.create_table(
        "meta",
        _text("key"),
        sa.Column("value", sa.LargeBinary(), nullable=False),
        _primary_key("meta", "key"),
    )
