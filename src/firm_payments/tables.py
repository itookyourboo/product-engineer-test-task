from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    ForeignKey,
    Identity,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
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
