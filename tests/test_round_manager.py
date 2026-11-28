"""RoundManager 单元测试: 轮次账务、R 口径、目标判定与生命周期

只使用内存账本与内存仓位, 不触网、不落盘。
"""

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest

from smart_trader.model import (
    EntryMode,
    OrderSide,
    OrderStatus,
    PositionCloseReason,
    PositionSide,
    RoundCloseReason,
    RoundStatus,
)
from smart_trader.storage.order_journal import OrderJournal
from smart_trader.strategy.grid_position import GridPosition, load_round_positions
from smart_trader.strategy.round_manager import RoundManager, unrealized_pnl
from smart_trader.strategy.signal_grid_config import SignalGridStrategyConfig
from tests.fakes import (
    DEFAULT_STRATEGY_KEY,
    DEFAULT_SYMBOL,
    make_order_record,
    make_position_row,
)

FIXED_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def make_config(**overrides: object) -> SignalGridStrategyConfig:
    """趋势模式 + 轮次止盈默认配置"""
    fields: dict[str, object] = {
        "symbol": DEFAULT_SYMBOL,
        "timeframe": "1m",
        "strategy_key": DEFAULT_STRATEGY_KEY,
        "entry_mode": EntryMode.TREND,
        "grid_spacing_rate": None,
        "trend_spacing_rate": 0.01,
        "enable_round_take_profit": True,
        "round_profit_target_ratio": 2.0,
        "round_min_profit_amount": 10.0,
    }
    fields.update(overrides)
    return SignalGridStrategyConfig.model_validate(fields)


def seed_position(
    journal: OrderJournal,
    position_id: str = "POS1",
    *,
    entry_price: float = 1.0,
    quantity: float = 100.0,
    exit_price: float | None = None,
    exit_qty: float = 0.0,
    round_id: str | None = None,
    closed: bool = False,
    position_side: PositionSide = PositionSide.LONG,
) -> GridPosition:
    """写入一个仓位及订单; exit_qty > 0 时附一笔已成交出场单"""
    entry_side = (
        OrderSide.BUY if position_side is PositionSide.LONG else OrderSide.SELL
    )
    row = make_position_row(
        position_id,
        position_side=position_side,
        main_order_side=entry_side,
        round_id=round_id,
    )
    entry = make_order_record(
        f"e-{position_id}",
        position_id,
        side=entry_side,
        price=entry_price,
        quantity=quantity,
        filled_qty=quantity,
        avg_price=entry_price,
        status=OrderStatus.CLOSED,
    )
    orders = [entry]
    if exit_qty > 0:
        assert exit_price is not None
        orders.append(
            make_order_record(
                f"x-{position_id}",
                position_id,
                side=entry_side.reversal(),
                price=exit_price,
                quantity=exit_qty,
                filled_qty=exit_qty,
                avg_price=exit_price,
                status=OrderStatus.CLOSED,
            )
        )
    journal.upsert_position(row)
    for order in orders:
        journal.append_order(order)
    if closed:
        journal.close_position(position_id, PositionCloseReason.EXIT_SETTLED)
        row = row.model_copy(
            update={
                "active": False,
                "closed_reason": PositionCloseReason.EXIT_SETTLED,
            }
        )
    return GridPosition.from_row(row, orders)


def make_manager(
    journal: OrderJournal,
    positions: list[GridPosition],
    **config_overrides: object,
) -> tuple[RoundManager, SignalGridStrategyConfig]:
    config = make_config(**config_overrides)
    manager = RoundManager(
        journal,
        DEFAULT_STRATEGY_KEY,
        lambda: config,
        lambda: list(positions),
        now=lambda: FIXED_NOW,
    )
    return manager, config


def test_first_round_is_created_and_running(journal: OrderJournal):
    """空策略首次启动必须创建一个 running 轮次"""
    manager, _ = make_manager(journal, [])

    assert manager.current.seq == 1
    assert manager.current.status is RoundStatus.RUNNING
    assert manager.entry_blocked() is False


