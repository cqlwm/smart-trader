"""策略执行轮次端到端测试

覆盖: 目标触发全平、收尾期禁止开仓、清零后新轮创建、手动全平 / 上限止损 /
外部对账结束轮次、重启后继续收尾、停用抛弃、新仓位轮次归属。
"""

import pytest

from smart_trader.exchange.ports import AccountPort
from smart_trader.model import (
    EntryMode,
    OrderResult,
    OrderSide,
    OrderStatus,
    RoundCloseReason,
    RoundStatus,
)
from smart_trader.storage.order_journal import OrderJournal
from smart_trader.strategy.signal_grid_strategy import SignalGridStrategy
from tests.fakes import (
    DEFAULT_STRATEGY_KEY,
    DEFAULT_SYMBOL,
    FakeAccountPort,
    FakeMarketDataPort,
    FakeTradingPort,
)
from tests.test_signal_grid_strategy import (
    TIMESTAMP,
    build_strategy,
    push_kline,
    seed_position,
)

STRATEGY_KEY = DEFAULT_STRATEGY_KEY


def build_round_strategy(
    *,
    account: AccountPort | None = None,
    **overrides: object,
) -> tuple[SignalGridStrategy, FakeTradingPort, OrderJournal, AccountPort]:
    """趋势模式 + 轮次止盈的集成策略"""
    fields: dict[str, object] = {
        "entry_mode": EntryMode.TREND,
        "grid_spacing_rate": None,
        "trend_spacing_rate": 0.01,
        "enable_round_take_profit": True,
        "round_profit_target_ratio": 2.0,
        "round_min_profit_amount": 10.0,
    }
    fields.update(overrides)
    return build_strategy(journal=None, account=account, **fields)


def adopt_all(strategy: SignalGridStrategy) -> None:
    """把测试预置仓位收编到当前轮次"""
    strategy._rounds.adopt(strategy.positions)


def queue_exit_fill(
    trading: FakeTradingPort,
    strategy: SignalGridStrategy,
    *,
    position_index: int = 0,
    price: float = 1.3,
) -> str:
    """为指定仓位的待成交出场单排队一条 CLOSED 成交回报"""
    position = strategy.positions[position_index]
    order = position.pending_exit_order
    assert order is not None, "测试前提: 仓位必须已有待成交出场单"
    trading.queue_query(
        OrderResult(
            custom_id=order.order_id,
            symbol=DEFAULT_SYMBOL,
            side=order.side,
            status=OrderStatus.CLOSED,
            quantity=order.quantity,
            filled_qty=order.quantity,
            price=order.price,
            avg_price=price,
        )
    )
    return order.order_id


def test_goal_reached_forces_exit_and_blocks_new_entry():
    """目标达成: 全部持仓 force 离场, 收尾期不再开新仓"""
    strategy, trading, _journal, _ = build_round_strategy()
    seed_position(strategy, entry_price=1.0, quantity=100.0)
    adopt_all(strategy)

    push_kline(strategy, 0.9, timestamp=TIMESTAMP)  # R = 10
    push_kline(strategy, 1.3, timestamp=TIMESTAMP + 60_000)  # +30 >= 2R

    assert strategy._rounds.current.status is RoundStatus.CLOSING
    assert (
        strategy._rounds.current.close_reason is RoundCloseReason.GOAL_REACHED
    )
    assert strategy.positions[0].pending_exit_order is not None, "应挂出全平出场单"
    exits = [request for request in trading.placed if request.side is OrderSide.SELL]
    entries = [request for request in trading.placed if request.side is OrderSide.BUY]
    assert len(exits) == 1, "有敞口仓位应挂一张出场单"
    assert entries == [], "目标触发的同一根 K 线不得再开新仓"

    # 收尾期再走一根: 即使目标不再满足, 也不得开新仓
    exit_order = strategy.positions[0].pending_exit_order
    assert exit_order is not None
    trading.queue_query(
        OrderResult(
            custom_id=exit_order.order_id,
            symbol=DEFAULT_SYMBOL,
            side=exit_order.side,
            status=OrderStatus.OPEN,
            quantity=exit_order.quantity,
            filled_qty=0.0,
            price=exit_order.price,
        ),
        OrderResult(
            custom_id=exit_order.order_id,
            symbol=DEFAULT_SYMBOL,
            side=exit_order.side,
            status=OrderStatus.CANCELED,
            quantity=exit_order.quantity,
            filled_qty=0.0,
            price=exit_order.price,
        ),
    )
    push_kline(strategy, 1.2, timestamp=TIMESTAMP + 120_000)

    assert strategy._rounds.current.status is RoundStatus.CLOSING
    assert not any(
        request.side is OrderSide.BUY for request in trading.placed
    ), "收尾期间不得出现新的入场单"


