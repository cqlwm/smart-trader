"""总览按账户分区: 配置归属 / 未归属分区 / 分区统计口径"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from smart_trader.api.app import create_app
from smart_trader.exchange.account_crypto import SecretCipher
from smart_trader.model import (
    DataSource,
    ExchangeAccountType,
    OrderSide,
    OrderStatus,
)
from smart_trader.storage.command_store import CommandStore
from smart_trader.storage.config_store import ConfigStore
from smart_trader.storage.exchange_account_store import ExchangeAccountStore
from smart_trader.storage.order_journal import OrderJournal
from smart_trader.storage.reader import OrderJournalReader
from smart_trader.strategy.config_payload import StrategyConfigPayload
from tests.api_harness import (
    AUTH_HEADERS,
    TEST_TOKEN,
    make_order,
    make_position,
    seed_position,
)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "overview.db"


@pytest.fixture
def journal(db_path: Path) -> Iterator[OrderJournal]:
    instance = OrderJournal(str(db_path))
    yield instance
    instance.close()


@pytest.fixture
def reader(db_path: Path, journal: OrderJournal) -> Iterator[OrderJournalReader]:
    instance = OrderJournalReader(str(db_path))
    yield instance
    instance.close()


@pytest.fixture
def configs(db_path: Path, journal: OrderJournal) -> Iterator[ConfigStore]:
    instance = ConfigStore(str(db_path))
    yield instance
    instance.close()


@pytest.fixture
def accounts(db_path: Path, journal: OrderJournal) -> Iterator[ExchangeAccountStore]:
    instance = ExchangeAccountStore(str(db_path), SecretCipher("master"))
    yield instance
    instance.close()


@pytest.fixture
def commands(db_path: Path, journal: OrderJournal) -> Iterator[CommandStore]:
    instance = CommandStore(str(db_path))
    yield instance
    instance.close()


@pytest.fixture
def client(
    reader: OrderJournalReader,
    commands: CommandStore,
    configs: ConfigStore,
    accounts: ExchangeAccountStore,
) -> Iterator[TestClient]:
    with TestClient(
        create_app(
            reader,
            commands,
            token=TEST_TOKEN,
            config_store=configs,
            account_store=accounts,
        ),
        headers=AUTH_HEADERS,
    ) as instance:
        yield instance


def _create_configs(
    store: ConfigStore, strategy_key: str, account_id: str, symbol: str
) -> None:
    payload = StrategyConfigPayload(
        account_id=account_id,
        symbol=symbol,
        timeframe="1m",
        data_source=DataSource.TIMER,
    )
    store.create(
        strategy_key=strategy_key,
        payload=payload.to_json(),
        enabled=False,
    )


def _seed_strategy(
    journal: OrderJournal,
    strategy_key: str,
    symbol: str,
    *,
    entry_price: float,
    exit_price: float,
    exit_qty: float,
    entry_qty: float = 10.0,
    active: bool = True,
    with_open_order: bool = False,
    with_unconfirmed_order: bool = False,
) -> None:
    """已实现盈亏由入场/出场成交派生: (exit - entry) × exit_qty"""
    position_id = f"POS_{strategy_key}"
    orders = [
        make_order(
            f"{strategy_key}-entry",
            position_id,
            strategy_key=strategy_key,
            symbol=symbol,
            side=OrderSide.BUY,
            status=OrderStatus.CLOSED,
            quantity=entry_qty,
            filled_qty=entry_qty,
            avg_price=entry_price,
        ),
        make_order(
            f"{strategy_key}-exit",
            position_id,
            strategy_key=strategy_key,
            symbol=symbol,
            side=OrderSide.SELL,
            status=OrderStatus.CLOSED,
            quantity=exit_qty,
            filled_qty=exit_qty,
            avg_price=exit_price,
        ),
    ]
    if with_open_order:
        orders.append(
            make_order(
                f"{strategy_key}-open-exit",
                position_id,
                strategy_key=strategy_key,
                symbol=symbol,
                side=OrderSide.SELL,
                status=OrderStatus.OPEN,
                quantity=1.0,
            )
        )
    if with_unconfirmed_order:
        orders.append(
            make_order(
                f"{strategy_key}-wal",
                position_id,
                strategy_key=strategy_key,
                symbol=symbol,
                side=OrderSide.SELL,
                status=None,
                quantity=1.0,
            )
        )
    seed_position(
        journal,
        make_position(
            position_id,
            strategy_key=strategy_key,
            symbol=symbol,
            active=active,
        ),
        orders,
    )


def _create_accounts(store: ExchangeAccountStore) -> None:
    store.create(
        name="实盘",
        account_type=ExchangeAccountType.LIVE,
        api_key="live-key",
        api_secret="live-secret",
        account_id="live",
    )
    store.create(
        name="演示",
        account_type=ExchangeAccountType.DEMO,
        api_key="demo-key",
        api_secret="demo-secret",
        account_id="demo",
        enabled=False,
    )
    store.create(
        name="模拟",
        account_type=ExchangeAccountType.PAPER,
        account_id="paper",
    )
    # 没有策略摘要的账户不应出现在总览
    store.create(
        name="空闲",
        account_type=ExchangeAccountType.PAPER,
        account_id="idle",
    )


def test_overview_groups_strategies_by_account(
    client: TestClient,
    journal: OrderJournal,
    configs: ConfigStore,
    accounts: ExchangeAccountStore,
):
    _create_accounts(accounts)
    _create_configs(configs, "live_strat", "live", "doge/usdt")
    _create_configs(configs, "demo_strat", "demo", "zec/usdt")
    _create_configs(configs, "paper_strat", "paper", "xrp/usdt")
    _seed_strategy(
        journal,
        "live_strat",
        "DOGE/USDT:USDT",
        entry_price=0.5,
        exit_price=3.0,
        exit_qty=5.0,
        with_open_order=True,
        with_unconfirmed_order=True,
    )
    _seed_strategy(
        journal,
        "demo_strat",
        "ZEC/USDT:USDT",
        entry_price=0.6,
        exit_price=0.3,
        exit_qty=10.0,
        entry_qty=100.0,
        active=False,
    )
    _seed_strategy(
        journal,
        "paper_strat",
        "XRP/USDT:USDT",
        entry_price=0.5,
        exit_price=1.0,
        exit_qty=2.0,
    )
    # 配置已删除的历史策略: 归属未知, 必须进入未归属分区
    _seed_strategy(
        journal,
        "orphan_strat",
        "ADA/USDT:USDT",
        entry_price=0.5,
        exit_price=7.5,
        exit_qty=1.0,
    )

    body = cast(dict[str, Any], client.get("/api/overview").json())

    assert "strategy_count" not in body, "不得再返回跨账户合计"
    assert [item["account_id"] for item in body["accounts"]] == [
        "live",
        "demo",
        "paper",
    ], "分区顺序必须是实盘 → Demo → 模拟"

    live = body["accounts"][0]
    assert live["account_name"] == "实盘"
    assert live["account_type"] == "live"
    assert live["account_enabled"] is True
    assert live["strategy_count"] == 1
    assert live["active_position_count"] == 1
    assert live["archived_position_count"] == 0
    assert live["open_order_count"] == 1
    assert live["unconfirmed_order_count"] == 1
    assert live["realized_pnl_total"] == pytest.approx(12.5)
    assert live["realized_pnl_active"] == pytest.approx(12.5)
    assert [item["strategy_key"] for item in live["strategies"]] == [
        "live_strat"
    ]
    assert live["strategies"][0]["account_id"] == "live", (
        "离线策略的账户归属必须来自配置, 不能依赖运行态心跳"
    )
    assert any(
        alert["code"] == "unconfirmed_order" for alert in live["alerts"]
    ), "未确认订单告警必须归属到对应账户"

    demo = body["accounts"][1]
    assert demo["account_name"] == "演示"
    assert demo["account_enabled"] is False
    assert demo["active_position_count"] == 0
    assert demo["archived_position_count"] == 1
    assert demo["realized_pnl_total"] == pytest.approx(-3.0)
    assert demo["realized_pnl_active"] == 0.0

    paper = body["accounts"][2]
    assert paper["account_type"] == "paper"
    assert paper["active_position_count"] == 1
    assert paper["realized_pnl_total"] == pytest.approx(1.0)

    unassigned = body["unassigned"]
    assert unassigned is not None
    assert unassigned["account_id"] is None
    assert unassigned["account_name"] == "未归属"
    assert unassigned["account_type"] is None
    assert unassigned["strategy_count"] == 1
    assert unassigned["realized_pnl_total"] == pytest.approx(7.0)
    assert [item["strategy_key"] for item in unassigned["strategies"]] == [
        "orphan_strat"
    ]


def test_overview_has_no_unassigned_when_every_strategy_has_account(
    client: TestClient,
    journal: OrderJournal,
    configs: ConfigStore,
    accounts: ExchangeAccountStore,
):
    _create_accounts(accounts)
    _create_configs(configs, "live_strat", "live", "doge/usdt")
    _seed_strategy(
        journal,
        "live_strat",
        "DOGE/USDT:USDT",
        entry_price=0.5,
        exit_price=0.7,
        exit_qty=1.0,
    )

    body = cast(dict[str, Any], client.get("/api/overview").json())

    assert body["unassigned"] is None
    assert len(body["accounts"]) == 1


def test_strategies_summary_uses_config_account_for_offline_strategy(
    client: TestClient,
    journal: OrderJournal,
    configs: ConfigStore,
    accounts: ExchangeAccountStore,
):
    _create_accounts(accounts)
    _create_configs(configs, "live_strat", "live", "doge/usdt")
    _seed_strategy(
        journal,
        "live_strat",
        "DOGE/USDT:USDT",
        entry_price=0.5,
        exit_price=0.7,
        exit_qty=1.0,
    )

    items = cast(list[dict[str, Any]], client.get("/api/strategies").json())

    assert len(items) == 1
    assert items[0]["account_id"] == "live"
