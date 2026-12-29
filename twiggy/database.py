from sqlalchemy import (
    BigInteger, CheckConstraint, Column, ForeignKey, Identity, Index, Integer,
    MetaData, Table, Text, UniqueConstraint, create_engine, text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import make_url

metadata = MetaData()
empty_object = text("'{}'::jsonb")

users = Table(
    "users", metadata,
    Column("id", Text, primary_key=True),
    Column("name", Text, nullable=False),
    Column("email", Text),
    Column("password_hash", Text),
    Column("profile", JSONB, nullable=False),
    Column("kind", Text, nullable=False),
    UniqueConstraint("email", name="uq_users_email"),
    CheckConstraint("kind IN ('account', 'eval', 'demo')", name="ck_users_kind"),
)

sessions = Table(
    "sessions", metadata,
    Column("digest", Text, primary_key=True),
    Column("user_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("expires_at", BigInteger, nullable=False),
)

carts = Table(
    "carts", metadata,
    Column("user_id", Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    Column("revision", Integer, nullable=False, server_default="0"),
    Column("guards", JSONB, nullable=False, server_default=empty_object),
)

cart_items = Table(
    "cart_items", metadata,
    Column("user_id", Text, ForeignKey("carts.user_id", ondelete="CASCADE"), primary_key=True),
    Column("dish_id", Text, primary_key=True),
    Column("quantity", Integer, nullable=False),
    Column("position", Integer, nullable=False),
    CheckConstraint("quantity BETWEEN 1 AND 50", name="ck_cart_items_quantity"),
)

confirmations = Table(
    "confirmations", metadata,
    Column("id", Text, primary_key=True),
    Column("user_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("cart_revision", Integer, nullable=False),
    Column("stage", Integer, nullable=False),
    Column("expires_at", BigInteger, nullable=False),
    CheckConstraint("stage IN (1, 2)", name="ck_confirmations_stage"),
)
Index("ix_confirmations_user_id", confirmations.c.user_id)

orders = Table(
    "orders", metadata,
    Column("id", Text, primary_key=True),
    Column("user_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("sequence", BigInteger, Identity(always=True), nullable=False),
    Column("snapshot", JSONB, nullable=False),
    Column("placed_at", BigInteger, nullable=False),
    Column("cancelled_at", BigInteger),
)
Index("ix_orders_owner_latest", orders.c.user_id, orders.c.placed_at.desc(), orders.c.sequence.desc())

genie_sessions = Table(
    "genie_sessions", metadata,
    Column("user_id", Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    Column("state", JSONB, nullable=False, server_default=empty_object),
    Column("revision", BigInteger, nullable=False, server_default="0"),
)


def postgres_url(value):
    if not value:
        raise RuntimeError("Set DATABASE_URL to the PostgreSQL connection URL.")
    url = make_url(value)
    if url.drivername in {"postgres", "postgresql"}:
        url = url.set(drivername="postgresql+psycopg")
    if url.drivername != "postgresql+psycopg":
        raise RuntimeError("DATABASE_URL must use PostgreSQL with the psycopg driver.")
    return url


def open_engine(value):
    return create_engine(postgres_url(value), pool_pre_ping=True, connect_args={"connect_timeout": 5})
