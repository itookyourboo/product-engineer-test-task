"""Create firm and payment tables.

Revision ID: 0001
Revises:
Create Date: 2026-12-08
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "firms",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("balance_cents", sa.BigInteger(), nullable=False),
        sa.Column("uuid", sa.String(length=36), nullable=False),
        sa.UniqueConstraint("uuid", name="uq_firms_uuid"),
        sa.CheckConstraint("balance_cents >= 0", name="ck_firms_balance_nonnegative"),
    )
    op.create_table(
        "payments",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("payer_firm_id", sa.BigInteger(), nullable=False),
        sa.Column("payee_firm_id", sa.BigInteger(), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.CheckConstraint("amount_cents > 0", name="ck_payments_amount_positive"),
        sa.CheckConstraint(
            "payer_firm_id <> payee_firm_id",
            name="ck_payments_distinct_firms",
        ),
        sa.ForeignKeyConstraint(
            ["payer_firm_id"],
            ["firms.id"],
            name="fk_payments_payer_firm_id_firms",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["payee_firm_id"],
            ["firms.id"],
            name="fk_payments_payee_firm_id_firms",
            ondelete="RESTRICT",
        ),
    )


def downgrade() -> None:
    op.drop_table("payments")
    op.drop_table("firms")
