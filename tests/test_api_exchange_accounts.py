"""交易所账户 API 测试: 密钥只写不读 / CRUD / 引用护栏 / 连接测试"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from smart_trader.api.app import create_app
from smart_trader.exchange.account_crypto import SecretCipher
from smart_trader.storage.command_store import CommandStore
from smart_trader.storage.config_store import ConfigStore
from smart_trader.storage.exchange_account_store import ExchangeAccountStore
from smart_trader.storage.order_journal import OrderJournal
from smart_trader.storage.reader import OrderJournalReader
from smart_trader.strategy.config_payload import StrategyConfigPayload
from tests.api_harness import AUTH_HEADERS, TEST_TOKEN


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "accounts.db"


@pytest.fixture
def journal(db_path: Path) -> Iterator[OrderJournal]:
    instance = OrderJournal(str(db_path))
    yield instance
    instance.close()


@pytest.fixture
def account_store(db_path: Path, journal: OrderJournal) -> Iterator[ExchangeAccountStore]:
    instance = ExchangeAccountStore(str(db_path), SecretCipher("api-master"))
    yield instance
    instance.close()


@pytest.fixture
def config_store(db_path: Path, journal: OrderJournal) -> Iterator[ConfigStore]:
    instance = ConfigStore(str(db_path))
    yield instance
    instance.close()


@pytest.fixture
def commands(db_path: Path, journal: OrderJournal) -> Iterator[CommandStore]:
    instance = CommandStore(str(db_path))
    yield instance
    instance.close()


@pytest.fixture
def client(
    db_path: Path,
    journal: OrderJournal,
    commands: CommandStore,
    config_store: ConfigStore,
    account_store: ExchangeAccountStore,
) -> Iterator[TestClient]:
    reader = OrderJournalReader(str(db_path))
    app = create_app(
        reader,
        commands,
        token=TEST_TOKEN,
        config_store=config_store,
        account_store=account_store,
    )
    try:
        with TestClient(app, headers=AUTH_HEADERS) as instance:
            yield instance
    finally:
        reader.close()


def _create(client: TestClient, body: dict[str, Any]) -> dict[str, Any]:
    response = client.post("/api/exchange-accounts", json=body)
    assert response.status_code == 201, response.text
    return cast(dict[str, Any], response.json())


def _paper_body(name: str = "paper") -> dict[str, Any]:
    return {
        "name": name,
        "account_type": "paper",
        "paper_initial_balance": 5000.0,
        "paper_fee_rate": 0.001,
        "paper_slippage_rate": 0.0002,
    }


def _live_body(name: str = "live") -> dict[str, Any]:
    return {
        "name": name,
        "account_type": "live",
        "api_key": "abcdefghijkl",
        "api_secret": "secret-value-123",
    }


def test_list_and_create_paper_account(client: TestClient):
    assert client.get("/api/exchange-accounts").json() == []

    created = _create(client, _paper_body())

    assert created["account_type"] == "paper"
    assert created["api_key_hint"] == ""
    assert "api_key" not in created
    assert "api_secret" not in created
    assert created["version"] == 1
    assert client.get("/api/exchange-accounts").json()[0]["id"] == created["id"]


def test_live_secret_is_not_readable(client: TestClient):
    created = _create(client, _live_body())

    assert created["api_key_hint"] == "abcd****ijkl"
    detail = client.get(f"/api/exchange-accounts/{created['id']}")
    assert detail.status_code == 200
    text = detail.text
    assert "abcdefghijkl" not in text
    assert "secret-value-123" not in text
    assert "api_key_encrypted" not in text
    assert "api_secret_encrypted" not in text


def test_live_account_requires_both_credentials(client: TestClient):
    response = client.post(
        "/api/exchange-accounts",
        json={"name": "bad", "account_type": "live", "api_key": "only-key"},
    )

    assert response.status_code == 422


def test_paper_account_rejects_credentials(client: TestClient):
    body = _paper_body()
    body["api_key"] = "key"
    body["api_secret"] = "secret"

    response = client.post("/api/exchange-accounts", json=body)

    assert response.status_code == 422


def test_update_version_conflict_and_name(client: TestClient):
    created = _create(client, _paper_body())
    url = f"/api/exchange-accounts/{created['id']}"

    updated = client.put(
        url, json={"expected_version": 1, "name": "renamed"}
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == "renamed"
    assert updated.json()["version"] == 2

    stale = client.put(url, json={"expected_version": 1, "name": "stale"})
    assert stale.status_code == 409


def test_disabling_referenced_account_is_rejected(
    client: TestClient, config_store: ConfigStore
):
    created = _create(client, _paper_body())
    payload = StrategyConfigPayload(account_id=created["id"])
    create = client.post(
        "/api/configs",
        json={
            "strategy_key": "paper_strategy",
            "enabled": True,
            "payload": payload.model_dump(mode="json"),
        },
    )
    assert create.status_code == 201, create.text

    response = client.put(
        f"/api/exchange-accounts/{created['id']}",
        json={"expected_version": 1, "enabled": False},
    )

    assert response.status_code == 409, "被策略引用的账户禁止停用"


def test_config_requires_existing_account(client: TestClient):
    payload = StrategyConfigPayload(account_id="missing")

    response = client.post(
        "/api/configs",
        json={
            "strategy_key": "bad_account",
            "enabled": True,
            "payload": payload.model_dump(mode="json"),
        },
    )

    assert response.status_code == 422


def test_paper_test_connection_is_valid(client: TestClient):
    created = _create(client, _paper_body())

    response = client.post(
        f"/api/exchange-accounts/{created['id']}/test"
    )

    assert response.status_code == 200
    assert response.json()["status"] == "valid"
    detail = client.get(f"/api/exchange-accounts/{created['id']}").json()
    assert detail["status"] == "valid"


def test_live_test_connection_failure_is_recorded(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    created = _create(client, _live_body())

    def fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("bad credentials abcdefghijkl")

    monkeypatch.setattr(
        "smart_trader.api.account_service.create_binance_exchange", fail
    )

    response = client.post(f"/api/exchange-accounts/{created['id']}/test")

    assert response.status_code == 200
    assert response.json()["status"] == "invalid"
    assert "abcdefghijkl" not in response.text, "错误摘要必须脱敏"
    detail = client.get(f"/api/exchange-accounts/{created['id']}").json()
    assert detail["status"] == "invalid"


def test_missing_account_returns_404(client: TestClient):
    assert client.get("/api/exchange-accounts/missing").status_code == 404
    assert (
        client.post("/api/exchange-accounts/missing/test").status_code == 404
    )
