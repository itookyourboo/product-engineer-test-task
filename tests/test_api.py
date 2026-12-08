from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from firm_payments.api import create_app
from firm_payments.settings import Settings


@pytest_asyncio.fixture
async def api_client() -> AsyncIterator[AsyncClient]:
    app = create_app(Settings())
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            yield client


async def create_client_with_settings(settings: Settings) -> AsyncIterator[AsyncClient]:
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            yield client


async def test_sample_request_returns_created_response(
    api_client: AsyncClient,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(5_000_000)
    first_payee_uuid = await firm_factory(50_000)
    second_payee_uuid = await firm_factory(200_000)

    response = await api_client.post(
        "/v1/bulk-payments",
        json={
            "payer_firm_uuid": str(payer_uuid),
            "payments": [
                {
                    "amount": "6250",
                    "payee_firm_uuid": str(second_payee_uuid),
                    "description": "Overflow returns, August 2026",
                },
                {
                    "amount": "5800.5",
                    "payee_firm_uuid": str(second_payee_uuid),
                    "description": "Amended returns, August 2026",
                },
                {
                    "amount": "1200.75",
                    "payee_firm_uuid": str(first_payee_uuid),
                    "description": "Bookkeeping cleanup, 3 clients",
                },
            ],
        },
    )

    assert response.status_code == 201
    assert response.json() == {"payment_count": 3, "total_amount": "13251.25"}


@pytest.mark.parametrize("changed_field", ["amount", "payee", "description", "order"])
async def test_idempotency_key_replays_normalized_payload_and_rejects_changes(
    api_client: AsyncClient,
    firm_factory: Callable[[int], Awaitable[UUID]],
    changed_field: str,
) -> None:
    payer_uuid = await firm_factory(1_000)
    payee_a_uuid = await firm_factory(0)
    payee_b_uuid = await firm_factory(0)
    headers = {"Idempotency-Key": "invoice-2026-001"}
    original_payments = [
        {"amount": "1.00", "payee_firm_uuid": str(payee_a_uuid), "description": "A"},
        {"amount": "2.00", "payee_firm_uuid": str(payee_b_uuid), "description": "B"},
    ]
    normalized_replay_payments = [
        {
            "amount": "0001.0",
            "payee_firm_uuid": str(payee_a_uuid).upper(),
            "description": "A",
        },
        original_payments[1],
    ]
    changed_payments = [dict(payment) for payment in original_payments]
    if changed_field == "amount":
        changed_payments[0]["amount"] = "1.01"
    elif changed_field == "payee":
        changed_payments[0]["payee_firm_uuid"] = str(payee_b_uuid)
    elif changed_field == "description":
        changed_payments[0]["description"] = "Changed description"
    else:
        changed_payments.reverse()

    first_response = await api_client.post(
        "/v1/bulk-payments",
        headers=headers,
        json={
            "payer_firm_uuid": str(payer_uuid),
            "payments": original_payments,
        },
    )
    replay_response = await api_client.post(
        "/v1/bulk-payments",
        headers=headers,
        json={
            "payer_firm_uuid": str(payer_uuid).upper(),
            "payments": normalized_replay_payments,
        },
    )
    mismatch_response = await api_client.post(
        "/v1/bulk-payments",
        headers=headers,
        json={
            "payer_firm_uuid": str(payer_uuid),
            "payments": changed_payments,
        },
    )

    assert first_response.status_code == 201
    assert replay_response.status_code == 201
    assert replay_response.json() == first_response.json()
    assert mismatch_response.status_code == 409
    assert mismatch_response.json()["detail"]["code"] == "idempotency_key_reused"


@pytest.mark.parametrize("unknown_role", ["payer", "payee"])
async def test_unknown_firm_returns_422_with_firm_not_found(
    api_client: AsyncClient,
    firm_factory: Callable[[int], Awaitable[UUID]],
    unknown_role: str,
) -> None:
    known_uuid = await firm_factory(0 if unknown_role == "payer" else 1_000)
    payer_uuid = uuid4() if unknown_role == "payer" else known_uuid
    payee_uuid = known_uuid if unknown_role == "payer" else uuid4()

    response = await api_client.post(
        "/v1/bulk-payments",
        json={
            "payer_firm_uuid": str(payer_uuid),
            "payments": [
                {
                    "amount": "1",
                    "payee_firm_uuid": str(payee_uuid),
                    "description": f"Unknown {unknown_role}",
                }
            ],
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "firm_not_found"


def test_openapi_documents_endpoint_responses_and_amount_limits() -> None:
    schema = create_app(Settings(_env_file=None)).openapi()
    operation = schema["paths"]["/v1/bulk-payments"]["post"]
    components = schema["components"]["schemas"]

    assert operation["responses"]["201"]["content"]["application/json"]["schema"]["$ref"] == (
        "#/components/schemas/BulkPaymentResponse"
    )
    for status_code in ("409", "422", "500", "503"):
        response_schema = operation["responses"][status_code]["content"]["application/json"][
            "schema"
        ]
        assert response_schema["$ref"] == "#/components/schemas/ErrorResponse"

    amount_schema = components["PaymentRequestItem"]["properties"]["amount"]
    assert amount_schema["maxLength"] == 20
    assert "leading zeroes" in amount_schema["description"].lower()
    assert "9,223,372,036,854,775,807 cents" in amount_schema["description"]

    key_parameter = next(
        parameter
        for parameter in operation["parameters"]
        if parameter["in"] == "header" and parameter["name"] == "Idempotency-Key"
    )
    assert key_parameter["required"] is False
    key_schema = key_parameter["schema"]
    string_schema = next(
        variant for variant in key_schema["anyOf"] if variant.get("type") == "string"
    )
    assert string_schema["maxLength"] == 255


@pytest.mark.parametrize("amount", [1, "0", "1.001", "1e2"])
async def test_invalid_amount_returns_422_invalid_request(
    api_client: AsyncClient,
    firm_factory: Callable[[int], Awaitable[UUID]],
    amount: object,
) -> None:
    payer_uuid = await firm_factory(1_000)
    payee_uuid = await firm_factory(0)

    response = await api_client.post(
        "/v1/bulk-payments",
        json={
            "payer_firm_uuid": str(payer_uuid),
            "payments": [
                {
                    "amount": amount,
                    "payee_firm_uuid": str(payee_uuid),
                    "description": "Invalid amount",
                }
            ],
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_request"


async def test_empty_batch_and_self_payment_return_422(
    api_client: AsyncClient,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(1_000)
    empty_response = await api_client.post(
        "/v1/bulk-payments",
        json={"payer_firm_uuid": str(payer_uuid), "payments": []},
    )
    self_response = await api_client.post(
        "/v1/bulk-payments",
        json={
            "payer_firm_uuid": str(payer_uuid),
            "payments": [
                {
                    "amount": "1",
                    "payee_firm_uuid": str(payer_uuid),
                    "description": "Self",
                }
            ],
        },
    )

    assert empty_response.status_code == 422
    assert empty_response.json()["detail"]["code"] == "invalid_request"
    assert self_response.status_code == 422
    assert self_response.json()["detail"]["code"] == "invalid_request"


async def test_insufficient_funds_returns_422(
    api_client: AsyncClient,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(100)
    payee_uuid = await firm_factory(0)

    response = await api_client.post(
        "/v1/bulk-payments",
        json={
            "payer_firm_uuid": str(payer_uuid),
            "payments": [
                {
                    "amount": "1.01",
                    "payee_firm_uuid": str(payee_uuid),
                    "description": "Too much",
                }
            ],
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "insufficient_funds"


async def test_configured_batch_limit_is_enforced() -> None:
    settings = Settings(_env_file=None, batch_limit=1)
    async for client in create_client_with_settings(settings):
        response = await client.post(
            "/v1/bulk-payments",
            json={
                "payer_firm_uuid": str(uuid4()),
                "payments": [
                    {"amount": "1", "payee_firm_uuid": str(uuid4()), "description": "One"},
                    {"amount": "1", "payee_firm_uuid": str(uuid4()), "description": "Two"},
                ],
            },
        )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_request"


async def test_health_endpoint_reports_liveness(api_client: AsyncClient) -> None:
    response = await api_client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