def test_round_closes_only_after_exit_filled_and_next_round_starts():
    """出场成交、敞口清零后结束本轮并创建下一轮"""
    strategy, trading, journal, _ = build_round_strategy()
    seed_position(strategy, entry_price=1.0, quantity=100.0)
    adopt_all(strategy)
    old_round_id = strategy._rounds.current_round_id

    push_kline(strategy, 0.9, timestamp=TIMESTAMP)
    push_kline(strategy, 1.3, timestamp=TIMESTAMP + 60_000)
    queue_exit_fill(trading, strategy, price=1.3)

    push_kline(strategy, 1.3, timestamp=TIMESTAMP + 120_000)

    rounds = journal.load_rounds(STRATEGY_KEY, limit=10)
    closed = next(item for item in rounds if item.id == old_round_id)
    assert closed.status is RoundStatus.CLOSED
    assert closed.close_reason is RoundCloseReason.GOAL_REACHED
    assert closed.closed_at is not None
    assert closed.realized_pnl == pytest.approx(30.0), "100 份 × 0.3 = +30"
    assert strategy._rounds.current.seq == 2
    assert strategy._rounds.current.status is RoundStatus.RUNNING
    assert strategy.positions == [], "旧轮仓位已全部归档"


def test_manual_close_ends_round_with_manual_reason():
    """手动全平结束本轮, 清仓后创建下一轮"""
    strategy, trading, journal, _ = build_round_strategy()
    seed_position(strategy, entry_price=1.0, quantity=100.0)
    adopt_all(strategy)
    old_round_id = strategy._rounds.current_round_id

    strategy.request_close_all()
    push_kline(strategy, 1.0, timestamp=TIMESTAMP)

    assert strategy._rounds.current.status is RoundStatus.CLOSING
    assert (
        strategy._rounds.current.close_reason is RoundCloseReason.MANUAL_CLOSE
    )
    queue_exit_fill(trading, strategy, price=1.0)
    push_kline(strategy, 1.0, timestamp=TIMESTAMP + 60_000)

    closed = next(
        item
        for item in journal.load_rounds(STRATEGY_KEY, limit=10)
        if item.id == old_round_id
    )
    assert closed.status is RoundStatus.CLOSED
    assert closed.close_reason is RoundCloseReason.MANUAL_CLOSE
    assert strategy._rounds.current.seq == 2


def test_max_order_stop_loss_ends_round():
    """达到最大层数止损结束本轮, 即使策略被暂停"""
    strategy, trading, journal, _ = build_round_strategy(
        max_order=2,
        enable_max_order_stop_loss=True,
        paused_after_stop_loss=True,
    )
    seed_position(strategy, "POS1", entry_price=1.0, quantity=100.0)
    seed_position(strategy, "POS2", entry_price=1.0, quantity=100.0)
    adopt_all(strategy)
    old_round_id = strategy._rounds.current_round_id

    push_kline(strategy, 1.0, timestamp=TIMESTAMP)

    assert strategy._rounds.current.status is RoundStatus.CLOSING
    assert (
        strategy._rounds.current.close_reason
        is RoundCloseReason.MAX_ORDER_STOP_LOSS
    )
    assert strategy.is_running is False, "上限止损默认暂停策略"

    queue_exit_fill(trading, strategy, position_index=0, price=1.0)
    queue_exit_fill(trading, strategy, position_index=1, price=1.0)
    push_kline(strategy, 1.0, timestamp=TIMESTAMP + 60_000)

    closed = next(
        item
        for item in journal.load_rounds(STRATEGY_KEY, limit=10)
        if item.id == old_round_id
    )
    assert closed.status is RoundStatus.CLOSED
    assert closed.close_reason is RoundCloseReason.MAX_ORDER_STOP_LOSS
    assert strategy._rounds.current.seq == 2