def test_observe_includes_realized_and_unrealized(journal: OrderJournal):
    """部分出场已实现亏损 + 剩余浮动亏损都必须计入本轮"""
    position = seed_position(
        journal, entry_price=1.0, quantity=100.0, exit_price=0.9, exit_qty=40.0
    )
    positions = [position]
    manager, _ = make_manager(journal, positions)

    metrics = manager.observe(0.9, running=True)

    assert metrics.realized_pnl == pytest.approx(-4.0), "40 份亏损 0.1 = -4"
    assert metrics.unrealized_pnl == pytest.approx(-6.0), "60 份浮亏 0.1 = -6"
    assert metrics.total_pnl == pytest.approx(-10.0)
    assert metrics.max_loss == pytest.approx(10.0)
    assert manager.current.status is RoundStatus.RUNNING


def test_unrealized_pnl_short_direction(journal: OrderJournal):
    """空头浮动盈亏方向与多头相反"""
    position = seed_position(
        journal,
        entry_price=1.0,
        quantity=100.0,
        position_side=PositionSide.SHORT,
    )

    assert unrealized_pnl([position], 0.9) == pytest.approx(10.0)


def test_max_loss_includes_archived_stop_loss(journal: OrderJournal):
    """已归档层的单层止损亏损通过归档累加器计入 R"""
    manager, _ = make_manager(journal, [])
    round_id = manager.current_round_id
    seed_position(
        journal,
        "POS-STOP",
        entry_price=1.0,
        quantity=100.0,
        exit_price=0.8,
        exit_qty=100.0,
        round_id=round_id,
        closed=True,
    )

    # 新管理器模拟重启: 从账本加载已归档仓位
    restarted, _ = make_manager(journal, [])
    metrics = restarted.observe(1.0, running=True)

    assert metrics.realized_pnl == pytest.approx(-20.0)
    assert metrics.max_loss == pytest.approx(20.0)
    assert metrics.total_pnl == pytest.approx(-20.0)


def test_r_ratchets_up_with_new_low(journal: OrderJournal):
    """R 取本轮累计盈亏最低点, 后续回升不缩小"""
    position = seed_position(journal, entry_price=1.0, quantity=100.0)
    manager, _ = make_manager(journal, [position])

    first = manager.observe(0.9, running=True)
    second = manager.observe(0.85, running=True)
    third = manager.observe(1.0, running=True)

    assert first.max_loss == pytest.approx(10.0)
    assert second.max_loss == pytest.approx(15.0)
    assert third.max_loss == pytest.approx(15.0), "R 只增不减"


def test_goal_triggers_at_ratio_times_max_loss(journal: OrderJournal):
    """累计盈亏 >= 2R 时锁存 closing(goal_reached)"""
    position = seed_position(journal, entry_price=1.0, quantity=100.0)
    manager, _ = make_manager(journal, [position])

    manager.observe(0.9, running=True)  # R=10
    metrics = manager.observe(1.3, running=True)  # +30 >= 20

    assert metrics.total_pnl == pytest.approx(30.0)
    assert manager.current.status is RoundStatus.CLOSING
    assert manager.current.close_reason is RoundCloseReason.GOAL_REACHED
    assert manager.entry_blocked() is True


def test_min_profit_floor_triggers_without_drawdown(journal: OrderJournal):
    """从未浮亏时 R=0, 目标退化为最小盈利金额"""
    position = seed_position(journal, entry_price=1.0, quantity=100.0)
    manager, _ = make_manager(journal, [position])

    below = manager.observe(1.05, running=True)  # +5 < 10
    assert below.target_amount == pytest.approx(10.0)
    assert manager.current.status is RoundStatus.RUNNING

    above = manager.observe(1.11, running=True)  # +11 >= 10
    assert above.total_pnl == pytest.approx(11.0)
    assert manager.current.status is RoundStatus.CLOSING


