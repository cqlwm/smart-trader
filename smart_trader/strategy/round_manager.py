"""策略执行轮次: 轮次账务、目标判定与状态机

轮次是策略之上的账务与目标单元（见 `.memory/02-domain-model.md` 第十三节）：

- 每轮从空仓开始，统计本轮全部仓位（含已归档）的已实现盈亏与浮动盈亏；
- `R = max(0, -min(本轮累计盈亏))`，只增不减，单层止损的已实现亏损计入 R；
- 趋势模式下可配置目标 `max(ratio × R, min_profit)`，累计盈亏达标即锁存
  `closing`，由策略对全部仓位强制离场；
- 敞口清零后结束本轮并创建下一轮（`abandoned` 除外）。

本模块不判断行情、不下单、不撤单；只维护轮次账务与状态，交易动作由
`SignalGridStrategy` 通过既有 `ExitPolicyChain` / Gateway 执行。
"""

from collections.abc import Callable
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict

from smart_trader import log
from smart_trader.model import (
    PositionSide,
    RoundCloseReason,
    RoundStatus,
)
from smart_trader.storage.order_journal import OrderJournal
from smart_trader.storage.records import StrategyRoundRow
from smart_trader.strategy.grid_position import GridPosition, load_round_positions
from smart_trader.strategy.signal_grid_config import SignalGridStrategyConfig

logger = log.getLogger(__name__)


class RoundMetrics(BaseModel):
    """一根完成 K 线上的轮次盈亏快照"""

    model_config = ConfigDict(extra="forbid")

    realized_pnl: float
    unrealized_pnl: float
    total_pnl: float
    max_loss: float
    target_amount: float


def unrealized_pnl(positions: list[GridPosition], close: float) -> float:
    """轮次浮动盈亏: (close - 仓位均价) × 持仓量 × 方向符号

    多头 +1 / 空头 -1；零数量或均价不可用的仓位不计。
    """
    total = 0.0
    for position in positions:
        if position.quantity <= 0 or position.price <= 0:
            continue
        sign = 1.0 if position.position_side is PositionSide.LONG else -1.0
        total += (close - position.price) * position.quantity * sign
    return total


