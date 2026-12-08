from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final
from uuid import UUID

from sqlalchemy import BigInteger, column, insert, select, update, values
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import InterfaceError as SQLAlchemyInterfaceError
from sqlalchemy.exc import OperationalError as SQLAlchemyOperationalError
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from firm_payments.errors import PaymentError
from firm_payments.tables import firms, idempotency_records, payments

MAX_BIGINT: Final = 2**63 - 1
_AMOUNT_PATTERN: Final = re.compile(r"[0-9]+(?:\.[0-9]{1,2})?")


@dataclass(frozen=True, slots=True)
class PaymentInput:
    amount_cents: int
    payee_firm_uuid: UUID
    description: str


@dataclass(frozen=True, slots=True)
class PaymentResult:
    payment_count: int
    total_amount_cents: int


class _ConfirmedDeadlock(Exception):
    pass


def parse_amount_to_cents(value: str) -> int:
    if not isinstance(value, str) or len(value) > 20 or _AMOUNT_PATTERN.fullmatch(value) is None:
        raise ValueError("amount must be a positive decimal string with at most two decimal places")

    whole, separator, fraction = value.partition(".")
    cents = int(whole) * 100 + int(fraction.ljust(2, "0") if separator else "0")
    if cents <= 0 or cents > MAX_BIGINT:
        raise ValueError("amount is outside the supported positive BIGINT cents range")
    return cents


