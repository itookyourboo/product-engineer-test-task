from __future__ import annotations

import pytest

from firm_payments.settings import Settings


def test_settings_defaults_are_bounded_and_use_sample_database() -> None:
    settings = Settings(_env_file=None)

    assert settings.batch_limit == 1000
    assert settings.pool_size == 5
    assert settings.max_overflow == 10
    assert settings.pool_timeout_seconds == 5
    assert settings.lock_timeout_ms == 2000
    assert settings.statement_timeout_ms == 5000
    assert settings.database_url.startswith("postgresql+psycopg://")


def test_settings_can_be_configured_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIRM_PAYMENTS_BATCH_LIMIT", "17")
    monkeypatch.setenv("FIRM_PAYMENTS_POOL_SIZE", "2")
    monkeypatch.setenv("FIRM_PAYMENTS_LOCK_TIMEOUT_MS", "250")
    monkeypatch.setenv("FIRM_PAYMENTS_STATEMENT_TIMEOUT_MS", "1200")

    settings = Settings(_env_file=None)

    assert settings.batch_limit == 17
    assert settings.pool_size == 2
    assert settings.lock_timeout_ms == 250
    assert settings.statement_timeout_ms == 1200


@pytest.mark.parametrize(
    "values",
    [
        {"batch_limit": 0},
        {"pool_size": 0},
        {"max_overflow": -1},
        {"pool_timeout_seconds": 0},
        {"lock_timeout_ms": 1000, "statement_timeout_ms": 1000},
        {"lock_timeout_ms": 2000, "statement_timeout_ms": 1000},
    ],
)
def test_settings_reject_invalid_limits(values: dict[str, int]) -> None:
    with pytest.raises(ValueError):
        Settings(_env_file=None, **values)
