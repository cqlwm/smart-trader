"""StrategyConfigPayload 契约: 默认值 / JSON 往返 / 信号物化 / 模板转换"""

import json

import pytest
from pandas import DataFrame

from smart_trader.model import (
    DataSource,
    EntryMode,
    MarketSignal,
    OrderSide,
    OrderSizeUnit,
    PlaceOrderBehavior,
    PositionSide,
    SignalKind,
    StrategySignalType,
    Symbol,
)
from smart_trader.strategy.alpha_trend_signal.alpha_trend_signal import AlphaTrendSignal
from smart_trader.strategy.config_payload import StrategyConfigPayload
from smart_trader.strategy.inverted_signal import InvertedSignal
from smart_trader.strategy.signal import Signal
from smart_trader.strategy.signal_grid_config import SignalGridStrategyConfig


def _template_config() -> SignalGridStrategyConfig:
    return SignalGridStrategyConfig(
        symbol=Symbol(base="doge", quote="usdt"),
        timeframe="1m",
        position_side=PositionSide.SHORT,
        master_side=OrderSide.SELL,
        per_order_amount=500,
        grid_spacing_rate=0.0001,
        max_order=50,
        signal=AlphaTrendSignal(atr_multiple=1.5, period=10),
        signal_kind=SignalKind.TRIGGER,
        enable_single_layer_signal_stop_loss=True,
        fixed_rate_take_profit=True,
        fixed_take_profit_rate=0.005,
        strategy_key="signal_grid_short_sell_dogeusdt_1m",
        enable_order_stop_loss=True,
        order_stop_loss_rate=0.05,
    )


class _OtherSignal(Signal):
    def evaluate(self, klines: DataFrame) -> MarketSignal:
        return MarketSignal()


def test_defaults_describe_a_single_ws_alpha_strategy():
    payload = StrategyConfigPayload()

    assert payload.symbol == "DOGE/USDT"
    assert payload.timeframe == "1m"
    assert payload.data_source is DataSource.WS
    assert payload.signal_type is StrategySignalType.ALPHA_TREND
    assert payload.position_side is PositionSide.LONG
    assert payload.master_side is OrderSide.BUY
    assert payload.per_order_amount == pytest.approx(0.02)
    assert payload.per_order_unit is OrderSizeUnit.BASE
    assert payload.entry_mode is EntryMode.GRID
    assert payload.trend_spacing_rate is None
    assert payload.place_order_behavior is PlaceOrderBehavior.CHASER_OPEN


def test_trend_mode_allows_empty_grid_spacing():
    """顺势模式: 网格间距可为空, 模式与字段原样透传"""
    payload = StrategyConfigPayload(
        entry_mode=EntryMode.TREND,
        grid_spacing_rate=None,
        trend_spacing_rate=0.0002,
    )

    config = payload.to_strategy_config("trend_only")

    assert config.entry_mode is EntryMode.TREND
    assert config.grid_spacing_rate is None, "网格间距留空必须原样透传"
    assert config.trend_spacing_rate == pytest.approx(0.0002)


def test_json_roundtrip_preserves_entry_mode_and_absent_grid_spacing():
    payload = StrategyConfigPayload(
        entry_mode=EntryMode.TREND,
        grid_spacing_rate=None,
        trend_spacing_rate=0.0002,
    )

    restored = StrategyConfigPayload.from_json(payload.to_json())

    assert restored.entry_mode is EntryMode.TREND, "加仓模式不得在往返中丢失"
    assert restored.grid_spacing_rate is None, "网格间距留空不得在往返中变成默认值"
    assert restored.trend_spacing_rate == pytest.approx(0.0002)


def test_from_strategy_config_keeps_entry_mode():
    config = SignalGridStrategyConfig(
        symbol=Symbol(base="doge", quote="usdt"),
        timeframe="1m",
        strategy_key="trend_only",
        entry_mode=EntryMode.TREND,
        grid_spacing_rate=None,
        trend_spacing_rate=0.0002,
    )

    payload = StrategyConfigPayload.from_strategy_config(
        config, data_source=DataSource.TIMER
    )

    assert payload.entry_mode is EntryMode.TREND
    assert payload.grid_spacing_rate is None
    assert payload.trend_spacing_rate == pytest.approx(0.0002)


