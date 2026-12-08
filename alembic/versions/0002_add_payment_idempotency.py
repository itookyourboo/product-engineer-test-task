"""Add successful payment idempotency outcomes.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-08
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "payment_idempotency",
        sa.Column("payer_firm_uuid", sa.String(length=36), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("request_hash", sa.LargeBinary(), nullable=False),
        sa.Column("payment_count", sa.Integer(), nullable=False),
        sa.Column("total_amount_cents", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "payer_firm_uuid",
            "idempotency_key",
            name="pk_payment_idempotency",
        ),
        sa.CheckConstraint(
            "octet_length(request_hash) = 32",
            name="ck_payment_idempotency_hash_size",
        ),
        sa.CheckConstraint("payment_count > 0", name="ck_payment_idempotency_payment_count"),
        sa.CheckConstraint(
            "total_amount_cents > 0",
            name="ck_payment_idempotency_total_positive",
        ),
    )


def downgrade() -> None:
    op.drop_table("payment_idempotency")
