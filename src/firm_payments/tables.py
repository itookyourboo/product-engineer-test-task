from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    LargeBinary,
    MetaData,
    PrimaryKeyConstraint,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
)

metadata = MetaData()

firms = Table(
    "firms",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("name", Text, nullable=False),
    Column("balance_cents", BigInteger, nullable=False),
    Column("uuid", String(36), nullable=False),
    UniqueConstraint("uuid", name="uq_firms_uuid"),
    CheckConstraint("balance_cents >= 0", name="ck_firms_balance_nonnegative"),
)

payments = Table(
    "payments",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column(
        "payer_firm_id",
        BigInteger,
        ForeignKey("firms.id", ondelete="RESTRICT"),
        nullable=False,
    ),
    Column(
        "payee_firm_id",
        BigInteger,
        ForeignKey("firms.id", ondelete="RESTRICT"),
        nullable=False,
    ),
    Column("amount_cents", BigInteger, nullable=False),
    Column("description", Text, nullable=False),
    CheckConstraint("amount_cents > 0", name="ck_payments_amount_positive"),
    CheckConstraint(
        "payer_firm_id <> payee_firm_id",
        name="ck_payments_distinct_firms",
    ),
)

idempotency_records = Table(
    "payment_idempotency",
    metadata,
    Column("payer_firm_uuid", String(36), nullable=False),
    Column("idempotency_key", String(255), nullable=False),
    Column("request_hash", LargeBinary, nullable=False),
    Column("payment_count", Integer, nullable=False),
    Column("total_amount_cents", BigInteger, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint(
        "payer_firm_uuid",
        "idempotency_key",
        name="pk_payment_idempotency",
    ),
    CheckConstraint("octet_length(request_hash) = 32", name="ck_payment_idempotency_hash_size"),
    CheckConstraint("payment_count > 0", name="ck_payment_idempotency_payment_count"),
    CheckConstraint("total_amount_cents > 0", name="ck_payment_idempotency_total_positive"),
)