def test_goal_is_latched_even_if_pnl_falls_back(journal: OrderJournal):
    """目标触发后价格回落也不回退到 running; 目标金额冻结在触发值"""
    position = seed_position(journal, entry_price=1.0, quantity=100.0)
    manager, _ = make_manager(journal, [position])

    manager.observe(0.9, running=True)  # R=10, target=20
    manager.observe(1.3, running=True)  # trigger
    metrics = manager.observe(0.5, running=True)  # 回落到大幅亏损, R 抬升

    assert manager.current.status is RoundStatus.CLOSING
    assert manager.current.close_reason is RoundCloseReason.GOAL_REACHED
    assert metrics.max_loss == pytest.approx(50.0), "R 继续反映本轮真实最大浮亏"
    assert metrics.target_amount == pytest.approx(20.0), (
        "目标金额应在触发时冻结, 不随收尾期新低抬升"
    )


def test_goal_not_triggered_when_paused(journal: OrderJournal):
    """暂停期间只记账, 不触发轮次目标"""
    position = seed_position(journal, entry_price=1.0, quantity=100.0)
    manager, _ = make_manager(journal, [position])

    manager.observe(0.9, running=False)
    metrics = manager.observe(1.3, running=False)

    assert metrics.total_pnl == pytest.approx(30.0)
    assert manager.current.status is RoundStatus.RUNNING


def test_goal_disabled_keeps_round_running(journal: OrderJournal):
    """未启用轮次止盈时不产生目标, 也不触发"""
    position = seed_position(journal, entry_price=1.0, quantity=100.0)
    manager, _ = make_manager(
        journal, [position], enable_round_take_profit=False
    )

    metrics = manager.observe(2.0, running=True)

    assert metrics.target_amount == 0.0
    assert manager.current.target_amount == 0.0
    assert manager.current.status is RoundStatus.RUNNING


def test_adopt_excludes_pre_round_realized_pnl(journal: OrderJournal):
    """收编存量仓位时, 升级前已实现盈亏进入基线"""
    position = seed_position(
        journal, entry_price=1.0, quantity=100.0, exit_price=0.9, exit_qty=40.0
    )
    manager, _ = make_manager(journal, [position])
    manager.adopt([position])

    metrics = manager.observe(1.0, running=True)

    assert manager.current.realized_baseline == pytest.approx(-4.0)
    assert metrics.realized_pnl == pytest.approx(0.0), "升级前 -4 不计入本轮"
    assert position.round_id == manager.current_round_id


def test_archived_positions_are_not_double_counted(journal: OrderJournal):
    """归档累加器与活跃快照不能重复统计同一仓位"""
    position = seed_position(
        journal, entry_price=1.0, quantity=100.0, exit_price=0.9, exit_qty=40.0
    )
    positions = [position]
    manager, _ = make_manager(journal, positions)
    manager.adopt(positions)

    before = manager.observe(1.0, running=True)
    positions.clear()  # 模拟仓位已移出活跃集合
    manager.on_positions_archived([position])
    manager.on_positions_archived([position])  # 重复通知必须幂等
    after = manager.observe(1.0, running=True)

    assert before.realized_pnl == pytest.approx(0.0)
    assert after.realized_pnl == pytest.approx(0.0), (
        "收编基线把升级前 -4 排除后, 归档不应重复累加"
    )


def test_complete_close_creates_next_round(journal: OrderJournal):
    """closing 轮次结束后创建下一轮, 基线/盈亏/R 归零"""
    manager, _ = make_manager(journal, [])
    manager.request_close(RoundCloseReason.MANUAL_CLOSE)

    closed = manager.complete_close(create_next=True)

    assert closed is True
    assert manager.current.seq == 2
    assert manager.current.status is RoundStatus.RUNNING
    assert manager.current.realized_baseline == 0.0
    assert manager.current.max_loss == 0.0
    old = journal.load_rounds(DEFAULT_STRATEGY_KEY, limit=10)
    assert old[-1].status is RoundStatus.CLOSED
    assert old[-1].close_reason is RoundCloseReason.MANUAL_CLOSE
    assert old[-1].closed_at is not None