class BulkPaymentService:
    def __init__(self, engine: AsyncEngine, batch_limit: int) -> None:
        if batch_limit < 1:
            raise ValueError("batch_limit must be positive")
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
        request_hash: bytes | None = None
        if idempotency_key is not None:
            if not idempotency_key.strip() or len(idempotency_key) > 255:
                raise PaymentError(
                    422,
                    "invalid_idempotency_key",
                    "Idempotency-Key must be nonblank and no longer than 255 characters.",
                )
            request_hash = _payment_request_hash(payer_firm_uuid, payment_inputs)

        for attempt in range(2):
            try:
                return await self._create_payment_once(
                    payer_firm_uuid,
                    payment_inputs,
                    total_amount_cents,
                    idempotency_key,
                    request_hash,
                )
            except _ConfirmedDeadlock:
                if attempt == 1:
                    raise PaymentError(
                        503,
                        "database_busy",
                        "The payment transaction was blocked by concurrent activity.",
                    ) from None

        raise RuntimeError("unreachable payment retry state")

    def _validate_request(
        self,
        payer_firm_uuid: UUID,
        payment_inputs: Sequence[PaymentInput],
    ) -> int:
        if not payment_inputs:
            raise PaymentError(422, "invalid_request", "At least one payment is required.")
        if len(payment_inputs) > self._batch_limit:
            raise PaymentError(
                422,
                "invalid_request",
                "The payment batch exceeds the configured limit.",
            )

        total_amount_cents = 0
        for payment_input in payment_inputs:
            if payment_input.payee_firm_uuid == payer_firm_uuid:
                raise PaymentError(422, "invalid_request", "A firm cannot pay itself.")
            if type(payment_input.amount_cents) is not int or not (
                0 < payment_input.amount_cents <= MAX_BIGINT
            ):
                raise PaymentError(
                    422,
                    "invalid_request",
                    "Payment amounts must be positive cents.",
                )
            total_amount_cents += payment_input.amount_cents
            if total_amount_cents > MAX_BIGINT:
                raise PaymentError(
                    422,
                    "amount_out_of_range",
                    "The total payment exceeds BIGINT limits.",
                )

        return total_amount_cents

    async def _create_payment_once(
        self,
        payer_firm_uuid: UUID,
        payment_inputs: Sequence[PaymentInput],
        total_amount_cents: int,
        idempotency_key: str | None,
        request_hash: bytes | None,
    ) -> PaymentResult:
        result: PaymentResult | None = None
        # A connection-release error after a confirmed commit must not imply a failed payment.
        commit_confirmed = False
        try:
            async with self._engine.connect() as connection:
                transaction = await connection.begin()
                try:
                    if idempotency_key is not None:
                        assert request_hash is not None
                        replay = await self._claim_idempotency_key(
                            connection,
                            payer_firm_uuid,
                            idempotency_key,
                            request_hash,
                            PaymentResult(len(payment_inputs), total_amount_cents),
                        )
                        if replay is not None:
                            await transaction.rollback()
                            return replay

                    result = await self._apply_payment(
                        connection,
                        payer_firm_uuid,
                        payment_inputs,
                        total_amount_cents,
                    )
                except PaymentError:
                    await transaction.rollback()
                    raise
                except DBAPIError as error:
                    if transaction.is_active:
                        try:
                            await transaction.rollback()
                        except DBAPIError:
                            pass
                    if _is_confirmed_deadlock(error):
                        raise _ConfirmedDeadlock from error
                    raise _database_error(error) from error
                except BaseException:
                    if transaction.is_active:
                        await transaction.rollback()
                    raise

                try:
                    await transaction.commit()
                    commit_confirmed = True
                except DBAPIError as error:
                    if _is_confirmed_deadlock(error):
                        raise _ConfirmedDeadlock from error
                    raise _database_error(error, commit_phase=True) from error
                return result
        except Exception as error:
            if commit_confirmed:
                assert result is not None
                return result
            if isinstance(error, SQLAlchemyTimeoutError):
                raise PaymentError(
                    503,
                    "database_busy",
                    "The payment service is busy; try again later.",
                ) from error
            if isinstance(error, DBAPIError):
                raise _database_error(error) from error
            raise

    async def _apply_payment(
        self,
        connection: AsyncConnection,
        payer_firm_uuid: UUID,
        payment_inputs: Sequence[PaymentInput],
        total_amount_cents: int,
    ) -> PaymentResult:
        participating_uuids = {str(payer_firm_uuid)}
        participating_uuids.update(str(payment.payee_firm_uuid) for payment in payment_inputs)

        lock_statement = (
            select(firms.c.id, firms.c.uuid, firms.c.balance_cents)
            .where(firms.c.uuid.in_(participating_uuids))
            .order_by(firms.c.id)
            .with_for_update()
        )
        firm_rows = (await connection.execute(lock_statement)).mappings().all()
        firms_by_uuid = {row["uuid"]: row for row in firm_rows}

        if participating_uuids.difference(firms_by_uuid):
            raise PaymentError(422, "firm_not_found", "One or more firms were not found.")

        payer = firms_by_uuid[str(payer_firm_uuid)]
        payer_balance = int(payer["balance_cents"])
        if payer_balance < total_amount_cents:
            raise PaymentError(422, "insufficient_funds", "The payer has insufficient funds.")

        balance_deltas: defaultdict[int, int] = defaultdict(int)
        balance_deltas[int(payer["id"])] -= total_amount_cents
        for payment_input in payment_inputs:
            payee = firms_by_uuid[str(payment_input.payee_firm_uuid)]
            balance_deltas[int(payee["id"])] += payment_input.amount_cents

        for firm_row in firm_rows:
            firm_id = int(firm_row["id"])
            new_balance = int(firm_row["balance_cents"]) + balance_deltas[firm_id]
            if not 0 <= new_balance <= MAX_BIGINT:
                raise PaymentError(
                    422,
                    "balance_out_of_range",
                    "A resulting firm balance would exceed BIGINT limits.",
                )

        deltas = values(
            column("firm_id", BigInteger),
            column("delta_cents", BigInteger),
            name="balance_deltas",
        ).data(list(balance_deltas.items()))
        update_statement = (
            update(firms)
            .values(balance_cents=firms.c.balance_cents + deltas.c.delta_cents)
            .where(firms.c.id == deltas.c.firm_id)
            .returning(firms.c.id)
        )
        updated_firm_ids = (await connection.execute(update_statement)).scalars().all()
        if len(updated_firm_ids) != len(balance_deltas):
            raise RuntimeError("balance update did not affect every participating firm")

        payment_rows = [
            {
                "payer_firm_id": int(payer["id"]),
                "payee_firm_id": int(firms_by_uuid[str(payment.payee_firm_uuid)]["id"]),
                "amount_cents": payment.amount_cents,
                "description": payment.description,
            }
            for payment in payment_inputs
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
        insert_statement = (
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
        inserted_key = await connection.scalar(insert_statement)
        if inserted_key is not None:
            return None

        existing = (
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
        ).mappings().one_or_none()
        if existing is None:
            raise PaymentError(
                500,
                "internal_error",
                "The idempotency outcome could not be loaded.",
            )
        if bytes(existing["request_hash"]) != request_hash:
            raise PaymentError(
                409,
                "idempotency_key_reused",
                "Idempotency-Key was already used with a different request.",
            )

        return PaymentResult(
            int(existing["payment_count"]),
            int(existing["total_amount_cents"]),
        )


def _is_confirmed_deadlock(error: DBAPIError) -> bool:
    return getattr(error.orig, "sqlstate", None) == "40P01"


def _payment_request_hash(
    payer_firm_uuid: UUID,
    payment_inputs: Sequence[PaymentInput],
) -> bytes:
    normalized_request = {
        "payer_firm_uuid": str(payer_firm_uuid),
        "payments": [
            {
                "amount_cents": payment.amount_cents,
                "payee_firm_uuid": str(payment.payee_firm_uuid),
                "description": payment.description,
            }
            for payment in payment_inputs
        ],
    }
    canonical_json = json.dumps(
        normalized_request,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical_json).digest()


def _database_error(error: DBAPIError, *, commit_phase: bool = False) -> PaymentError:
    sqlstate = getattr(error.orig, "sqlstate", None)
    if sqlstate in {"40001", "55P03", "57014"}:
        return PaymentError(
            503,
            "database_busy",
            "The payment service is busy; try again later.",
        )

    if sqlstate is not None and sqlstate.startswith(("08", "53", "57")):
        if commit_phase and sqlstate.startswith("08"):
            return _unknown_commit_outcome()
        return PaymentError(
            503,
            "database_unavailable",
            "The payment service is temporarily unavailable.",
        )

    is_connection_failure = error.connection_invalidated or isinstance(
        error,
        (SQLAlchemyInterfaceError, SQLAlchemyOperationalError),
    )
    if is_connection_failure:
        if commit_phase:
            return _unknown_commit_outcome()
        return PaymentError(
            503,
            "database_unavailable",
            "The payment service is temporarily unavailable.",
        )

    if commit_phase and sqlstate is None:
        return _unknown_commit_outcome()

    return PaymentError(
        500,
        "internal_error",
        "The payment transaction could not be completed.",
    )


def _unknown_commit_outcome() -> PaymentError:
    return PaymentError(
        503,
        "outcome_unknown",
        "The database did not confirm the transaction outcome.",
    )