def test_external_reconcile_clearing_ends_round():
    """外部对账把本地仓位清零时结束本轮"""
    account = FakeAccountPort()  # 交易所侧无持仓
    strategy, _, journal, _ = build_round_strategy(account=account)
    seed_position(strategy, entry_price=1.0, quantity=100.0)
    adopt_all(strategy)
    old_round_id = strategy._rounds.current_round_id

    push_kline(strategy, 1.0, timestamp=TIMESTAMP)

    assert strategy.positions == [], "本地仓位应被外部对账归档"
    closed = next(
        item
        for item in journal.load_rounds(STRATEGY_KEY, limit=10)
        if item.id == old_round_id
    )
    assert closed.status is RoundStatus.CLOSED
    assert closed.close_reason is RoundCloseReason.EXTERNAL_RECONCILED
    assert strategy._rounds.current.seq == 2


def test_new_position_carries_current_round_id():
    """新建仓位必须归属当前轮次"""
    strategy, _, _, _ = build_round_strategy()

    push_kline(strategy, 1.0, timestamp=TIMESTAMP)

    assert len(strategy.positions) == 1
    assert strategy.positions[0].round_id == strategy._rounds.current_round_id


def test_restart_continues_closing_round_and_finishes_after_fill():
    """closing 轮次跨重启恢复, 出场成交后结束并开新轮"""
    strategy, trading, journal, account = build_round_strategy()
    seed_position(strategy, entry_price=1.0, quantity=100.0)
    adopt_all(strategy)
    old_round_id = strategy._rounds.current_round_id
    push_kline(strategy, 0.9, timestamp=TIMESTAMP)
    push_kline(strategy, 1.3, timestamp=TIMESTAMP + 60_000)

    restarted = SignalGridStrategy(
        strategy.config,
        trading,
        FakeMarketDataPort(),
        journal,
        account,
        reconcile_min_age_seconds=0.0,
    )

    assert restarted._rounds.current_round_id == old_round_id
    assert restarted._rounds.is_closing() is True
    assert restarted.positions[0].pending_exit_order is not None

    queue_exit_fill(trading, restarted, price=1.3)
    push_kline(restarted, 1.3, timestamp=TIMESTAMP + 120_000)

    closed = next(
        item
        for item in journal.load_rounds(STRATEGY_KEY, limit=10)
        if item.id == old_round_id
    )
    assert closed.status is RoundStatus.CLOSED
    assert closed.close_reason is RoundCloseReason.GOAL_REACHED
    assert restarted._rounds.current.seq == 2


def test_abandon_closes_round_without_next():
    """停用抛弃结束本轮且不创建下一轮"""
    strategy, _, journal, _ = build_round_strategy()
    seed_position(strategy, entry_price=1.0, quantity=100.0)
    adopt_all(strategy)
    old_round_id = strategy._rounds.current_round_id

    count = strategy.abandon_positions()

    assert count == 1
    assert strategy.positions == []
    assert strategy._rounds.current.status is RoundStatus.CLOSED
    assert strategy._rounds.current.close_reason is RoundCloseReason.ABANDONED
    assert journal.load_current_round(STRATEGY_KEY) is None
    closed = next(
        item
        for item in journal.load_rounds(STRATEGY_KEY, limit=10)
        if item.id == old_round_id
    )
    assert closed.status is RoundStatus.CLOSED
    assert closed.close_reason is RoundCloseReason.ABANDONED


def test_new_entry_after_abandon_gets_lazily_created_round():
    """抛弃后不重启进程: 新仓位必须写入懒创建的新轮"""
    strategy, _, _, _ = build_round_strategy()
    seed_position(strategy, entry_price=1.0, quantity=100.0)
    adopt_all(strategy)
    strategy.abandon_positions()

    push_kline(strategy, 1.0, timestamp=TIMESTAMP)

    assert strategy._rounds.current.seq == 2
    assert strategy._rounds.current.status is RoundStatus.RUNNING
    assert len(strategy.positions) == 1
    assert strategy.positions[0].round_id == strategy._rounds.current_round_id