def test_grid_mode_requires_grid_spacing():
    with pytest.raises(ValueError, match="grid_spacing_rate 必填"):
        StrategyConfigPayload(entry_mode=EntryMode.GRID, grid_spacing_rate=None)


def test_grid_mode_rejects_trend_spacing():
    with pytest.raises(ValueError, match="trend_spacing_rate 必须为空"):
        StrategyConfigPayload(entry_mode=EntryMode.GRID, trend_spacing_rate=0.0002)


def test_trend_mode_requires_trend_spacing():
    with pytest.raises(ValueError, match="trend_spacing_rate 必填"):
        StrategyConfigPayload(entry_mode=EntryMode.TREND, grid_spacing_rate=None)


def test_trend_mode_rejects_grid_spacing():
    """默认网格间距 0.01 与 trend 模式冲突"""
    with pytest.raises(ValueError, match="grid_spacing_rate 必须为空"):
        StrategyConfigPayload(entry_mode=EntryMode.TREND, trend_spacing_rate=0.0002)


def test_strategy_config_rejects_mode_field_mismatch():
    with pytest.raises(ValueError, match="grid_spacing_rate 必填"):
        SignalGridStrategyConfig(
            symbol=Symbol(base="doge", quote="usdt"),
            timeframe="1m",
            strategy_key="no_spacing",
            entry_mode=EntryMode.GRID,
            grid_spacing_rate=None,
        )



def test_json_roundtrip_preserves_every_field():
    payload = StrategyConfigPayload.from_strategy_config(
        _template_config(), data_source=DataSource.TIMER
    )

    restored = StrategyConfigPayload.from_json(payload.to_json())

    assert restored == payload, "JSON 往返必须无损"
    assert restored.signal_kind is SignalKind.TRIGGER
    assert restored.enable_order_stop_loss is True
    assert restored.enable_single_layer_signal_stop_loss is True, (
        "单层信号止损开关必须随配置往返"
    )


def test_to_strategy_config_materializes_alpha_trend_signal():
    payload = StrategyConfigPayload(
        symbol="doge/usdt:usdt",
        timeframe="1m",
        data_source=DataSource.TIMER,
        signal_type=StrategySignalType.ALPHA_TREND,
        atr_multiple=1.7,
        period=12,
        position_side=PositionSide.SHORT,
        master_side=OrderSide.SELL,
        per_order_amount=123,
        per_order_unit=OrderSizeUnit.QUOTE,
    )

    config = payload.to_strategy_config("grid_doge_1m")

    assert payload.symbol == "DOGE/USDT", "symbol 必须规范化为大写 BASE/QUOTE"
    assert config.strategy_key == "grid_doge_1m"
    assert config.symbol == Symbol(base="DOGE", quote="USDT")
    assert isinstance(config.signal, AlphaTrendSignal)
    assert config.signal.atr_multiple == pytest.approx(1.7)
    assert config.signal.period == 12
    assert config.position_side is PositionSide.SHORT
    assert config.master_side is OrderSide.SELL
    assert config.per_order_amount == pytest.approx(123)
    assert config.per_order_unit is OrderSizeUnit.QUOTE


def test_to_strategy_config_uses_none_signal_when_disabled():
    payload = StrategyConfigPayload(signal_type=StrategySignalType.NONE)

    config = payload.to_strategy_config("plain_grid")

    assert config.signal is None, "signal_type=none 必须物化为无信号策略"


def test_to_strategy_config_materializes_inverted_alpha_trend_signal():
    """alpha_trend_inverse 物化为包装后的 AlphaTrendSignal, 指标参数透传"""
    payload = StrategyConfigPayload(
        signal_type=StrategySignalType.ALPHA_TREND_INVERSE,
        atr_multiple=1.7,
        period=12,
    )

    config = payload.to_strategy_config("inverse_doge_1m")

    assert isinstance(config.signal, InvertedSignal), (
        f"应物化为 InvertedSignal, 实际 {type(config.signal).__name__}"
    )
    inner = config.signal.inner
    assert isinstance(inner, AlphaTrendSignal), "内层必须是 AlphaTrendSignal"
    assert inner.atr_multiple == pytest.approx(1.7), "atr_multiple 必须透传"
    assert inner.period == 12, "period 必须透传"


