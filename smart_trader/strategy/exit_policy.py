"""离场策略链: 可组合的离场判定

每个策略只负责一个离场条件, 互不知晓; `ExitPolicyChain` 把决策合并。
策略不得下单、撤单或归档 —— 那是 `SignalGridStrategy` 的职责。
"""

from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence

from pydantic import BaseModel, ConfigDict

from smart_trader.model import MarketSignal, OrderSide, SignalDirection, SignalKind
from smart_trader.strategy.grid_position import GridPosition


class ExitContext(BaseModel):
    """离场策略上下文: 纯数据, 不含 Kline / DataFrame

    @param positions 当前逻辑仓位快照（批量止损需要跨仓位统计, 与 EntryContext 对称）
    @param close 最新收盘价; 必填 —— 无收盘价的上下文会让策略按错误价格做离场判定
    @param market_signal 本根 K 线的行情信号; None 表示未配置信号
    """

    model_config = ConfigDict(extra="forbid")

    positions: list[GridPosition] = []
    close: float
    market_signal: MarketSignal | None = None


class ExitDecision(BaseModel):
    """离场决策

    @param should_exit 是否应当离场
    @param force 是否强制离场（可覆盖休息中的出场挂单: 撤单结算后重挂）

    @note 止盈类策略恒为 force=False, 保留原挂单不重复下单
    """

    model_config = ConfigDict(extra="forbid")

    should_exit: bool = False
    force: bool = False


class ExitPolicy(ABC):
    """离场策略: 只判断一个条件"""

    @abstractmethod
    def evaluate(self, position: GridPosition, ctx: ExitContext) -> ExitDecision: ...


class ExitPolicyChain:
    """离场策略链: 合并全部策略的决策

    合并规则 `should_exit = any` / `force = any`, **与策略顺序无关**。
    """

    def __init__(self, policies: Sequence[ExitPolicy]) -> None:
        self._policies = list(policies)

    @property
    def policies(self) -> list[ExitPolicy]:
        """已装配的离场策略（只读）"""
        return list(self._policies)

    def decide(self, position: GridPosition, ctx: ExitContext) -> ExitDecision:
        should_exit = False
        force = False
        for policy in self._policies:
            decision = policy.evaluate(position, ctx)
            should_exit = should_exit or decision.should_exit
            force = force or decision.force
        return ExitDecision(should_exit=should_exit, force=force)


class ForceExitPolicy(ExitPolicy):
    """仓位外部强制离场（达到仓位上限止损 / 手动 close_position）

    @param trigger 回调: 返回 True 时全部仓位强制离场
    """

    def __init__(self, trigger: Callable[[], bool]) -> None:
        self._trigger = trigger

    def evaluate(self, position: GridPosition, ctx: ExitContext) -> ExitDecision:
        if self._trigger():
            return ExitDecision(should_exit=True, force=True)
        return ExitDecision()


class RoundExitPolicy(ExitPolicy):
    """轮次收尾: `closing` 轮次对全部有敞口/存活订单的仓位强制离场

    轮次目标达成 / 手动全平 / 达到上限止损 / 外部对账清仓都会把轮次置为
    `closing`。本策略只读轮次状态, 不判断目标是否仍然满足（目标一旦触发即锁存）。
    零敞口且无存活订单的空仓位跳过, 避免每根 K 线产生无单可下的强制离场日志。

    @param trigger 回调: 轮次是否处于 closing
    """

    def __init__(self, trigger: Callable[[], bool]) -> None:
        self._trigger = trigger

    def evaluate(self, position: GridPosition, ctx: ExitContext) -> ExitDecision:
        if not self._trigger():
            return ExitDecision()
        if position.quantity <= 0 and not position.has_live_orders:
            return ExitDecision()
        return ExitDecision(should_exit=True, force=True)


class StopLossPolicy(ExitPolicy):
    """仓位自身止损

    `enable_stop_loss` 是总开关, `enable_trailing_stop` 只选模式:
    - 固定止损: 触发价 = 仓位均价 × (1 ∓ stop_loss_rate) 实时计算 —— 活参数,
      修改费率（改库或改配置）后重启即生效;
    - 跟踪止损: 读 ratchet 字段 `trailing_stop_price`（开仓播种、只向盈利方向
      抬升; 缺失时无法判定, 不触发, 也不回退费率计算）。
    方向由仓位的 `entry_side` 决定, 含等号。
    """

    def evaluate(self, position: GridPosition, ctx: ExitContext) -> ExitDecision:
        if not position.enable_stop_loss:
            return ExitDecision()

        if position.enable_trailing_stop:
            stop_price = position.trailing_stop_price   # ratchet 未播种 → 不判定, 不降级
        else:
            stop_price = self._fixed_stop_price(position)
        if stop_price is None:
            return ExitDecision()

        if position.entry_side == OrderSide.BUY:
            triggered = ctx.close <= stop_price
        else:
            triggered = ctx.close >= stop_price
        if not triggered:
            return ExitDecision()
        return ExitDecision(should_exit=True, force=True)

    @staticmethod
    def _fixed_stop_price(position: GridPosition) -> float | None:
        """固定止损触发价: 仓位均价 × (1 ∓ stop_loss_rate); 无成本基准时无法判定"""
        if position.price <= 0:
            return None
        return position.price * (
            1 - position.stop_loss_rate * position.entry_side.to_int()
        )


