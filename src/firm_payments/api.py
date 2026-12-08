from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator
from starlette import status

from firm_payments.db import create_database_engine
from firm_payments.errors import PaymentError
from firm_payments.payments import (
    BulkPaymentService,
    PaymentInput,
    parse_amount_to_cents,
)
from firm_payments.settings import Settings


class PaymentRequestItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: Annotated[
        StrictStr,
        Field(
            max_length=20,
            description=(
                "A positive decimal string with at most two fractional digits. Leading zeroes "
                "are allowed. The 20-character input limit is separate from the positive signed "
                "BIGINT cent range (1 through 9,223,372,036,854,775,807 cents)."
            ),
        ),
    ]
    payee_firm_uuid: UUID
    description: StrictStr

    @field_validator("amount")
    @classmethod
    def validate_amount(cls, value: str) -> str:
        parse_amount_to_cents(value)
        return value


class BulkPaymentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payer_firm_uuid: UUID
    payments: Annotated[list[PaymentRequestItem], Field(min_length=1)]


class BulkPaymentResponse(BaseModel):
    payment_count: int
    total_amount: str


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    detail: ErrorDetail


def create_app(settings: Settings | None = None) -> FastAPI:
    app_settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_database_engine(app_settings)
        app.state.payment_service = BulkPaymentService(engine, app_settings.batch_limit)
        try:
            yield
        finally:
            await engine.dispose()

    app = FastAPI(title="Firm Payments", lifespan=lifespan)

    @app.exception_handler(PaymentError)
    async def handle_payment_error(_: Request, error: PaymentError) -> JSONResponse:
        return JSONResponse(
            status_code=error.status_code,
            content={"detail": {"code": error.code, "message": error.message}},
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_: Request, __: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "detail": {
                    "code": "invalid_request",
                    "message": "The request body is invalid.",
                }
            },
        )

    @app.post(
        "/v1/bulk-payments",
        status_code=status.HTTP_201_CREATED,
        response_model=BulkPaymentResponse,
        responses={
            409: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            500: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
    )
    async def create_bulk_payment(
        payload: BulkPaymentRequest,
        request: Request,
        idempotency_key: Annotated[
            str | None,
            Header(
                alias="Idempotency-Key",
                max_length=255,
                description="Optional retry key scoped to the payer firm UUID.",
            ),
        ] = None,
    ) -> BulkPaymentResponse:
        payment_inputs = [
            PaymentInput(
                amount_cents=parse_amount_to_cents(payment.amount),
                payee_firm_uuid=payment.payee_firm_uuid,
                description=payment.description,
            )
            for payment in payload.payments
        ]
        result = await request.app.state.payment_service.create_payment(
            payload.payer_firm_uuid,
            payment_inputs,
            idempotency_key=idempotency_key,
        )
        total_amount = f"{result.total_amount_cents // 100}.{result.total_amount_cents % 100:02d}"
        return BulkPaymentResponse(
            payment_count=result.payment_count,
            total_amount=total_amount,
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app