def test_close_now_abandoned_does_not_create_next(journal: OrderJournal):
    """抛弃结束当前轮次且不创建下一轮"""
    manager, _ = make_manager(journal, [])

    manager.close_now(RoundCloseReason.ABANDONED, create_next=False)

    assert manager.current.status is RoundStatus.CLOSED
    assert manager.current.close_reason is RoundCloseReason.ABANDONED
    assert journal.load_current_round(DEFAULT_STRATEGY_KEY) is None


def test_observe_after_abandon_lazily_creates_next_round(journal: OrderJournal):
    """抛弃后若不重启进程就恢复运行, 下一根 K 线必须懒创建新轮"""
    manager, _ = make_manager(journal, [])
    manager.close_now(RoundCloseReason.ABANDONED, create_next=False)

    metrics = manager.observe(1.0, running=True)

    assert manager.current.seq == 2
    assert manager.current.status is RoundStatus.RUNNING
    assert metrics.total_pnl == pytest.approx(0.0)
    assert journal.load_current_round(DEFAULT_STRATEGY_KEY) is not None


def test_round_metrics_are_persisted(journal: OrderJournal):
    """observe 后 API/重启读取到同一份轮次快照"""
    position = seed_position(journal, entry_price=1.0, quantity=100.0)
    manager, _ = make_manager(journal, [position])

    manager.observe(0.9, running=True)
    loaded = journal.load_current_round(DEFAULT_STRATEGY_KEY)

    assert loaded is not None
    assert loaded.realized_pnl == pytest.approx(0.0), "未出场部分不计入已实现"
    assert loaded.unrealized_pnl == pytest.approx(-10.0)
    assert loaded.total_pnl == pytest.approx(-10.0)
    assert loaded.max_loss == pytest.approx(10.0)
    assert loaded.target_amount == pytest.approx(20.0)


def test_restart_rebuilds_archived_realized_from_ledger(journal: OrderJournal):
    """重启后从该轮全部仓位（含归档）重新汇总已实现盈亏"""
    manager, _ = make_manager(journal, [])
    round_id = manager.current_round_id
    seed_position(
        journal,
        "POS-CLOSED",
        entry_price=1.0,
        quantity=100.0,
        exit_price=1.2,
        exit_qty=100.0,
        round_id=round_id,
        closed=True,
    )

    restarted, _ = make_manager(journal, [])
    loaded = load_round_positions(journal, round_id)

    assert [position.id for position in loaded] == ["POS-CLOSED"]
    assert restarted.observe(1.0, running=True).realized_pnl == pytest.approx(20.0)


def test_entry_blocked_only_while_closing(journal: OrderJournal):
    """入场闸门只在 closing 时拦截"""
    manager, _ = make_manager(journal, [])

    assert manager.entry_blocked() is False
    manager.request_close(RoundCloseReason.MAX_ORDER_STOP_LOSS)
    assert manager.entry_blocked() is True


def test_request_close_keeps_first_reason(journal: OrderJournal):
    """多个结束事件先后到达时保留首个原因"""
    manager, _ = make_manager(journal, [])
    manager.request_close(RoundCloseReason.GOAL_REACHED)
    manager.request_close(RoundCloseReason.MANUAL_CLOSE)

    assert manager.current.close_reason is RoundCloseReason.GOAL_REACHED


def test_round_config_rejected_in_grid_mode():
    """轮次止盈只允许 trend 模式"""
    with pytest.raises(ValueError, match="entry_mode=trend"):
        make_config(
            entry_mode=EntryMode.GRID,
            grid_spacing_rate=0.01,
            trend_spacing_rate=None,
        )


@pytest.fixture
def journal() -> Iterator[OrderJournal]:
    instance = OrderJournal(":memory:")
    try:
        yield instance
    finally:
        instance.close()
