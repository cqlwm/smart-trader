"""存储层 schema 与冻结契约的等价性测试

`schema.py` 的 SQLAlchemy 元数据建出的库结构, 必须与硬编码 DDL
（本文件底部的冻结快照）完全一致: 列名 / 类型 / NOT NULL / 默认值 / 主键 / 索引。

这份快照是"库结构契约":
- 有意变更库结构时, 必须同步更新本快照;
- 无意的结构漂移（改漏一列、类型写错、索引丢失）会在本测试中被抓住。

归一化说明: SQLite 对 `TEXT PRIMARY KEY` 不隐含 NOT NULL（历史遗留行为）,
SQLAlchemy 建表会显式 NOT NULL; 两者语义等价, 比较时按 `notnull or pk` 归一。
"""

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text

from smart_trader.storage import schema
from smart_trader.storage.order_journal import OrderJournal

_TABLES = (
    "grid_positions",
    "orders",
    "commands",
    "strategy_configs",
    "position_acks",
    "strategy_kline_state",
    "strategy_rounds",
    "exchange_accounts",
    "paper_account_state",
    "paper_orders",
    "paper_positions",
)


def _normalize_columns(
    rows: list[tuple[Any, ...]],
) -> list[tuple[Any, ...]]:
    """PRAGMA table_info 归一化: (列名, 类型, notnull或pk, 默认值, pk)"""
    return [(row[1], row[2], row[3] or row[5], row[4], row[5]) for row in rows]


def _snapshot(
    execute: Callable[[str], list[tuple[Any, ...]]],
) -> dict[str, dict[str, Any]]:
    """库结构快照: 每张表的列定义与索引（索引名 + 索引列）"""
    snapshot: dict[str, dict[str, Any]] = {}
    for table in _TABLES:
        columns = _normalize_columns(execute(f"PRAGMA table_info({table})"))
        index_names = sorted(str(row[1]) for row in execute(f"PRAGMA index_list({table})"))
        indexes = {
            name: [tuple(row) for row in execute(f"PRAGMA index_info({name})")]
            for name in index_names
        }
        snapshot[table] = {"columns": columns, "indexes": indexes}
    return snapshot


def _frozen_snapshot() -> dict[str, dict[str, Any]]:
    """契约基准: 冻结 DDL 建出的结构"""
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(_FROZEN_DDL)
        return _snapshot(
            lambda sql: [tuple(row) for row in conn.execute(sql).fetchall()]
        )
    finally:
        conn.close()


def _metadata_snapshot() -> dict[str, dict[str, Any]]:
    """schema.metadata 建出的结构"""
    engine = create_engine("sqlite://")
    try:
        with engine.connect() as conn:
            schema.metadata.create_all(conn)
            return _snapshot(
                lambda sql: [tuple(row) for row in conn.execute(text(sql))]
            )
    finally:
        engine.dispose()


def _journal_file_snapshot(tmp_path: Path) -> dict[str, dict[str, Any]]:
    """OrderJournal 通过真实文件路径建出的结构"""
    path = str(tmp_path / "schema.db")
    journal = OrderJournal(path)
    journal.close()
    conn = sqlite3.connect(path)
    try:
        return _snapshot(
            lambda sql: [tuple(row) for row in conn.execute(sql).fetchall()]
        )
    finally:
        conn.close()


class TestSchemaEquivalence:
    def test_metadata_matches_frozen_contract(self):
        assert _metadata_snapshot() == _frozen_snapshot(), (
            "schema.metadata 建出的库结构必须与冻结契约完全一致"
        )

    def test_journal_created_database_matches_frozen_contract(self, tmp_path: Path):
        assert _journal_file_snapshot(tmp_path) == _frozen_snapshot(), (
            "OrderJournal 实际建出的库结构必须与冻结契约完全一致"
        )

    def test_metadata_defines_exactly_expected_tables(self):
        assert set(schema.metadata.tables) == set(_TABLES), (
            "metadata 只应包含账本两张表 + commands 控制面表 + strategy_configs 配置表,"
            " 不得多也不得少"
        )


