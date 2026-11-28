"""ExchangeAccountStore 测试: 加密落库 / 掩码 / CRUD / 版本与类型约束"""

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from smart_trader.exchange.account_crypto import SecretCipher
from smart_trader.model import (
    ExchangeAccountStatus,
    ExchangeAccountType,
)
from smart_trader.storage.exchange_account_store import (
    ExchangeAccountInvalidError,
    ExchangeAccountNameExistsError,
    ExchangeAccountStore,
    ExchangeAccountVersionConflictError,
)
from smart_trader.storage.order_journal import OrderJournal


@pytest.fixture
def db_path(tmp_path: Path) -> str:
    path = str(tmp_path / "accounts.db")
    journal = OrderJournal(path)
    journal.close()
    return path


@pytest.fixture
def store(db_path: str) -> Iterator[ExchangeAccountStore]:
    instance = ExchangeAccountStore(db_path, SecretCipher("test-master-key"))
    yield instance
    instance.close()


def test_create_paper_account_without_credentials(store: ExchangeAccountStore):
    row = store.create(
        name="模拟盘",
        account_type=ExchangeAccountType.PAPER,
        paper_initial_balance=5000.0,
        paper_fee_rate=0.001,
        paper_slippage_rate=0.0002,
    )

    assert row.id.startswith("ACC")
    assert row.api_key_encrypted is None
    assert row.api_key_hint == ""
    assert row.account_type is ExchangeAccountType.PAPER
    assert row.status is ExchangeAccountStatus.UNVALIDATED
    assert row.version == 1
    assert store.get(row.id) is not None


def test_create_live_account_encrypts_secret(db_path: str, store: ExchangeAccountStore):
    row = store.create(
        name="实盘",
        account_type=ExchangeAccountType.LIVE,
        api_key="abcdefghijkl",
        api_secret="secret-value-123",
    )

    assert row.api_key_hint == "abcd****ijkl"
    assert row.api_key_encrypted != "abcdefghijkl"
    assert row.api_secret_encrypted != "secret-value-123"
    api_key, api_secret = store.credentials(row.id)
    assert api_key == "abcdefghijkl"
    assert api_secret == "secret-value-123"

    with sqlite3.connect(db_path) as conn:
        raw = conn.execute(
            "SELECT api_key_encrypted, api_secret_encrypted FROM exchange_accounts "
            "WHERE id = ?",
            (row.id,),
        ).fetchone()
    assert raw is not None
    assert "abcdefghijkl" not in raw[0]
    assert "secret-value-123" not in raw[1]


def test_live_account_requires_both_credentials(store: ExchangeAccountStore):
    with pytest.raises(ExchangeAccountInvalidError, match="同时提供"):
        store.create(
            name="缺 secret",
            account_type=ExchangeAccountType.DEMO,
            api_key="key",
        )


def test_paper_account_rejects_credentials(store: ExchangeAccountStore):
    with pytest.raises(ExchangeAccountInvalidError, match="不需要 API Key"):
        store.create(
            name="paper with key",
            account_type=ExchangeAccountType.PAPER,
            api_key="key",
            api_secret="secret",
        )


def test_duplicate_name_is_rejected(store: ExchangeAccountStore):
    store.create(name="dup", account_type=ExchangeAccountType.PAPER)

    with pytest.raises(ExchangeAccountNameExistsError):
        store.create(name="dup", account_type=ExchangeAccountType.PAPER)


def test_update_version_conflict(store: ExchangeAccountStore):
    row = store.create(name="paper", account_type=ExchangeAccountType.PAPER)

    with pytest.raises(ExchangeAccountVersionConflictError):
        store.update(row.id, expected_version=2, name="new name")


def test_update_keeps_secrets_when_blank(store: ExchangeAccountStore):
    row = store.create(
        name="live",
        account_type=ExchangeAccountType.LIVE,
        api_key="key-123456",
        api_secret="secret-123456",
    )

    updated = store.update(
        row.id, expected_version=1, name="renamed", api_key="", api_secret=""
    )

    assert updated.name == "renamed"
    assert updated.version == 2
    assert store.credentials(row.id) == ("key-123456", "secret-123456")


def test_update_credentials_requires_both(store: ExchangeAccountStore):
    row = store.create(
        name="live",
        account_type=ExchangeAccountType.LIVE,
        api_key="key-123456",
        api_secret="secret-123456",
    )

    with pytest.raises(ExchangeAccountInvalidError, match="同时提供"):
        store.update(row.id, expected_version=1, api_key="new-key")


def test_update_credentials_resets_validation(store: ExchangeAccountStore):
    row = store.create(
        name="live",
        account_type=ExchangeAccountType.LIVE,
        api_key="key-123456",
        api_secret="secret-123456",
    )
    store.set_validation(row.id, ExchangeAccountStatus.VALID)

    updated = store.update(
        row.id,
        expected_version=1,
        api_key="new-key-1234",
        api_secret="new-secret-1234",
    )

    assert updated.status is ExchangeAccountStatus.UNVALIDATED
    assert updated.last_validated_at is None
    assert store.credentials(row.id) == ("new-key-1234", "new-secret-1234")


def test_set_validation_does_not_bump_version(store: ExchangeAccountStore):
    row = store.create(name="paper", account_type=ExchangeAccountType.PAPER)

    store.set_validation(
        row.id, ExchangeAccountStatus.INVALID, error="boom"
    )

    loaded = store.get(row.id)
    assert loaded is not None
    assert loaded.status is ExchangeAccountStatus.INVALID
    assert loaded.validation_error == "boom"
    assert loaded.version == 1


def test_missing_cipher_rejects_live_but_allows_paper(db_path: str):
    instance = ExchangeAccountStore(db_path, None)
    try:
        with pytest.raises(ExchangeAccountInvalidError, match="SMART_TRADER_SECRET_KEY"):
            instance.create(
                name="live",
                account_type=ExchangeAccountType.LIVE,
                api_key="key",
                api_secret="secret",
            )
        paper = instance.create(
            name="paper", account_type=ExchangeAccountType.PAPER
        )
        assert paper.id
    finally:
        instance.close()
