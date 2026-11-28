"""信号网格策略的配置与平仓结果契约"""

from pydantic import BaseModel, ConfigDict, Field, model_validator

from smart_trader.model import (
    EntryMode,
    OrderSide,
    OrderSizeUnit,
    PlaceOrderBehavior,
    PositionSide,
    SignalKind,
    Symbol,
)
from smart_trader.strategy.grid_position import GridPosition
from smart_trader.strategy.signal import Signal


def validate_spacing_mode(
    entry_mode: EntryMode,
    grid_spacing_rate: float | None,
    trend_spacing_rate: float | None,
) -> None:
    """校验加仓模式与间距字段的一致性

    - `grid`: 网格间距必填, 顺势间距必须为空;
    - `trend`: 顺势间距必填, 网格间距必须为空。

    @raise ValueError: 模式要求的字段为空, 或无关字段非空
    """
    if entry_mode is EntryMode.GRID:
        if grid_spacing_rate is None:
            raise ValueError("entry_mode=grid 时 grid_spacing_rate 必填")
        if trend_spacing_rate is not None:
            raise ValueError("entry_mode=grid 时 trend_spacing_rate 必须为空")
        return
    if trend_spacing_rate is None:
        raise ValueError("entry_mode=trend 时 trend_spacing_rate 必填")
    if grid_spacing_rate is not None:
        raise ValueError("entry_mode=trend 时 grid_spacing_rate 必须为空")


class SignalGridStrategyConfig(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    symbol: Symbol
    timeframe: str
    position_side: PositionSide = PositionSide.LONG
    master_side: OrderSide = OrderSide.BUY
    # 单层规模: amount + unit 是唯一来源; quote 单位在开仓时按收盘价折算数量
    per_order_amount: float = Field(default=0.02, ge=0)
    per_order_unit: OrderSizeUnit = OrderSizeUnit.BASE
    # 加仓间距口径: grid = 网格间距, trend = 顺势阶梯;
    # 必须与间距字段一致（见 validate_spacing_mode）
    entry_mode: EntryMode = EntryMode.GRID
    # 加仓间距阈值, 正负号决定语义(见 GridSpacingGate):
    #   正数: 单向 —— 仅亏损方向走出间距后加仓
    #   负数: 双向距离限制 —— 距基准仓位不超过 |值| 即加仓(盈利方向也放行)
    # 仅 grid 模式填写; trend 模式必须为空
    grid_spacing_rate: float | None = 0.01
    # 顺势加仓间距: 仅 trend 模式填写; 以最外层仓位为基准, 盈利方向
    # 走出间距才加仓（只有一层时第二层无条件加仓, 两层以上另允许收盘价落在
    # 最外层两层开仓价之间的小回踩加仓）
    trend_spacing_rate: float | None = None
    max_order: int = 10000
    highest_price: float = 1000000
    lowest_price: float = 0

    # 行情信号: 唯一的决策注入点, 闸门链与策略链共享同一实例
    signal: Signal | None = None
    # 信号种类: TRIGGER=无方向倾向(任何非中性信号都触发) / DIRECTIONAL=有方向倾向
    signal_kind: SignalKind = SignalKind.DIRECTIONAL

    # 信号止盈: 反向信号命中且该层**浮盈**（close 在成本价盈利侧）时离场
    # （非 force —— 已有出场挂单的盈利层保留原挂单不重复挂）
    enable_signal_take_profit: bool = True
    # 信号止损: 反向信号命中且全仓浮亏层 >= 2 时, 全部浮亏层强制离场
    # （force 撤单重挂; 少于两层浮亏不触发, 避免震荡磨损）
    enable_signal_stop_loss: bool = False
    # 单层信号止损: 把上述触发门槛从两层降为一层（独立开关, 默认关闭）
    enable_single_layer_signal_stop_loss: bool = False

    # 固定比例止盈
    fixed_rate_take_profit: bool = False
    # 当fixed_rate_take_profit为True时, 是否使用限价单止盈
    # 开启会在入场订单完成之后创建止盈订单(默认情况下只有K线的收盘价达到止盈标准时才会触发止盈)
    take_profit_use_limit_order: bool = False
    # 固定比例止盈率
    fixed_take_profit_rate: float = 0.006

    # 轮次止盈（仅 trend 模式）: 本轮累计盈亏 >= max(ratio × R, 最小盈利)
    # R = 本轮累计盈亏最低点的绝对值（含单层止损产生的已实现亏损）
    enable_round_take_profit: bool = False
    round_profit_target_ratio: float = Field(default=2.0, gt=0)
    round_min_profit_amount: float = Field(default=10.0, ge=0)

    place_order_behavior: PlaceOrderBehavior = PlaceOrderBehavior.CHASER_OPEN

    # 账本归属键: 多策略共享一个数据库, 按此键存取订单
    strategy_key: str
    # 交易所账户: 创建策略时选择, 之后不可修改
    account_id: str = Field(default="default", min_length=1)

    # 达到最大订单数全部止损
    enable_max_order_stop_loss: bool = False
    # 止损后暂停策略
    paused_after_stop_loss: bool = True
    # 单笔订单止损
    enable_order_stop_loss: bool = False
    order_stop_loss_rate: float = Field(default=0.05, ge=0)
    # 跟踪止损
    enable_trailing_stop: bool = False
    trailing_stop_rate: float = 0.02
    trailing_stop_activation_profit_rate: float = 0.01

    @model_validator(mode="after")
    def _require_consistent_spacing(self) -> "SignalGridStrategyConfig":
        """加仓模式必须与间距字段一致"""
        validate_spacing_mode(
            self.entry_mode, self.grid_spacing_rate, self.trend_spacing_rate
        )
        return self

    @model_validator(mode="after")
    def _require_trend_for_round_take_profit(self) -> "SignalGridStrategyConfig":
        """轮次止盈当前只支持趋势模式"""
        if self.enable_round_take_profit and self.entry_mode is not EntryMode.TREND:
            raise ValueError("enable_round_take_profit 仅支持 entry_mode=trend")
        return self


class CloseOutcome(BaseModel):
    """一次平仓检查的结果

    @param acted 本根K线是否产生过平仓动作(挂出场单 / 撤单 / 归档);
        平仓优先于开仓 —— acted 为真时本根K线不再开仓
    @param exit_settled 强制结算后可平量耗尽的仓位（出场结算语义归档）
    @param entry_discarded 未成交入场单被撤后归零的仓位（入场丢弃语义归档）
    """

    acted: bool = False
    exit_settled: list[GridPosition] = []
    entry_discarded: list[GridPosition] = []