class RoundManager:
    """当前轮次的账务与生命周期

    @param journal 账本（轮次行 + 仓位归属）
    @param strategy_key 策略键
    @param config 读取当前策略配置（支持热更新；回调返回同一 config 对象）
    @param positions 当前活跃逻辑仓位快照
    @param now 时钟（测试注入）
    """

    def __init__(
        self,
        journal: OrderJournal,
        strategy_key: str,
        config: Callable[[], SignalGridStrategyConfig],
        positions: Callable[[], list[GridPosition]],
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._journal = journal
        self._strategy_key = strategy_key
        self._config = config
        self._positions = positions
        self._now = now or (lambda: datetime.now(UTC))

        current = journal.load_current_round(strategy_key)
        if current is None:
            current = self._new_round(journal.next_round_seq(strategy_key))
        self._round = current
        self._archived_realized = 0.0
        self._archived_ids: set[str] = set()
        for position in load_round_positions(journal, current.id):
            if position.active:
                continue
            self._archived_realized += position.realized_pnl
            self._archived_ids.add(position.id)
        logger.info(
            "轮次已加载: %s #%s status=%s R=%s baseline=%s",
            strategy_key,
            current.seq,
            current.status.value,
            current.max_loss,
            current.realized_baseline,
        )

    # ---- 只读状态 ----

    @property
    def current(self) -> StrategyRoundRow:
        """当前轮次行"""
        return self._round

    @property
    def current_round_id(self) -> str:
        """当前轮次号（新仓位写入）"""
        self.ensure_open_round()
        return self._round.id

    def ensure_open_round(self) -> None:
        """当前轮次已结束（如停用抛弃）时懒创建下一轮

        抛弃后策略可能在不重启进程的情况下被重新启用; 没有这一步,
        新仓位会继续写入已经 closed 的轮次。
        """
        if self._round.status is not RoundStatus.CLOSED:
            return
        self._start_next_round()
        logger.warning(
            "当前轮次已结束, 懒创建新轮次: %s #%s",
            self._strategy_key,
            self._round.seq,
        )

    def is_closing(self) -> bool:
        """轮次是否处于收尾期（禁止开新仓）"""
        return self._round.status is RoundStatus.CLOSING

    def entry_blocked(self) -> bool:
        """入场闸门回调: closing 轮次禁止开新仓"""
        return self.is_closing()

    # ---- 收编 / 归档 ----

    def adopt(self, positions: list[GridPosition]) -> None:
        """收编不属于当前轮次的活跃仓位

        存量升级 / 异常残留仓位：写入当前 `round_id`，并把其已有已实现盈亏
        累加进 `realized_baseline`，保证升级前盈亏不被重复计入本轮。
        """
        adopted = [
            position for position in positions if position.round_id != self._round.id
        ]
        if not adopted:
            return
        baseline = sum(position.realized_pnl for position in adopted)
        for position in adopted:
            position.round_id = self._round.id
        self._journal.assign_positions_round(
            [position.id for position in adopted], self._round.id
        )
        self._round.realized_baseline += baseline
        self._save()
        logger.warning(
            "轮次收编存量仓位: %s #%s, %s 笔, 已实现基线 +%s",
            self._strategy_key,
            self._round.seq,
            len(adopted),
            baseline,
        )

    def on_positions_archived(self, positions: list[GridPosition]) -> None:
        """仓位归档后累加已实现盈亏（调用方必须已把仓位移出活跃集合）"""
        for position in positions:
            if position.round_id != self._round.id:
                continue
            if position.id in self._archived_ids:
                continue
            self._archived_ids.add(position.id)
            self._archived_realized += position.realized_pnl

    # ---- 每根完成 K 线 ----

    def observe(self, close: float, *, running: bool) -> RoundMetrics:
        """刷新轮次盈亏、R 与目标；达标时锁存 closing

        @param close 最新完成 K 线收盘价
        @param running 策略是否处于决策运行态；暂停时不触发目标
        """
        self.ensure_open_round()
        active = self._positions()
        realized = (
            self._archived_realized
            + sum(position.realized_pnl for position in active)
            - self._round.realized_baseline
        )
        unrealized = unrealized_pnl(active, close)
        total = realized + unrealized
        max_loss = max(self._round.max_loss, -total if total < 0 else 0.0)
        config = self._config()
        target = (
            max(
                config.round_profit_target_ratio * max_loss,
                config.round_min_profit_amount,
            )
            if config.enable_round_take_profit
            else 0.0
        )

        self._round.realized_pnl = realized
        self._round.unrealized_pnl = unrealized
        self._round.total_pnl = total
        self._round.max_loss = max_loss
        if self._round.status is RoundStatus.RUNNING:
            # 目标在 running 期间随 R 抬升; 进入 closing 后冻结为触发时的目标
            self._round.target_amount = target
            if running and target > 0 and total >= target:
                self._round.status = RoundStatus.CLOSING
                self._round.close_reason = RoundCloseReason.GOAL_REACHED
                self._round.triggered_at = self._now().isoformat()
                logger.info(
                    "轮次目标达成: %s #%s total=%s R=%s target=%s",
                    self._strategy_key,
                    self._round.seq,
                    total,
                    max_loss,
                    target,
                )

        self._save()
        return RoundMetrics(
            realized_pnl=realized,
            unrealized_pnl=unrealized,
            total_pnl=total,
            max_loss=max_loss,
            target_amount=self._round.target_amount,
        )

    def request_close(self, reason: RoundCloseReason) -> None:
        """请求结束当前轮次: 锁存 closing（已有结束原因时保留首个原因）"""
        if self._round.status is RoundStatus.CLOSED:
            return
        if self._round.status is RoundStatus.CLOSING:
            return
        self._round.status = RoundStatus.CLOSING
        self._round.close_reason = reason
        self._round.triggered_at = self._now().isoformat()
        self._save()
        logger.info(
            "轮次进入收尾: %s #%s reason=%s",
            self._strategy_key,
            self._round.seq,
            reason.value,
        )

    def complete_close(self, *, create_next: bool = True) -> bool:
        """敞口清零后结束本轮（仅对 closing 生效）

        @return 是否实际结束了本轮
        """
        if self._round.status is not RoundStatus.CLOSING:
            return False
        self._finalize_metrics()
        self._round.status = RoundStatus.CLOSED
        self._round.closed_at = self._now().isoformat()
        self._save()
        logger.info(
            "轮次结束: %s #%s reason=%s realized=%s R=%s",
            self._strategy_key,
            self._round.seq,
            (
                self._round.close_reason.value
                if self._round.close_reason is not None
                else "?"
            ),
            self._round.realized_pnl,
            self._round.max_loss,
        )
        if create_next:
            self._start_next_round()
        return True

    def close_now(
        self, reason: RoundCloseReason, *, create_next: bool = False
    ) -> None:
        """立即结束当前轮次（用于停用抛弃: 仓位已归档, 无敞口收尾过程）"""
        if self._round.status is RoundStatus.CLOSED:
            return
        self._finalize_metrics()
        self._round.status = RoundStatus.CLOSED
        self._round.close_reason = reason
        self._round.triggered_at = self._round.triggered_at or self._now().isoformat()
        self._round.closed_at = self._now().isoformat()
        self._save()
        logger.warning(
            "轮次立即结束: %s #%s reason=%s realized=%s",
            self._strategy_key,
            self._round.seq,
            reason.value,
            self._round.realized_pnl,
        )
        if create_next:
            self._start_next_round()

    # ---- 内部 ----

    def _new_round(self, seq: int) -> StrategyRoundRow:
        """创建并落库一个新的 running 轮次"""
        round_row = StrategyRoundRow(
            id=self._journal.generate_round_id(),
            strategy_key=self._strategy_key,
            seq=seq,
            status=RoundStatus.RUNNING,
            started_at=self._now().isoformat(),
        )
        self._journal.save_round(round_row)
        logger.info(
            "轮次开始: %s #%s id=%s", self._strategy_key, seq, round_row.id
        )
        return round_row

    def _start_next_round(self) -> None:
        """结束后的下一轮: 重置已归档累加器与基线"""
        seq = self._journal.next_round_seq(self._strategy_key)
        self._round = self._new_round(seq)
        self._archived_realized = 0.0
        self._archived_ids.clear()

    def _finalize_metrics(self) -> None:
        """结束时用归档累加器写最终盈亏（此时应已无活跃仓位）"""
        realized = self._archived_realized - self._round.realized_baseline
        self._round.realized_pnl = realized
        self._round.unrealized_pnl = 0.0
        self._round.total_pnl = realized
        self._round.max_loss = max(
            self._round.max_loss, -realized if realized < 0 else 0.0
        )

    def _save(self) -> None:
        self._journal.save_round(self._round)