def test_from_strategy_config_extracts_fields_and_signal_parameters():
    original = _template_config()

    payload = StrategyConfigPayload.from_strategy_config(
        original, data_source=DataSource.TIMER
    )

    assert payload.symbol == "DOGE/USDT"
    assert payload.timeframe == "1m"
    assert payload.data_source is DataSource.TIMER
    assert payload.signal_type is StrategySignalType.ALPHA_TREND
    assert payload.atr_multiple == pytest.approx(1.5)
    assert payload.period == 10
    assert payload.signal_kind is SignalKind.TRIGGER
    assert payload.position_side is PositionSide.SHORT
    assert payload.master_side is OrderSide.SELL
    assert payload.per_order_amount == pytest.approx(500)
    assert payload.per_order_unit is OrderSizeUnit.BASE
    assert payload.enable_order_stop_loss is True
    assert payload.order_stop_loss_rate == pytest.approx(0.05)


def test_from_strategy_config_accepts_none_signal_as_signal_type_none():
    config = SignalGridStrategyConfig(
        symbol=Symbol(base="doge", quote="usdt"),
        timeframe="1m",
        strategy_key="plain_grid",
        signal=None,
    )

    payload = StrategyConfigPayload.from_strategy_config(
        config, data_source=DataSource.WS
    )

    assert payload.signal_type is StrategySignalType.NONE
    assert payload.data_source is DataSource.WS


def test_from_strategy_config_extracts_inverted_signal_type():
    """反转信号回写为 alpha_trend_inverse, 指标参数从内层提取"""
    original = _template_config()
    original.signal = InvertedSignal(AlphaTrendSignal(atr_multiple=2.0, period=14))

    payload = StrategyConfigPayload.from_strategy_config(
        original, data_source=DataSource.TIMER
    )

    assert payload.signal_type is StrategySignalType.ALPHA_TREND_INVERSE, (
        f"应识别为反转信号, 实际 {payload.signal_type}"
    )
    assert payload.atr_multiple == pytest.approx(2.0), "内层 atr_multiple 必须提取"
    assert payload.period == 14, "内层 period 必须提取"


def test_json_roundtrip_preserves_inverted_signal_type():
    payload = StrategyConfigPayload(
        signal_type=StrategySignalType.ALPHA_TREND_INVERSE
    )

    restored = StrategyConfigPayload.from_json(payload.to_json())

    assert restored.signal_type is StrategySignalType.ALPHA_TREND_INVERSE, (
        "JSON 往返后反转信号类型不得丢失"
    )


def test_json_roundtrip_preserves_quote_size_unit():
    payload = StrategyConfigPayload(
        per_order_amount=100.0, per_order_unit=OrderSizeUnit.QUOTE
    )

    restored = StrategyConfigPayload.from_json(payload.to_json())

    assert restored.per_order_amount == pytest.approx(100.0)
    assert restored.per_order_unit is OrderSizeUnit.QUOTE, "金额单位不得在往返中丢失"


def test_negative_per_order_amount_is_rejected():
    with pytest.raises(ValueError):
        StrategyConfigPayload(per_order_amount=-1.0)


def test_from_strategy_config_rejects_inverted_unknown_signal():
    """包装器内层不是 AlphaTrendSignal 时同样拒绝"""
    config = SignalGridStrategyConfig(
        symbol=Symbol(base="doge", quote="usdt"),
        timeframe="1m",
        strategy_key="custom_signal",
        signal=InvertedSignal(_OtherSignal()),
    )

    with pytest.raises(TypeError, match="不支持的信号实现"):
        StrategyConfigPayload.from_strategy_config(
            config, data_source=DataSource.WS
        )


def test_from_strategy_config_rejects_unknown_signal_implementation():
    config = SignalGridStrategyConfig(
        symbol=Symbol(base="doge", quote="usdt"),
        timeframe="1m",
        strategy_key="custom_signal",
        signal=_OtherSignal(),
    )

    with pytest.raises(ValueError, match="不支持的信号实现"):
        StrategyConfigPayload.from_strategy_config(
            config, data_source=DataSource.WS
        )


@pytest.mark.parametrize("raw", ["", "   ", "DOGEUSDT", "DOGE/USDT/BTC"])
def test_invalid_symbol_is_rejected(raw: str):
    with pytest.raises(ValueError):
        StrategyConfigPayload(symbol=raw)


def test_empty_timeframe_is_rejected():
    with pytest.raises(ValueError):
        StrategyConfigPayload(timeframe="")