# ---- 旧版 DDL（closed_reason 引入前的存量库结构, 供迁移测试建档） ----

_PRE_REASON_DDL = """
CREATE TABLE grid_positions (
    id TEXT PRIMARY KEY,
    strategy_key TEXT NOT NULL,
    symbol TEXT NOT NULL,
    position_side TEXT NOT NULL,
    main_order_side TEXT NOT NULL,
    opening_quantity REAL NOT NULL DEFAULT 0,
    opening_price REAL NOT NULL DEFAULT 0,
    fixed_take_profit_rate REAL NOT NULL,
    signal_min_take_profit_rate REAL NOT NULL,
    enable_stop_loss INTEGER NOT NULL DEFAULT 0,
    stop_loss_rate REAL NOT NULL DEFAULT 0,
    enable_trailing_stop INTEGER NOT NULL DEFAULT 0,
    trailing_stop_rate REAL NOT NULL DEFAULT 0,
    trailing_stop_activation_rate REAL NOT NULL DEFAULT 0,
    trailing_stop_price REAL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_grid_positions_strategy ON grid_positions(strategy_key, active);

CREATE TABLE orders (
    order_id TEXT PRIMARY KEY,
    grid_position_id TEXT NOT NULL,
    strategy_key TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    type TEXT NOT NULL,
    price REAL,
    quantity REAL NOT NULL DEFAULT 0,
    filled_qty REAL NOT NULL DEFAULT 0,
    avg_price REAL,
    status TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_orders_position ON orders(grid_position_id);
CREATE INDEX idx_orders_pending ON orders(strategy_key, status);
"""


def create_pre_reason_database(
    db_path: str, with_position: bool = False, strategy_key: str = "dogeusdt_long_buy_1m"
) -> None:
    """用旧版 DDL(无 closed_reason 列)建一个存量库, 可选预置一条活跃仓位"""
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(_PRE_REASON_DDL)
        if with_position:
            conn.execute(
                "INSERT INTO grid_positions (id, strategy_key, symbol, position_side,"
                " main_order_side, fixed_take_profit_rate,"
                " signal_min_take_profit_rate, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "POS-LEGACY",
                    strategy_key,
                    "DOGE/USDT:USDT",
                    "long",
                    "buy",
                    0.01,
                    0.002,
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                ),
            )
        conn.commit()
    finally:
        conn.close()


# ---- 冻结契约（硬编码 DDL 快照, 勿随手修改, 见文件头说明） ----

