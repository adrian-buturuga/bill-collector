"""SQLAlchemy tables. Every change here needs a matching Alembic revision."""

from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Dialect,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    TypeDecorator,
    UniqueConstraint,
)


def require_aware(value: datetime) -> None:
    """Refuse a datetime without a timezone; it could mean any moment."""
    if value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")


class UTCDateTime(TypeDecorator[datetime]):
    """A moment stored as naive UTC, which is all SQLite can hold, and read back aware."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        """Convert to naive UTC."""
        if value is None:
            return None
        require_aware(value)
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        """Mark the stored value as UTC."""
        return None if value is None else value.replace(tzinfo=UTC)


metadata = MetaData(
    naming_convention={
        "pk": "pk_%(table_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s",
        "uq": "uq_%(table_name)s_%(column_0_N_name)s",
        "ix": "ix_%(table_name)s_%(column_0_N_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
    }
)


def _money(prefix: str) -> tuple[Column[int], Column[str], CheckConstraint]:
    """Columns of an optional amount; minor units and currency are set together."""
    minor, currency = f"{prefix}_minor", f"{prefix}_currency"
    return (
        Column(minor, Integer),
        Column(currency, String(3)),
        CheckConstraint(f"({minor} IS NULL) = ({currency} IS NULL)", name=prefix),
    )


def _owner(column: str, target: str) -> Column[str]:
    """A reference to the row this one belongs to and is deleted with."""
    return Column(column, ForeignKey(target, ondelete="CASCADE"), nullable=False)


household = Table(
    "household",
    metadata,
    Column("id", String, primary_key=True),
    Column("name", String, nullable=False),
    Column("slug", String, nullable=False, unique=True),
)

account = Table(
    "account",
    metadata,
    Column("id", String, primary_key=True),
    Column("short_id", String(8), nullable=False, unique=True),
    Column(
        "household_id",
        ForeignKey("household.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    ),
    Column("connector", String, nullable=False),
    Column("label", String, nullable=False),
    Column("state", String, nullable=False),
    # The last guided sign-in, or answer in one, whatever came of it.
    Column("last_sign_in_at", UTCDateTime),
    CheckConstraint(
        "state IN ('new', 'ok', 'failing', 'action_required', 'invalid_credentials')",
        name="state",
    ),
)

secret = Table(
    "secret",
    metadata,
    _owner("account_id", "account.id"),
    Column("kind", String, nullable=False),
    Column("sealed", LargeBinary, nullable=False),
    Column("updated_at", UTCDateTime, nullable=False),
    # The key starts with account_id, which also serves lookups by account.
    UniqueConstraint("account_id", "kind"),
    CheckConstraint("kind IN ('credentials', 'session')", name="kind"),
)

location = Table(
    "location",
    metadata,
    Column("id", String, primary_key=True),
    _owner("account_id", "account.id"),
    Column("provider_location_id", String, nullable=False),
    # Null means the location belongs to the account's household.
    Column("household_id", ForeignKey("household.id", ondelete="RESTRICT"), index=True),
    Column("label", String, nullable=False),
    *_money("balance"),
    # When the provider last reported the location, and when it last gave the balance.
    Column("balance_at", UTCDateTime),
    Column("balance_given_at", UTCDateTime),
    # What the owner no longer wants to see: the whole location or its balance.
    Column("dismissed", String),
    UniqueConstraint("account_id", "provider_location_id"),
    CheckConstraint("dismissed IN ('location', 'balance')", name="dismissed"),
)

bill = Table(
    "bill",
    metadata,
    Column("id", String, primary_key=True),
    _owner("location_id", "location.id"),
    Column("provider_bill_id", String, nullable=False),
    Column("number", String),
    Column("issue_date", Date),
    Column("due_date", Date),
    *_money("total"),
    *_money("remaining"),
    Column("remaining_given_at", UTCDateTime),
    Column("explicitly_paid", Boolean, nullable=False),
    Column("provider_status", String),
    Column("first_seen", UTCDateTime, nullable=False),
    Column("last_seen", UTCDateTime, nullable=False),
    Column("manual_paid_at", UTCDateTime),
    # When the provider changed the total of the bill.
    Column("total_changed_at", UTCDateTime),
    UniqueConstraint("location_id", "provider_bill_id"),
)

check_run = Table(
    "check_run",
    metadata,
    Column("id", String, primary_key=True),
    _owner("account_id", "account.id"),
    Column("started_at", UTCDateTime, nullable=False),
    Column("finished_at", UTCDateTime),
    Column("outcome", String, nullable=False),
    Column("category", String),
    Column("bills", Integer, nullable=False),
    Index(None, "account_id", "started_at"),
    CheckConstraint(
        "outcome IN ('running', 'ok', 'partial', 'failed', 'interrupted')", name="outcome"
    ),
    CheckConstraint(
        "category IN ('invalid_credentials', 'action_required', 'rate_limited', 'blocked', "
        "'provider_unavailable', 'format_changed', 'login_limit')",
        name="category",
    ),
)

login_attempt = Table(
    "login_attempt",
    metadata,
    # Gives the order in which they were made, which their times may not.
    Column("id", Integer, primary_key=True),
    _owner("account_id", "account.id"),
    Column("at", UTCDateTime, nullable=False),
    Column("failed", Boolean, nullable=False),
    # When it was first found to be later than the clock, which was wrong then or before.
    Column("seen_ahead_at", UTCDateTime),
    Index(None, "account_id"),
)

admin = Table(
    "admin",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("password_hash", String, nullable=False),
    Column("created_at", UTCDateTime, nullable=False),
    # There is one administrator.
    CheckConstraint("id = 1", name="single"),
)

web_session = Table(
    "web_session",
    metadata,
    Column("token_hash", String, primary_key=True),
    Column("csrf_token", String, nullable=False),
    Column("created_at", UTCDateTime, nullable=False),
    Column("last_seen_at", UTCDateTime, nullable=False),
)

meta = Table(
    "meta",
    metadata,
    Column("key", String, primary_key=True),
    Column("value", LargeBinary, nullable=False),
)
