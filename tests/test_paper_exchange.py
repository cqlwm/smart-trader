"""PaperExchange v1 撮合与持久化测试"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from smart_trader.exceptions import SmartTraderError
from smart_trader.exchange.paper.paper_exchange import PaperExchange
from smart_trader.model import (
    Kline,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
)
from smart_trader.storage.order_journal import OrderJournal
from smart_trader.storage.paper_store import PaperExchangeStore
from tests.fakes import DEFAULT_SYMBOL


def _kline(
    *,
    high: float,
    low: float,
    close: float,
    timestamp: int,
    timeframe: str = "1m",
) -> Kline:
    return Kline(
        symbol=DEFAULT_SYMBOL,
        timeframe=timeframe,
        open=close,
        high=high,
        low=low,
        close=close,
        volume=1.0,
        timestamp=timestamp,
        finished=True,
    )


def _limit(
    custom_id: str,
    side: OrderSide,
    price: float,
    quantity: float = 100.0,
) -> OrderRequest:
    return OrderRequest(
        custom_id=custom_id,
        symbol=DEFAULT_SYMBOL,
        side=side,
        type=OrderType.LIMIT,
        quantity=quantity,
        price=price,
        position_side=(
            PositionSide.LONG if side is OrderSide.BUY else PositionSide.SHORT
        ),
    )


@pytest.fixture
def db_path(tmp_path: Path) -> str:
    path = str(tmp_path / "paper.db")
    journal = OrderJournal(path)
    journal.close()
    return path


@pytest.fixture
def store(db_path: str) -> Iterator[PaperExchangeStore]:
    instance = PaperExchangeStore(db_path)
    yield instance
    instance.close()


@pytest.fixture
def paper(store: PaperExchangeStore) -> PaperExchange:
    return PaperExchange(
        "ACC1",
        store,
        initial_balance=10000.0,
        fee_rate=0.001,
        slippage_rate=0.0,
    )


def test_buy_limit_fills_when_low_crosses(paper: PaperExchange):
    result = paper.place(_limit("buy1", OrderSide.BUY, 1.0))
    assert result.status is OrderStatus.OPEN

    paper.on_kline(_kline(high=1.2, low=0.9, close=1.0, timestamp=1_000))

    queried = paper.query("buy1", DEFAULT_SYMBOL)
    assert queried is not None
    assert queried.status is OrderStatus.CLOSED
    assert queried.filled_qty == pytest.approx(100.0)
    positions = paper.positions(DEFAULT_SYMBOL)
    assert len(positions) == 1
    assert positions[0].side is PositionSide.LONG
    assert positions[0].quantity == pytest.approx(100.0)
    assert positions[0].entry_price == pytest.approx(1.0)


def test_buy_limit_not_filled_when_low_above_price(paper: PaperExchange):
    paper.place(_limit("buy1", OrderSide.BUY, 0.9))

    paper.on_kline(_kline(high=1.2, low=1.0, close=1.1, timestamp=1_000))

    queried = paper.query("buy1", DEFAULT_SYMBOL)
    assert queried is not None
    assert queried.status is OrderStatus.OPEN


def test_long_roundtrip_realizes_profit_and_fees(paper: PaperExchange, store: PaperExchangeStore):
    paper.place(_limit("buy1", OrderSide.BUY, 1.0))
    paper.on_kline(_kline(high=1.2, low=0.9, close=1.0, timestamp=1_000))
    paper.place(_limit("sell1", OrderSide.SELL, 1.1))
    paper.on_kline(_kline(high=1.3, low=1.0, close=1.1, timestamp=2_000))

    assert paper.positions(DEFAULT_SYMBOL) == []
    state = store.state("ACC1")
    assert state is not None
    assert state.realized_pnl == pytest.approx(10.0)
    assert state.fees_paid == pytest.approx(0.21)  # 100*1.0*0.001 + 100*1.1*0.001
    assert state.cash_balance == pytest.approx(10000.0 + 10.0 - 0.21)


def test_short_roundtrip_realizes_profit(paper: PaperExchange, store: PaperExchangeStore):
    paper.place(_limit("sell1", OrderSide.SELL, 1.0))
    paper.on_kline(_kline(high=1.1, low=0.8, close=0.9, timestamp=1_000))
    paper.place(_limit("buy1", OrderSide.BUY, 0.9))
    paper.on_kline(_kline(high=1.0, low=0.8, close=0.9, timestamp=2_000))

    assert paper.positions(DEFAULT_SYMBOL) == []
    state = store.state("ACC1")
    assert state is not None
    assert state.realized_pnl == pytest.approx(10.0)


def test_reverse_fill_closes_then_flips(paper: PaperExchange):
    paper.place(_limit("buy1", OrderSide.BUY, 1.0))
    paper.on_kline(_kline(high=1.1, low=0.9, close=1.0, timestamp=1_000))
    paper.place(_limit("sell1", OrderSide.SELL, 1.1, quantity=150.0))
    paper.on_kline(_kline(high=1.2, low=1.0, close=1.1, timestamp=2_000))

    positions = paper.positions(DEFAULT_SYMBOL)
    assert len(positions) == 1
    assert positions[0].side is PositionSide.SHORT
    assert positions[0].quantity == pytest.approx(50.0)
    assert positions[0].entry_price == pytest.approx(1.1)


def test_slippage_worsens_fill_price(store: PaperExchangeStore):
    paper = PaperExchange(
        "ACC1",
        store,
        initial_balance=10000.0,
        fee_rate=0.0,
        slippage_rate=0.01,
    )
    paper.place(_limit("buy1", OrderSide.BUY, 1.0))
    paper.on_kline(_kline(high=1.2, low=0.9, close=1.0, timestamp=1_000))

    positions = paper.positions(DEFAULT_SYMBOL)
    assert positions[0].entry_price == pytest.approx(1.01)


def test_same_kline_is_not_processed_twice(paper: PaperExchange):
    paper.place(_limit("buy1", OrderSide.BUY, 1.0))
    kline = _kline(high=1.2, low=0.9, close=1.0, timestamp=1_000)

    paper.on_kline(kline)
    paper.on_kline(kline)

    positions = paper.positions(DEFAULT_SYMBOL)
    assert positions[0].quantity == pytest.approx(100.0), "同一根 K 线不得重复成交"


def test_cancel_prevents_fill(paper: PaperExchange):
    paper.place(_limit("buy1", OrderSide.BUY, 1.0))

    canceled = paper.cancel("buy1", DEFAULT_SYMBOL)
    assert canceled is not None
    assert canceled.status is OrderStatus.CANCELED

    paper.on_kline(_kline(high=1.2, low=0.9, close=1.0, timestamp=1_000))
    assert paper.positions(DEFAULT_SYMBOL) == []


def test_market_order_is_rejected(paper: PaperExchange):
    request = OrderRequest(
        custom_id="m1",
        symbol=DEFAULT_SYMBOL,
        side=OrderSide.BUY,
        type=OrderType.MARKET,
        quantity=1.0,
        position_side=PositionSide.LONG,
    )

    with pytest.raises(SmartTraderError, match="只支持限价单"):
        paper.place(request)


def test_missing_custom_id_is_rejected(paper: PaperExchange):
    with pytest.raises(SmartTraderError, match="custom_id"):
        paper.place(_limit("", OrderSide.BUY, 1.0))


def test_open_order_survives_restart(db_path: str):
    store = PaperExchangeStore(db_path)
    paper = PaperExchange(
        "ACC1", store, initial_balance=10000.0, fee_rate=0.0, slippage_rate=0.0
    )
    paper.place(_limit("buy1", OrderSide.BUY, 1.0))
    store.close()

    store2 = PaperExchangeStore(db_path)
    paper2 = PaperExchange(
        "ACC1", store2, initial_balance=10000.0, fee_rate=0.0, slippage_rate=0.0
    )
    paper2.on_kline(_kline(high=1.2, low=0.9, close=1.0, timestamp=1_000))

    assert len(paper2.positions(DEFAULT_SYMBOL)) == 1
    store2.close()