def test_unknown_field_is_rejected():
    data = json.loads(StrategyConfigPayload().to_json())
    data["unknown_field"] = 1

    with pytest.raises(ValueError):
        StrategyConfigPayload.model_validate(data)


def test_from_json_rejects_malformed_json():
    with pytest.raises(ValueError):
        StrategyConfigPayload.from_json("{not json")


def test_from_json_rejects_non_object_json():
    with pytest.raises(TypeError):
        StrategyConfigPayload.from_json("[]")


@pytest.mark.parametrize("field", ["period", "atr_multiple"])
def test_indicator_parameters_must_be_positive(field: str):
    data = json.loads(StrategyConfigPayload().to_json())
    data[field] = 0

    with pytest.raises(ValueError):
        StrategyConfigPayload.model_validate(data)


# ---- 轮次止盈 ----


def test_round_take_profit_defaults_are_disabled():
    """轮次止盈默认关闭: 存量配置行为不变"""
    payload = StrategyConfigPayload()

    assert payload.enable_round_take_profit is False
    assert payload.round_profit_target_ratio == pytest.approx(2.0)
    assert payload.round_min_profit_amount == pytest.approx(10.0)


def test_account_id_defaults_to_default_and_roundtrips():
    """账户默认 default, JSON 往返与策略配置物化保持一致"""
    payload = StrategyConfigPayload()

    assert payload.account_id == "default"

    payload = StrategyConfigPayload(account_id="ACC123")
    restored = StrategyConfigPayload.from_json(payload.to_json())
    config = restored.to_strategy_config("acc_strategy")

    assert restored.account_id == "ACC123"
    assert config.account_id == "ACC123"


def test_empty_account_id_is_rejected():
    with pytest.raises(ValueError):
        StrategyConfigPayload(account_id="")


def test_round_take_profit_json_roundtrip():
    """轮次参数可 JSON 往返并物化到策略配置"""
    payload = StrategyConfigPayload(
        entry_mode=EntryMode.TREND,
        grid_spacing_rate=None,
        trend_spacing_rate=0.0002,
        enable_round_take_profit=True,
        round_profit_target_ratio=3.0,
        round_min_profit_amount=25.0,
    )

    restored = StrategyConfigPayload.from_json(payload.to_json())
    config = restored.to_strategy_config("trend_round")

    assert restored.enable_round_take_profit is True
    assert config.enable_round_take_profit is True
    assert config.round_profit_target_ratio == pytest.approx(3.0)
    assert config.round_min_profit_amount == pytest.approx(25.0)


def test_round_take_profit_rejected_in_grid_mode():
    """轮次止盈当前只支持 trend 模式, 网格模式必须拒绝"""
    with pytest.raises(ValueError, match="entry_mode=trend"):
        StrategyConfigPayload(
            entry_mode=EntryMode.GRID,
            grid_spacing_rate=0.01,
            enable_round_take_profit=True,
        )


def test_from_strategy_config_copies_round_fields():
    """模板配置 → 载荷必须保留轮次参数"""
    config = SignalGridStrategyConfig(
        symbol=Symbol(base="doge", quote="usdt"),
        timeframe="1m",
        strategy_key="trend_round_copy",
        entry_mode=EntryMode.TREND,
        grid_spacing_rate=None,
        trend_spacing_rate=0.0002,
        enable_round_take_profit=True,
        round_profit_target_ratio=2.5,
        round_min_profit_amount=15.0,
    )

    payload = StrategyConfigPayload.from_strategy_config(
        config, data_source=DataSource.WS
    )

    assert payload.enable_round_take_profit is True
    assert payload.round_profit_target_ratio == pytest.approx(2.5)
    assert payload.round_min_profit_amount == pytest.approx(15.0)


@pytest.mark.parametrize(
    "field,value",
    [
        ("round_profit_target_ratio", 0),
        ("round_profit_target_ratio", -1),
        ("round_min_profit_amount", -1),
    ],
)
def test_round_take_profit_parameters_are_validated(field: str, value: float):
    data = json.loads(StrategyConfigPayload().to_json())
    data["entry_mode"] = "trend"
    data["grid_spacing_rate"] = None
    data["trend_spacing_rate"] = 0.0002
    data["enable_round_take_profit"] = True
    data[field] = value

    with pytest.raises(ValueError):
        StrategyConfigPayload.model_validate(data)
