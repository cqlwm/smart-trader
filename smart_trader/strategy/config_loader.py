"""按数据库配置装配策略任务（P3）

统一入口按每个配置行的 `data_source` 分别调用本加载器：`ws` 交给 WebSocket
事件循环、`timer` 交给定时拉取事件循环。启动时批量装配；运行中的热新增由
`StrategyRuntime` 对单条配置复用本加载器（见 .memory/01 第十五节）。

身份字段变更与启停仍要求重启：本加载器只负责构造新任务，不替换运行中的
策略实例。

空集合返回空列表: 统一入口以控制台为宿主, 没有可运行策略时仍须提供
配置与账本查看能力; 是否告警由调用方（`StrategyRuntime`）决定。
"""

from collections.abc import Callable, Iterable

from smart_trader.exchange.ports import MarketDataPort, TradingAccountPort
from smart_trader.model import DataSource, StrategyLifecycle
from smart_trader.storage.order_journal import OrderJournal
from smart_trader.storage.records import StrategyConfigRecord
from smart_trader.strategy.config_payload import StrategyConfigPayload
from smart_trader.strategy.signal_grid_strategy import SignalGridStrategy
from smart_trader.task.strategy_task import StrategyTask

_GUARD_LIFECYCLES = (StrategyLifecycle.DISABLING, StrategyLifecycle.GUARD)


def should_load(record: StrategyConfigRecord) -> bool:
    """启用配置正常加载; 停用流程/守护态配置以暂停态加载"""
    return record.enabled or record.lifecycle in _GUARD_LIFECYCLES


def build_strategy_tasks(
    records: Iterable[StrategyConfigRecord],
    *,
    data_source: DataSource,
    exchange_for: Callable[[str], TradingAccountPort],
    market: MarketDataPort,
    journal: OrderJournal,
) -> list[StrategyTask]:
    """把启用且数据源匹配的配置行装配为 StrategyTask 列表

    @param records 配置行（顺序即加载顺序, 便于复现）
    @param data_source 要装配的数据源类型
    @param exchange_for 按 account_id 解析交易/账户端口
    @param market 公共行情（与账户解耦; 所有策略共享）
    @param journal 账本（策略据此恢复活跃仓位）
    @return 匹配 data_source 的启用策略任务; 没有匹配项时为空列表
    @raise ValueError 载荷非法 / 账户解析失败
    """
    tasks: list[StrategyTask] = []
    for record in records:
        if not should_load(record):
            continue
        try:
            payload = StrategyConfigPayload.from_json(record.payload)
        except (ValueError, TypeError) as exc:
            raise ValueError(
                f"策略配置 {record.strategy_key} 无效: {exc}"
            ) from exc
        if payload.data_source is not data_source:
            continue
        config = payload.to_strategy_config(record.strategy_key)
        exchange = exchange_for(payload.account_id)
        strategy = SignalGridStrategy(
            config,
            trading=exchange,
            market=market,
            journal=journal,
            account=exchange,
        )
        if not record.desired_running or record.lifecycle is not StrategyLifecycle.ACTIVE:
            strategy.pause()
        tasks.append(StrategyTask(symbol=config.symbol, strategy=strategy))
    return tasks