_FROZEN_DDL = """
CREATE TABLE IF NOT EXISTS grid_positions (
    id TEXT PRIMARY KEY,
    strategy_key TEXT NOT NULL,
    symbol TEXT NOT NULL,
    position_side TEXT NOT NULL,
    main_order_side TEXT NOT NULL,
    opening_quantity REAL NOT NULL DEFAULT 0,
    opening_price REAL NOT NULL DEFAULT 0,
    fixed_take_profit_rate REAL NOT NULL,
    signal_min_take_profit_rate REAL NOT NULL,
    enable_stop_loss INTEGER NOT NULL DEFAULT 0,
    stop_loss_rate REAL NOT NULL DEFAULT 0,
    enable_trailing_stop INTEGER NOT NULL DEFAULT 0,
    trailing_stop_rate REAL NOT NULL DEFAULT 0,
    trailing_stop_activation_rate REAL NOT NULL DEFAULT 0,
    trailing_stop_price REAL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_reason TEXT,
    round_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_grid_positions_strategy ON grid_positions(strategy_key, active);
CREATE INDEX IF NOT EXISTS idx_grid_positions_round ON grid_positions(round_id);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    grid_position_id TEXT NOT NULL,
    strategy_key TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    type TEXT NOT NULL,
    price REAL,
    quantity REAL NOT NULL DEFAULT 0,
    filled_qty REAL NOT NULL DEFAULT 0,
    avg_price REAL,
    status TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_position ON orders(grid_position_id);
CREATE INDEX IF NOT EXISTS idx_orders_pending ON orders(strategy_key, status);

CREATE TABLE IF NOT EXISTS commands (
    id TEXT PRIMARY KEY,
    strategy_key TEXT,
    action TEXT NOT NULL,
    status TEXT NOT NULL,
    params TEXT NOT NULL DEFAULT '{}',
    result TEXT,
    requested_by TEXT NOT NULL DEFAULT 'web',
    idempotency_key TEXT UNIQUE,
    requested_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_commands_status ON commands(status, requested_at);
CREATE INDEX IF NOT EXISTS idx_commands_strategy ON commands(strategy_key, requested_at);

CREATE TABLE IF NOT EXISTS strategy_configs (
    strategy_key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    version INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_by TEXT NOT NULL DEFAULT 'web',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    desired_running INTEGER NOT NULL DEFAULT 1,
    lifecycle TEXT NOT NULL DEFAULT 'active',
    disable_policy TEXT,
    disable_requested_at TEXT,
    disable_completed_at TEXT,
    disable_error TEXT
);

CREATE TABLE IF NOT EXISTS position_acks (
    id TEXT PRIMARY KEY,
    strategy_key TEXT NOT NULL,
    symbol TEXT NOT NULL,
    position_side TEXT NOT NULL,
    external_qty REAL NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    acknowledged_by TEXT NOT NULL DEFAULT 'web',
    acknowledged_at TEXT NOT NULL,
    revoked_at TEXT,
    revoked_by TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_position_acks_active ON position_acks(strategy_key, status);

CREATE TABLE IF NOT EXISTS strategy_kline_state (
    strategy_key TEXT PRIMARY KEY,
    last_finished_kline_ms INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS strategy_rounds (
    id TEXT PRIMARY KEY,
    strategy_key TEXT NOT NULL,
    seq INTEGER NOT NULL,
    status TEXT NOT NULL,
    close_reason TEXT,
    realized_baseline REAL NOT NULL DEFAULT 0,
    max_loss REAL NOT NULL DEFAULT 0,
    realized_pnl REAL NOT NULL DEFAULT 0,
    unrealized_pnl REAL NOT NULL DEFAULT 0,
    total_pnl REAL NOT NULL DEFAULT 0,
    target_amount REAL NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    triggered_at TEXT,
    closed_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_strategy_rounds_current ON strategy_rounds(strategy_key, status);
CREATE INDEX IF NOT EXISTS idx_strategy_rounds_seq ON strategy_rounds(strategy_key, seq);

CREATE TABLE IF NOT EXISTS exchange_accounts (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    exchange TEXT NOT NULL,
    account_type TEXT NOT NULL,
    api_key_encrypted TEXT,
    api_secret_encrypted TEXT,
    api_key_hint TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'unvalidated',
    last_validated_at TEXT,
    validation_error TEXT,
    paper_initial_balance REAL NOT NULL DEFAULT 10000,
    paper_fee_rate REAL NOT NULL DEFAULT 0.0005,
    paper_slippage_rate REAL NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL DEFAULT 'web',
    updated_by TEXT NOT NULL DEFAULT 'web',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_account_state (
    account_id TEXT PRIMARY KEY,
    initial_balance REAL NOT NULL,
    cash_balance REAL NOT NULL,
    realized_pnl REAL NOT NULL DEFAULT 0,
    fees_paid REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_orders (
    account_id TEXT NOT NULL,
    custom_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity REAL NOT NULL,
    price REAL,
    filled_qty REAL NOT NULL DEFAULT 0,
    avg_price REAL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_id, custom_id)
);
CREATE INDEX IF NOT EXISTS idx_paper_orders_symbol ON paper_orders(account_id, symbol, status);

CREATE TABLE IF NOT EXISTS paper_positions (
    account_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    position_side TEXT NOT NULL,
    quantity REAL NOT NULL,
    avg_price REAL NOT NULL DEFAULT 0,
    realized_pnl REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_id, symbol)
);
"""
