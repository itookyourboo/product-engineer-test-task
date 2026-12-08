from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import FastAPI, Header, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette import status

from firm_payments.db import create_database_engine
from firm_payments.payments import BulkPaymentService, PaymentInput
from firm_payments.settings import Settings


class BulkPaymentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payer_firm_uuid: UUID
    payments: Annotated[list[PaymentInput], Field(min_length=1)]


class BulkPaymentResponse(BaseModel):
    payment_count: int
    total_amount: str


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

    @app.post(
        "/v1/bulk-payments",
        status_code=status.HTTP_201_CREATED,
        response_model=BulkPaymentResponse,
        responses={
            409: {"description": "Idempotency key conflict."},
            500: {"description": "Unexpected database or application error."},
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
        result = await request.app.state.payment_service.create_payment(
            payload.payer_firm_uuid,
            payload.payments,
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