class FixedTakeProfitPolicy(ExitPolicy):
    """固定比例止盈（`profit_level` 档位 2）

    是否启用由"是否放进策略链"表达, 不设开关字段。
    阈值含等号与否由 `GridPosition.profit_level` 决定（严格 `>`, 不含等号）。
    """

    def evaluate(self, position: GridPosition, ctx: ExitContext) -> ExitDecision:
        if position.profit_level(ctx.close) == 2:
            return ExitDecision(should_exit=True)
        return ExitDecision()


class SignalExitPolicy(ExitPolicy):
    """信号止盈（反向信号命中且该层**浮盈**）

    止盈的字面语义: 有浮盈（`profit_and_loss_ratio(close) > 0`，即 close 在
    成本价盈利侧）才离场，无盈利门槛；浮亏/持平不归本策略管。
    是否启用由"是否放进策略链"表达（`enable_signal_take_profit` 由装配处决定）,
    不设开关字段。

    @param kind TRIGGER: 任何非中性信号即可; DIRECTIONAL: 仅命中出场方向时
    @param exit_side 策略的实际出场方向（多头仓位的出场方向为 SELL）
    """

    def __init__(self, kind: SignalKind, exit_side: OrderSide) -> None:
        self._kind = kind
        self._exit_side = exit_side

    def evaluate(self, position: GridPosition, ctx: ExitContext) -> ExitDecision:
        signal = ctx.market_signal
        if signal is None or signal.direction is SignalDirection.NEUTRAL:
            return ExitDecision()

        if (
            self._kind is SignalKind.DIRECTIONAL
            and signal.direction is not SignalDirection.of_order_side(self._exit_side)
        ):
            return ExitDecision()

        if position.profit_and_loss_ratio(ctx.close) > 0:
            return ExitDecision(should_exit=True)
        return ExitDecision()


class LayeredReducePolicy(ExitPolicy):
    """信号止损（反向信号命中且全仓**至少 N 层浮亏**时, 全部浮亏层一起离场）

    - `quantity > 0` 且 `profit_and_loss_ratio(close) < 0` 的层计入浮亏层;
    - **默认少于两层不触发**: 单层小浮亏在震荡中是噪声, 触发只会制造磨损;
      开启单层信号止损开关后门槛降为 1 层（`min_losing_layers=1`）;
    - 达到门槛时对**全部浮亏层**产出 `should_exit=True` —— 策略逐仓位询问
      策略链, 因此同一根完成 K 线会整批剥掉, 浮盈/持平层不动;
    - 已有未成交出场单的浮亏层仍被选中（`force=True` 撤单重挂）;
    - `force=True`: 逆势减仓必须实际减仓, 每根完成 K 线撤单重挂到最新收盘价。

    由 `enable_signal_stop_loss` / `enable_single_layer_signal_stop_loss`
    装配, 与 `SignalExitPolicy` 按盈亏状态天然互斥: 浮盈走止盈, 浮亏走止损
    （Step 24）。

    @param kind TRIGGER: 任何非中性信号即可; DIRECTIONAL: 仅命中出场方向时
    @param exit_side 策略的实际出场方向（多头仓位的出场方向为 SELL）
    @param min_losing_layers 触发所需的最少浮亏层数（1 或 2）
    """

    def __init__(
        self,
        kind: SignalKind,
        exit_side: OrderSide,
        min_losing_layers: int = 2,
    ) -> None:
        self._kind = kind
        self._exit_side = exit_side
        self.min_losing_layers = min_losing_layers

    def evaluate(self, position: GridPosition, ctx: ExitContext) -> ExitDecision:
        signal = ctx.market_signal
        if signal is None or signal.direction is SignalDirection.NEUTRAL:
            return ExitDecision()

        if (
            self._kind is SignalKind.DIRECTIONAL
            and signal.direction is not SignalDirection.of_order_side(self._exit_side)
        ):
            return ExitDecision()

        losing = self._losing_layers(ctx)
        if len(losing) < self.min_losing_layers:
            return ExitDecision()
        if not any(item.id == position.id for item in losing):
            return ExitDecision()
        return ExitDecision(should_exit=True, force=True)

    @staticmethod
    def _losing_layers(ctx: ExitContext) -> list[GridPosition]:
        """全仓浮亏层: `quantity > 0` 且 `profit_and_loss_ratio(close) < 0`"""
        return [
            item
            for item in ctx.positions
            if item.quantity > 0 and item.profit_and_loss_ratio(ctx.close) < 0
        ]


class RestingTakeProfitPolicy:
    """盘中休息限价止盈单挂单价

    **不进 `ExitPolicyChain`**: 它不判断是否离场, 只提供挂单价。
    止盈率取自仓位的 `fixed_take_profit_rate`（与 `profit_level` 同源）。

    @param entry_side 策略的实际入场方向（多头为 BUY）
    """

    def __init__(self, entry_side: OrderSide) -> None:
        self._entry_side = entry_side

    def limit_price(self, position: GridPosition) -> float:
        return position.price * (
            1 + self._entry_side.to_int() * position.fixed_take_profit_rate
        )