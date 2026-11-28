"""ExchangeAccountRegistry 测试: live/demo/paper 解析、缓存与 K 线分发"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from smart_trader.exchange.account_crypto import SecretCipher
from smart_trader.exchange.account_registry import ExchangeAccountRegistry
from smart_trader.exchange.paper.paper_exchange import PaperExchange
from smart_trader.exchange.ports import TradingAccountPort
from smart_trader.model import (
    ExchangeAccountType,
    Kline,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
)
from smart_trader.storage.exchange_account_store import (
    ExchangeAccountInvalidError,
    ExchangeAccountNotFoundError,
    ExchangeAccountStore,
)
from smart_trader.storage.order_journal import OrderJournal
from smart_trader.storage.paper_store import PaperExchangeStore
from tests.fake_exchange import StatefulFakeExchange
from tests.fakes import DEFAULT_SYMBOL


@pytest.fixture
def db_path(tmp_path: Path) -> str:
    path = str(tmp_path / "registry.db")
    journal = OrderJournal(path)
    journal.close()
    return path


@pytest.fixture
def account_store(db_path: str) -> Iterator[ExchangeAccountStore]:
    instance = ExchangeAccountStore(db_path, SecretCipher("master"))
    yield instance
    instance.close()


@pytest.fixture
def paper_store(db_path: str) -> Iterator[PaperExchangeStore]:
    instance = PaperExchangeStore(db_path)
    yield instance
    instance.close()


class RecordingBuilder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bool]] = []

    def __call__(
        self, api_key: str, api_secret: str, is_test: bool
    ) -> TradingAccountPort:
        self.calls.append((api_key, api_secret, is_test))
        return StatefulFakeExchange()


def test_paper_account_resolves_to_paper_exchange(
    account_store: ExchangeAccountStore, paper_store: PaperExchangeStore
):
    row = account_store.create(
        name="paper", account_type=ExchangeAccountType.PAPER
    )
    registry = ExchangeAccountRegistry(account_store, paper_store)

    exchange = registry.resolve(row.id)

    assert isinstance(exchange, PaperExchange)
    assert registry.resolve(row.id) is exchange, "成功实例必须缓存"


def test_live_and_demo_builder_receive_decrypted_credentials(
    account_store: ExchangeAccountStore, paper_store: PaperExchangeStore
):
    live = account_store.create(
        name="live",
        account_type=ExchangeAccountType.LIVE,
        api_key="live-key-1234",
        api_secret="live-secret-1234",
    )
    demo = account_store.create(
        name="demo",
        account_type=ExchangeAccountType.DEMO,
        api_key="demo-key-1234",
        api_secret="demo-secret-1234",
    )
    builder = RecordingBuilder()
    registry = ExchangeAccountRegistry(
        account_store, paper_store, exchange_builder=builder
    )

    registry.resolve(live.id)
    registry.resolve(demo.id)

    assert builder.calls == [
        ("live-key-1234", "live-secret-1234", False),
        ("demo-key-1234", "demo-secret-1234", True),
    ]


def test_disabled_account_is_rejected(
    account_store: ExchangeAccountStore, paper_store: PaperExchangeStore
):
    row = account_store.create(
        name="paper", account_type=ExchangeAccountType.PAPER, enabled=False
    )
    registry = ExchangeAccountRegistry(account_store, paper_store)

    with pytest.raises(ExchangeAccountInvalidError, match="已停用"):
        registry.resolve(row.id)


def test_missing_account_is_rejected(
    account_store: ExchangeAccountStore, paper_store: PaperExchangeStore
):
    registry = ExchangeAccountRegistry(account_store, paper_store)

    with pytest.raises(ExchangeAccountNotFoundError):
        registry.resolve("missing")


def test_on_kline_dispatches_to_paper_exchange(
    account_store: ExchangeAccountStore, paper_store: PaperExchangeStore
):
    row = account_store.create(
        name="paper", account_type=ExchangeAccountType.PAPER
    )
    registry = ExchangeAccountRegistry(account_store, paper_store)
    paper = registry.resolve(row.id)
    assert isinstance(paper, PaperExchange)
    paper.place(
        OrderRequest(
            custom_id="buy1",
            symbol=DEFAULT_SYMBOL,
            side=OrderSide.BUY,
            type=OrderType.LIMIT,
            quantity=100.0,
            price=1.0,
            position_side=PositionSide.LONG,
        )
    )

    registry.on_kline(
        Kline(
            symbol=DEFAULT_SYMBOL,
            timeframe="1m",
            open=1.0,
            high=1.2,
            low=0.9,
            close=1.0,
            volume=1.0,
            timestamp=1_000,
            finished=True,
        )
    )

    result = paper.query("buy1", DEFAULT_SYMBOL)
    assert result is not None
    assert result.status is OrderStatus.CLOSED
