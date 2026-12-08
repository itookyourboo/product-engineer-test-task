from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator
from sqlalchemy import BigInteger, column, insert, select, update, values
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from firm_payments.tables import firms, idempotency_records, payments

MAX_BIGINT: Final = 2**63 - 1
_AMOUNT_PATTERN: Final = re.compile(r"[0-9]+(?:\.[0-9]{1,2})?")


class PaymentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount_cents: int = Field(
        validation_alias="amount",
        description=(
            "A positive decimal string with at most two fractional digits. Leading zeroes are "
            "allowed. The 20-character limit is separate from the positive BIGINT cent range "
            "(1 through 9,223,372,036,854,775,807 cents)."
        ),
        json_schema_extra={"maxLength": 20},
    )
    payee_firm_uuid: UUID
    description: StrictStr

    @field_validator("amount_cents", mode="before", json_schema_input_type=StrictStr)
    @classmethod
    def parse_amount(cls, value: str) -> int:
        return parse_amount_to_cents(value)


@dataclass(frozen=True, slots=True)
class PaymentResult:
    payment_count: int
    total_amount_cents: int


def parse_amount_to_cents(value: str) -> int:
    if not isinstance(value, str) or len(value) > 20 or _AMOUNT_PATTERN.fullmatch(value) is None:
        raise ValueError("amount must be a positive decimal string with at most two decimals")

    whole, separator, fraction = value.partition(".")
    cents = int(whole) * 100 + int(fraction.ljust(2, "0") if separator else "0")
    if cents <= 0 or cents > MAX_BIGINT:
        raise ValueError("amount is outside the supported positive BIGINT cents range")
    return cents


class BulkPaymentService:
    def __init__(self, engine: AsyncEngine, batch_limit: int) -> None:
        self._engine = engine
        self._batch_limit = batch_limit

    async def create_payment(
        self,
        payer_firm_uuid: UUID,
        payment_inputs: Sequence[PaymentInput],
        *,
        idempotency_key: str | None = None,
    ) -> PaymentResult:
        total_amount_cents = self._validate_request(payer_firm_uuid, payment_inputs)
        request_hash = None
        if idempotency_key is not None:
            if not idempotency_key.strip():
                raise HTTPException(422, "Idempotency-Key must not be blank.")
            request_hash = _payment_request_hash(payer_firm_uuid, payment_inputs)

        async with self._engine.begin() as connection:
            replay = None
            if idempotency_key is not None and request_hash is not None:
                replay = await self._claim_idempotency_key(
                    connection,
                    payer_firm_uuid,
                    idempotency_key,
                    request_hash,
                    PaymentResult(len(payment_inputs), total_amount_cents),
                )

            if replay is not None:
                return replay
            return await self._apply_payment(
                connection,
                payer_firm_uuid,
                payment_inputs,
                total_amount_cents,
            )

    def _validate_request(
        self,
        payer_firm_uuid: UUID,
        payment_inputs: Sequence[PaymentInput],
    ) -> int:
        if len(payment_inputs) > self._batch_limit:
            raise HTTPException(422, "The payment batch exceeds the configured limit.")
        if any(item.payee_firm_uuid == payer_firm_uuid for item in payment_inputs):
            raise HTTPException(422, "A firm cannot pay itself.")

        total = sum(item.amount_cents for item in payment_inputs)
        if total > MAX_BIGINT:
            raise HTTPException(422, "The total payment exceeds BIGINT limits.")
        return total

    async def _apply_payment(
        self,
        connection: AsyncConnection,
        payer_firm_uuid: UUID,
        payment_inputs: Sequence[PaymentInput],
        total_amount_cents: int,
    ) -> PaymentResult:
        participating_uuids = {str(payer_firm_uuid)}
        participating_uuids.update(str(payment.payee_firm_uuid) for payment in payment_inputs)

        statement = (
            select(firms.c.id, firms.c.uuid, firms.c.balance_cents)
            .where(firms.c.uuid.in_(participating_uuids))
            .order_by(firms.c.id)
            .with_for_update()
        )
        firm_rows = (await connection.execute(statement)).mappings().all()
        firms_by_uuid = {row["uuid"]: row for row in firm_rows}

        if participating_uuids.difference(firms_by_uuid):
            raise HTTPException(422, "One or more firms were not found.")

        payer = firms_by_uuid[str(payer_firm_uuid)]
        if int(payer["balance_cents"]) < total_amount_cents:
            raise HTTPException(422, "The payer has insufficient funds.")

        balance_deltas: defaultdict[int, int] = defaultdict(int)
        balance_deltas[int(payer["id"])] -= total_amount_cents
        for item in payment_inputs:
            payee = firms_by_uuid[str(item.payee_firm_uuid)]
            balance_deltas[int(payee["id"])] += item.amount_cents

        for row in firm_rows:
            firm_id = int(row["id"])
            new_balance = int(row["balance_cents"]) + balance_deltas[firm_id]
            if not 0 <= new_balance <= MAX_BIGINT:
                raise HTTPException(422, "A resulting firm balance would exceed BIGINT limits.")

        deltas = values(
            column("firm_id", BigInteger),
            column("delta_cents", BigInteger),
            name="balance_deltas",
        ).data(list(balance_deltas.items()))
        await connection.execute(
            update(firms)
            .values(balance_cents=firms.c.balance_cents + deltas.c.delta_cents)
            .where(firms.c.id == deltas.c.firm_id)
        )

        payment_rows = [
            {
                "payer_firm_id": int(payer["id"]),
                "payee_firm_id": int(firms_by_uuid[str(item.payee_firm_uuid)]["id"]),
                "amount_cents": item.amount_cents,
                "description": item.description,
            }
            for item in payment_inputs
        ]
        await connection.execute(insert(payments).values(payment_rows))
        return PaymentResult(len(payment_inputs), total_amount_cents)

    async def _claim_idempotency_key(
        self,
        connection: AsyncConnection,
        payer_firm_uuid: UUID,
        idempotency_key: str,
        request_hash: bytes,
        result: PaymentResult,
    ) -> PaymentResult | None:
        inserted_key = await connection.scalar(
            pg_insert(idempotency_records)
            .values(
                payer_firm_uuid=str(payer_firm_uuid),
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                payment_count=result.payment_count,
                total_amount_cents=result.total_amount_cents,
            )
            .on_conflict_do_nothing(
                index_elements=[
                    idempotency_records.c.payer_firm_uuid,
                    idempotency_records.c.idempotency_key,
                ]
            )
            .returning(idempotency_records.c.idempotency_key)
        )
        if inserted_key is not None:
            return None

        existing = (
            (
                await connection.execute(
                    select(
                        idempotency_records.c.request_hash,
                        idempotency_records.c.payment_count,
                        idempotency_records.c.total_amount_cents,
                    ).where(
                        idempotency_records.c.payer_firm_uuid == str(payer_firm_uuid),
                        idempotency_records.c.idempotency_key == idempotency_key,
                    )
                )
            )
            .mappings()
            .one()
        )
        if bytes(existing["request_hash"]) != request_hash:
            raise HTTPException(409, "Idempotency-Key was already used with a different request.")
        return PaymentResult(
            int(existing["payment_count"]),
            int(existing["total_amount_cents"]),
        )


def _payment_request_hash(
    payer_firm_uuid: UUID,
    payment_inputs: Sequence[PaymentInput],
) -> bytes:
    payload = {
        "payer_firm_uuid": str(payer_firm_uuid),
        "payments": [
            {
                "amount_cents": item.amount_cents,
                "payee_firm_uuid": str(item.payee_firm_uuid),
                "description": item.description,
            }
            for item in payment_inputs
        ],
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).digest()
